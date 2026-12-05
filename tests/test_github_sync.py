"""Mock-only synchronization tests. No tokens or network required."""
import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from research_orchestrator.cli import main
from research_orchestrator.store import Store, ResearchError
from research_orchestrator.github_sync import (
    GitHub, STATES, apply, body, config, marker, plan, reconcile, title,
)

from research_orchestrator.github_state import associations

ALIAS = "0123456789abcdef0123456789abcdef"
REPO = "example/synthetic"


class FakeGitHub:
    def __init__(self):
        self.rows = []
        self.members = []
        self.writes = []
        self.public = False
        self.project_public = False
        self.fail_option = False

    def request(self, method, path, payload=None):
        if method == "GET" and path == "/repos/" + REPO:
            return {"full_name": REPO, "private": not self.public,
                    "visibility": "public" if self.public else "private", "id": 42}
        if method == "GET":
            number = int(path.rsplit("/", 1)[1])
            return dict(next(row for row in self.rows if row["number"] == number))
        self.writes.append((method, path, payload))
        if method == "POST":
            number = max((row["number"] for row in self.rows), default=0) + 1
            row = {"number": number, "node_id": f"I_{number}", "state": "open", "updated_at": "now", **payload}
            self.rows.append(row)
            return dict(row)
        number = int(path.rsplit("/", 1)[1])
        row = next(row for row in self.rows if row["number"] == number)
        row.update(payload)
        return dict(row)

    def issues(self, repo):
        return [dict(r) for r in self.rows]

    def project(self, p, allow_public):
        if self.project_public and not allow_public:
            raise ResearchError("Public project")
        return {"id": p["id"], "field": "F_1", "options": {s: s for s in STATES}, "public": self.project_public}

    def items(self, p):
        return [dict(r) for r in self.members]

    def add_item(self, project, issue):
        self.writes.append(("add", project, issue))
        self.members.append({"id": "PI_1", "issue": issue, "archived": False, "option": None})
        return "PI_1"

    def set_option(self, project, item, field, option):
        self.writes.append(("set", project, item, field, option))
        if self.fail_option:
            raise ResearchError("Simulated partial failure")
        self.members[0]["option"] = option


class SyncFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(self.tmp.name)
        self.store.init()
        self.store.create("T1", "SECRET TITLE", "SECRET PROJECT", "SECRET OBJECTIVE", "SECRET ACCEPTANCE")
        self.store.prompt("T1", "SECRET PROMPT", "SECRET AUTHOR")
        self.c = {"repository": REPO, "allowed_repositories": [REPO], "allow_public": False,
                  "tasks": {"T1": ALIAS}}
        self.gh = FakeGitHub()

    def project_config(self):
        self.c["project"] = {"id": "PVT_1", "field": "Research status", "options": {s: s for s in STATES}}

    def run_apply(self):
        return apply(self.store, self.c, self.gh, plan(self.store, self.c, self.gh)["approval"])

