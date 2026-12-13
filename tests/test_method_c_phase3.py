"""Offline integration tests for the Method C Phase 3 candidate."""
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import bridge_worker
from minifish import method_c_phase3 as phase3
from minifish.models import Observation


E, R, B, TREE = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)
RUN = phase3.ReadRun(9001, 1, E, R)
ISSUE = 812
BODY = {"mode": "read_only", "url": "https://example.com/", "goal": "公開タイトルを読む"}
WORKER_RUN = "run_0123456789abcdef"
JOB_ID = f"issue_{ISSUE}"
INVOCATION = "1" * 32
CGROUP = "/system.slice/mf2-p3-9001-1.service"


class FixtureBrowser:
    """Page evidence without a process, Chromium, sockets or a real page."""

    def __init__(self, **kwargs):
        assert kwargs["headless"] and kwargs["profile_path"] is None and kwargs["capture_dir"] is None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None

    def goto(self, url):
        assert url == BODY["url"]
        self.current_url = url

    def observe(self):
        return Observation(self.current_url, "Example Domain", "", "private-example-excerpt is synthetic.")

    def screenshot(self, _step):
        return None

    def html_capture(self, _step):
        return None

    def execute(self, _action):
        raise AssertionError("READ candidate must not execute interactive actions")


def issue_event():
    owner = {"id": phase3.OWNER_ID}
    return {
        "repository": {"full_name": phase3.REPOSITORY},
        "action": "opened",
        "sender": owner,
        "issue": {
            "user": owner, "number": ISSUE, "state": "open",
            "title": phase3.TITLE_PREFIX + " 一件", "body": json.dumps(BODY),
        },
    }


def git_ref(name, sha):
    return {"ref": name, "object": {"type": "commit", "sha": sha}}


