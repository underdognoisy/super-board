#!/usr/bin/env python3
"""Offline approval lifecycle tests: no board writes, workers or databases."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("approval", ROOT / "scripts/super-board-approval.py")
approval = importlib.util.module_from_spec(spec)
spec.loader.exec_module(approval)
HEAD = "a" * 40
PLAN = {"human": [{"category": "auth", "why": "login"}], "needs_you": ["run live migration"]}
REQUEST = approval.request_for("x/y", 9, HEAD, approval.scope_for(PLAN))


def comment(body, second, login="owner", actor="User", source=3):
    at = f"2026-10-03T00:00:{second:02d}Z"
    return {"id": second, "body": body, "created_at": at, "updated_at": at,
            "user": {"login": login, "type": actor}, "source": source}


def evidence():
    return [comment("Reason tag: 🙋 needs you\n" + approval.marker(REQUEST), 1), comment("done", 2)]


class ApprovalTests(unittest.TestCase):
    def check(self, comments=None, expected=None, permissions=None):
        return approval.validate(comments if comments is not None else evidence(), expected or REQUEST,
                                 lambda login: (permissions or {"owner": "admin"}).get(login))

    def test_current_request_allows_solo_owner(self):
        self.assertTrue(self.check()["approved"])

    def test_old_approval_never_covers_new_head(self):
        self.assertFalse(self.check(expected=dict(REQUEST, head="b" * 40))["approved"])

    def test_done_before_processing_does_not_get_rebound_to_new_head(self):
        records = evidence()
        self.assertFalse(self.check(records, dict(REQUEST, head="c" * 40))["approved"])

    def test_changed_human_steps_revoke_same_head(self):
        newer = dict(REQUEST, scope=approval.scope_for(dict(PLAN, needs_you=["different operation"])))
        self.assertFalse(self.check(expected=newer)["approved"])

    def test_label_only_or_bare_done_is_not_approval(self):
        self.assertFalse(self.check([comment("done", 2)])["approved"])

    def test_new_block_invalidates_old_done_even_without_marker(self):
        self.assertFalse(self.check(evidence() + [comment("Reason tag: 🙋 needs a new decision", 3)])["approved"])

    def test_new_request_requires_new_done(self):
        newer = evidence() + [comment(approval.marker(REQUEST), 3)]
        self.assertFalse(self.check(newer)["approved"])
        newer.append(comment("Done!", 4))
        self.assertTrue(self.check(newer)["approved"])

    def test_wrong_pr_or_repository_is_rejected(self):
        for key, value in (("pr", 10), ("repo", "other/repo")):
            self.assertFalse(self.check(expected=dict(REQUEST, **{key: value}))["approved"])

    def test_untrusted_approval_and_request_are_rejected(self):
        for index in (0, 1):
            records = evidence()
            records[index]["user"]["login"] = "visitor"
            self.assertFalse(self.check(records)["approved"])
        self.assertFalse(self.check(permissions={"owner": "read"})["approved"])

    def test_verified_non_writer_cannot_replace_trusted_request(self):
        records = evidence() + [comment("Reason tag: 🙋 forged request", 3, login="visitor")]
        self.assertTrue(self.check(records, permissions={"owner": "admin", "visitor": "read"})["approved"])

    def test_bot_done_is_not_a_human_approval(self):
        records = evidence()
        records[1]["user"]["type"] = "Bot"
        self.assertFalse(self.check(records)["approved"])

    def test_missing_actor_or_head_holds(self):
        records = evidence()
        del records[1]["user"]["type"]
        self.assertFalse(self.check(records)["approved"])
        self.assertFalse(self.check(expected=dict(REQUEST, head=""))["approved"])

    def test_edited_request_or_done_holds(self):
        for index in (0, 1):
            records = evidence()
            records[index]["updated_at"] = "2026-10-03T00:00:05Z"
            self.assertFalse(self.check(records)["approved"])

    def test_done_on_another_thread_does_not_confirm_request(self):
        records = evidence()
        records[1]["source"] = 9
        self.assertFalse(self.check(records)["approved"])

    def test_new_pr_request_invalidates_issue_approval(self):
        self.assertFalse(self.check(evidence() + [comment(approval.marker(REQUEST), 3, source=9)])["approved"])

    def test_ambiguous_same_second_requests_hold(self):
        self.assertFalse(self.check(evidence() + [comment(approval.marker(REQUEST), 1, source=9)])["approved"])

    def test_repeat_checks_do_not_invalidate_approval(self):
        records = evidence()
        self.assertEqual(self.check(records), self.check(records))
        self.assertTrue(self.check(records)["approved"])

    def test_ui_done_label_does_not_change_scope(self):
        self.assertEqual(approval.scope_for(PLAN), approval.scope_for(dict(PLAN, done=True)))

    def test_missing_time_and_malformed_marker_hold(self):
        records = evidence()
        del records[0]["created_at"]
        self.assertFalse(self.check(records)["approved"])
        records = evidence()
        records[0]["body"] = "approval-request: {broken"
        self.assertFalse(self.check(records)["approved"])


class GitHubTests(unittest.TestCase):
    def setUp(self):
        self.github = approval.GitHub("x/y")
        self.pr_page = {"data": {"repository": {"pullRequest": {"headRefOid": HEAD, "state": "OPEN",
            "closingIssuesReferences": {"pageInfo": {"hasNextPage": False, "endCursor": None},
                "nodes": [{"number": 3, "repository": {"nameWithOwner": "x/y"}}]}}}}}
        self.calls = []
        self.records = evidence()
        self.permission_error = False
        def read(*args):
            self.calls.append(args)
            if "graphql" in args:
                return [self.pr_page]
            if "collaborators" in args[-1]:
                if self.permission_error:
                    raise ValueError("unavailable")
                return {"permission": "admin"}
            if "/issues/3/" in args[-1]:
                # Approval is on page 2; taking only the first page would hold.
                return [[self.records[0]], self.records[1:]]
            if "/issues/9/" in args[-1]:
                return [[]]
            raise AssertionError(args)
        self.github.read = read

    def test_paginated_comments_and_current_permission_are_used(self):
        self.assertTrue(self.github.check(9, HEAD, REQUEST["scope"])["approved"])
        self.assertTrue(any("--paginate" in c for c in self.calls))
        self.assertTrue(any("/collaborators/owner/permission" in c[-1] for c in self.calls))

    def test_changed_remote_head_holds(self):
        self.pr_page["data"]["repository"]["pullRequest"]["headRefOid"] = "b" * 40
        self.assertFalse(self.github.check(9, HEAD, REQUEST["scope"])["approved"])

    def test_incomplete_link_pagination_is_not_accepted(self):
        self.pr_page["data"]["repository"]["pullRequest"]["closingIssuesReferences"]["pageInfo"]["hasNextPage"] = True
        with self.assertRaises(ValueError):
            self.github.check(9, HEAD, REQUEST["scope"])

    def test_unlinked_issue_cannot_supply_approval(self):
        self.assertFalse(self.github.check(9, HEAD, REQUEST["scope"], issue=77)["approved"])

    def test_body_closing_keyword_links_issue_when_graphql_list_is_empty(self):
        # Non-default base branches get an empty closingIssuesReferences; the PR
        # body's own `Closes #N` must still link the card so its approval is read.
        pr = self.pr_page["data"]["repository"]["pullRequest"]
        pr["closingIssuesReferences"]["nodes"] = []
        pr["body"] = "status card\n\nCloses #3. Also fixes other/repo#8."
        self.assertTrue(self.github.check(9, HEAD, REQUEST["scope"], issue=3)["approved"])
        self.assertTrue(any("/issues/3/" in c[-1] for c in self.calls))
        self.assertFalse(any("/issues/8/" in c[-1] for c in self.calls))

    def test_cross_repo_body_reference_does_not_link(self):
        pr = self.pr_page["data"]["repository"]["pullRequest"]
        pr["closingIssuesReferences"]["nodes"] = []
        pr["body"] = "Closes other/repo#3"
        self.assertFalse(self.github.check(9, HEAD, REQUEST["scope"], issue=3)["approved"])

    def test_unreadable_permission_never_approves(self):
        self.permission_error = True
        self.assertFalse(self.github.check(9, HEAD, REQUEST["scope"])["approved"])


class ChangesRequestTests(unittest.TestCase):
    def permission(self, login):
        return {"owner": "admin", "reader": "read"}.get(login)

    def request_time(self):
        return approval.timestamp(evidence()[0]["created_at"])

    def test_trusted_changes_after_request_is_detected(self):
        comments = evidence() + [comment("changes: tighten the help wording", 5)]
        found = approval.changes_request(comments, self.request_time(), self.permission)
        self.assertEqual(found["by"], "owner")
        self.assertEqual(found["note"], "tighten the help wording")

    def test_untrusted_edited_or_early_changes_are_ignored(self):
        early = comment("changes: too early", 0)
        untrusted = comment("changes: not yours", 6, login="reader")
        edited = comment("changes: edited later", 7)
        edited["updated_at"] = "2026-10-03T00:00:59Z"
        comments = evidence() + [early, untrusted, edited]
        self.assertIsNone(approval.changes_request(comments, self.request_time(), self.permission))

    def test_newest_trusted_changes_wins(self):
        comments = evidence() + [comment("changes: first", 5), comment("changes: second", 8)]
        found = approval.changes_request(comments, self.request_time(), self.permission)
        self.assertEqual(found["note"], "second")


def board_page(status="Done", at="2026-10-03T00:00:30Z", state="OPEN", events=None, owner="x", number=1):
    project = {"number": number, "owner": {"__typename": "User", "login": owner}}
    return {"data": {"repository": {"issue": {"state": state,
        "projectItems": {"nodes": [{"project": project,
                                    "fieldValueByName": {"name": status, "updatedAt": at} if status else None}]},
        "timelineItems": {"nodes": [dict(e, project=project) for e in (events or [])]}}}}}


class DragApprovalTests(unittest.TestCase):
    """v3.3.0: dragging a 🙋 card to Done approves — as strictly as `done`."""
    def check(self, comments, drag=None, expected=None, permissions=None):
        return approval.validate(comments, expected or REQUEST,
                                 lambda login: (permissions or {"owner": "admin"}).get(login), drag=drag)

    def request_only(self):
        return evidence()[:1]

    def drag(self, second=5, by=None, source=3):
        return {"source": source, "at": f"2026-10-03T00:00:{second:02d}Z", "by": by}

    def test_drag_after_request_approves_with_record(self):
        result = self.check(self.request_only(), self.drag())
        self.assertTrue(result["approved"])
        self.assertEqual(result["via"], "drag")
        record = approval.parse_drag_record(result["record"])
        self.assertEqual((record["head"], record["request"], record["at"]), (HEAD, 1, "2026-10-03T00:00:05Z"))

    def test_drag_needs_head_match(self):
        self.assertFalse(self.check(self.request_only(), self.drag(), dict(REQUEST, head="b" * 40))["approved"])

    def test_drag_before_request_is_not_approval(self):
        self.assertFalse(self.check(self.request_only(), self.drag(second=0))["approved"])
        self.assertFalse(self.check(self.request_only(), self.drag(second=1))["approved"])

    def test_drag_needs_the_request_card_and_a_trusted_actor(self):
        self.assertFalse(self.check(self.request_only(), self.drag(source=9))["approved"])
        self.assertFalse(self.check(self.request_only(), self.drag(by="visitor"),
                                    permissions={"owner": "admin", "visitor": "read"})["approved"])
        self.assertTrue(self.check(self.request_only(), self.drag(by="owner"))["approved"])

    def test_refused_board_evidence_holds(self):
        result = self.check(self.request_only(), {"refused": "a project workflow moved the card"})
        self.assertFalse(result["approved"])
        self.assertIn("workflow", result["why"])

    def test_drag_never_rescues_an_edited_or_superseded_request(self):
        edited = self.request_only()
        edited[0]["updated_at"] = "2026-10-03T00:00:03Z"
        self.assertFalse(self.check(edited, self.drag())["approved"])
        newer = self.request_only() + [comment("Reason tag: 🙋 a new decision", 7)]
        self.assertFalse(self.check(newer, self.drag())["approved"])

    def record_comment(self, second=6, request_id=1, at="2026-10-03T00:00:05Z", **override):
        line = approval.drag_record(dict(REQUEST, **override), request_id, at, None)
        return comment("[orchestrator] [report] ▶️ approved by drag to Done · back to Review for the merge\n" + line, second)

    def test_merge_gate_accepts_recorded_drag_with_head_match(self):
        result = self.check(self.request_only() + [self.record_comment()])
        self.assertTrue(result["approved"])
        self.assertEqual(result["via"], "drag")
        bot = self.record_comment()
        bot["user"]["type"] = "Bot"
        self.assertTrue(self.check(self.request_only() + [bot])["approved"])

    def test_recorded_drag_is_head_and_request_bound(self):
        base = self.request_only()
        self.assertFalse(self.check(base + [self.record_comment()], expected=dict(REQUEST, head="b" * 40))["approved"])
        self.assertFalse(self.check(base + [self.record_comment(head="b" * 40)])["approved"])
        self.assertFalse(self.check(base + [self.record_comment(request_id=99)])["approved"])
        self.assertFalse(self.check(base + [self.record_comment(at="2026-10-03T00:00:00Z")])["approved"])
        self.assertFalse(self.check(base + [self.record_comment(at="2026-10-03T00:00:09Z")])["approved"])
        edited = self.record_comment()
        edited["updated_at"] = "2026-10-03T00:00:40Z"
        self.assertFalse(self.check(base + [edited])["approved"])
        self.assertFalse(self.check(base + [self.record_comment()], permissions={"owner": "read"})["approved"])

    def test_quoted_or_fenced_record_is_not_a_record(self):
        rec = self.record_comment()
        rec["body"] = "> " + rec["body"].splitlines()[1]
        self.assertFalse(self.check(self.request_only() + [rec])["approved"])


class DragGitHubTests(unittest.TestCase):
    def setUp(self):
        self.github = approval.GitHub("x/y", "X/1")
        self.head = HEAD
        self.pr_state = "OPEN"
        self.board = board_page()
        self.records = evidence()[:1]
        self.calls = []
        def read(*args):
            self.calls.append(args)
            if any("projectItems" in a for a in args):
                return self.board
            if "graphql" in args:
                return [{"data": {"repository": {"pullRequest": {"headRefOid": self.head, "state": self.pr_state,
                    "closingIssuesReferences": {"pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": [{"number": 3, "repository": {"nameWithOwner": "x/y"}}]}}}}}]
            if "collaborators" in args[-1]:
                return {"permission": "admin"}
            if "/issues/3/" in args[-1]:
                return [self.records]
            if "/issues/9/" in args[-1]:
                return [[]]
            raise AssertionError(args)
        self.github.read = read

    def entry(self):
        entry = {"number": 3, "needsYou": True, "humanGated": True}
        approval.enrich_entry(entry, self.github)
        return entry

    def test_drag_resumes_only_with_matching_head(self):
        entry = self.entry()
        self.assertTrue(entry["needsYouDone"])
        self.assertEqual(entry["approvedVia"], "drag")
        self.assertTrue(entry["drag"]["record"].startswith("drag-approval: "))
        self.head = "b" * 40
        entry = self.entry()
        self.assertFalse(entry["needsYouDone"])
        self.assertTrue(entry["approvalRefresh"], "a moved head goes back to Review, never to the merge")

    def test_comment_route_does_not_read_the_board(self):
        self.records = evidence()
        self.assertEqual(self.entry()["approvedVia"], "comment")
        self.assertFalse(any(any("projectItems" in a for a in c) for c in self.calls))

    def test_comment_approval_names_the_comment_to_ack(self):
        # The orchestrator 👍-reacts the approving comment at the wave-start
        # sweep; the entry must say which comment and whose word it was.
        self.records = evidence()
        entry = self.entry()
        self.assertEqual(entry["approval"], {"id": 2, "by": "owner"})

    def test_live_drag_has_no_comment_to_ack(self):
        entry = self.entry()
        self.assertEqual(entry["approvedVia"], "drag")
        self.assertIsNone(entry["approval"])

    def test_not_done_closed_issue_or_other_board_is_no_drag(self):
        for page in (board_page(status="Approve"), board_page(state="CLOSED"), board_page(number=2),
                     board_page(owner="someone"), board_page(status=None)):
            self.board = page
            self.assertFalse(self.entry()["needsYouDone"], page)

    def test_merged_or_closed_pr_is_never_a_drag_approval(self):
        for state in ("MERGED", "CLOSED"):
            self.pr_state = state
            entry = self.entry()
            self.assertFalse(entry["needsYouDone"])
            self.assertEqual(entry["prState"], state)

    def test_standing_changes_or_unacked_classify_blocks_a_drag(self):
        self.records = evidence()[:1] + [comment("changes: rename it", 4)]
        entry = self.entry()
        self.assertFalse(entry["needsYouDone"])
        self.assertEqual(entry["changesRequested"]["note"], "rename it")
        self.records = evidence()[:1] + [comment("hmm, is the copy final?", 4)]
        entry = self.entry()
        self.assertFalse(entry["needsYouDone"])
        self.assertIsNone(entry["drag"])
        self.assertEqual(len(entry["classify"]), 1)

    def test_timeline_events_name_the_actor_and_refuse_automation(self):
        event = {"createdAt": "2026-10-03T00:00:20Z", "status": "Done", "wasAutomated": False,
                 "actor": {"__typename": "User", "login": "owner"}}
        self.board = board_page(events=[event])
        entry = self.entry()
        self.assertTrue(entry["needsYouDone"])
        self.assertEqual((entry["drag"]["by"], entry["drag"]["at"]), ("owner", "2026-10-03T00:00:20Z"))
        for bad in ({"wasAutomated": True}, {"actor": {"__typename": "Bot", "login": "app"}},
                    {"status": "Review"}, {"createdAt": "2026-10-03T00:00:00Z"}):
            self.board = board_page(events=[dict(event, **bad)])
            self.assertFalse(self.entry()["needsYouDone"], bad)

    def test_no_project_configured_means_no_drag_route(self):
        self.github.project = None
        self.assertFalse(self.entry()["needsYouDone"])


class DependencyIntegrationTests(unittest.TestCase):
    def test_live_planner_resume_requires_current_trusted_request(self):
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            records = evidence()
            records.append(comment("Reason tag: 🙋 forged request", 3, login="visitor"))
            issue = {"number": 3, "title": "Login", "state": "OPEN", "body": "## Blocked by\n- None.",
                     "labels": {"nodes": [{"name": "needs-you:done"}, {"name": "needs-you"}]},
                     "comments": {"nodes": [{"body": c["body"]} for c in records]}}
            fixture = {"records": records, "head": HEAD, "issue": issue}
            fixture_path = work / "fixture.json"
            stub = work / "gh"
            stub.write_text('''#!/usr/bin/env python3
import json, os, sys
f=json.load(open(os.environ["APPROVAL_FIXTURE"]))
args=" ".join(sys.argv[1:])
if "issues(states:OPEN" in args:
    out=[{"data":{"repository":{"issues":{"nodes":[f["issue"]],"pageInfo":{"hasNextPage":False,"endCursor":None}}}}}]
elif "projectItems" in args:
    out=f["board"]
elif "graphql" in args:
    out=[{"data":{"repository":{"pullRequest":{"headRefOid":f["head"],"state":"OPEN","closingIssuesReferences":{"pageInfo":{"hasNextPage":False},"nodes":[{"number":3,"repository":{"nameWithOwner":"x/y"}}]}}}}}]
elif "/issues/3/comments" in args:
    out=[f["records"]]
elif "/issues/9/comments" in args:
    out=[[]]
elif "/collaborators/owner/permission" in args:
    out={"permission":"admin"}
elif "/collaborators/visitor/permission" in args:
    out={"permission":"read"}
else:
    sys.exit(1)
print(json.dumps(out))
''')
            stub.chmod(0o755)
            env = dict(os.environ, PATH=str(work) + os.pathsep + os.environ["PATH"], APPROVAL_FIXTURE=str(fixture_path), SB_GITHUB_RETRY_DELAY="0", SB_GITHUB_HALT_FILE=str(work / "halt.json"))
            def deps(*extra):
                fixture_path.write_text(json.dumps(fixture))
                run = subprocess.run([str(ROOT / "scripts/super-board-deps.sh"), "--repo", "x/y", *extra], env=env,
                                     capture_output=True, text=True, check=True)
                return json.loads(run.stdout)["3"]
            self.assertTrue(deps()["needsYouDone"], "current approval resumes even after an outsider fake block")
            fixture["head"] = "b" * 40
            self.assertFalse(deps()["needsYouDone"], "new code must never inherit old done or label")
            self.assertTrue(deps().get("approvalRefresh"), "stale request must be sent for fresh review/request")
            fixture["head"] = HEAD
            fixture["records"].append(comment("Reason tag: 🙋 a new maintainer request", 4))
            self.assertFalse(deps()["needsYouDone"], "a newer maintainer request must block resume")
            # Drag to Done through the real deps.sh → approval.py --project path.
            fixture["records"] = evidence()[:1]
            fixture["issue"]["comments"]["nodes"] = [{"body": c["body"]} for c in fixture["records"]]
            fixture["board"] = board_page()
            self.assertFalse(deps()["needsYouDone"], "without --project the drag route is off")
            dragged = deps("--project", "x/1")
            self.assertTrue(dragged["needsYouDone"], dragged)
            self.assertEqual(dragged["approvedVia"], "drag")


if __name__ == "__main__":
    unittest.main()
