"""Tests for haiku-dispatch. Run: python3 -m unittest discover -s ~/.claude/skills/haiku-dispatch/tests -v"""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import dispatch  # noqa: E402
from dispatch import (GitHubError, Issue, NotFound, Verdict, build_plan, check_problems,  # noqa: E402
                      decide, load_policy, parse_declaration, parse_verdict, Resolver)

REPO = "example/working-repo"


# --------------------------------------------------------------------------- fakes

def issue(n, body="", state="OPEN", reason="", labels=("ready",), closing=()):
    return Issue(number=n, title=f"Issue {n}", body=body, state=state, state_reason=reason,
                 labels=tuple(labels), closing_prs=tuple(closing))


def pr(n, sha="aaa111", state="OPEN", base="main", merge_state="CLEAN", rollup=None, labels=(), review=""):
    return {"number": n, "url": f"https://github.com/{REPO}/pull/{n}", "state": state, "isDraft": False,
            "headRefOid": sha, "mergeStateStatus": merge_state, "baseRefName": base, "labels": list(labels),
            "rollup": rollup or [], "reviewDecision": review, "mergedAt": None, "mergeCommit": None}


class FakeGh:
    """In-memory stand-in for GhClient. Records every write it receives."""

    def __init__(self, issues, prs=None, target="main"):
        self.issues = dict(issues)
        self.prs = dict(prs or {})
        self.target = target
        self.writes = []

    def default_branch(self):
        return self.target

    def ready_numbers(self):
        return sorted(n for n, i in self.issues.items() if i.state == "OPEN" and "ready" in i.labels)

    def get_issue(self, n):
        if n not in self.issues:
            raise NotFound(f"Could not resolve to an Issue with the number of {n}.")
        return self.issues[n]

    def get_pr(self, n):
        if n not in self.prs:
            raise GitHubError(f"no pull request #{n}")
        return self.prs[n]

    def pr_diff(self, n):
        return "diff --git a/x b/x"

    def remove_label(self, n, label):
        self.writes.append(("remove_label", n, label))
        i = self.issues[n]
        self.issues[n] = replace(i, labels=tuple(l for l in i.labels if l != label))

    def merge_pr(self, n, sha, method):
        self.writes.append(("merge", n, sha, method))
        p = self.prs[n]
        if p["headRefOid"] != sha:
            raise GitHubError("Pull request head changed since it was reviewed")
        self.prs[n] = {**p, "state": "MERGED", "mergeCommit": {"oid": "merge000"}}

    def close_issue_completed(self, n):
        self.writes.append(("close", n))
        self.issues[n] = replace(self.issues[n], state="CLOSED", state_reason="COMPLETED")


def city_gen_graph(done=()):
    """The dependency graph from the spec. `done` lists issues closed as completed with a merged PR into main."""
    spec = {
        5: "Depends on: none",
        2: "Depends on: #5",
        6: "Depends on: #5",
        7: "Depends on: #6, #2",
        8: "Depends on: #6",
        9: "Depends on: #8",
        10: "Depends on: #8",
    }
    issues, prs = {}, {}
    for n, body in spec.items():
        if n in done:
            prs[100 + n] = pr(100 + n, state="MERGED", base="main")
            issues[n] = issue(n, body, state="CLOSED", reason="COMPLETED", labels=(), closing=(100 + n,))
        else:
            issues[n] = issue(n, body)
    return issues, prs


def plan_for(gh, ready=None, claims=None, max_concurrent=10):
    ready = gh.ready_numbers() if ready is None else ready
    return build_plan(gh, REPO, max_concurrent, claims or {}, ready)


class DispatchPriorityTests(unittest.TestCase):
    def test_priority_before_capacity_with_active_and_blocked_work(self):
        gh = FakeGh({
            1: issue(1, labels=("ready", "priority:P1")),
            2: issue(2, "Depends on: #80", labels=("ready", "priority:P0")),
            3: issue(3, labels=("ready", "priority:P0")),
            80: issue(80, labels=("ready", "priority:P0")),
        })
        plan = plan_for(gh, claims={"3": {"status": "running"}}, max_concurrent=2)
        self.assertEqual([80], [d["number"] for d in plan["dispatch"]])
        self.assertEqual([1], [d["number"] for d in plan["waiting_for_capacity"]])
        self.assertEqual([2], [d["number"] for d in plan["blocked"]])

    def test_direct_dependents_default_and_conflicting_labels(self):
        gh = FakeGh({
            1: issue(1, labels=("ready", "priority:P0", "priority:P5")),
            2: issue(2), 3: issue(3), 4: issue(4, labels=("ready", "priority:P2")),
            5: issue(5, "Depends on: #4"),
        })
        plan = plan_for(gh)
        self.assertEqual([4, 2, 3, 1], [d["number"] for d in plan["dispatch"]])
        self.assertTrue(any("conflicting priorities" in note for note in plan["notes"]))