class OfflinePhase3(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.event = issue_event()
        self.binding = phase3.prepare_read(self.event, RUN)[3]
        self.history = [{
            "user": {"id": phase3.OWNER_ID}, "environments": [{"name": phase3.ENVIRONMENT}],
            "state": "approved", "comment": self.binding["approval"],
        }]
        self.ref = self.binding["claim_ref"]
        self.main_before = R
        self.main_after = R
        self.tag_present = False
        self.tag_after = R
        self.ack = (201, git_ref(self.ref, R))
        self.proof = {
            "workflow_sha": E, "claim_sha": R, "base_sha": B,
            "baseline_tree_sha": TREE, "locked_tree_sha": TREE, "relock_tree_sha": TREE,
            "execution_parents": [B], "relock_parents": [E], "only_execution_lock_guards_changed": True,
        }
        self.admission = {
            "binding_sha256": phase3.digest(self.binding), "invocation_id": INVOCATION,
            "p1": "PASS", "p2": "PASS", "private_network": True, "barrier_parked": True, "cgroup": CGROUP,
        }
        self.expected_result = {"job_id": JOB_ID, "run_id": WORKER_RUN, "title": "Example Domain", "url": BODY["url"]}
        self.monitor = {
            "binding_sha256": phase3.digest(self.binding), "result_verdict": "PASS",
            "result_sha256": phase3.digest(self.expected_result),
            "stop": {
                "admission_sha256": phase3.digest(self.admission),
                "admitted": {
                    "contained_before_release": True, "invocation_id": INVOCATION, "released_at_ns": 10,
                },
                "terminal": {
                    "invocation_id": INVOCATION, "result": "timeout", "observed_at_ns": 30_000_000_010,
                    "main_pid": 0, "observed_cgroup": CGROUP, "cgroup_population": "removed",
                    "members": [], "survivors": [],
                },
                "cleanup_faults": [],
            },
        }
        self.report_changes = {}
        self.comment_changes = {}
        self.return_error = None
        self.comment_body = None
        self.approved_factory_raised = False
        sandbox = TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        for target, options in (
            ("bridge_worker.RUN_ROOT", {"new": Path(sandbox.name)}),
            ("minifish.runner.PlaywrightBrowser", {"new": FixtureBrowser}),
            ("minifish.models.uuid.uuid4", {"return_value": SimpleNamespace(hex=WORKER_RUN[4:])}),
            ("socket.create_connection", {"side_effect": AssertionError("real network access")}),
            ("subprocess.Popen", {"side_effect": AssertionError("real process start")}),
        ):
            guard = patch(target, **options)
            guard.start()
            self.addCleanup(guard.stop)
        self.ports = phase3.Phase3Ports(self.verify_relock, self.read_ref, self.create_ref,
                                       self.admit, self.worker, self.inspect, self.post, self.read_comment)

    def verify_relock(self, run):
        self.calls.append("verify_relock")
        self.assertEqual(run, RUN)
        return self.proof

    def read_ref(self, ref):
        already_posted = "claim" in self.calls
        if ref == phase3.MAIN_REF:
            self.calls.append("main_after" if already_posted else "main_before")
            return 200, git_ref(ref, self.main_after if already_posted else self.main_before)
        self.assertEqual(ref, self.ref)
        if already_posted:
            self.calls.append("claim_readback")
            return 200, git_ref(ref, self.tag_after)
        self.calls.append("claim_absence")
        return (200, git_ref(ref, R)) if self.tag_present else (404, None)

    def create_ref(self, payload):
        self.calls.append("claim")
        self.assertEqual(payload, {"ref": self.ref, "sha": R})
        if isinstance(self.ack, Exception):
            raise self.ack
        return self.ack

    def admit(self, binding):
        self.calls.append("admit")
        self.assertEqual(binding, self.binding)
        return deepcopy(self.admission)

    def worker(self, payload, binding, admission):
        self.calls.append("worker")
        self.assertEqual(binding, self.binding)
        self.assertEqual(admission, self.admission)
        if self.approved_factory_raised:
            raise TimeoutError("mock release lost")
        return {**bridge_worker.run_job(payload), **self.report_changes}

    def inspect(self, binding):
        self.calls.append("inspect")
        self.assertEqual(binding, self.binding)
        return self.monitor

    def post(self, number, body):
        self.calls.append("publish")
        self.assertEqual(number, ISSUE)
        if self.return_error:
            raise self.return_error
        self.comment_body = body
        return 551

    def read_comment(self, comment_id):
        self.calls.append("return_readback")
        self.assertEqual(comment_id, 551)
        return {"id": comment_id, "issue_url": f"https://api.github.com/repos/{phase3.REPOSITORY}/issues/{ISSUE}",
                "body": self.comment_body, "user": {"login": phase3.RESULT_AUTHOR}, **self.comment_changes}

    def exercise(self, run=RUN):
        return phase3.execute_read(self.event, run, review_history=self.history, ports=self.ports)

    def test_owner_issue_reaches_one_verified_return_via_existing_runner(self):
        outcome = self.exercise()
        self.assertEqual(outcome["status"], "RETURN_VERIFIED")
        self.assertEqual(self.calls, ["verify_relock", "claim_absence", "main_before", "claim",
                                     "claim_readback", "main_after", "admit", "worker",
                                     "inspect", "publish", "return_readback"])
        self.assertEqual(outcome["receipt"]["result"], self.expected_result)
        self.assertEqual(outcome["receipt"]["binding"]["workflow_sha"], E)
        self.assertEqual(outcome["receipt"]["binding"]["claim_sha"], R)
        self.assertNotIn("private-example-excerpt", self.comment_body)
        self.assertEqual(outcome["comment_id"], 551)

    def test_legacy_or_foreign_issue_is_not_dispatched(self):
        for key, value in (("sender", {"id": 13}), ("action", "edited"), ("repository", {})):
            with self.subTest(key=key):
                self.event = {**issue_event(), key: value}
                self.assertEqual(self.exercise()["status"], "BLOCKED")
                self.assertEqual(self.calls, [])
        self.event = issue_event()
        self.event["issue"]["title"] = "[MINIFISH READ] old route"
        self.assertEqual(self.exercise()["status"], "BLOCKED")
        self.assertEqual(self.calls, [])

    def test_original_payload_contract_blocks_mode_and_unknown_fields(self):
        for body in ({**BODY, "mode": "agent"}, {**BODY, "token": "fixture"}, {**BODY, "url": "file:///tmp/x"}):
            with self.subTest(body=body):
                self.event["issue"]["body"] = json.dumps(body)
                self.assertEqual(self.exercise()["status"], "BLOCKED")
                self.assertEqual(self.calls, [])

    def test_issue_edit_invalidates_prior_review(self):
        self.event["issue"]["title"] += " 編集"
        self.assertEqual(self.exercise()["reason"], "APPROVAL_REQUIRED")
        self.assertEqual(self.calls, [])

    def test_review_cannot_change_e_r_run_or_attempt(self):
        for run in (replace(RUN, execution_sha=B), replace(RUN, relock_sha=B),
                    replace(RUN, run_id=9002), replace(RUN, attempt=2)):
            with self.subTest(run=run):
                self.assertEqual(self.exercise(run)["status"], "BLOCKED")
                self.assertEqual(self.calls, [])

    def test_wrong_or_repeated_review_has_no_external_side_effect(self):
        self.history = self.history * 2
        self.assertEqual(self.exercise()["reason"], "APPROVAL_REQUIRED")
        self.assertEqual(self.calls, [])

    def test_incomplete_relock_proof_denies_before_claim(self):
        for attr, value in (("locked_tree_sha", None), ("relock_parents", [B]),
                            ("only_execution_lock_guards_changed", False)):
            with self.subTest(attr=attr):
                self.calls.clear()
                normal = self.proof[attr]
                self.proof[attr] = value
                self.assertEqual(self.exercise()["status"], "BLOCKED")
                self.assertEqual(self.calls, ["verify_relock"])
                self.proof[attr] = normal

    def test_existing_claim_cannot_resume_even_with_matching_target(self):
        self.tag_present = True
        self.assertEqual(self.exercise()["reason"], "CLAIM_CONFLICT_OR_REJECTED")
        self.assertNotIn("claim", self.calls)
        self.assertNotIn("admit", self.calls)

    def test_moving_main_before_claim_blocks_creation(self):
        self.main_before = E
        self.assertEqual(self.exercise()["status"], "BLOCKED")
        self.assertNotIn("claim", self.calls)

    def test_moving_main_after_claim_blocks_admission(self):
        self.main_after = E
        self.assertEqual(self.exercise()["status"], "BLOCKED")
        self.assertEqual(self.calls.count("claim"), 1)
        self.assertNotIn("admit", self.calls)

    def test_wrong_tag_readback_does_not_release(self):
        self.tag_after = E
        self.assertEqual(self.exercise()["status"], "BLOCKED")
        self.assertEqual(self.calls.count("claim"), 1)
        self.assertNotIn("admit", self.calls)

    def test_ack_loss_cannot_retry_or_admit(self):
        self.ack = TimeoutError("mock response loss")
        self.assertEqual(self.exercise()["reason"], "CLAIM_UNCONFIRMED")
        self.assertEqual(self.calls.count("claim"), 1)
        self.assertNotIn("admit", self.calls)

    def test_fail_closed_on_missing_factory_admission(self):
        self.admission["private_network"] = False
        self.assertEqual(self.exercise()["reason"], "WORKER_ADMISSION_UNCONFIRMED")
        self.assertEqual(self.calls[-2:], ["admit", "inspect"])
        self.assertNotIn("worker", self.calls)

    def test_stale_or_uncertain_stop_withholds_result(self):
        for changes in ({"survivors": [77]}, {"invocation_id": "2" * 32},
                        {"main_pid": None}, {"members": [17]}, {"observed_at_ns": 9},
                        {"cgroup_population": "unknown"}, {"observed_cgroup": "/system.slice/other.service"}):
            with self.subTest(changes=changes):
                self.calls.clear()
                original = self.monitor["stop"]["terminal"]
                self.monitor["stop"]["terminal"] = {**original, **changes}
                self.assertEqual(self.exercise()["status"], "UNKNOWN_STOP")
                self.assertNotIn("publish", self.calls)
                self.monitor["stop"]["terminal"] = original

    def test_separate_monitor_must_verify_result_fingerprint(self):
        self.monitor["result_sha256"] = "0" * 64
        self.assertEqual(self.exercise()["reason"], "INDEPENDENT_RESULT_UNCONFIRMED")
        self.assertNotIn("publish", self.calls)

    def test_monitor_from_other_run_does_not_prove_stop(self):
        self.monitor["binding_sha256"] = "0" * 64
        self.assertEqual(self.exercise()["status"], "UNKNOWN_STOP")
        self.assertNotIn("publish", self.calls)

    def test_worker_error_still_observes_external_stop(self):
        self.approved_factory_raised = True
        self.assertEqual(self.exercise()["reason"], "INDEPENDENT_RESULT_UNCONFIRMED")
        self.assertEqual(self.calls[-2:], ["worker", "inspect"])

    def test_claimed_runner_pass_without_guard_evidence_is_rejected(self):
        self.report_changes["supervisor_pass"] = False
        self.assertEqual(self.exercise()["reason"], "INDEPENDENT_RESULT_UNCONFIRMED")
        self.assertNotIn("publish", self.calls)

    def test_wrong_issue_or_comment_author_is_not_acknowledged(self):
        for changes in ({"issue_url": f"https://api.github.com/repos/{phase3.REPOSITORY}/issues/2"},
                        {"user": {"login": "untrusted"}}, {"body": "changed body"}):
            with self.subTest(changes=changes):
                self.calls.clear()
                self.comment_changes = changes
                self.assertEqual(self.exercise()["status"], "RETURN_UNCONFIRMED")
                self.assertEqual(self.calls.count("publish"), 1)

    def test_uncertain_comment_post_does_not_retry(self):
        self.return_error = TimeoutError("mock return response loss")
        self.assertEqual(self.exercise()["status"], "RETURN_UNCONFIRMED")
        self.assertEqual(self.calls.count("publish"), 1)
        self.assertNotIn("return_readback", self.calls)


if __name__ == "__main__":
    unittest.main()
