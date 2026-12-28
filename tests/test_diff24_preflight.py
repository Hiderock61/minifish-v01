import base64
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from minifish import diff24_preflight as gate


class PrivateArchiveGateTests(unittest.TestCase):
    def test_missing_or_wrong_archive_fails_closed(self):
        for value in (None, "", "!", base64.b64encode(b"x" * gate.ARCHIVE_SIZE).decode()):
            with self.assertRaises(ValueError):
                gate.load_archive(value)
        with self.assertRaises(ValueError):
            gate.check_before(None, goal_match=True, permission=True, ready=True)
        with self.assertRaises(ValueError):
            gate.check_before(b"x" * gate.ARCHIVE_SIZE, goal_match=True, permission=True, ready=True)

    def test_malformed_or_authorizing_output_fails_closed(self):
        # Only the adapter's output checks are mocked here; this is not an
        # execution of the private original.
        archive = b"x" * gate.ARCHIVE_SIZE
        pin = sha256(archive).hexdigest()
        payload = {"failure_history": [], "goal_match": True, "mode": "before",
                   "permission": True, "ready": True}
        wire = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        good = {"schema": "diff24.equipment/0.1", "mode": "before", "status": "CANDIDATE",
                "next_action": "EXECUTE_CANDIDATE", "input_sha256": sha256(wire).hexdigest(),
                "execution_authorized": False, "external_writes": 0}
        variants = [b"not-json", json.dumps(good | {"execution_authorized": True}).encode(),
                    json.dumps(good | {"input_sha256": "0" * 64}).encode(),
                    json.dumps(good | {"external_writes": 1}).encode(),
                    json.dumps(good | {"status": "HOLD"}).encode()]
        with patch.object(gate, "ARCHIVE_SHA256", pin):
            for output in variants:
                with patch.object(gate.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, output, b"")):
                    with self.assertRaises(ValueError):
                        gate.check_before(archive, goal_match=True, permission=True, ready=True)
            with patch.object(gate.subprocess, "run", side_effect=subprocess.TimeoutExpired([], 5)):
                with self.assertRaises(ValueError):
                    gate.check_before(archive, goal_match=True, permission=True, ready=True)

    def test_exact_private_original_when_available(self):
        location = os.environ.get("MF2_TEST_DIFF24_EQUIPMENT_PATH")
        if not location:
            self.skipTest("private original not supplied to this test runner")
        archive = Path(location).read_bytes()
        self.assertEqual(gate.load_archive(base64.b64encode(archive).decode()), archive)
        result = gate.check_before(archive, goal_match=True, permission=True, ready=True)
        self.assertEqual(result["status"], "CANDIDATE")
        self.assertIs(result["execution_authorized"], False)
        for flags in [(False, True, True), (True, None, True), (True, True, None)]:
            with self.assertRaises(ValueError):
                gate.check_before(archive, goal_match=flags[0], permission=flags[1], ready=flags[2])