# --------------------------------------------------------------------------- declaration parsing

class ParseDeclarationTests(unittest.TestCase):
    def test_none(self):
        d = parse_declaration("Intro\n\nDepends on: none\n")
        self.assertEqual(d.status, "none")

    def test_single_and_multiple_deps(self):
        self.assertEqual(parse_declaration("Depends on: #5").deps, (5,))
        self.assertEqual(parse_declaration("Depends on: #6, #2").deps, (6, 2))

    def test_duplicates_collapse_and_whitespace_tolerated(self):
        self.assertEqual(parse_declaration("  depends on:   #6 ,#6,  #2   ").deps, (6, 2))

    def test_keyword_case_insensitive(self):
        self.assertEqual(parse_declaration("DEPENDS ON: #5").deps, (5,))

    def test_absent_declaration_is_absent_not_none(self):
        self.assertEqual(parse_declaration("No declaration here, see #5 and **Blocks #2.**").status, "absent")

    def test_references_elsewhere_are_ignored(self):
        body = "**Blocks #2.** This relates to #5.\nAfter PlayCanvas: see #9.\nDepends on: #5"
        self.assertEqual(parse_declaration(body).deps, (5,))

    def test_fenced_code_is_ignored(self):
        body = "Example:\n```\nDepends on: #99\n```\n"
        self.assertEqual(parse_declaration(body).status, "absent")

    def test_malformed_entries(self):
        for body in ["Depends on: #a", "Depends on: none, #5", "Depends on: #5 and #6",
                     "Depends on:", "Depends on: #0", "Depends on: 5", "Depends on: #5 (see notes)"]:
            with self.subTest(body=body):
                self.assertEqual(parse_declaration(body).status, "malformed")

    def test_multiple_declaration_lines_are_malformed(self):
        self.assertEqual(parse_declaration("Depends on: none\nDepends on: #5").status, "malformed")


# --------------------------------------------------------------------------- expected graph from the spec

class ExpectedGraphTests(unittest.TestCase):
    def test_everything_ready_initially_only_5_is_eligible(self):
        gh = FakeGh(*city_gen_graph())
        plan = plan_for(gh)
        self.assertEqual([d["number"] for d in plan["dispatch"]], [5])
        blocked = {b["number"]: [w["number"] for w in b["waiting_on"]] for b in plan["blocked"]}
        self.assertEqual(blocked, {2: [5], 6: [5], 7: [6, 2], 8: [6], 9: [8], 10: [8]})

    def test_5_done_releases_2_and_6(self):
        gh = FakeGh(*city_gen_graph(done={5}))
        plan = plan_for(gh)
        self.assertEqual([d["number"] for d in plan["dispatch"]], [6, 2])  # 6 unblocks 7 and 8
        blocked = {b["number"]: [w["number"] for w in b["waiting_on"]] for b in plan["blocked"]}
        self.assertEqual(blocked, {7: [6, 2], 8: [6], 9: [8], 10: [8]})

    def test_6_done_releases_8_even_with_2_open(self):
        gh = FakeGh(*city_gen_graph(done={5, 6}))
        plan = plan_for(gh)
        self.assertEqual([d["number"] for d in plan["dispatch"]], [8, 2])  # 8 unblocks 9 and 10
        blocked = {b["number"]: [w["number"] for w in b["waiting_on"]] for b in plan["blocked"]}
        self.assertEqual(blocked, {7: [2], 9: [8], 10: [8]})

    def test_8_done_releases_9_and_10_independently_of_2(self):
        gh = FakeGh(*city_gen_graph(done={5, 6, 8}))
        plan = plan_for(gh)
        self.assertEqual([d["number"] for d in plan["dispatch"]], [2, 9, 10])
        blocked = {b["number"]: [w["number"] for w in b["waiting_on"]] for b in plan["blocked"]}
        self.assertEqual(blocked, {7: [2]})

    def test_7_waits_for_both_6_and_2(self):
        gh = FakeGh(*city_gen_graph(done={5, 6}))
        plan = plan_for(gh, ready=[7])
        self.assertEqual(plan["dispatch"], [])
        self.assertEqual([w["number"] for w in plan["blocked"][0]["waiting_on"]], [2])

        gh = FakeGh(*city_gen_graph(done={5, 2}))
        plan = plan_for(gh, ready=[7])
        self.assertEqual([w["number"] for w in plan["blocked"][0]["waiting_on"]], [6])

    def test_prerequisites_carry_merged_pr_references_for_the_implementer(self):
        gh = FakeGh(*city_gen_graph(done={5, 6}))
        plan = plan_for(gh, ready=[7])
        self.assertEqual(plan["blocked"][0]["waiting_on"][0]["number"], 2)
        plan = plan_for(gh, ready=[8])
        self.assertEqual(plan["dispatch"][0]["prerequisites"][0]["merged_pr_number"], 106)


