from copy import deepcopy
import io
import json
import os
from pathlib import Path
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from minifish.method_c_live import run_once
from minifish.diff24_preflight import ARCHIVE_SHA256, check_before


SHA = "a" * 40
OWNER = {"id": 113356792}
REPO = "Hiderock61/minifish-v01"
CLAIM = "refs/tags/minifish-method-c/claimed/issue_123"


class LiveGateTests(unittest.TestCase):
    def setUp(self):
        self.event = {"action": "opened", "repository": {"full_name": REPO}, "sender": OWNER,
                      "issue": {"user": OWNER, "number": 123, "state": "open",
                                "title": "[MINIFISH 2 READ] Title",
                                "body": json.dumps({"mode": "read_only", "url": "https://example.com/",
                                                    "goal": "公開タイトルを読む"})}}
        self.current = deepcopy(self.event["issue"])
        self.current["repository_url"] = "https://api.github.com/repos/" + REPO
        self.current["performed_via_github_app"] = {"id": 1144995, "slug": "chatgpt-codex-connector"}
        invocation = "1" * 32
        unit = "mf2-live-42-000000000001.service"
        group = "/system.slice/" + unit
        self.stop = {"invocation_id": invocation, "unit": unit, "cgroup": group, "pids_max": 1,
                     "released_at_ns": 2, "observed_at_ns": 3,
                     "parked": {"InvocationID": invocation, "PrivateNetwork": "yes", "ControlGroup": group,
                                "KillMode": "control-group"},
                     "terminal": {"InvocationID": invocation, "Result": "success", "MainPID": "0"},
                     "stopped": {"ActiveState": "inactive", "MainPID": "0"},
                     "cgroup_population": "removed", "members": [], "survivors": [], "cleanup_faults": []}
        self.calls = []
        self.tag = None
        self.comment = None
        self.lose_claim = False
        self.lose_return = False

    def request(self, method, endpoint, payload=None):
        self.calls.append((method, endpoint))
        if (method, endpoint) == ("GET", "/issues/123"):
            return 200, self.current
        if endpoint == "/git/ref/heads/main":
            return 200, {"ref": "refs/heads/main", "object": {"type": "commit", "sha": SHA}}
        if endpoint == "/git/ref/" + CLAIM.removeprefix("refs/"):
            return (200, self.tag) if self.tag else (404, {})
        if (method, endpoint) == ("POST", "/git/refs"):
            self.assertEqual(payload, {"ref": CLAIM, "sha": SHA})
            self.tag = {"ref": CLAIM, "object": {"type": "commit", "sha": SHA}}
            if self.lose_claim:
                raise TimeoutError
            return 201, self.tag
        if (method, endpoint) == ("POST", "/issues/123/comments"):
            self.comment = {"id": 9, "body": payload["body"], "user": {"login": "github-actions[bot]"},
                            "issue_url": "https://api.github.com/repos/" + REPO + "/issues/123"}
            if self.lose_return:
                raise TimeoutError
            return 201, self.comment
        if endpoint == "/issues/comments/9":
            return 200, self.comment
        self.fail((method, endpoint))

    def factory(self):
        self.calls.append(("factory", ""))
        return {"url": "https://example.com/", "title": "Example Domain", "web_fetches": 1,
                "source_sha256": "2" * 64, "stop": self.stop}

    def result(self, preflight=lambda: None, *, force_missing=False, reject=False):
        private = os.environ.get("MF2_TEST_DIFF24_EQUIPMENT_PATH")
        archive = Path(private).read_bytes() if private and not force_missing else None

        def equipment(data, **kw):
            self.calls.append(("diff24", ""))
            if reject:
                raise ValueError("DIFF24_NOT_CANDIDATE")
            if private or force_missing:
                return check_before(data, **kw)
            # Existing control-flow regression tests remain runnable in a
            # public checkout; the real private original is tested separately.
            return {"schema": "diff24.equipment/0.1", "mode": "before",
                    "status": "CANDIDATE", "next_action": "EXECUTE_CANDIDATE",
                    "archive_sha256": ARCHIVE_SHA256, "input_sha256": "a" * 64,
                    "execution_authorized": False, "external_writes": 0}

        with redirect_stdout(io.StringIO()), patch("minifish.method_c_live.check_before", side_effect=equipment):
            return run_once(self.event, run_id=42, source_sha=SHA, request=self.request,
                            preflight=preflight, factory=self.factory, equipment_archive=archive)

    def test_delegated_title_returns_only_after_stop(self):
        out = self.result()
        self.assertEqual(out["status"], "RETURN_VERIFIED")
        self.assertEqual(out["receipt"]["authorization"], "predelegated_scope")
        self.assertEqual(out["receipt"]["diff24_preflight"]["archive_sha256"], ARCHIVE_SHA256)
        self.assertLess(self.calls.index(("diff24", "")), self.calls.index(("POST", "/git/refs")))
        self.assertLess(self.calls.index(("POST", "/git/refs")), self.calls.index(("factory", "")))
        self.assertEqual(self.calls[-3:], [("GET", "/issues/123"), ("POST", "/issues/123/comments"),
                                          ("GET", "/issues/comments/9")])

    def test_preflight_and_edited_issue_block_before_claim(self):
        def unavailable():
            raise RuntimeError("systemd unavailable")
        self.assertEqual(self.result(preflight=unavailable)["status"], "BLOCKED")
        self.current["body"] += " "
        self.assertEqual(self.result()["status"], "BLOCKED")
        self.assertIsNone(self.tag)

    def test_lost_claim_and_replay_never_start_worker(self):
        self.lose_claim = True
        self.assertEqual(self.result()["status"], "BLOCKED")
        self.assertEqual(self.result()["status"], "BLOCKED")
        self.assertNotIn(("factory", ""), self.calls)
        self.assertEqual(self.calls.count(("POST", "/git/refs")), 1)

    def test_unrecognized_request_app_never_claims(self):
        self.current["performed_via_github_app"] = {"id": 7, "slug": "chatgpt-codex-connector"}
        self.assertEqual(self.result()["status"], "BLOCKED")
        self.assertIsNone(self.tag)
        self.assertNotIn(("diff24", ""), self.calls)

    def test_missing_private_original_never_claims_or_starts(self):
        self.assertEqual(self.result(force_missing=True)["status"], "BLOCKED")
        self.assertNotIn(("POST", "/git/refs"), self.calls)
        self.assertNotIn(("factory", ""), self.calls)

    def test_diff24_rejection_never_claims_or_starts(self):
        self.assertEqual(self.result(reject=True)["status"], "BLOCKED")
        self.assertNotIn(("POST", "/git/refs"), self.calls)
        self.assertNotIn(("factory", ""), self.calls)

    def test_residual_prevents_return(self):
        self.stop["survivors"] = [55]
        self.assertNotEqual(self.result()["status"], "RETURN_VERIFIED")
        self.assertIsNone(self.comment)

    def test_stop_from_other_invocation_prevents_return(self):
        self.stop["terminal"]["InvocationID"] = "3" * 32
        self.assertNotEqual(self.result()["status"], "RETURN_VERIFIED")
        self.assertIsNone(self.comment)

    def test_lost_return_attempt_is_not_repeated(self):
        self.lose_return = True
        self.assertEqual(self.result()["status"], "RETURN_UNCONFIRMED")
        self.assertEqual(self.calls.count(("POST", "/issues/123/comments")), 1)
