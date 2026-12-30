#!/usr/bin/env python3
"""haiku-dispatch: dependency-aware selection, claiming and bookkeeping for ready GitHub issues.

  plan    read-only evaluation; prints a dispatch summary (--json for machines)
  watch   repeats the evaluation on an interval, printing CANDIDATE / BLOCKED / ERROR events
  claim   re-verify one issue, remove its ready label, record the claim
  finish  record the outcome of a claim
  record  record a claim made by hand (local bookkeeping only, no GitHub writes)

Dependency rules (see SKILL.md): a "Depends on:" line in an issue body lists prerequisites
that must all be satisfied. A prerequisite is satisfied only when it is closed as completed
and a merged PR closing it has landed in the target branch. Anything ambiguous is an error
that needs a human, never a guess.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

LABEL = "ready"
CLAIMED_STATUSES = ("running", "done", "escalated")  # these block re-dispatch; only running uses capacity
DEFAULT_MAX_CONCURRENT = 2
DEFAULT_STATE_DIR = Path.home() / ".claude" / "state" / "haiku-dispatch"
DECL_LINE = re.compile(r"^\s*depends\s+on:", re.IGNORECASE)
DECL_FULL = re.compile(r"^\s*depends\s+on:\s*(.*?)\s*$", re.IGNORECASE)


# --------------------------------------------------------------------------- errors

class GitHubError(Exception):
    """A gh call failed."""


class NotFound(GitHubError):
    """The number does not name an issue."""


class Inaccessible(GitHubError):
    """gh could not read the issue (auth, network, permissions)."""


class DepError(Exception):
    """A dependency cannot be satisfied or verified; needs human review."""


# --------------------------------------------------------------------------- parsing

@dataclass(frozen=True)
class Declaration:
    status: str  # none | deps | absent | malformed
    deps: tuple = ()
    error: str = ""


def parse_declaration(body: str | None) -> Declaration:
    """Parse the standalone 'Depends on:' declaration from an issue body.

    Lines inside fenced code blocks and any other mention of issues are ignored.
    A missing declaration is 'absent' (the spec says issues *may* contain one).
    """
    found: list[str] = []
    in_fence = False
    for line in (body or "").splitlines():
        if line.strip().startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if not in_fence and DECL_LINE.match(line):
            found.append(line)
    if not found:
        return Declaration("absent")
    if len(found) > 1:
        return Declaration("malformed", error="more than one Depends on line")
    value = DECL_FULL.match(found[0]).group(1)
    if value.lower() == "none":
        return Declaration("none")
    deps: list[int] = []
    for part in value.split(","):
        part = part.strip()
        m = re.fullmatch(r"#(\d+)", part)
        if not m or int(m.group(1)) == 0:
            return Declaration("malformed", error=f"unrecognised entry {part!r}")
        n = int(m.group(1))
        if n not in deps:
            deps.append(n)
    return Declaration("deps", tuple(deps))


# --------------------------------------------------------------------------- GitHub access

@dataclass(frozen=True)
class Issue:
    number: int
    title: str
    body: str
    state: str          # OPEN | CLOSED
    state_reason: str   # COMPLETED | NOT_PLANNED | DUPLICATE | ""
    labels: tuple
    closing_prs: tuple  # PR numbers that close this issue


class GhClient:
    """Thin wrapper over the gh CLI. Reads only, except remove_label."""

    def __init__(self, repo: str):
        self.repo = repo

    def _gh(self, args: list[str]) -> subprocess.CompletedProcess:
        return subprocess.run(["gh", *args], capture_output=True, text=True)

    def _json(self, args: list[str]):
        p = self._gh(args)
        if p.returncode != 0:
            raise GitHubError((p.stderr or p.stdout).strip() or f"gh {args[0]} {args[1]} failed")
        return json.loads(p.stdout)

    def default_branch(self) -> str:
        data = self._json(["repo", "view", self.repo, "--json", "defaultBranchRef"])
        return data["defaultBranchRef"]["name"]

    def ready_numbers(self) -> list[int]:
        # Search results can lag label changes by a moment, so claim() re-reads each issue.
        rows = self._json(["issue", "list", "-R", self.repo, "--search", f"is:issue is:open label:{LABEL}",
                           "--limit", "200", "--json", "number"])
        return [r["number"] for r in rows]

    def get_issue(self, n: int) -> Issue:
        p = self._gh(["issue", "view", str(n), "-R", self.repo, "--json",
                      "number,title,body,state,stateReason,labels,closedByPullRequestsReferences"])
        if p.returncode != 0:
            err = (p.stderr or p.stdout).strip()
            if "Could not resolve" in err or "not found" in err.lower():
                raise NotFound(err)
            raise Inaccessible(err)
        d = json.loads(p.stdout)
        return Issue(
            number=d["number"],
            title=d["title"],
            body=d.get("body") or "",
            state=d["state"],
            state_reason=d.get("stateReason") or "",
            labels=tuple(lbl["name"] for lbl in d.get("labels") or []),
            closing_prs=tuple(r["number"] for r in d.get("closedByPullRequestsReferences") or []),
        )

    def get_pr(self, n: int) -> dict:
        d = self._json(["pr", "view", str(n), "-R", self.repo, "--json",
                        "number,url,state,isDraft,headRefOid,mergeStateStatus,baseRefName,labels,"
                        "statusCheckRollup,reviewDecision,mergedAt,mergeCommit"])
        d["labels"] = [lbl["name"] for lbl in d.get("labels") or []]
        d["rollup"] = d.get("statusCheckRollup") or []
        return d

    def pr_diff(self, n: int) -> str:
        p = self._gh(["pr", "diff", str(n), "-R", self.repo])
        if p.returncode != 0:
            raise GitHubError((p.stderr or p.stdout).strip() or f"could not read diff for PR #{n}")
        return p.stdout

    def merge_pr(self, n: int, sha: str, method: str) -> None:
        flag = {"squash": "--squash", "merge": "--merge", "rebase": "--rebase"}[method]
        p = self._gh(["pr", "merge", str(n), "-R", self.repo, flag, "--match-head-commit", sha])
        if p.returncode != 0:
            raise GitHubError((p.stderr or p.stdout).strip() or f"merge of PR #{n} failed")

    def close_issue_completed(self, n: int) -> None:
        p = self._gh(["issue", "close", str(n), "-R", self.repo, "--reason", "completed"])
        if p.returncode != 0:
            raise GitHubError((p.stderr or p.stdout).strip() or f"could not close #{n}")

    def remove_label(self, n: int, label: str) -> None:
        p = self._gh(["issue", "edit", str(n), "-R", self.repo, "--remove-label", label])
        if p.returncode != 0:
            raise GitHubError((p.stderr or p.stdout).strip() or f"could not remove {label} from #{n}")


# --------------------------------------------------------------------------- resolution

@dataclass
class Verdict:
    number: int
    title: str = ""
    status: str = "error"  # eligible | blocked | error
    waiting_on: list = field(default_factory=list)     # [{number, reason}]
    prerequisites: list = field(default_factory=list)  # [{number, title, merged_pr_url}]
    errors: list = field(default_factory=list)         # [str]
    notes: list = field(default_factory=list)          # [str]

    def finish(self) -> "Verdict":
        self.status = "error" if self.errors else "blocked" if self.waiting_on else "eligible"
        return self


class Resolver:
    """Evaluates dependency graphs against live (or fake) GitHub state. One instance per evaluation."""

    def __init__(self, gh, target: str):
        self.gh = gh
        self.target = target
        self._issues: dict[int, Issue | Exception] = {}
        self._prs: dict[int, dict | Exception] = {}

    def issue(self, n: int) -> Issue:
        if n not in self._issues:
            try:
                self._issues[n] = self.gh.get_issue(n)
            except GitHubError as e:
                self._issues[n] = e
        cached = self._issues[n]
        if isinstance(cached, Exception):
            raise cached
        return cached

    def pr(self, n: int) -> dict:
        if n not in self._prs:
            try:
                self._prs[n] = self.gh.get_pr(n)
            except GitHubError as e:
                self._prs[n] = e
        cached = self._prs[n]
        if isinstance(cached, Exception):
            raise cached
        return cached

    def dep_status(self, d: int) -> tuple[str, object]:
        """Return ('satisfied', merged_pr) or ('unsatisfied', reason); raise DepError when unverifiable."""
        try:
            iss = self.issue(d)
        except NotFound:
            raise DepError("no such issue")
        except GitHubError as e:
            raise DepError(f"inaccessible ({e})")
        if iss.state == "OPEN":
            return "unsatisfied", "open"
        if iss.state_reason != "COMPLETED":
            raise DepError(f"closed as {iss.state_reason or 'unspecified'}; needs human review")
        elsewhere: list[dict] = []
        for pn in iss.closing_prs:
            try:
                pr = self.pr(pn)
            except GitHubError as e:
                raise DepError(f"cannot read closing PR #{pn} ({e})")
            if pr["state"] == "MERGED":
                if pr["baseRefName"] == self.target:
                    return "satisfied", pr
                elsewhere.append(pr)
        if elsewhere:
            return "unsatisfied", f"merged into {elsewhere[0]['baseRefName']}, not {self.target}"
        raise DepError(f"closed as completed with no merged PR into {self.target}; cannot verify integration")

    def evaluate(self, n: int) -> Verdict:
        v = Verdict(number=n)
        try:
            iss = self.issue(n)
        except GitHubError as e:
            v.errors.append(f"cannot read issue: {e}")
            return v.finish()
        v.title = iss.title
        if iss.state != "OPEN":
            v.errors.append("issue is not open")
        self._check_node(v, n, (n,), root=True)
        return v.finish()

    def _check_node(self, v: Verdict, n: int, path: tuple, root: bool) -> None:
        try:
            iss = self.issue(n)
        except GitHubError as e:
            v.errors.append(f"#{n}: cannot read issue ({e})")
            return
        decl = parse_declaration(iss.body)
        if decl.status == "malformed":
            v.errors.append(f"#{n}: malformed Depends on declaration ({decl.error})")
            return
        if decl.status == "absent" and root:
            v.notes.append(f"#{n}: no Depends on line; treated as none")
        for d in decl.deps:
            self._check_edge(v, n, d, path, root)

    def _check_edge(self, v: Verdict, n: int, d: int, path: tuple, root: bool) -> None:
        if d == n:
            v.errors.append(f"#{n} depends on itself")
            return
        if d in path:
            cycle = " -> ".join(f"#{p}" for p in path + (d,))
            v.errors.append(f"circular dependency: {cycle}")
            return
        try:
            status, info = self.dep_status(d)
        except DepError as e:
            v.errors.append(f"#{n} depends on #{d}: {e}")
            return
        if status == "satisfied":
            if root:
                v.prerequisites.append({
                    "number": d,
                    "title": self.issue(d).title,
                    "merged_pr_url": info.get("url"),
                    "merged_pr_number": info.get("number"),
                })
            return
        if root:
            v.waiting_on.append({"number": d, "reason": info})
        # Validate the open prerequisite's own declaration so malformed or cyclic graphs are caught.
        self._check_node(v, d, path + (d,), root=False)


# --------------------------------------------------------------------------- plan

def build_plan(gh, repo: str, max_concurrent: int, claims: dict, ready: list[int], assumed: bool = False) -> dict:
    target = gh.default_branch()
    resolver = Resolver(gh, target)
    active = sorted(int(k) for k, c in claims.items() if c["status"] == "running")
    capacity = max(0, max_concurrent - len(active))

    plan = {
        "repo": repo,
        "target_branch": target,
        "max_concurrent": max_concurrent,
        "assumed_ready": assumed,
        "active_claims": [{"number": k, **claims[str(k)]} for k in active],
        "claimed": [],
        "dispatch": [],
        "waiting_for_capacity": [],
        "blocked": [],
        "errors": [],
        "notes": [],
        "remaining_capacity": 0,
    }

    # Every claim is reported, even though claiming removes the ready label from its issue.
    for k in sorted(claims, key=int):
        rec = claims[k]
        if rec["status"] in CLAIMED_STATUSES:
            plan["claimed"].append({"number": int(k), "status": rec["status"], "branch": rec.get("branch"),
                                    "reason": rec.get("escalation")})
    claimed_numbers = {int(k) for k, rec in claims.items() if rec["status"] in CLAIMED_STATUSES}

    eligible: list[Verdict] = []
    dependents: dict[int, int] = {}
    for n in sorted(set(ready) - claimed_numbers):
        v = resolver.evaluate(n)
        plan["notes"].extend(v.notes)
        if v.status != "error":
            for dep in set(parse_declaration(resolver.issue(n).body).deps):
                dependents[dep] = dependents.get(dep, 0) + 1
        if v.status == "error":
            plan["errors"].append({"number": n, "title": v.title, "messages": v.errors})
        elif v.status == "blocked":
            plan["blocked"].append({"number": n, "title": v.title, "waiting_on": v.waiting_on})
        else:
            eligible.append(v)

    # Rank the entire eligible set before plan and watch apply the worker limit.
    def rank(v):
        labels = set(resolver.issue(v.number).labels) & PRIORITY_LABELS
        if len(labels) > 1:
            plan["notes"].append(f"#{v.number}: conflicting priorities {sorted(labels)}, using lowest urgency")
        priority = max((int(label[-1]) for label in labels), default=2)
        return priority, -dependents.get(v.number, 0), v.number

    eligible.sort(key=rank)
    for v in eligible[:capacity]:
        plan["dispatch"].append({"number": v.number, "title": v.title, "prerequisites": v.prerequisites,
                                 "branch": branch_name(v.number, v.title)})
    for v in eligible[capacity:]:
        plan["waiting_for_capacity"].append({"number": v.number, "title": v.title})
    plan["remaining_capacity"] = capacity - len(plan["dispatch"])
    return plan


def format_plan(plan: dict) -> str:
    out = [f"haiku-dispatch plan: {plan['repo']} (target {plan['target_branch']}, "
           f"max concurrent {plan['max_concurrent']})"]
    if plan["assumed_ready"]:
        out.append("SIMULATED ready labels for this run. Read-only: no labels changed, nothing dispatched.")
    else:
        out.append("Read-only: nothing dispatched, no labels changed.")

    def section(title, rows, fmt):
        out.append("")
        out.append(f"{title} ({len(rows)})")
        for r in rows:
            out.append("  " + fmt(r))
        if not rows:
            out.append("  none")

    section("Dispatch", plan["dispatch"], lambda d: (
        f"#{d['number']} {d['title']}; prerequisites: "
        + (", ".join(f"#{p['number']} (PR #{p['merged_pr_number']})" for p in d["prerequisites"]) or "none")
    ))
    section("Waiting for capacity", plan["waiting_for_capacity"], lambda d: f"#{d['number']} {d['title']}")
    section("Blocked", plan["blocked"], lambda b: (
        f"#{b['number']} {b['title']}; waiting on "
        + ", ".join(f"#{w['number']} ({w['reason']})" for w in b["waiting_on"])
    ))
    section("Already claimed", plan["claimed"], lambda c: f"#{c['number']} {c['status']} (branch {c['branch']})")
    section("Needs human intervention", plan["errors"], lambda e: f"#{e['number']} {e['title']}: "
            + "; ".join(e["messages"]))
    section("Active claims", plan["active_claims"], lambda c: f"#{c['number']} branch {c.get('branch')}")
    if plan["notes"]:
        out.append("")
        out.append("Notes")
        out.extend("  " + n for n in plan["notes"])
    out.append("")
    out.append(f"Remaining capacity: {plan['remaining_capacity']} of {plan['max_concurrent']}")
    return "\n".join(out)


# --------------------------------------------------------------------------- policy

DEFAULT_POLICY = {
    "auto_merge": False,              # per repository; off unless configured
    "max_remediation_cycles": 3,
    # What happens once the cycle limit is reached with findings still open:
    #   "escalate"        stop and report to a human (default)
    #   "file_and_merge"  file each remaining finding as a prioritized issue, then merge if
    #                     required checks and repository protections allow it
    "after_cycle_limit": "escalate",
    # Under file_and_merge, only findings at these severities require remediation. Others are
    # filed as issues before merge. Unrecognised severities always block.
    "blocking_severities": ["High", "Medium", "Low"],
    "hold_labels": ["hold", "do-not-merge"],
    "merge_method": "squash",
}


def load_policy(state_dir: Path, repo: str) -> dict:
    """Per-repo policy from <state_dir>/config.json: {"repos": {"owner/repo": {...overrides...}}}."""
    path = Path(state_dir) / "config.json"
    repos = {}
    if path.exists() and path.read_text().strip():
        repos = json.loads(path.read_text()).get("repos", {})
    return {**DEFAULT_POLICY, **repos.get(repo, {})}


# --------------------------------------------------------------------------- review verdicts and checks

VERDICT_RE = re.compile(r"^\s*VERDICT:\s*(NO_REQUIRED_CHANGES|REQUIRED_CHANGES|NEEDS_CLARIFICATION)\s*$", re.M)
PASSING_CONCLUSIONS = {"SUCCESS", "NEUTRAL", "SKIPPED"}


def parse_verdict(text: str | None) -> str | None:
    """Exactly one VERDICT line is required; anything else is None and is escalated."""
    found = set(VERDICT_RE.findall(text or ""))
    return found.pop() if len(found) == 1 else None


FINDING_SEVERITY_RE = re.compile(r"^\s*(?:-|\d+\.)\s*\*\*([A-Za-z]+)\b", re.M)
KNOWN_SEVERITIES = {"high", "medium", "low"}


def parse_findings(text: str | None) -> list[str]:
    """Severity of each finding in a Codex report, in order: '- **High — ...**' style bullets."""
    return FINDING_SEVERITY_RE.findall(text or "")


def split_findings(latest: dict | None, policy: dict) -> tuple[list, list]:
    """(blocking, advisory) findings of the latest review.

    Blocking findings need remediation. Advisory findings are filed as issues and do not block.
    Only file_and_merge lets some severities be advisory. A review with no readable findings
    counts as blocking, so the gate never waives what it cannot read.
    """
    sev = list((latest or {}).get("severities") or [])
    if not sev:
        return ["unparsed findings"], []
    if policy.get("after_cycle_limit") != "file_and_merge":
        return sev, []
    blocking_keys = {x.lower() for x in policy.get("blocking_severities", [])}
    blocking, advisory = [], []
    for x in sev:
        key = x.lower()
        if key in blocking_keys or key not in KNOWN_SEVERITIES:
            blocking.append(x)
        else:
            advisory.append(x)
    return blocking, advisory


def check_problems(rollup: list) -> tuple[list[str], list[str]]:
    """Return (pending, failing) check names from a statusCheckRollup list."""
    pending: list[str] = []
    failing: list[str] = []
    for c in rollup or []:
        if "status" in c or "conclusion" in c:  # CheckRun
            name = c.get("name") or c.get("workflowName") or "check"
            if c.get("status") != "COMPLETED":
                pending.append(name)
            elif (c.get("conclusion") or "") not in PASSING_CONCLUSIONS:
                failing.append(name)
        else:  # StatusContext
            name = c.get("context") or "status"
            state = c.get("state") or ""
            if state in ("PENDING", "EXPECTED", ""):
                pending.append(name)
            elif state != "SUCCESS":
                failing.append(name)
    return pending, failing


@dataclass
class Decision:
    action: str   # review | remediate | wait | ready | merge | escalate | merged
    reasons: list


def decide(pr: dict, latest: dict | None, cycles: int, policy: dict, issue_labels=(),
           followups: list | None = None) -> Decision:
    """Next step for a claimed PR. Pure: all facts come in as arguments.

    latest: the most recent Codex review record, {sha, verdict, ...}, or None.
    cycles: remediation cycles already used on this claim.
    followups: issue numbers filed for the remaining findings of the current head, or None.
    """
    if pr["state"] == "MERGED":
        return Decision("merged", [])
    if pr["state"] != "OPEN":
        return Decision("escalate", ["PR was closed without merging"])
    if pr.get("reviewDecision") == "CHANGES_REQUESTED":
        return Decision("escalate", ["a human reviewer requested changes"])
    holds = [l for l in list(pr.get("labels", [])) + list(issue_labels) if l in policy["hold_labels"]]
    if holds:
        return Decision("escalate", [f"human hold label present: {', '.join(sorted(set(holds)))}"])
    if latest is None or latest.get("sha") != pr["headRefOid"]:
        return Decision("review", ["Codex review needed for head " + pr["headRefOid"][:12]])
    verdict = latest.get("verdict")
    if verdict is None:
        return Decision("escalate", ["Codex review output had no single VERDICT line"])
    if verdict == "NEEDS_CLARIFICATION":
        return Decision("escalate", ["Codex reports the requirements are ambiguous or contradictory"])

    pending, failing = check_problems(pr.get("rollup", []))
    blocking, advisory = split_findings(latest, policy)
    needs: list[str] = []
    if verdict == "REQUIRED_CHANGES" and blocking:
        needs.append(f"Codex requires changes ({len(blocking)} blocking finding(s))")
    if failing:
        needs.append("failing checks: " + ", ".join(failing))
    if pr.get("mergeStateStatus") == "DIRTY":
        needs.append("merge conflict with base branch")
    if pr.get("mergeStateStatus") == "BEHIND":
        needs.append("branch is behind base branch")
    carried: list[str] = []
    if needs:
        if cycles < policy["max_remediation_cycles"]:
            return Decision("remediate", needs)
        if policy.get("after_cycle_limit") != "file_and_merge":
            return Decision("escalate", [f"unresolved after {cycles} remediation cycles: " + "; ".join(needs)])
        # Past the limit on a prototype repo: remaining findings become issues and the PR merges.
        # Failing checks and merge conflicts still block, because the merge must satisfy required checks.
        if failing or pr.get("mergeStateStatus") in ("DIRTY", "BEHIND"):
            return Decision("escalate", [f"cannot merge after {cycles} remediation cycles: " + "; ".join(needs)])
        if followups is None:
            return Decision("file_followups", needs)
        carried.append("Codex's remaining findings filed as " + ", ".join(f"#{i}" for i in followups))
    elif verdict == "REQUIRED_CHANGES" and advisory:
        # Only advisory findings remain: file them as issues, then merge without another cycle.
        if followups is None:
            return Decision("file_followups", [f"{len(advisory)} advisory finding(s) to file as issues"])
        carried.append("advisory findings filed as " + ", ".join(f"#{i}" for i in followups))

    if pending:
        return Decision("wait", ["checks pending: " + ", ".join(pending)])
    state = pr.get("mergeStateStatus") or ""
    if state in ("", "UNKNOWN"):
        return Decision("wait", ["merge state not computed yet"])
    if state == "BLOCKED":
        return Decision("escalate", ["repository protections prevent merging (required reviews or checks not satisfied)"])
    if state not in ("CLEAN", "HAS_HOOKS", "UNSTABLE"):
        return Decision("escalate", [f"unexpected merge state {state}"])
    if not policy["auto_merge"]:
        return Decision("ready", ["all gates pass; auto_merge is off for this repo, so a human merges"] + carried)
    if carried:
        return Decision("merge", ["checks passed, protections satisfied"] + carried)
    return Decision("merge", ["Codex verified, checks passed, protections satisfied"])


def followups_for_head(rec: dict, head: str) -> list | None:
    """Issue numbers recorded for the remaining findings of this exact head, else None."""
    f = rec.get("followups") or {}
    return list(f["issues"]) if f.get("sha") == head else None


# --------------------------------------------------------------------------- Codex review

class ReviewError(Exception):
    """Codex could not be run or produced no output."""


def review_prompt(n: int, title: str, body: str, sha: str) -> str:
    return (
        f"You are the review gate for GitHub issue #{n} ({title}). The working directory is a checkout of "
        f"pull request head {sha}. The change under review is `git diff origin/main...HEAD`; read it there, "
        "and read any files you need for context.\n\n"
        "Compare the change against the issue. Check every checklist item and acceptance check: each must be "
        "implemented, or explicitly justified as out of scope. Also look for bugs, missing or weak tests, "
        "spec deviations, and work the issue excludes that was implemented anyway.\n\n"
        "Report only actionable findings, ranked by severity, with file:line references. Do not modify files.\n\n"
        "End your reply with exactly one line, and nothing after it:\n"
        "VERDICT: NO_REQUIRED_CHANGES\n"
        "or\nVERDICT: REQUIRED_CHANGES\n"
        "or\nVERDICT: NEEDS_CLARIFICATION (only if the issue is ambiguous or self-contradictory)\n\n"
        f"=== ISSUE #{n} ===\n{body}\n"
    )


def _git(checkout: Path, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(checkout), *args], capture_output=True, text=True)
    if p.returncode != 0:
        raise ReviewError(f"git {args[0]} failed: {(p.stderr or p.stdout).strip()[-300:]}")
    return p.stdout


def checkout_pr_head(checkout: Path, pr_number: int, sha: str, worktree: Path) -> None:
    """Make a detached worktree at the PR head so Codex reads the exact reviewed tree."""
    if worktree.exists():
        remove_worktree(checkout, worktree)
    _git(checkout, "fetch", "-q", "origin", f"refs/pull/{pr_number}/head",
         "+refs/heads/main:refs/remotes/origin/main")
    worktree.parent.mkdir(parents=True, exist_ok=True)
    _git(checkout, "worktree", "add", "--detach", str(worktree), sha)


def remove_worktree(checkout: Path, worktree: Path) -> None:
    subprocess.run(["git", "-C", str(checkout), "worktree", "remove", "--force", str(worktree)],
                   capture_output=True, text=True)
    subprocess.run(["git", "-C", str(checkout), "worktree", "prune"], capture_output=True, text=True)


def run_codex(prompt: str, out_file: Path, cwd: Path) -> str:
    out_file.parent.mkdir(parents=True, exist_ok=True)
    if out_file.exists():
        out_file.unlink()
    try:
        p = subprocess.run(["codex", "exec", "-s", "read-only", "-C", str(cwd), "-o", str(out_file), "-"],
                           input=prompt, capture_output=True, text=True, timeout=1800)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ReviewError(f"codex did not run: {e}")
    if p.returncode != 0 or not out_file.exists():
        raise ReviewError(f"codex failed (exit {p.returncode}): {(p.stderr or '').strip()[-300:]}")
    return out_file.read_text()


# --------------------------------------------------------------------------- state

def state_file(state_dir: Path, repo: str) -> Path:
    return state_dir / (repo.replace("/", "__") + ".json")


def load_claims(path: Path) -> dict:
    if not path.exists() or not path.read_text().strip():
        return {}
    return json.loads(path.read_text()).get("claims", {})


def save_claims(path: Path, claims: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"claims": claims}, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)


@contextlib.contextmanager
def locked(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def branch_name(n: int, title: str) -> str:
    words = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    slug = "-".join(words.split("-")[:6])[:40].strip("-")
    return f"issue-{n}-{slug}" if slug else f"issue-{n}"


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- commands

def parse_numbers(text: str) -> list[int]:
    return [int(x.strip().lstrip("#")) for x in text.split(",") if x.strip()]


def cmd_plan(args) -> int:
    gh = GhClient(args.repo)
    claims = load_claims(state_file(args.state_dir, args.repo))
    try:
        ready = parse_numbers(args.assume_ready) if args.assume_ready else gh.ready_numbers()
        plan = build_plan(gh, args.repo, args.max_concurrent, claims, ready, assumed=bool(args.assume_ready))
    except GitHubError as e:
        print(f"gh error: {e}", file=sys.stderr)
        return 2
    print(json.dumps(plan, indent=2) if args.json else format_plan(plan))
    return 0


def cmd_watch(args) -> int:
    gh = GhClient(args.repo)
    path = state_file(args.state_dir, args.repo)
    last: dict[str, str] = {}
    while True:
        try:
            claims = load_claims(path)
            plan = build_plan(gh, args.repo, args.max_concurrent, claims, gh.ready_numbers())
            policy = load_policy(args.state_dir, args.repo)
            current: dict[str, str] = {}
            for d in plan["dispatch"]:
                print(f"CANDIDATE #{d['number']}: {d['title']}", flush=True)
            for b in plan["blocked"]:
                key = f"blocked#{b['number']}"
                sig = ",".join(str(w["number"]) for w in b["waiting_on"])
                current[key] = sig
                if last.get(key) != sig:
                    waits = ", ".join(f"#{w['number']}" for w in b["waiting_on"])
                    print(f"BLOCKED #{b['number']}: waiting on {waits}", flush=True)
            for e in plan["errors"]:
                key = f"error#{e['number']}"
                sig = "; ".join(e["messages"])
                current[key] = sig
                if last.get(key) != sig:
                    print(f"ERROR #{e['number']}: {sig} (needs human review)", flush=True)
            for n, rec in claims.items():
                if rec["status"] != "running" or not rec.get("pr"):
                    continue
                try:
                    pr = gh.get_pr(rec["pr"])
                    d = decide(pr, latest_review(rec), rec.get("cycles", 0), policy,
                               gh.get_issue(int(n)).labels, followups_for_head(rec, pr["headRefOid"]))
                except GitHubError as e:
                    print(f"MONITOR_ERROR: PR #{rec['pr']}: {e}", flush=True)
                    continue
                key = f"pr#{n}"
                sig = f"{d.action}|{'; '.join(d.reasons)}"
                current[key] = sig
                if last.get(key) != sig and d.action != "wait":
                    print(f"PR_ACTION #{n} (PR #{rec['pr']}): {d.action} - {'; '.join(d.reasons)}", flush=True)
            last = current
        except GitHubError as e:
            print(f"MONITOR_ERROR: {e}", flush=True)
        time.sleep(args.interval)


def cmd_claim(args) -> int:
    gh = GhClient(args.repo)
    path = state_file(args.state_dir, args.repo)
    n = args.issue
    with locked(path):
        claims = load_claims(path)
        rec = claims.get(str(n))
        if rec and rec["status"] in CLAIMED_STATUSES:
            return refuse(f"#{n} already claimed ({rec['status']})")
        active = sum(1 for c in claims.values() if c["status"] == "running")
        if active >= args.max_concurrent:
            return refuse(f"no capacity: {active} of {args.max_concurrent} claims running")
        try:
            if n not in gh.ready_numbers():
                return refuse(f"#{n} is not open and labelled {LABEL}")
            target = gh.default_branch()
            verdict = Resolver(gh, target).evaluate(n)
            if verdict.status != "eligible":
                return refuse(f"#{n} is {verdict.status}: " + "; ".join(
                    verdict.errors + [f"waiting on #{w['number']} ({w['reason']})" for w in verdict.waiting_on]))
            gh.remove_label(n, LABEL)
            if LABEL in gh.get_issue(n).labels:
                return refuse(f"#{n} still carries {LABEL} after removal; not recorded")
        except GitHubError as e:
            return refuse(f"GitHub error: {e}")
        branch = branch_name(n, verdict.title)
        claims[str(n)] = {"status": "running", "branch": branch, "claimed_at": now(), "pr": None}
        save_claims(path, claims)
    print(json.dumps({"claimed": n, "title": verdict.title, "branch": branch,
                      "prerequisites": verdict.prerequisites}, indent=2))
    return 0


def refuse(msg: str) -> int:
    print(f"REFUSED: {msg}", file=sys.stderr)
    return 1


def cmd_finish(args) -> int:
    path = state_file(args.state_dir, args.repo)
    with locked(path):
        claims = load_claims(path)
        rec = claims.get(str(args.issue))
        if not rec:
            return refuse(f"#{args.issue} has no claim record")
        rec["status"] = args.status
        rec["finished_at"] = now()
        if args.pr:
            rec["pr"] = args.pr
        save_claims(path, claims)
    print(json.dumps({"issue": args.issue, **rec}, indent=2))
    return 0


def cmd_record(args) -> int:
    path = state_file(args.state_dir, args.repo)
    with locked(path):
        claims = load_claims(path)
        claims[str(args.issue)] = {"status": args.status, "branch": args.branch,
                                   "claimed_at": now(), "pr": None, "recorded_by_hand": True}
        save_claims(path, claims)
    print(f"recorded #{args.issue} as {args.status} (branch {args.branch}); no GitHub changes made")
    return 0


def latest_review(rec: dict) -> dict | None:
    reviews = rec.get("reviews") or []
    return reviews[-1] if reviews else None


def cmd_attach(args) -> int:
    path = state_file(args.state_dir, args.repo)
    with locked(path):
        claims = load_claims(path)
        rec = claims.get(str(args.issue))
        if not rec or rec["status"] != "running":
            return refuse(f"#{args.issue} has no running claim")
        rec["pr"] = args.pr
        save_claims(path, claims)
    print(f"attached PR #{args.pr} to #{args.issue}")
    return 0


def cmd_review(args) -> int:
    gh = GhClient(args.repo)
    path = state_file(args.state_dir, args.repo)
    rec = load_claims(path).get(str(args.issue))  # read outside the lock: Codex can run for a long time
    if not rec or rec["status"] != "running" or not rec.get("pr"):
        return refuse(f"#{args.issue} needs a running claim with an attached PR")
    try:
        pr = gh.get_pr(rec["pr"])
        if pr["state"] != "OPEN":
            return refuse(f"PR #{rec['pr']} is {pr['state']}; nothing to review")
        issue = gh.get_issue(args.issue)
        sha = pr["headRefOid"]
        slug = f"{args.repo.replace('/', '__')}__{args.issue}__{sha[:12]}"
        report = Path(args.state_dir) / "reports" / f"{slug}.md"
        worktree = Path(args.state_dir) / "worktrees" / slug
        checkout = Path(args.checkout).resolve()
        checkout_pr_head(checkout, rec["pr"], sha, worktree)
        try:
            text = run_codex(review_prompt(args.issue, issue.title, issue.body, sha), report, worktree)
        finally:
            remove_worktree(checkout, worktree)
    except (GitHubError, ReviewError) as e:
        return refuse(f"review failed: {e}")
    entry = {"sha": sha, "verdict": parse_verdict(text), "at": now(), "report": str(report),
             "severities": parse_findings(text)}
    with locked(path):
        claims = load_claims(path)
        claims[str(args.issue)].setdefault("reviews", []).append(entry)
        save_claims(path, claims)
    print(json.dumps(entry, indent=2))
    return 0


def cmd_assess(args) -> int:
    gh = GhClient(args.repo)
    policy = load_policy(args.state_dir, args.repo)
    rec = load_claims(state_file(args.state_dir, args.repo)).get(str(args.issue))
    if not rec or rec["status"] != "running" or not rec.get("pr"):
        return refuse(f"#{args.issue} needs a running claim with an attached PR")
    try:
        pr = gh.get_pr(rec["pr"])
        labels = gh.get_issue(args.issue).labels
    except GitHubError as e:
        return refuse(f"GitHub error: {e}")
    d = decide(pr, latest_review(rec), rec.get("cycles", 0), policy, labels,
               followups_for_head(rec, pr["headRefOid"]))
    print(json.dumps({"issue": args.issue, "pr": rec["pr"], "head": pr["headRefOid"], "action": d.action,
                      "reasons": d.reasons, "cycles": rec.get("cycles", 0),
                      "auto_merge": policy["auto_merge"]}, indent=2))
    return 0


def cmd_remediate(args) -> int:
    policy = load_policy(args.state_dir, args.repo)
    path = state_file(args.state_dir, args.repo)
    with locked(path):
        claims = load_claims(path)
        rec = claims.get(str(args.issue))
        if not rec or rec["status"] != "running" or not rec.get("pr"):
            return refuse(f"#{args.issue} needs a running claim with an attached PR")
        used = rec.get("cycles", 0)
        if used >= policy["max_remediation_cycles"]:
            return refuse(f"#{args.issue} has used {used} remediation cycles; escalate instead")
        rec["cycles"] = used + 1
        save_claims(path, claims)
    latest = latest_review(rec)
    print(json.dumps({"issue": args.issue, "pr": rec["pr"], "branch": rec.get("branch"),
                      "cycle": used + 1, "max": policy["max_remediation_cycles"],
                      "review_report": latest.get("report") if latest else None}, indent=2))
    return 0


def cmd_merge(args) -> int:
    gh = GhClient(args.repo)
    policy = load_policy(args.state_dir, args.repo)
    path = state_file(args.state_dir, args.repo)
    rec = load_claims(path).get(str(args.issue))
    if not rec or rec["status"] != "running" or not rec.get("pr"):
        return refuse(f"#{args.issue} needs a running claim with an attached PR")
    if not policy["auto_merge"]:
        return refuse(f"auto_merge is off for {args.repo}; a human merges")
    pr_number = rec["pr"]
    try:
        pr = gh.get_pr(pr_number)
        labels = gh.get_issue(args.issue).labels
        d = decide(pr, latest_review(rec), rec.get("cycles", 0), policy, labels,
               followups_for_head(rec, pr["headRefOid"]))
        if d.action != "merge":
            return refuse(f"not mergeable now ({d.action}): " + "; ".join(d.reasons))
        sha = pr["headRefOid"]
        gh.merge_pr(pr_number, sha, policy["merge_method"])

        after = gh.get_pr(pr_number)  # verify against the reviewed SHA and the target branch
        target = gh.default_branch()
        if after["state"] != "MERGED" or after["headRefOid"] != sha or after["baseRefName"] != target:
            raise GitHubError(f"post-merge check failed: state={after['state']} head={after['headRefOid'][:12]} "
                              f"base={after['baseRefName']}")
        if gh.get_issue(args.issue).state != "CLOSED":
            gh.close_issue_completed(args.issue)
        issue = gh.get_issue(args.issue)
        if issue.state != "CLOSED" or issue.state_reason != "COMPLETED":
            raise GitHubError(f"#{args.issue} did not close as completed")
    except GitHubError as e:
        with locked(path):
            claims = load_claims(path)
            claims[str(args.issue)].update(status="escalated", escalation=f"merge: {e}", escalated_at=now())
            save_claims(path, claims)
        return refuse(f"merge escalated: {e}")

    merge_oid = (after.get("mergeCommit") or {}).get("oid")
    with locked(path):
        claims = load_claims(path)
        claims[str(args.issue)].update(status="done", merged_sha=sha, merge_commit=merge_oid, finished_at=now())
        save_claims(path, claims)
    print(json.dumps({"issue": args.issue, "pr": pr_number, "merged_head": sha, "merge_commit": merge_oid,
                      "issue_state": "CLOSED/COMPLETED"}, indent=2))
    return 0


PRIORITY_LABELS = {f"priority:P{i}" for i in range(0, 6)}


def cmd_followups(args) -> int:
    """Record the GitHub issues filed for a PR's remaining Codex findings, past the cycle limit.

    Only valid when the policy is file_and_merge, the cycle limit is spent, and the latest review
    on the current head still requires changes. Each filed issue must be open, must not carry
    ready (filing a follow-up is not dispatch authority), and must carry one priority label.
    """
    gh = GhClient(args.repo)
    policy = load_policy(args.state_dir, args.repo)
    path = state_file(args.state_dir, args.repo)
    rec = load_claims(path).get(str(args.issue))
    if not rec or rec["status"] != "running" or not rec.get("pr"):
        return refuse(f"#{args.issue} needs a running claim with an attached PR")
    if policy.get("after_cycle_limit") != "file_and_merge":
        return refuse(f"after_cycle_limit is not file_and_merge for {args.repo}")
    issue_numbers = parse_numbers(args.issues)
    if not issue_numbers or args.issue in issue_numbers:
        return refuse("give one or more follow-up issue numbers, none of them the claimed issue")
    try:
        pr = gh.get_pr(rec["pr"])
        latest = latest_review(rec)
        if not latest or latest.get("sha") != pr["headRefOid"]:
            return refuse("the head has moved since the last review; review it again first")
        if latest.get("verdict") != "REQUIRED_CHANGES":
            return refuse(f"latest verdict is {latest.get('verdict')}; follow-up issues apply only to REQUIRED_CHANGES")
        blocking, advisory = split_findings(latest, policy)
        if blocking and rec.get("cycles", 0) < policy["max_remediation_cycles"]:
            return refuse("blocking findings remain and remediation cycles are not spent; remediate first")
        for n in issue_numbers:
            issue = gh.get_issue(n)
            if issue.state != "OPEN":
                return refuse(f"follow-up #{n} is not open")
            if LABEL in issue.labels:
                return refuse(f"follow-up #{n} carries ready; follow-ups must not be dispatched by label")
            if not PRIORITY_LABELS & set(issue.labels):
                return refuse(f"follow-up #{n} has no priority:P0..P5 label")
    except GitHubError as e:
        return refuse(f"GitHub error: {e}")
    with locked(path):
        claims = load_claims(path)
        claims[str(args.issue)]["followups"] = {"sha": pr["headRefOid"], "issues": issue_numbers, "recorded_at": now()}
        save_claims(path, claims)
    print(json.dumps({"issue": args.issue, "pr": rec["pr"], "head": pr["headRefOid"],
                      "followups": issue_numbers}, indent=2))
    return 0


def cmd_escalate(args) -> int:
    path = state_file(args.state_dir, args.repo)
    with locked(path):
        claims = load_claims(path)
        rec = claims.get(str(args.issue))
        if not rec:
            return refuse(f"#{args.issue} has no claim record")
        rec.update(status="escalated", escalation=args.reason, escalated_at=now())
        save_claims(path, claims)
    print(f"escalated #{args.issue}: {args.reason}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dispatch.py", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--repo", required=True, help="owner/repo")
    common.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR)
    common.add_argument("--max-concurrent", type=int, default=DEFAULT_MAX_CONCURRENT)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("plan", parents=[common], help="read-only evaluation")
    p.add_argument("--json", action="store_true")
    p.add_argument("--assume-ready", help="dry run only: treat these issue numbers as ready, e.g. 2,5,6")
    p.set_defaults(func=cmd_plan)

    p = sub.add_parser("watch", parents=[common], help="evaluate on an interval and print events")
    p.add_argument("--interval", type=int, default=60)
    p.set_defaults(func=cmd_watch)

    p = sub.add_parser("claim", parents=[common], help="remove ready label and record a claim")
    p.add_argument("--issue", type=int, required=True)
    p.set_defaults(func=cmd_claim)

    p = sub.add_parser("finish", parents=[common], help="record the outcome of a claim")
    p.add_argument("--issue", type=int, required=True)
    p.add_argument("--status", choices=["done", "failed"], required=True)
    p.add_argument("--pr")
    p.set_defaults(func=cmd_finish)

    p = sub.add_parser("record", parents=[common], help="record a claim made by hand; no GitHub writes")
    p.add_argument("--issue", type=int, required=True)
    p.add_argument("--branch", required=True)
    p.add_argument("--status", choices=["running", "done", "failed"], default="running")
    p.set_defaults(func=cmd_record)

    p = sub.add_parser("attach", parents=[common], help="attach an opened PR to a running claim")
    p.add_argument("--issue", type=int, required=True)
    p.add_argument("--pr", type=int, required=True)
    p.set_defaults(func=cmd_attach)

    p = sub.add_parser("review", parents=[common], help="run the Codex review gate on the PR head")
    p.add_argument("--issue", type=int, required=True)
    p.add_argument("--checkout", default=".", help="local clone of the repo, used to fetch the PR head")
    p.set_defaults(func=cmd_review)

    p = sub.add_parser("assess", parents=[common], help="decide the next step for a claimed PR")
    p.add_argument("--issue", type=int, required=True)
    p.set_defaults(func=cmd_assess)

    p = sub.add_parser("remediate", parents=[common], help="spend one remediation cycle; prints the brief")
    p.add_argument("--issue", type=int, required=True)
    p.set_defaults(func=cmd_remediate)

    p = sub.add_parser("merge", parents=[common], help="merge if and only if assess says merge (auto_merge only)")
    p.add_argument("--issue", type=int, required=True)
    p.set_defaults(func=cmd_merge)

    p = sub.add_parser("followups", parents=[common],
                       help="record follow-up issues for remaining findings past the cycle limit")
    p.add_argument("--issue", type=int, required=True)
    p.add_argument("--issues", required=True, help="comma-separated follow-up issue numbers")
    p.set_defaults(func=cmd_followups)

    p = sub.add_parser("escalate", parents=[common], help="mark a claim as needing a human")
    p.add_argument("--issue", type=int, required=True)
    p.add_argument("--reason", required=True)
    p.set_defaults(func=cmd_escalate)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