# --------------------------------------------------------------------------- dependency rules

class DependencyRuleTests(unittest.TestCase):
    def evaluate(self, issues, prs=None, n=1):
        return Resolver(FakeGh(issues, prs), "main").evaluate(n)

    def test_open_pr_does_not_satisfy(self):
        issues = {1: issue(1, "Depends on: #2"), 2: issue(2, "", state="CLOSED", reason="COMPLETED", closing=(9,))}
        prs = {9: pr(9, state="OPEN")}
        v = self.evaluate(issues, prs)
        self.assertEqual(v.status, "error")
        self.assertIn("no merged PR", v.errors[0])

    def test_closed_unmerged_pr_does_not_satisfy(self):
        issues = {1: issue(1, "Depends on: #2"), 2: issue(2, "", state="CLOSED", reason="COMPLETED", closing=(9,))}
        prs = {9: pr(9, state="CLOSED")}
        self.assertEqual(self.evaluate(issues, prs).status, "error")

    def test_merged_into_other_branch_is_not_integrated(self):
        issues = {1: issue(1, "Depends on: #2"), 2: issue(2, "", state="CLOSED", reason="COMPLETED", closing=(9,))}
        prs = {9: pr(9, state="MERGED", base="feature-x")}
        v = self.evaluate(issues, prs)
        self.assertEqual(v.status, "blocked")
        self.assertIn("not main", v.waiting_on[0]["reason"])

    def test_closed_not_planned_needs_human(self):
        issues = {1: issue(1, "Depends on: #2"), 2: issue(2, "", state="CLOSED", reason="NOT_PLANNED")}
        v = self.evaluate(issues)
        self.assertEqual(v.status, "error")
        self.assertIn("human review", v.errors[0])

    def test_self_reference(self):
        v = self.evaluate({1: issue(1, "Depends on: #1")})
        self.assertEqual(v.status, "error")
        self.assertIn("itself", v.errors[0])

    def test_two_node_cycle_is_reported_for_both(self):
        issues = {1: issue(1, "Depends on: #2"), 2: issue(2, "Depends on: #1")}
        gh = FakeGh(issues)
        plan = build_plan(gh, REPO, 10, {}, [1, 2])
        self.assertEqual(len(plan["errors"]), 2)
        self.assertTrue(all("circular" in e["messages"][0] for e in plan["errors"]))

    def test_missing_dependency(self):
        v = self.evaluate({1: issue(1, "Depends on: #99")})
        self.assertEqual(v.status, "error")
        self.assertIn("no such issue", v.errors[0])

    def test_malformed_prerequisite_blocks_transitively(self):
        issues = {1: issue(1, "Depends on: #2"), 2: issue(2, "Depends on: #abc")}
        v = self.evaluate(issues)
        self.assertEqual(v.status, "error")
        self.assertIn("malformed", v.errors[0])

    def test_absent_declaration_is_eligible_with_note(self):
        v = self.evaluate({1: issue(1, "no declaration")})
        self.assertEqual(v.status, "eligible")
        self.assertTrue(v.notes)

    def test_malformed_declaration_on_ready_issue_is_error(self):
        v = self.evaluate({1: issue(1, "Depends on: none, #5")})
        self.assertEqual(v.status, "error")

    def test_closed_ready_issue_is_error(self):
        v = self.evaluate({1: issue(1, "Depends on: none", state="CLOSED", reason="COMPLETED")})
        self.assertEqual(v.status, "error")


# --------------------------------------------------------------------------- verdicts, checks, decisions