class SyncTest(SyncFixture):
    def setUp(self):
        super().setUp()
        reconcile(self.store, self.c, self.gh, ALIAS, 42, confirm_absent=True)

    def test_dry_run_redacts_and_never_writes(self):
        p = plan(self.store, self.c, self.gh)
        self.assertEqual(p["entries"][0]["issue_action"], "create")
        self.assertNotIn("SECRET", json.dumps(p))
        self.assertNotIn('"T1"', json.dumps(p))
        self.assertFalse(self.gh.writes)

    def test_create_then_idempotent(self):
        self.run_apply()
        self.assertEqual(len(self.gh.writes), 1)
        self.assertNotIn("SECRET", json.dumps(self.gh.writes))
        self.run_apply()
        self.assertEqual(len(self.gh.writes), 1)

    def test_update_status_without_closing(self):
        self.run_apply()
        self.store.start("T1", "SECRET AGENT")
        self.run_apply()
        self.assertEqual(self.gh.rows[0]["body"], body(ALIAS, "running"))
        self.assertEqual(self.gh.rows[0]["state"], "open")

    def test_stale_approval(self):
        p = plan(self.store, self.c, self.gh)
        self.store.start("T1", "agent")
        with self.assertRaisesRegex(ResearchError, "Plan changed"):
            apply(self.store, self.c, self.gh, p["approval"])
        self.assertFalse(self.gh.writes)

    def test_bad_approval(self):
        with self.assertRaises(ResearchError):
            apply(self.store, self.c, self.gh, "yes")
        self.assertFalse(self.gh.writes)

    def test_manual_edit_conflict(self):
        self.run_apply()
        self.gh.rows[0]["body"] += "\nUser note"
        with self.assertRaisesRegex(ResearchError, "edited"):
            plan(self.store, self.c, self.gh)

    def test_removed_marker_detected_by_title(self):
        self.run_apply()
        self.gh.rows[0]["body"] = "Human edit"
        with self.assertRaisesRegex(ResearchError, "edited"):
            plan(self.store, self.c, self.gh)

    def test_local_state_changes_between_plan_and_write(self):
        approved = plan(self.store, self.c, self.gh)["approval"]
        original = self.gh.issues
        def changed(repo):
            result = original(repo)
            self.store.start("T1", "agent")
            return result
        with patch.object(self.gh, "issues", side_effect=changed):
            with self.assertRaisesRegex(ResearchError, "Local status changed"):
                apply(self.store, self.c, self.gh, approved)
        self.assertFalse(self.gh.writes)

    def test_project_automation_unmapped_status(self):
        self.project_config()
        original = self.gh.add_item
        def changed(project, issue):
            result = original(project, issue)
            self.gh.members[0]["option"] = "external-option"
            return result
        with patch.object(self.gh, "add_item", side_effect=changed):
            with self.assertRaisesRegex(ResearchError, "Unmapped"):
                self.run_apply()
        self.assertEqual([w[0] for w in self.gh.writes], ["POST", "add"])

    def test_new_default_requires_separate_approval(self):
        self.project_config()
        initial = plan(self.store, self.c, self.gh)
        self.assertEqual(initial["entries"][0]["project_action"], "add_and_set")
        add = self.gh.add_item
        def with_default(project, issue):
            result = add(project, issue)
            self.gh.members[0]["option"] = "waiting"
            return result
        with patch.object(self.gh, "add_item", side_effect=with_default):
            with self.assertRaisesRegex(ResearchError, "different status"):
                apply(self.store, self.c, self.gh, initial["approval"])
        self.assertEqual([w[0] for w in self.gh.writes], ["POST", "add"])
        fresh = plan(self.store, self.c, self.gh)
        self.assertEqual(fresh["entries"][0]["item"]["option"], "waiting")
        apply(self.store, self.c, self.gh, fresh["approval"])
        self.assertEqual(self.gh.members[0]["option"], "ready")

    def test_duplicate_appearing_after_replan_stops_patch(self):
        self.run_apply()
        self.store.start("T1", "operator")
        approved = plan(self.store, self.c, self.gh)["approval"]
        current = self.gh.issues(REPO)
        duplicate = dict(current[0], number=2, node_id="I_2")
        with patch.object(self.gh, "issues", side_effect=[current, [*current, duplicate]]):
            with self.assertRaisesRegex(ResearchError, "Duplicate"):
                apply(self.store, self.c, self.gh, approved)
        self.assertEqual(len(self.gh.writes), 1)

    def test_lost_create_response_recovers_without_repeating_create(self):
        request = self.gh.request
        def lost(method, path, payload=None):
            result = request(method, path, payload)
            if method == "POST":
                raise ResearchError("Synthetic lost response")
            return result
        with patch.object(self.gh, "request", side_effect=lost):
            with self.assertRaisesRegex(ResearchError, "lost"):
                self.run_apply()
        self.run_apply()
        self.assertEqual([w[0] for w in self.gh.writes], ["POST"])

    def test_changed_configuration_stops_apply(self):
        path = Path(self.tmp.name) / "config.json"
        path.write_text(json.dumps({**self.c, "allow_public": True}))
        approved = plan(self.store, self.c, self.gh)["approval"]
        with self.assertRaisesRegex(ResearchError, "Configuration changed"):
            apply(self.store, self.c, self.gh, approved, path)
        self.assertFalse(self.gh.writes)

    def test_visibility_change_during_apply(self):
        approved = plan(self.store, self.c, self.gh)["approval"]
        get = self.gh.request
        calls = 0
        def changed(method, path, payload=None):
            nonlocal calls
            calls += 1
            if calls == 2:
                self.gh.public = True
            return get(method, path, payload)
        with patch.object(self.gh, "request", side_effect=changed):
            with self.assertRaisesRegex(ResearchError, "Public repository"):
                apply(self.store, self.c, self.gh, approved)
        self.assertFalse(self.gh.writes)

    def test_both_identifiers_removed_requires_manual_inventory(self):
        self.run_apply()
        self.gh.rows[0].update(title="Human title", body="Human note")
        with self.assertRaisesRegex(ResearchError, "issue #1 was edited"):
            self.run_apply()
        self.assertEqual(len(self.gh.writes), 1)

    def test_export_does_not_read_full_task_status(self):
        with patch.object(self.store, "status", side_effect=AssertionError("Private task data read")):
            self.run_apply()

    def test_duplicate_marker(self):
        self.run_apply()
        self.gh.rows.append(dict(self.gh.rows[0], number=2))
        with self.assertRaisesRegex(ResearchError, "Duplicate"):
            plan(self.store, self.c, self.gh)

    def test_closed_issue(self):
        self.run_apply()
        self.gh.rows[0]["state"] = "closed"
        with self.assertRaisesRegex(ResearchError, "closed"):
            plan(self.store, self.c, self.gh)

    def test_public_repository_requires_opt_in(self):
        self.gh.public = True
        with self.assertRaisesRegex(ResearchError, "Public repository"):
            plan(self.store, self.c, self.gh)
        self.c["allow_public"] = True
        self.assertTrue(plan(self.store, self.c, self.gh)["public"])

    def test_internal_repository_is_not_private_opt_in(self):
        metadata = {"full_name": REPO, "id": 42, "private": True, "visibility": "internal"}
        with patch.object(self.gh, "request", return_value=metadata):
            with self.assertRaisesRegex(ResearchError, "visibility"):
                self.run_apply()
        self.assertFalse(self.gh.writes)

    def test_issues_round_trip_through_http_transport(self):
        fake = self.gh
        observed = []
        class Opener:
            def open(self, req, timeout):
                method, path = req.get_method(), req.selector
                payload = json.loads(req.data) if req.data is not None else None
                observed.append((method, path, payload))
                if method == "GET" and "?" in path:
                    data = fake.issues(REPO)
                else:
                    data = fake.request(method, path, payload)
                return io.BytesIO(json.dumps(data).encode())
        transport = GitHub(token="dummy", opener=Opener())
        original = plan(self.store, self.c, transport)
        self.assertTrue(all(method == "GET" for method, _, _ in observed))
        apply(self.store, self.c, transport, original["approval"])
        fresh = plan(self.store, self.c, transport)
        apply(self.store, self.c, transport, fresh["approval"])
        writes = [(method, path, payload) for method, path, payload in observed if method != "GET"]
        self.assertEqual(writes, [("POST", "/repos/" + REPO + "/issues",
                                   {"title": title(ALIAS), "body": body(ALIAS, "ready")})])

    def test_public_project_requires_opt_in(self):
        self.project_config()
        self.gh.project_public = True
        with self.assertRaisesRegex(ResearchError, "Public project"):
            plan(self.store, self.c, self.gh)
        self.assertFalse(self.gh.writes)

    def test_project_add_and_status_update(self):
        self.project_config()
        self.run_apply()
        self.assertEqual([w[0] for w in self.gh.writes], ["POST", "add", "set"])
        self.run_apply()
        self.assertEqual(len(self.gh.writes), 3)
        self.store.start("T1", "agent")
        self.run_apply()
        self.assertEqual([w[0] for w in self.gh.writes[-2:]], ["PATCH", "set"])
        self.assertEqual(self.gh.members[0]["option"], "running")

    def test_partial_failure_replan(self):
        self.project_config()
        self.gh.fail_option = True
        with self.assertRaisesRegex(ResearchError, "partial"):
            self.run_apply()
        self.assertEqual(len(self.gh.rows), 1)
        self.assertEqual(len(self.gh.members), 1)
        self.gh.fail_option = False
        self.run_apply()
        self.assertEqual(len(self.gh.rows), 1)
        self.assertEqual(len(self.gh.members), 1)
        self.assertEqual(self.gh.members[0]["option"], "ready")

    def test_archived_item_conflict(self):
        self.project_config()
        self.run_apply()
        self.gh.members[0]["archived"] = True
        with self.assertRaisesRegex(ResearchError, "archived"):
            plan(self.store, self.c, self.gh)

    def test_config_validation(self):
        path = Path(self.tmp.name) / "sync.json"
        path.write_text(json.dumps(self.c), encoding="utf-8")
        self.assertEqual(config(path), self.c)
        for change in ({"allowed_repositories": ["other/repo"]}, {"tasks": {"T1": "private title"}},
                       {"token": "secret"}, {"allow_public": "yes"}, {"repository": "../x"}):
            path.write_text(json.dumps({**self.c, **change}), encoding="utf-8")
            with self.assertRaises(ResearchError):
                config(path)

    def test_unknown_task(self):
        self.c["tasks"] = {"T2": ALIAS}
        with self.assertRaisesRegex(ResearchError, "Unknown configured"):
            plan(self.store, self.c, self.gh)


