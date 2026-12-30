---
name: haiku-dispatch
description: Run a GitHub issue pipeline from a lightweight coordinator. Watch a repo for open issues labelled "ready" whose Depends on prerequisites are merged, claim each one by removing the label, and hand it to an Opus implementer that uses the arbiter skill and a Codex review. Then drive the PR through Codex review and remediation cycles, merging automatically where the repo's policy allows. Use when the user asks to monitor issues, pick up ready tickets, dispatch implementation, or auto-merge PRs.
---

# haiku-dispatch

The coordinator (Haiku) watches, claims, dispatches, and drives gates. It never implements and never makes technical acceptance decisions. The implementer reads tickets; Codex reviews; the scripted gates decide merges.

All GitHub state logic lives in `scripts/dispatch.py` (stdlib Python, tests in `tests/`). Run it as:

```
DISPATCH="python3 ~/.claude/skills/haiku-dispatch/scripts/dispatch.py"
```

Per-repo policy lives in `~/.claude/state/haiku-dispatch/config.json`:

```json
{"repos": {"<owner>/<repo>": {"auto_merge": true, "max_remediation_cycles": 5, "after_cycle_limit": "file_and_merge", "blocking_severities": ["High"], "merge_method": "squash"}}}
```

`auto_merge` defaults to false. With it off, the pipeline stops at `ready` and a human merges. `max_remediation_cycles` defaults to 3. `after_cycle_limit` defaults to `escalate`; set it to `file_and_merge` for a prototype repo to file leftover findings as issues and merge (see section 4). `blocking_severities` (default: every severity) lists the Codex finding severities that require remediation under `file_and_merge`. The working repository uses `["High"]`. Claim and state records live beside it, in `<owner>__<repo>.json`.

## 1. Dependencies

An issue declares prerequisites with a standalone line in its body:

```
Depends on: none
Depends on: #5
Depends on: #6, #2
```

All listed prerequisites are conjunctive. The resolver applies these rules:

- Only standalone `Depends on:` lines count. Code fences, prose references and `Blocks` lines are ignored. An issue with no such line is treated as `none` and the plan notes it.
- A prerequisite is satisfied only when it is closed as completed **and** a merged PR closing it has landed in the target branch.
- An open PR does not satisfy. A closed unmerged PR does not satisfy.
- Closed as not planned or duplicate: escalate for a human.
- Closed as completed with no merged PR into the target: escalate, because integration cannot be verified.
- Merged into a non-target branch: unsatisfied, reported as not integrated.
- Self-references, cycles, malformed declarations, missing or inaccessible issues: escalate. Dependencies are resolved recursively, so a malformed prerequisite blocks everything above it.

Ready is human authorization to implement. Issues without `ready` are never dispatched, whatever their dependencies.

## 2. Watch

Start the watch with the Monitor tool, persistent:

```
python3 -u ~/.claude/skills/haiku-dispatch/scripts/dispatch.py watch --repo <owner/repo> --max-concurrent 2 --interval 60
```

It re-evaluates every cycle and prints:

- `CANDIDATE #n: title`: eligible and within capacity. Claim it.
- `BLOCKED #n: waiting on ...`: printed on change only.
- `ERROR #n: ... (needs human review)`: printed on change only.
- `PR_ACTION #n (PR #p): action - reasons`: a claimed PR needs the next pipeline step. Printed on change, `wait` excluded.
- `MONITOR_ERROR`: a gh call failed. Keep watching.

The Monitor tool expires after a short window whatever timeout is requested. When it expires, re-arm it. Once re-armed, a plan run also picks up blocked issues that have since unblocked, because prerequisites are re-read every cycle.

### Keeping the watch alive across compaction

Do not rely on remembering to re-arm. Schedule a recurring re-arm check with CronCreate, so the watch comes back without a human or a fresh turn:

1. Check CronList first. If a job whose prompt mentions `dispatch.py watch` for this repo already exists, do not create another.
2. Otherwise create one with `CronCreate`, `recurring: true`, cron `3,13,23,33,43,53 * * * *`. It runs every 10 minutes, which is shorter than the Monitor window, so a gap after expiry is at most about 10 minutes plus scheduler lateness. Off-minute picks avoid :00 and :30.
3. The prompt must be self-contained, because it runs after compaction. It should:
   - run `ps -o pid,command -ax | grep "dispatch.py watch" | grep -v grep | grep -v zsh` and do nothing else if a watch is running;
   - otherwise start the Monitor tool with the same description, `timeout_ms` 1800000, and the watch command from section 2;
   - never start a second watch, kill processes, change labels or comment on GitHub;
   - route any `PR_ACTION` or `CANDIDATE` event through this skill and AGENTS.md.

Limits to tell the user:
- CronCreate jobs are session-only. They survive compaction in the same session but end when Claude exits.
- Recurring jobs auto-expire after 30 days.
- Ticks run up to 50% of their period late, so a tick can be up to 5 minutes late.

Put the cron job ID in the compaction summary, so the resumed session can check it with CronList and can cancel it with CronDelete when the run is finished.

## 3. Claim and dispatch

### Before each dispatch

Run this before every claim, and again whenever a worker slot opens. A `CANDIDATE` event starts it; it does not authorize a claim by itself.

1. **Pull main.** In the main checkout (`<main checkout>`): `git pull --ff-only origin main`. If that fails, stop and report. Record the base SHA with `git rev-parse origin/main`.
2. **Read AGENTS.md from main.** Use `git show origin/main:AGENTS.md`, not the working copy or a remembered version. Apply its sections on dispatch priority, issue dependencies, parallel work and current ticket boundaries.
3. **Rank the eligible set.** Start from `plan`'s dispatch list only: ready, prerequisites satisfied, unclaimed. Order by priority label: `priority:P0` through `priority:P5`, lowest number first. An unlabeled issue counts as P2. Read the tier definitions from AGENTS.md on main each time, since they change. If an issue carries conflicting priority labels, flag it for cleanup and use the lower urgency. Within a tier, prefer the issue with the most direct open ready dependents, counting standalone `Depends on:` declarations only. Break remaining ties by lowest issue number.
4. **Check parallel-work rules.** Check active claims in the dispatcher's state, open PRs and active branches. Never launch a second worker for an existing claim. If the candidate's ownership in AGENTS.md conflicts with an active claim (one writer per shared function or schema), leave it ready and take the next eligible issue. A shared file alone is not a conflict.
5. **Claim the top candidate** with the command below. Then give its implementer the base SHA from step 1.
6. **Report** any higher-priority issue that is blocked, with its blocker, and any deferred candidates with the reason.

`plan` and `watch` rank eligible issues before applying worker capacity. Take eligible P0 work at the next free slot. Check ownership before claiming and leave active workers in place. After updating the dispatcher, reload the local instructions and restart the watcher so it uses the new code.

On `CANDIDATE #n`, after the steps above:

```
$DISPATCH claim --repo <REPO> --issue <n> --max-concurrent 2
```

`claim` re-reads everything under a lock: the ready label, the claim record, capacity, and the dependency graph. It removes `ready`, verifies the removal, and records the claim with its branch name. It prints the prerequisites with their merged PR numbers. If any check fails it refuses, changes nothing, and exits 1.

Then spawn an Opus implementer with the Agent tool: `subagent_type` general-purpose, `model` opus, `isolation` worktree, `run_in_background` true. Its prompt must tell it to:

1. Fetch the ticket: `gh issue view <n> -R <REPO> --json title,body`. The issue is the spec, and its checklist and acceptance checks are the definition of done. Read the prerequisite issues and the merged PR references listed in the claim output.
2. Read AGENTS.md and README.md first and follow them. AGENTS.md is read at the base SHA the coordinator gives, which is `origin/main` at dispatch time. Follow its parallel-work rules and ticket boundaries for any shared function or schema you touch.
3. Invoke the `arbiter` skill and run the implementation through it.
4. Install dependencies from the lockfile in the fresh worktree. Do not copy node_modules. Run the tests.
5. Commit to the branch named in the claim output.
6. Run its own Codex pre-review: write a prompt to scratchpad with the issue and `git diff main...HEAD`, run `codex exec -s read-only - < prompt`, evaluate each finding through the arbiter process, fix the valid ones, and rerun Codex once.
7. Push, then open a PR with `gh pr create -R <REPO>`. The body includes `Closes #<n>`, the base SHA it started from, the functions and schemas it changed, a summary, test results, the Codex review section, and known limitations.
8. Report the PR number back to the coordinator.

Do not merge. Do not force-push. Do not add or remove labels. Do not run `pkill`, `killall`, or any command that terminates processes. Stop only test browsers you started, by their own PID. A previous implementer's process-killing command closed apps on the user's machine.

When the implementer reports a PR, attach it:

```
$DISPATCH attach --repo <REPO> --issue <n> --pr <pr>
```

## 4. PR pipeline

Once a PR is attached, the watch reports `PR_ACTION`. Act on the action from `assess`, which is the gate:

```
$DISPATCH assess --repo <REPO> --issue <n>
```

| action | what the coordinator does |
|---|---|
| `review` | Run `$DISPATCH review --repo <REPO> --issue <n>`. This runs Codex on the PR head, read-only, against the issue, and records the verdict and the report path. |
| `remediate` | Run `$DISPATCH remediate --repo <REPO> --issue <n>`. It spends one cycle and prints the report path. Dispatch an Opus remediation agent (below). Then re-assess. |
| `wait` | Nothing. Checks are pending. |
| `ready` | Auto-merge is off for this repo. Report the PR to the user. Stop. |
| `file_followups` | Under `file_and_merge`, either the cycle limit is spent with findings still open, or only advisory (non-blocking) findings remain. Each finding is filed as an issue before the PR merges. Spawn an Opus agent (below) to file one GitHub issue per remaining actionable finding. Then run `$DISPATCH followups --repo <REPO> --issue <n> --issues <a,b,...>`. It checks each issue is open, not labelled `ready`, and carries a `priority:P0`–`P5` label, and records it against this head. Then re-assess, which goes to `merge` when the gates pass. |
| `merge` | Run `$DISPATCH merge --repo <REPO> --issue <n>`. |
| `escalate` | Run `$DISPATCH escalate --repo <REPO> --issue <n> --reason "..."` and report to the user. |
| `merged` | Nothing left to do on the PR. |

**Remediation agent.** Spawn an Opus agent in a worktree on the PR branch. Its prompt includes the issue number, the PR number, the branch, and the Codex report file, which it must read as data. It must:

1. Use the `arbiter` skill to evaluate each finding. Fix the valid blocking findings (High, under the working repository's policy), with tests. Reject the wrong ones with reasons. Other findings may be fixed if cheap, but they do not have to be; unfixed ones are filed as issues.
2. For a failing check, fix the failure. For a merge conflict, merge the base branch and resolve. For a branch that is behind, merge the base branch in.
3. Run the tests, commit, and push to the same branch. Do not force-push. Do not merge. Do not change labels.
4. Report back, with the rejected findings and their reasons.

Then the coordinator runs `review` again on the new head. Codex must verify, and the cycle limit applies.

**QA policy.** On a prototype repo with `after_cycle_limit: file_and_merge` (the working repository):

1. Only blocking findings trigger remediation. On the working repository those are High findings, plus failing checks and conflicts. Run up to five remediation cycles per PR. Each cycle is followed by a Codex review on the new head.
2. Merge immediately when a review passes. Medium and Low findings are advisory: they never count against the merge. They are filed as issues (`file_followups`), each with a priority label chosen from AGENTS.md, so they are prioritized in the backlog. Then the PR merges without another cycle. A review with no readable findings, or an unrecognised severity, counts as blocking.
3. After five cycles, if Codex still requires changes, convert each remaining actionable finding into a GitHub issue. Every issue needs a priority label (`priority:P0`–`P5`), a title, the reproduction context from the Codex report, the affected files, and the PR and head SHA it came from. Do not add `ready`. Record them with `followups`. Then merge, provided required checks pass and repository protections allow it.
4. Failing checks and merge conflicts still block. They are not follow-up issues. Escalate them.
5. After the merge, verify it reached main, close the issue as completed, and reevaluate eligible work.
6. Do not leave a completed PR open. If a PR is complete and gates pass, merge it in the same turn.

The follow-up filing agent gets the report path, the PR number and the head SHA. It files only what the report lists as actionable, and reports the issue numbers back. It does not change labels on any other issue and does not comment on the PR.

**Merge gate.** `merge` refuses unless every gate holds, and it re-runs `assess` itself first:

- Codex gave `NO_REQUIRED_CHANGES` on the exact head SHA being merged, or, past the cycle limit under `file_and_merge`, `REQUIRED_CHANGES` with follow-up issues recorded for that head.
- No checks are pending or failing.
- `mergeStateStatus` is `CLEAN` (or `HAS_HOOKS`, or `UNSTABLE` with no failing checks).
- No hold label on the PR or the issue, no human `CHANGES_REQUESTED`.
- Auto-merge is on for the repo.

It merges with `gh pr merge --squash --match-head-commit <reviewed-sha>`. The guard means a head that moved after review cannot be merged. It never uses `--admin` and never bypasses branch protection. It then verifies the PR is MERGED, the head equals the reviewed SHA, and the base is the target branch. It closes the issue with `--reason completed`, verifies that, and marks the claim `done`.

**Escalate** only when:

- Review disagreement persists after the remediation cycles, under the default `escalate` policy (3 by default). The `assess` reason reads "unresolved after N remediation cycles". Under `file_and_merge` this becomes `file_followups` instead.
- Tests or merge conflicts cannot be resolved within those cycles. Under `file_and_merge` this still escalates: failing checks and conflicts block the merge.
- Requirements are ambiguous or contradictory: Codex returns `NEEDS_CLARIFICATION`.
- A human hold exists: a label of `hold` or `do-not-merge`, or a human reviewer requested changes.
- Repository protections prevent merging: `mergeStateStatus` is `BLOCKED`.
- The review output has no single `VERDICT:` line.

Escalated claims block re-dispatch and do not use capacity. They stay visible in every plan under "Already claimed" with the reason.

## 5. Reevaluate

After any merge, the next watch cycle re-reads prerequisites, so issues that depended on the merged work become `CANDIDATE` events. Claim them as in section 3. This is the "reevaluate and dispatch" step.

## 6. Dry runs and reporting

Read-only, never claims, never changes labels:

```
$DISPATCH plan --repo <REPO> --max-concurrent 2
$DISPATCH plan --repo <REPO> --max-concurrent 2 --assume-ready 2,5,6,7,8,9,10
```

`--assume-ready` treats the given numbers as ready for the run only. Use it to exercise the graph against real GitHub data without touching labels.

Each report lists dispatched issues, blocked issues and their outstanding prerequisites, claimed issues, dependency errors needing human intervention, and remaining capacity.

Run the tests after any change to the script:

```
python3 -m unittest discover -s ~/.claude/skills/haiku-dispatch/tests
```

## Notes

- The pipeline pushes branches, opens PRs, and, where the repo's policy allows, merges them. Those are the outward-facing steps. A repo with `auto_merge` off stops at `ready`.
- The coordinator does not post comments on issues or PRs. Escalations go to the user, not to GitHub, so nothing repeats on GitHub.
- The branch name for each claim is in the claim output, so the implementer and the coordinator agree on it.
- One implementer per issue. Several may run in parallel, limited by `--max-concurrent`.