class VerdictTests(unittest.TestCase):
    def test_single_verdict_line(self):
        self.assertEqual(parse_verdict("findings...\nVERDICT: REQUIRED_CHANGES\n"), "REQUIRED_CHANGES")
        self.assertEqual(parse_verdict("VERDICT: NO_REQUIRED_CHANGES"), "NO_REQUIRED_CHANGES")
        self.assertEqual(parse_verdict("VERDICT: NEEDS_CLARIFICATION"), "NEEDS_CLARIFICATION")

    def test_missing_contradictory_or_decorated_verdicts_are_none(self):
        self.assertIsNone(parse_verdict("no verdict here"))
        self.assertIsNone(parse_verdict("VERDICT: NO_REQUIRED_CHANGES\nVERDICT: REQUIRED_CHANGES"))
        self.assertIsNone(parse_verdict("VERDICT: NO_REQUIRED_CHANGES."))
        self.assertIsNone(parse_verdict(None))


class CheckTests(unittest.TestCase):
    def test_check_runs(self):
        rollup = [
            {"name": "test", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"name": "lint", "status": "COMPLETED", "conclusion": "SKIPPED"},
            {"name": "build", "status": "IN_PROGRESS", "conclusion": ""},
            {"name": "e2e", "status": "COMPLETED", "conclusion": "FAILURE"},
        ]
        pending, failing = check_problems(rollup)
        self.assertEqual(pending, ["build"])
        self.assertEqual(failing, ["e2e"])

    def test_status_contexts(self):
        rollup = [{"context": "ci/a", "state": "SUCCESS"}, {"context": "ci/b", "state": "PENDING"},
                  {"context": "ci/c", "state": "ERROR"}]
        pending, failing = check_problems(rollup)
        self.assertEqual(pending, ["ci/b"])
        self.assertEqual(failing, ["ci/c"])


class DecisionTests(unittest.TestCase):
    policy = {**dispatch.DEFAULT_POLICY, "auto_merge": True}
    fresh = {"sha": "aaa111", "verdict": "NO_REQUIRED_CHANGES"}

    def decide(self, p=None, latest=fresh, cycles=0, policy=None, labels=()):
        return decide(p or pr(20), latest, cycles, policy or self.policy, labels)

    def test_no_review_for_head_means_review(self):
        self.assertEqual(self.decide(latest=None).action, "review")
        self.assertEqual(self.decide(latest={"sha": "old", "verdict": "NO_REQUIRED_CHANGES"}).action, "review")

    def test_unparseable_or_ambiguous_review_escalates(self):
        self.assertEqual(self.decide(latest={"sha": "aaa111", "verdict": None}).action, "escalate")
        self.assertEqual(self.decide(latest={"sha": "aaa111", "verdict": "NEEDS_CLARIFICATION"}).action, "escalate")

    def test_required_changes_remediates_until_the_cycle_limit(self):
        latest = {"sha": "aaa111", "verdict": "REQUIRED_CHANGES"}
        self.assertEqual(self.decide(latest=latest, cycles=0).action, "remediate")
        self.assertEqual(self.decide(latest=latest, cycles=2).action, "remediate")
        d = self.decide(latest=latest, cycles=3)
        self.assertEqual(d.action, "escalate")
        self.assertIn("3 remediation cycles", d.reasons[0])

    def test_failing_checks_remediate_then_escalate(self):
        failing = pr(20, rollup=[{"name": "test", "status": "COMPLETED", "conclusion": "FAILURE"}])
        self.assertEqual(self.decide(failing, cycles=1).action, "remediate")
        self.assertEqual(self.decide(failing, cycles=3).action, "escalate")

    def test_conflict_remediates(self):
        self.assertEqual(self.decide(pr(20, merge_state="DIRTY")).action, "remediate")

    def test_pending_checks_wait(self):
        p = pr(20, rollup=[{"name": "test", "status": "IN_PROGRESS", "conclusion": ""}])
        self.assertEqual(self.decide(p).action, "wait")

    def test_protections_block_escalates(self):
        self.assertEqual(self.decide(pr(20, merge_state="BLOCKED")).action, "escalate")

    def test_human_holds_escalate(self):
        self.assertEqual(self.decide(pr(20, labels=["hold"])).action, "escalate")
        self.assertEqual(self.decide(labels=["do-not-merge"]).action, "escalate")

    def test_human_changes_requested_escalates(self):
        self.assertEqual(self.decide(pr(20, review="CHANGES_REQUESTED")).action, "escalate")

    def test_all_gates_pass_merges_only_when_auto_merge_on(self):
        self.assertEqual(self.decide().action, "merge")
        off = {**dispatch.DEFAULT_POLICY, "auto_merge": False}
        self.assertEqual(self.decide(policy=off).action, "ready")

    def test_merged_and_closed_states(self):
        self.assertEqual(self.decide(pr(20, state="MERGED")).action, "merged")
        self.assertEqual(self.decide(pr(20, state="CLOSED")).action, "escalate")

    def test_uncomputed_merge_state_waits(self):
        self.assertEqual(self.decide(pr(20, merge_state="UNKNOWN")).action, "wait")