class AssociationTest(SyncFixture):
    def preview(self):
        return plan(self.store, self.c, self.gh)

    def confirm(self, **kwargs):
        return reconcile(self.store, self.c, self.gh, ALIAS, 42, confirm_absent=True, **kwargs)

    def bind(self, number=7, node_id="I_7"):
        return reconcile(self.store, self.c, self.gh, ALIAS, 42, number=number, node_id=node_id)

    def legacy_issue(self, **changes):
        row = {"number": 7, "node_id": "I_7", "title": title(ALIAS), "body": body(ALIAS, "ready"),
               "state": "open", "updated_at": "now"}
        self.gh.rows.append(dict(row, **changes))
        return self.gh.rows[-1]

    def test_old_workspace_preview_leaves_database_untouched(self):
        p = self.preview()
        self.assertEqual(p["entries"][0]["issue_action"], "reconcile")
        with self.assertRaisesRegex(ResearchError, "reconcile"):
            apply(self.store, self.c, self.gh, p["approval"])
        with self.store.transaction() as db:
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='github_issues'").fetchone())
        self.assertFalse(self.gh.writes)

    def test_legacy_adoption_is_previewed_validated_and_durable(self):
        row = self.legacy_issue()
        p = self.preview()
        self.assertEqual(p["entries"][0]["association_action"], "adopt")
        self.assertFalse(associations(self.store, 42))
        with patch.object(self.gh, "request", wraps=self.gh.request) as reads:
            apply(self.store, self.c, self.gh, p["approval"])
            self.assertIn(("GET", "/repos/" + REPO + "/issues/7"), [call.args for call in reads.call_args_list])
        self.assertFalse(self.gh.writes)
        self.store = Store(self.tmp.name)
        self.assertEqual(associations(self.store, 42)[ALIAS],
                         {"phase": "bound", "attempt": None, "number": 7, "node_id": "I_7"})
        for edits in ({"title": "edited"}, {"body": "edited"}, {"title": "edited", "body": "edited"}):
            with self.subTest(edits=edits):
                row.update(title=title(ALIAS), body=body(ALIAS, "ready"))
                row.update(edits)
                with self.assertRaisesRegex(ResearchError, "#7 was edited"):
                    self.run_apply()
        self.assertFalse(self.gh.writes)

    def test_edited_unmapped_legacy_issue_requires_positive_identification(self):
        row = self.legacy_issue(title="Manual title", body="Local test comment")
        self.assertEqual(self.preview()["entries"][0]["issue_action"], "reconcile")
        with self.assertRaisesRegex(ResearchError, "identity"):
            self.bind(node_id="wrong")
        self.bind()
        with self.assertRaisesRegex(ResearchError, "#7 was edited"):
            self.run_apply()
        row.update(title=title(ALIAS), body=body(ALIAS, "ready"))
        self.run_apply()
        self.assertFalse(self.gh.writes)

    def test_stale_number_node_missing_and_conflicting_marker(self):
        row = self.legacy_issue()
        self.run_apply()
        for changes in ({"number": 8}, {"node_id": "replacement"}):
            with self.subTest(changes=changes):
                self.gh.rows = [dict(row, **changes)]
                with self.assertRaisesRegex(ResearchError, "identity disagrees"):
                    self.preview()
        self.gh.rows = []
        with self.assertRaisesRegex(ResearchError, "missing"):
            self.confirm()
        self.gh.rows = [dict(row, title="Edited", body=None), dict(row, number=8, node_id="I_8")]
        with self.assertRaisesRegex(ResearchError, "disagree"):
            self.preview()
        self.assertEqual(associations(self.store, 42)[ALIAS]["number"], 7)
        self.assertFalse(self.gh.writes)

    def test_reassigned_alias_cannot_adopt_or_bind_another_association(self):
        row = self.legacy_issue()
        self.run_apply()
        other = "f" * 32
        self.c["tasks"]["T1"] = other
        row.update(title=title(other), body=body(other, "ready"))
        with self.assertRaisesRegex(ResearchError, "different alias"):
            self.preview()
        with self.assertRaisesRegex(ResearchError, "different alias"):
            reconcile(self.store, self.c, self.gh, other, 42, number=7, node_id="I_7")
        self.assertFalse(self.gh.writes)

    def test_reconcile_refuses_wrong_destination_pr_other_alias_and_closed_issue(self):
        with self.assertRaisesRegex(ResearchError, "Repository ID"):
            reconcile(self.store, self.c, self.gh, ALIAS, 43, confirm_absent=True)
        for change in ({"pull_request": {}}, {"state": "closed"}, {"title": title("f" * 32)},
                       {"body": marker("f" * 32)}):
            with self.subTest(change=change):
                self.gh.rows.clear()
                self.legacy_issue(**change)
                with self.assertRaises(ResearchError):
                    self.bind()
        self.assertFalse(associations(self.store, 42))

    def test_new_repository_at_same_name_cannot_reuse_creation_approval(self):
        self.confirm()
        original = self.preview()
        request = self.gh.request
        def replaced(method, path, payload=None):
            return dict(request(method, path, payload), id=43)
        with patch.object(self.gh, "request", side_effect=replaced):
            self.assertEqual(self.preview()["entries"][0]["issue_action"], "reconcile")
            with self.assertRaisesRegex(ResearchError, "Plan changed"):
                apply(self.store, self.c, self.gh, original["approval"])
        self.assertFalse(self.gh.writes)

    def test_interrupted_create_requires_inspection_and_a_new_approval(self):
        self.confirm()
        first = self.preview()
        def interrupt(method, path, payload=None):
            if method == "POST":
                self.assertEqual(associations(Store(self.tmp.name), 42)[ALIAS]["phase"], "pending")
                raise KeyboardInterrupt()
            return {"full_name": REPO, "private": True, "visibility": "private", "id": 42}
        with patch.object(self.gh, "request", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            apply(self.store, self.c, self.gh, first["approval"])
        self.store = Store(self.tmp.name)
        entry = self.preview()["entries"][0]
        self.assertEqual(entry["issue_action"], "reconcile")
        with self.assertRaisesRegex(ResearchError, "current pending attempt"):
            self.confirm()
        with self.assertRaisesRegex(ResearchError, "current pending attempt"):
            self.confirm(attempt="stale")
        self.confirm(attempt=entry["attempt"])
        self.assertNotEqual(self.preview()["approval"], first["approval"])
        with self.assertRaisesRegex(ResearchError, "Plan changed"):
            apply(self.store, self.c, self.gh, first["approval"])
        self.run_apply()
        self.assertEqual(len(self.gh.rows), 1)

    def test_lost_ack_and_removed_identifiers_never_replay_automatically(self):
        self.confirm()
        request = self.gh.request
        def ambiguous(method, path, payload=None):
            response = request(method, path, payload)
            if method == "POST":
                return {"number": response["number"]}
            return response
        with patch.object(self.gh, "request", side_effect=ambiguous), self.assertRaises(ResearchError):
            self.run_apply()
        self.gh.rows[0].update(title="Manual title", body=None)
        self.assertEqual(self.preview()["entries"][0]["association"], "pending")
        with self.assertRaisesRegex(ResearchError, "reconcile"):
            self.run_apply()
        self.bind(number=1, node_id="I_1")
        self.assertEqual(associations(self.store, 42)[ALIAS]["phase"], "bound")
        with self.assertRaisesRegex(ResearchError, "#1 was edited"):
            self.preview()
        self.assertEqual(len(self.gh.writes), 1)

    def test_bind_failure_after_post_recovers_through_approved_adoption(self):
        self.confirm()
        from research_orchestrator.github_state import save_association
        def disk_failure(store, repo_id, alias, phase, **values):
            if phase == "bound":
                raise OSError("synthetic disk error")
            save_association(store, repo_id, alias, phase, **values)
        with patch("research_orchestrator.github_sync.save_association", side_effect=disk_failure):
            with self.assertRaises(OSError):
                self.run_apply()
        p = self.preview()
        self.assertEqual(p["entries"][0]["association_action"], "adopt")
        self.assertEqual(p["entries"][0]["association"], "pending")
        apply(self.store, self.c, self.gh, p["approval"])
        self.assertEqual(associations(self.store, 42)[ALIAS]["number"], 1)
        self.assertEqual(len(self.gh.writes), 1)

    def test_failed_intent_commit_prevents_post(self):
        self.confirm()
        approval = self.preview()["approval"]
        with patch("research_orchestrator.github_sync.save_association", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                apply(self.store, self.c, self.gh, approval)
        self.assertFalse(self.gh.writes)
        self.assertEqual(associations(self.store, 42)[ALIAS]["phase"], "ready")

    def test_inconsistent_inventory_cannot_be_adopted(self):
        row = self.legacy_issue()
        for collision in ({"number": 7, "node_id": "I_8"}, {"number": 8, "node_id": "I_7"}):
            with self.subTest(collision=collision):
                self.gh.rows = [row, dict(row, title="Other", body=None, **collision)]
                with self.assertRaisesRegex(ResearchError, "identity disagrees"):
                    self.run_apply()
        self.assertFalse(associations(self.store, 42))
        self.assertFalse(self.gh.writes)

    def test_unresolved_second_alias_blocks_entire_batch(self):
        self.confirm()
        self.store.create("T2", "test", "demo", "test", "test")
        self.c["tasks"]["T2"] = "f" * 32
        with self.assertRaisesRegex(ResearchError, "reconcile"):
            self.run_apply()
        self.assertFalse(self.gh.writes)
        self.assertEqual(associations(self.store, 42)[ALIAS]["phase"], "ready")

    def test_process_lock_blocks_apply_and_reconcile_then_releases_on_exit(self):
        self.confirm()
        approved = self.preview()["approval"]
        script = """
import os, sys
from research_orchestrator.github_state import sync_writer
from research_orchestrator.store import Store
with sync_writer(Store(sys.argv[1])):
    print("locked", flush=True)
    sys.stdin.readline()
    os._exit(0)
"""
        with subprocess.Popen([sys.executable, "-c", script, self.tmp.name], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True) as child:
            try:
                self.assertEqual(child.stdout.readline().strip(), "locked")
                with self.assertRaisesRegex(ResearchError, "workspace sync lock"):
                    apply(self.store, self.c, self.gh, approved)
                with self.assertRaisesRegex(ResearchError, "workspace sync lock"):
                    self.confirm()
                self.assertFalse(self.gh.writes)
            finally:
                child.communicate("\n", timeout=15)
        self.run_apply()
        self.assertEqual(len(self.gh.writes), 1)

    def test_cli_reconcile_records_only_local_state(self):
        path = Path(self.tmp.name) / "sync.json"
        path.write_text(json.dumps(self.c), encoding="utf-8")
        args = ["--root", self.tmp.name, "github", "reconcile", "--config", str(path),
                "--alias", ALIAS, "--repository-id", "42", "--confirm-absent"]
        out = io.StringIO()
        with patch("research_orchestrator.github_sync.GitHub", return_value=self.gh), contextlib.redirect_stdout(out):
            self.assertEqual(main(args), 0)
        self.assertEqual(json.loads(out.getvalue())["association"], "ready")
        self.assertEqual(self.preview()["entries"][0]["issue_action"], "create")
        self.assertFalse(self.gh.writes)

    def test_repository_changes_after_post_leave_original_attempt_pending(self):
        self.confirm()
        request = self.gh.request
        def change(method, path, payload=None):
            result = request(method, path, payload)
            if method == "GET" and self.gh.writes:
                result["id"] = 43
            return result
        with patch.object(self.gh, "request", side_effect=change):
            with self.assertRaisesRegex(ResearchError, "after creation"):
                self.run_apply()
        self.assertEqual(associations(self.store, 42)[ALIAS]["phase"], "pending")
        self.assertFalse(associations(self.store, 43))

    def test_independent_workspaces_can_race_remote_creation(self):
        self.confirm()
        with tempfile.TemporaryDirectory() as other_root:
            other = Store(other_root)
            other.init()
            other.create("T1", "test", "demo", "test", "test")
            reconcile(other, self.c, self.gh, ALIAS, 42, confirm_absent=True)
            approval = plan(other, self.c, self.gh)["approval"]
            request = self.gh.request
            def interleave(method, path, payload=None):
                if method == "POST":
                    # The other client completes after our final inventory and before our POST.
                    with patch.object(self.gh, "request", side_effect=request):
                        apply(other, self.c, self.gh, approval)
                return request(method, path, payload)
            with patch.object(self.gh, "request", side_effect=interleave):
                self.run_apply()
            self.assertEqual(len(self.gh.rows), 2)
            self.assertNotEqual(associations(other, 42)[ALIAS]["number"], associations(self.store, 42)[ALIAS]["number"])
            with self.assertRaisesRegex(ResearchError, "Duplicate"):
                self.preview()


class TransportTest(unittest.TestCase):
    def test_reject_invalid_token_without_echo(self):
        for token in ("secret\nheader", " secret", "secret\t"):
            with self.assertRaises(ResearchError) as exc:
                GitHub(token=token)
            self.assertNotIn(token, str(exc.exception))

    def test_issue_pagination_and_pr_filter(self):
        gh = GitHub(token="dummy")
        with patch.object(gh, "request", side_effect=[
            [{"number": n, "title": "Synthetic", "body": None} for n in range(100)],
            [{"number": 101, "title": "PR", "body": None, "pull_request": {}}, {"number": 102, "title": "Issue", "body": None}],
        ]) as request:
            self.assertEqual(len(gh.issues(REPO)), 101)
            self.assertIn("page=2", request.call_args.args[1])

    def test_partial_inventory_rejected(self):
        gh = GitHub(token="dummy")
        with patch.object(gh, "request", return_value=[{"number": 1}]):
            with self.assertRaisesRegex(ResearchError, "inventory"):
                gh.issues(REPO)

    def test_partial_graphql_data_rejected(self):
        gh = GitHub(token="dummy")
        with patch.object(gh, "request", return_value={"data": {"node": None}, "errors": [{}]}):
            with self.assertRaises(ResearchError):
                gh.graphql("query { viewer { login } }", {})

    def test_graphql_errors_are_sanitized(self):
        gh = GitHub(token="dummy")
        with patch.object(gh, "request", return_value={"errors": [{"message": "SECRET"}]}):
            with self.assertRaises(ResearchError) as exc:
                gh.graphql("query {}", {})
            self.assertNotIn("SECRET", str(exc.exception))

    def test_http_error_is_sanitized(self):
        class Opener:
            def open(self, req, timeout):
                raise urllib.error.HTTPError(req.full_url, 403, "SECRET", {}, None)
        gh = GitHub(token="dummy", opener=Opener())
        with self.assertRaisesRegex(ResearchError, "403") as exc:
            gh.request("GET", "/repos/example/synthetic")
        self.assertNotIn("SECRET", str(exc.exception))

    def test_project_schema_resolution(self):
        gh = GitHub(token="dummy")
        p = {"id": "PVT_1", "field": "Research status", "options": {s: s for s in STATES}}
        node = {"__typename": "ProjectV2", "id": "PVT_1", "public": False,
                "fields": {"nodes": [{"id": "F_1", "name": p["field"],
                                      "options": [{"id": "O_" + s, "name": s} for s in STATES]}],
                           "pageInfo": {"hasNextPage": False, "endCursor": None}}}
        with patch.object(gh, "graphql", return_value={"node": node}):
            self.assertEqual(gh.project(p, False)["options"]["ready"], "O_ready")

    def test_project_item_query(self):
        gh = GitHub(token="dummy")
        p = {"id": "PVT_1", "field": "Research status"}
        node = {"items": {"nodes": [{"id": "PI_1", "isArchived": False, "content": {"id": "I_1"},
                                     "fieldValueByName": {"optionId": "O_ready"}}],
                          "pageInfo": {"hasNextPage": False, "endCursor": None}}}
        with patch.object(gh, "graphql", return_value={"node": node}) as gql:
            self.assertEqual(gh.items(p), [{"id": "PI_1", "issue": "I_1", "archived": False, "option": "O_ready"}])
            self.assertIn("archivedStates:[ARCHIVED,NOT_ARCHIVED]", gql.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