class FileAndMergeTests(unittest.TestCase):
    """After the cycle limit, a prototype repo files remaining findings as issues and merges."""
    policy = {**dispatch.DEFAULT_POLICY, "auto_merge": True, "max_remediation_cycles": 5,
              "after_cycle_limit": "file_and_merge"}
    required = {"sha": "aaa111", "verdict": "REQUIRED_CHANGES"}
    failing_rollup = [{"name": "test", "status": "COMPLETED", "conclusion": "FAILURE"}]

    def decide(self, p=None, latest=required, cycles=5, followups=None, policy=None):
        return decide(p or pr(20), latest, cycles, policy or self.policy, (), followups)

    def test_below_the_limit_still_remediates(self):
        self.assertEqual(self.decide(cycles=4, followups=None).action, "remediate")

    def test_at_the_limit_asks_for_follow_up_issues_first(self):
        d = self.decide(cycles=5)
        self.assertEqual(d.action, "file_followups")
        self.assertTrue(any(r.startswith("Codex requires changes") for r in d.reasons))

    def test_follow_ups_filed_for_this_head_then_merge_with_the_reason(self):
        d = self.decide(followups=[30, 31])
        self.assertEqual(d.action, "merge")
        self.assertIn("#30, #31", " ".join(d.reasons))

    def test_follow_ups_for_another_head_do_not_count(self):
        rec = {"followups": {"sha": "old999", "issues": [30]}}
        self.assertIsNone(dispatch.followups_for_head(rec, "aaa111"))
        self.assertEqual(dispatch.followups_for_head({"followups": {"sha": "aaa111", "issues": [30]}}, "aaa111"),
                         [30])
        self.assertIsNone(dispatch.followups_for_head({}, "aaa111"))

    def test_failing_checks_still_block_the_merge(self):
        self.assertEqual(self.decide(pr(20, rollup=self.failing_rollup), followups=[30]).action, "escalate")

    def test_conflicts_and_behind_still_block_the_merge(self):
        self.assertEqual(self.decide(pr(20, merge_state="DIRTY"), followups=[30]).action, "escalate")
        self.assertEqual(self.decide(pr(20, merge_state="BEHIND"), followups=[30]).action, "escalate")

    def test_protections_still_block_after_follow_ups(self):
        self.assertEqual(self.decide(pr(20, merge_state="BLOCKED"), followups=[30]).action, "escalate")

    def test_pending_checks_wait_after_follow_ups(self):
        pending = [{"name": "build", "status": "IN_PROGRESS", "conclusion": ""}]
        self.assertEqual(self.decide(pr(20, rollup=pending), followups=[30]).action, "wait")

    def test_default_policy_still_escalates_at_the_limit(self):
        d = self.decide(policy={**dispatch.DEFAULT_POLICY, "auto_merge": True, "max_remediation_cycles": 5})
        self.assertEqual(d.action, "escalate")
        self.assertIn("5 remediation cycles", d.reasons[0])

    def test_auto_merge_off_reports_ready_and_keeps_the_follow_ups(self):
        off = {**self.policy, "auto_merge": False}
        d = self.decide(policy=off, followups=[30])
        self.assertEqual(d.action, "ready")
        self.assertIn("#30", " ".join(d.reasons))


class HighOnlyTests(unittest.TestCase):
    """The working repository gates on High findings only. Medium and Low are filed as issues and do not loop."""
    policy = {**dispatch.DEFAULT_POLICY, "auto_merge": True, "max_remediation_cycles": 5,
              "after_cycle_limit": "file_and_merge", "blocking_severities": ["High"]}

    def latest(self, severities, verdict="REQUIRED_CHANGES", sha="aaa111"):
        rec = {"sha": sha, "verdict": verdict}
        if severities is not None:
            rec["severities"] = severities
        return rec

    def decide(self, severities, cycles=0, followups=None, p=None, verdict="REQUIRED_CHANGES"):
        return decide(p or pr(20), self.latest(severities, verdict), cycles, self.policy, (), followups)

    def test_parse_findings_reads_bullets_and_numbered_items(self):
        text = ("- **High — `dist/a.js:1`** — broken\n\n"
                "- **Medium — `dist/b.js:2`** — meh\n"
                "3. **Low** — cosmetic\n"
                "VERDICT: REQUIRED_CHANGES\n")
        self.assertEqual(dispatch.parse_findings(text), ["High", "Medium", "Low"])
        self.assertEqual(dispatch.parse_findings("no findings here"), [])

    def test_a_high_finding_remediates_before_the_limit(self):
        self.assertEqual(self.decide(["High", "Medium"], cycles=0).action, "remediate")

    def test_medium_only_files_as_issues_then_merges_without_a_cycle(self):
        d = self.decide(["Medium", "Medium"], cycles=0)
        self.assertEqual(d.action, "file_followups")
        self.assertIn("2 advisory", d.reasons[0])
        merged = self.decide(["Medium", "Medium"], cycles=0, followups=[40, 41])
        self.assertEqual(merged.action, "merge")
        self.assertIn("#40, #41", " ".join(merged.reasons))

    def test_low_only_is_advisory_too(self):
        self.assertEqual(self.decide(["Low"], cycles=0).action, "file_followups")

    def test_high_past_the_limit_files_everything_then_merges(self):
        self.assertEqual(self.decide(["High", "Medium"], cycles=5).action, "file_followups")
        self.assertEqual(self.decide(["High", "Medium"], cycles=5, followups=[40, 41]).action, "merge")

    def test_failing_checks_still_block_even_when_only_medium_remains(self):
        failing = pr(20, rollup=[{"name": "test", "status": "COMPLETED", "conclusion": "FAILURE"}])
        self.assertEqual(self.decide(["Medium"], p=failing).action, "remediate")

    def test_reviews_without_severities_stay_blocking(self):
        self.assertEqual(self.decide(None).action, "remediate")

    def test_unreadable_findings_stay_blocking(self):
        self.assertEqual(self.decide([]).action, "remediate")

    def test_unknown_severity_blocks(self):
        self.assertEqual(self.decide(["Critical"]).action, "remediate")

    def test_no_required_changes_ignores_severities(self):
        self.assertEqual(self.decide(["High"], verdict="NO_REQUIRED_CHANGES").action, "merge")

    def test_blocking_defaults_to_every_severity_outside_file_and_merge(self):
        escalate = {**dispatch.DEFAULT_POLICY, "auto_merge": True, "max_remediation_cycles": 3}
        d = decide(pr(20), self.latest(["Medium"]), 0, escalate, (), None)
        self.assertEqual(d.action, "remediate")


class PolicyTests(unittest.TestCase):
    def test_auto_merge_is_off_by_default_and_configurable_per_repo(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertFalse(load_policy(Path(d), REPO)["auto_merge"])
            (Path(d) / "config.json").write_text(json.dumps(
                {"repos": {REPO: {"auto_merge": True}, "other/repo": {"auto_merge": False}}}))
            self.assertTrue(load_policy(Path(d), REPO)["auto_merge"])
            self.assertEqual(load_policy(Path(d), REPO)["max_remediation_cycles"], 3)
            self.assertFalse(load_policy(Path(d), "unlisted/repo")["auto_merge"])


# --------------------------------------------------------------------------- commands (state on disk, GitHub faked)

class CommandFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name)
        (self.state / "config.json").write_text(json.dumps({"repos": {REPO: {"auto_merge": True}}}))
        self.issues, self.prs = city_gen_graph(done={5})
        self.gh = FakeGh(self.issues, self.prs)
        self.patch = mock.patch.object(dispatch, "GhClient", lambda repo: self.gh)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def run_cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = dispatch.main([args[0], "--repo", REPO, "--state-dir", str(self.state), *args[1:]])
        return code, out.getvalue()

    def claims(self):
        return dispatch.load_claims(dispatch.state_file(self.state, REPO))

    def open_pr_for(self, issue_n, pr_n=30, sha="aaa111", merge_state="CLEAN", rollup=None):
        self.prs[pr_n] = pr(pr_n, sha=sha, merge_state=merge_state, rollup=rollup)
        self.gh.prs = self.prs
        self.run_cli("attach", "--issue", str(issue_n), "--pr", str(pr_n))

    def fake_codex(self, verdict_text):
        """Stub Codex and the worktree plumbing; the review never touches git or the network."""
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(dispatch, "run_codex", lambda prompt, out, cwd: verdict_text))
        stack.enter_context(mock.patch.object(dispatch, "checkout_pr_head", lambda *a: None))
        stack.enter_context(mock.patch.object(dispatch, "remove_worktree", lambda *a: None))
        return stack

    def test_claim_removes_label_and_records_then_refuses_second_claim(self):
        code, out = self.run_cli("claim", "--issue", "2")
        self.assertEqual(code, 0)
        self.assertNotIn("ready", self.gh.issues[2].labels)
        self.assertEqual(self.claims()["2"]["status"], "running")
        self.assertEqual(self.claims()["2"]["branch"], "issue-2-issue-2")
        self.assertEqual(self.run_cli("claim", "--issue", "2")[0], 1)

    def test_claim_refuses_when_not_eligible_or_not_ready(self):
        self.assertEqual(self.run_cli("claim", "--issue", "7")[0], 1)  # waits on #2
        self.assertEqual(self.run_cli("claim", "--issue", "6")[0], 0)
        self.assertEqual(self.run_cli("claim", "--issue", "10")[0], 1)  # waits on #8

    def test_claim_respects_capacity(self):
        self.run_cli("claim", "--issue", "6", "--max-concurrent", "1")
        self.assertEqual(self.run_cli("claim", "--issue", "2", "--max-concurrent", "1")[0], 1)

    def test_full_pipeline_review_then_merge_closes_and_verifies_sha(self):
        self.run_cli("claim", "--issue", "6")
        self.open_pr_for(6, pr_n=31, sha="sha-one")
        with self.fake_codex("findings\nVERDICT: NO_REQUIRED_CHANGES\n"):
            self.assertEqual(self.run_cli("review", "--issue", "6")[0], 0)
        _, out = self.run_cli("assess", "--issue", "6")
        self.assertEqual(json.loads(out)["action"], "merge")

        code, out = self.run_cli("merge", "--issue", "6")
        self.assertEqual(code, 0, out)
        self.assertIn(("merge", 31, "sha-one", "squash"), self.gh.writes)
        self.assertIn(("close", 6), self.gh.writes)
        self.assertEqual(self.gh.issues[6].state_reason, "COMPLETED")
        self.assertEqual(self.claims()["6"]["status"], "done")
        self.assertEqual(self.claims()["6"]["merged_sha"], "sha-one")

    def test_merge_refused_when_auto_merge_off(self):
        (self.state / "config.json").write_text(json.dumps({"repos": {REPO: {"auto_merge": False}}}))
        self.run_cli("claim", "--issue", "6")
        self.open_pr_for(6, pr_n=31)
        with self.fake_codex("VERDICT: NO_REQUIRED_CHANGES"):
            self.run_cli("review", "--issue", "6")
        self.assertEqual(self.run_cli("merge", "--issue", "6")[0], 1)
        self.assertEqual(self.gh.writes, [("remove_label", 6, "ready")])
        self.assertEqual(json.loads(self.run_cli("assess", "--issue", "6")[1])["action"], "ready")

    def test_head_change_after_review_forces_a_new_review_and_blocks_merge(self):
        self.run_cli("claim", "--issue", "6")
        self.open_pr_for(6, pr_n=31, sha="sha-one")
        with self.fake_codex("VERDICT: NO_REQUIRED_CHANGES"):
            self.run_cli("review", "--issue", "6")
        self.prs[31] = {**self.prs[31], "headRefOid": "sha-two"}
        self.assertEqual(json.loads(self.run_cli("assess", "--issue", "6")[1])["action"], "review")
        self.assertEqual(self.run_cli("merge", "--issue", "6")[0], 1)
        self.assertEqual(self.prs[31]["state"], "OPEN")

    def test_remediation_cycles_are_capped_at_three_then_escalate(self):
        self.run_cli("claim", "--issue", "6")
        self.open_pr_for(6, pr_n=31)
        with self.fake_codex("VERDICT: REQUIRED_CHANGES"):
            self.run_cli("review", "--issue", "6")
        for expected in (1, 2, 3):
            code, out = self.run_cli("remediate", "--issue", "6")
            self.assertEqual((code, json.loads(out)["cycle"]), (0, expected))
        self.assertEqual(self.run_cli("remediate", "--issue", "6")[0], 1)
        self.assertEqual(json.loads(self.run_cli("assess", "--issue", "6")[1])["action"], "escalate")

    def test_escalation_blocks_redispatch_and_frees_capacity(self):
        self.run_cli("claim", "--issue", "6")
        self.run_cli("escalate", "--issue", "6", "--reason", "conflict unresolved")
        self.assertEqual(self.claims()["6"]["status"], "escalated")
        self.assertEqual(self.run_cli("claim", "--issue", "6")[0], 1)
        plan = plan_for(self.gh, claims=self.claims(), max_concurrent=1)
        # #2 is now eligible and takes the single slot; the escalated #6 neither uses capacity nor re-dispatches.
        self.assertEqual([d["number"] for d in plan["dispatch"]], [2])
        self.assertEqual(plan["active_claims"], [])
        self.assertEqual(plan["remaining_capacity"], 0)
        self.assertEqual(plan["claimed"][0]["reason"], "conflict unresolved")
        self.assertNotIn(6, [d["number"] for d in plan["dispatch"] + plan["waiting_for_capacity"]])

    def test_failing_checks_are_not_merged(self):
        self.run_cli("claim", "--issue", "6")
        self.open_pr_for(6, pr_n=31, rollup=[{"name": "test", "status": "COMPLETED", "conclusion": "FAILURE"}])
        with self.fake_codex("VERDICT: NO_REQUIRED_CHANGES"):
            self.run_cli("review", "--issue", "6")
        self.assertEqual(json.loads(self.run_cli("assess", "--issue", "6")[1])["action"], "remediate")
        self.assertEqual(self.run_cli("merge", "--issue", "6")[0], 1)

    def test_unparseable_review_escalates(self):
        self.run_cli("claim", "--issue", "6")
        self.open_pr_for(6, pr_n=31)
        with self.fake_codex("I think it looks fine."):
            self.run_cli("review", "--issue", "6")
        self.assertEqual(json.loads(self.run_cli("assess", "--issue", "6")[1])["action"], "escalate")

    def test_post_merge_failure_escalates_instead_of_marking_done(self):
        self.run_cli("claim", "--issue", "6")
        self.open_pr_for(6, pr_n=31, sha="sha-one")
        with self.fake_codex("VERDICT: NO_REQUIRED_CHANGES"):
            self.run_cli("review", "--issue", "6")

        def merge_but_wrong_base(n, sha, method):
            self.prs[n] = {**self.prs[n], "state": "MERGED", "baseRefName": "elsewhere"}
        self.gh.merge_pr = merge_but_wrong_base
        code, out = self.run_cli("merge", "--issue", "6")
        self.assertEqual(code, 1)
        self.assertEqual(self.claims()["6"]["status"], "escalated")

    def test_plan_is_read_only(self):
        before = dict(self.issues)
        code, out = self.run_cli("plan", "--assume-ready", "2,5,6,7,8,9,10")
        self.assertEqual(code, 0)
        self.assertIn("SIMULATED", out)
        self.assertEqual(self.gh.writes, [])
        self.assertEqual(self.issues, before)
        self.assertEqual(self.claims(), {})

    def test_record_and_finish(self):
        self.assertEqual(self.run_cli("record", "--issue", "5", "--branch", "issue-5-building-levels")[0], 0)
        self.assertEqual(self.claims()["5"]["status"], "running")
        self.assertEqual(self.run_cli("finish", "--issue", "5", "--status", "done", "--pr", "https://x/pull/1")[0], 0)
        self.assertEqual(self.claims()["5"]["status"], "done")
        self.assertEqual(self.gh.writes, [])


class ReviewPromptTests(unittest.TestCase):
    def test_prompt_does_not_embed_the_diff_and_points_codex_at_the_worktree(self):
        p = dispatch.review_prompt(12, "Title", "Body text", "abc123")
        self.assertIn("git diff origin/main...HEAD", p)
        self.assertIn("Body text", p)
        self.assertIn("VERDICT: NO_REQUIRED_CHANGES", p)
        self.assertNotIn("PULL REQUEST DIFF", p)

    def test_codex_runs_read_only_in_the_given_worktree(self):
        with mock.patch.object(dispatch.subprocess, "run") as run, tempfile.TemporaryDirectory() as d:
            out = Path(d) / "r.md"

            def fake_run(argv, **kw):
                out.write_text("VERDICT: NO_REQUIRED_CHANGES")
                return mock.Mock(returncode=0, stdout="", stderr="")
            run.side_effect = fake_run
            text = dispatch.run_codex("prompt", out, Path("/some/worktree"))
            argv = run.call_args.args[0]
            self.assertEqual(argv[:6], ["codex", "exec", "-s", "read-only", "-C", "/some/worktree"])
            self.assertEqual(text, "VERDICT: NO_REQUIRED_CHANGES")


class BranchNameTests(unittest.TestCase):
    def test_branch_names(self):
        self.assertEqual(dispatch.branch_name(5, "Generate configurable building levels (±N), basements and vertical connections"),
                         "issue-5-generate-configurable-building-levels-n")
        self.assertEqual(dispatch.branch_name(7, "!!!"), "issue-7")


if __name__ == "__main__":
    unittest.main()
