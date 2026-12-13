"""Method C on wire fixtures with a separate outer witness and a real Python worker."""

from base64 import b64encode
from copy import deepcopy
from dataclasses import replace
from hashlib import sha1, sha256
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import bridge_worker
from minifish import method_c_phase3 as phase3
from minifish.method_c_phase3_ports import FactoryCommands, GitHubResponse, run_offline
from minifish.models import Observation


ISSUE = 812
RUN_ID = 9001
COMMENT = 551
REPO_URL = "https://api.github.com/repos/" + phase3.REPOSITORY
ISSUE_PATH = f"/issues/{ISSUE}"
RUN_PATH = f"/actions/runs/{RUN_ID}"
MAIN_PATH = "/git/ref/heads/main"
CLAIM_PATH = f"/git/ref/tags/minifish-method-c/claimed/issue_{ISSUE}"
COMMENT_PATH = f"/issues/comments/{COMMENT}"
INVOCATION = "1" * 32
UNIT = f"mf2-p3-{RUN_ID}-1.service"
OWNER = {"id": phase3.OWNER_ID}
BODY = {"mode": "read_only", "url": "https://example.com/", "goal": "公開タイトルを読む"}


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def sha(value):
    return sha256(encoded(value)).hexdigest()


def git_object(kind, data):
    return sha1(f"{kind} {len(data)}\0".encode("ascii") + data, usedforsecurity=False).hexdigest()


def wire(status, value):
    body = encoded(value)
    return GitHubResponse(status, body, len(body))


class GitHubFixture:
    def __init__(self):
        event = {"repository": {"full_name": phase3.REPOSITORY}, "action": "opened", "sender": OWNER,
                 "issue": {"user": OWNER, "number": ISSUE, "state": "open",
                           "title": phase3.TITLE_PREFIX + " 一件", "body": json.dumps(BODY, ensure_ascii=False)}}
        self.event = deepcopy(event)
        self.issue = {**deepcopy(event["issue"]), "repository_url": REPO_URL}
        self.git = {}
        self.git_overrides = {}
        self.calls = []
        self.issue_reads = 0
        self.issue_edits = {}
        self.tag = None
        self.comment = None
        self.claim_reply = None
        self.comment_reply = None
        self.ref_override = None
        locked = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "minifish-phase2-precheck.yml").read_bytes()
        assert locked.count(b"${{ false && ") == 2
        baseline = self.workflow_tree(locked)
        opened = self.workflow_tree(locked.replace(b"${{ false && ", b"${{ "))
        self.base = self.commit(baseline, None, "closed fixture base")
        self.execution = self.commit(opened, self.base, "closed fixture execution")
        self.relock = self.commit(baseline, self.execution, "closed fixture restored")
        self.run = phase3.ReadRun(RUN_ID, 1, self.execution, self.relock)
        self.run_record = {"id": RUN_ID, "run_attempt": 1, "head_sha": self.execution, "head_branch": "main",
                           "repository": {"full_name": phase3.REPOSITORY}, "actor": dict(OWNER)}
        self.history = []
        self.approve_event()
        self.main_before = self.main_after = self.relock

    def commit(self, tree, parent, message):
        payload = f"tree {tree}\n" + (f"parent {parent}\n" if parent else "")
        payload += "author Fixture <offline@example.invalid> 100 +0000\n"
        payload += "committer Fixture <offline@example.invalid> 100 +0000\n\n" + message + "\n"
        oid = git_object("commit", payload.encode("ascii"))
        self.git["/git/commits/" + oid] = {"sha": oid, "tree": {"sha": tree},
                                            "parents": [{"sha": parent}] if parent else []}
        return oid

    def tree(self, name, oid, *, directory=False):
        mode = "040000" if directory else "100644"
        tree = [{"path": name, "mode": mode, "sha": oid, "type": "tree" if directory else "blob"}]
        payload = mode.lstrip("0").encode() + b" " + name.encode() + b"\0" + bytes.fromhex(oid)
        root = git_object("tree", payload)
        self.git["/git/trees/" + root] = {"sha": root, "truncated": False, "tree": tree}
        return root

    def workflow_tree(self, contents):
        blob = git_object("blob", contents)
        self.git["/git/blobs/" + blob] = {"sha": blob, "encoding": "base64",
                                         "content": b64encode(contents).decode(), "size": len(contents)}
        workflows = self.tree("minifish-phase2-precheck.yml", blob)
        github = self.tree("workflows", workflows, directory=True)
        return self.tree(".github", github, directory=True)

    def approve_event(self):
        _, _, _, binding = phase3.prepare_read(self.event, self.run)
        self.history = [{"user": dict(OWNER), "environments": [{"name": phase3.ENVIRONMENT}],
                         "state": "approved", "comment": binding["approval"]}]

    @staticmethod
    def ref(path, oid):
        return {"ref": "refs/" + path.removeprefix("/git/ref/"), "object": {"type": "commit", "sha": oid}}

    def request(self, method, path, payload):
        call = {"method": method, "path": path, "request": payload.decode() if payload else None}
        self.calls.append(call)
        try:
            response = self.respond(method, path, json.loads(payload) if payload else None)
        except TimeoutError:
            call["error"] = "response_lost"
            raise
        call.update(status=response.status, length=response.length, response=response.body.decode())
        return response

    def respond(self, method, path, payload):
        if method == "GET":
            if path == ISSUE_PATH:
                self.issue_reads += 1
                self.issue.update(self.issue_edits.get(self.issue_reads, {}))
                return wire(200, self.issue)
            if path == RUN_PATH:
                return wire(200, self.run_record)
            if path == RUN_PATH + "/approvals":
                return wire(200, self.history)
            if path in self.git:
                return self.git_overrides.get(path, wire(200, self.git[path]))
            if path == MAIN_PATH:
                return wire(200, self.ref(path, self.main_after if self.tag else self.main_before))
            if path == CLAIM_PATH:
                if self.ref_override is not None:
                    return self.ref_override
                return wire(200, self.tag) if self.tag else wire(404, {"message": "Not Found"})
            if path == COMMENT_PATH and self.comment is not None:
                return wire(200, self.comment)
        if method == "POST" and path == "/git/refs" and self.tag is None:
            assert payload == {"ref": self.ref(CLAIM_PATH, self.relock)["ref"], "sha": self.relock}
            self.tag = self.ref(CLAIM_PATH, self.relock)
            if self.claim_reply == "lost":
                raise TimeoutError
            return self.claim_reply or wire(201, self.tag)
        if method == "POST" and path == ISSUE_PATH + "/comments" and self.comment is None:
            self.comment = {"id": COMMENT, "issue_url": REPO_URL + ISSUE_PATH,
                            "body": payload["body"], "user": {"login": phase3.RESULT_AUTHOR}}
            if self.comment_reply == "lost":
                raise TimeoutError
            return self.comment_reply or wire(201, self.comment)
        raise AssertionError((method, path))

    def posts(self, path):
        return sum(c["method"] == "POST" and c["path"] == path for c in self.calls)


class ManagerFixture:
    """The simulated manager owns process state. It never sees the worker report."""

    def __init__(self):
        self.park_request = None
        self.release_request = None
        self.changes = {}
        self.reads = []

    def park(self, request):
        assert self.park_request is None and request["unit"] == UNIT
        self.park_request = request

    def released(self, request):
        assert self.release_request is None and request["invocation_id"] == INVOCATION
        self.release_request = request

    def read(self, unit, stage):
        self.reads.append(stage)
        assert unit == UNIT
        request = self.park_request
        group = request["cgroup"]
        sample = {"binding_sha256": request["binding_sha256"]}
        if stage in ("parked", "before_release"):
            key = {"RuntimeMaxSec": "RuntimeMaxUSec", "TimeoutStartSec": "TimeoutStartUSec",
                   "TimeoutStopSec": "TimeoutStopUSec"}
            sample.update(service={key.get(k, k): v for k, v in request["properties"].items()},
                          started_ns=1_000_000_000,
                          observed_ns=2_000_000_000 if stage == "parked" else 3_000_000_000,
                          cgroup={"path": group, "exists": True, "procs": "41\n", "events": "populated 1\n"},
                          process={"pid": 41, "starttime": 500, "uid": 65534, "cgroup": "0::" + group},
                          service_uid=65534, barrier={"owner_uid": 0, "mode": 0o755, "released": False})
            sample["service"].update(Id=unit, LoadState="loaded", ActiveState="active", InvocationID=INVOCATION,
                                     ControlGroup=group, MainPID="41")
        elif self.release_request is not None:
            release = self.release_request
            sample.update(admission_sha256=release["admission_sha256"], observed_ns=5_000_000_000,
                          service={"Id": unit, "InvocationID": INVOCATION, "ActiveState": "inactive",
                                   "Result": "success", "MainPID": "0"},
                          release={"InvocationID": INVOCATION, "fixture_sha256": request["fixture_sha256"],
                                   "count": 1, "exclusive_create": True, "at_ns": 4_000_000_000},
                          cgroup={"path": group, "exists": False, "procs": None, "events": None},
                          observed_processes={"41": 500, "42": 501}, terminal_processes={"41": None, "42": None},
                          cleanup={"close_barrier": 0, "stop_unit": 0, "remove_gate": 0})
        else:
            raise TimeoutError("no terminal fixture for a released job")
        if stage in self.changes:
            self.changes[stage](sample)
        return sample


class FixtureBrowser:
    def __init__(self, document, reads):
        self.document = document
        self.reads = reads

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def goto(self, url):
        assert url == self.document["url"] and not self.reads
        self.current_url = url
        self.reads.append(url)

    def observe(self):
        return Observation(self.current_url, self.document["title"], "", self.document["text_excerpt"])

    def screenshot(self, _step):
        return None

    def html_capture(self, _step):
        return None

    def execute(self, _action):
        raise AssertionError("interactive browser action requested")


class OfflineFixture:
    def __init__(self):
        self.github = GitHubFixture()
        self.manager = ManagerFixture()
        self.capability_faults = {}
        self.probe_calls = []
        self.worker_reads = []
        self.report_changes = {}
        self.report_lost = False
        self.worker_report = None

    def probe_inputs(self, stage):
        fault = self.capability_faults.get(stage)
        env = {"RUNNER_ENVIRONMENT": "github-hosted", "ImageOS": "ubuntu24", "ImageVersion": "offline-fixture",
               "GITHUB_RUN_ATTEMPT": "1", "GITHUB_RUN_ID": str(RUN_ID), "GITHUB_REPOSITORY": phase3.REPOSITORY,
               "APPROVED_WORKFLOW_SHA": self.github.execution, "ACTUAL_WORKFLOW_SHA": self.github.execution,
               "RUNNER_TEMP": "/fixture/temp"}
        record = {"phase": stage, "env": env, "reads": []}
        self.probe_calls.append(record)

        def read_text(path):
            text = {"/etc/os-release": 'ID=ubuntu\nVERSION_ID="24.04"\n', "/proc/1/comm": "systemd\n",
                    "/proc/self/mountinfo": "1 2 0:3 / /sys/fs/cgroup rw - cgroup2 cgroup rw\n"}[path]
            record["reads"].append([path, text])
            return text

        def lstat(path):
            assert path in ("/run/" + UNIT.removesuffix(".service"), "/fixture/temp/mf2-phase3-evidence")
            record["reads"].append([path, "present" if fault == "work_area_present" else "absent"])
            if fault != "work_area_present":
                raise FileNotFoundError

        def command(argv):
            if argv == ["/usr/bin/systemctl", "--version"]:
                text, code = "systemd offline-fixture\n", 0
            elif argv == ["/usr/bin/sudo", "-n", "--", "/usr/bin/id", "-u"]:
                text, code = "0\n", 0
            else:
                assert argv[:-1] == ["/usr/bin/sudo", "-n", "--", "/usr/bin/systemctl", "show", "--no-pager",
                                     "--property=LoadState"] and argv[-1] in ("system.slice", UNIT)
                present = argv[-1] == "system.slice" or fault == "unit_present"
                text, code = ("LoadState=loaded\n", 0) if present else ("LoadState=not-found\n", 1)
            record["reads"].append([argv, code, text])
            return SimpleNamespace(returncode=code, stdout=text)

        inputs = {"env": env, "read_text": read_text, "lstat": lstat, "command": command,
                  "is_file": lambda path: path == "/sys/fs/cgroup/cgroup.controllers",
                  "is_dir": lambda path: path == "/fixture/temp", "geteuid": lambda: 0 if fault == "root" else 1001}
        if fault == "missing_accessor":
            del inputs["command"]
        return inputs

    def worker(self, request, payload, fixture):
        assert sha256(fixture).hexdigest() == request["fixture_sha256"]
        assert payload["number"] == ISSUE and request["job_id"] == f"issue_{ISSUE}"
        self.manager.released(request)
        browser = FixtureBrowser(json.loads(fixture), self.worker_reads)
        with tempfile.TemporaryDirectory() as temp, patch("bridge_worker.RUN_ROOT", Path(temp)), \
                patch("minifish.runner.PlaywrightBrowser", return_value=browser), \
                patch("minifish.models.uuid.uuid4", return_value=SimpleNamespace(hex=request["worker_run_id"][4:])):
            self.worker_report = {**bridge_worker.run_job(payload), **self.report_changes}
        if self.report_lost:
            raise TimeoutError
        return self.worker_report

    def run(self):
        fake = self.github
        commands = FactoryCommands(self.probe_inputs, self.manager.park, self.worker)
        with patch("os.uname", return_value=SimpleNamespace(release="offline-fixture")):
            return run_offline(fake.event, fake.run, github=fake.request, factory=commands, observe=self.manager.read)


class Phase3ClosedPortsTests(unittest.TestCase):
    def setUp(self):
        self.io_guards = {}
        for target in ("socket.socket", "socket.create_connection", "socket.getaddrinfo", "subprocess.Popen", "os.system"):
            mock = self.enterContext(patch(target, side_effect=AssertionError("outside the closed fixture: " + target)))
            self.io_guards[target] = mock
            self.addCleanup(mock.assert_not_called)

    def hold(self, fixture, *, claims=0, returns=0, reads=0):
        report = fixture.run()
        self.assertEqual(report["state"], "HOLD", report)
        self.assertEqual(fixture.github.posts("/git/refs"), claims)
        self.assertEqual(fixture.github.posts(ISSUE_PATH + "/comments"), returns)
        self.assertEqual(len(fixture.worker_reads), reads)
        return report

    def test_fixed_title_passes_through_every_boundary_once(self):
        fixture = OfflineFixture()
        report = fixture.run()
        fake, manager = fixture.github, fixture.manager
        self.assertEqual(report["state"], "READY_FOR_INDEPENDENT_REVIEW", report)
        self.assertEqual(report["source"], "fixed_offline_data")
        outcome, evidence = report["outcome"], report["evidence"]
        receipt = outcome["receipt"]
        self.assertEqual(receipt["source"], report["source"])
        binding = receipt["binding"]
        self.assertEqual(binding["job_id"], f"issue_{ISSUE}")
        self.assertEqual((binding["workflow_sha"], binding["claim_sha"]), (fake.execution, fake.relock))
        approval = evidence["approval_contract"]
        manifest = {"job": approval["job"], "repository": approval["repository"], "run_id": approval["run_id"],
                    "source_sha": approval["source_sha"], "scope": encoded(approval["scope"]).decode()}
        self.assertEqual("MF2 APPROVE " + sha(manifest), fake.history[0]["comment"])
        self.assertEqual(approval["scope"]["fixture_sha256"], sha256(phase3.FIXTURE).hexdigest())
        self.assertEqual(approval["scope"]["safety_policy_sha256"], sha(evidence["safety_policy"]))
        self.assertEqual(evidence["relock"]["base_sha"], fake.base)
        self.assertEqual(fake.tag, fake.ref(CLAIM_PATH, fake.relock))
        self.assertEqual(evidence["admission"]["binding_sha256"], sha(binding))
        self.assertEqual(manager.park_request["properties"]["PrivateNetwork"], "yes")
        self.assertEqual(manager.reads, ["parked", "before_release", "terminal"])
        self.assertEqual(fixture.worker_reads, ["https://example.com/"])
        self.assertEqual(receipt["result"], {"job_id": f"issue_{ISSUE}", "run_id": manager.release_request["worker_run_id"],
                                            "title": "Example Domain", "url": "https://example.com/"})
        self.assertEqual(sha(receipt["result"]), receipt["result_sha256"])
        self.assertEqual(sha(evidence["independent_witness"]), receipt["monitor_sha256"])
        self.assertEqual(outcome["comment_id"], COMMENT)
        self.assertEqual(fake.comment, evidence["comment_readback"])
        self.assertEqual([call["path"] for call in fake.calls if call["method"] == "POST"],
                         ["/git/refs", ISSUE_PATH + "/comments"])
        paths = [call["path"] for call in fake.calls]
        index = paths.index("/git/refs")
        self.assertEqual(paths[index - 1:index + 3], [MAIN_PATH, "/git/refs", CLAIM_PATH, MAIN_PATH])
        self.assertEqual(paths[-1], COMMENT_PATH)
        events = [row["event"] for row in evidence["timeline"]]
        self.assertLess(events.index("preclaim_p1"), events.index("formal_p1"))
        self.assertLess(events.index("admission_verified"), events.index("release_once"))
        publication = next(i for i, row in enumerate(evidence["timeline"])
                           if row.get("method") == "POST" and row.get("path") == ISSUE_PATH + "/comments")
        self.assertLess(events.index("independent_stop_checked"), publication)

        capture = os.environ.get("MF2_PHASE3_QA_CAPTURE")
        if capture:
            sample = {"result": report, "github_wire": fake.calls, "event": fake.event,
                      "probe_wire": fixture.probe_calls, "worker_report": fixture.worker_report,
                      "fixed_data": phase3.FIXTURE.decode("utf-8"), "worker_reads": fixture.worker_reads,
                      "manager_observation_order": manager.reads,
                      "external_io_guard_calls": {name: guard.call_count for name, guard in self.io_guards.items()}}
            with open(capture, "x", encoding="utf-8") as destination:
                json.dump(sample, destination, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False)
                destination.write("\n")

    def test_u005_only_allows_the_accepted_title_read(self):
        invalid = [json.dumps({**BODY, key: value}) for key, value in (
            ("url", "https://docs.python.org/3/"), ("url", "https://example.com/?q=1"),
            ("url", "https://example.com/redirect"), ("url", "https://example.com:443/"),
            ("mode", "agent"), ("goal", "公開本文を読む"), ("credential", "fake"),
        )]
        invalid.extend([json.dumps(BODY)[:-1] + ',"mode":"read_only"}', "[]", " " * 4001])
        for raw in invalid:
            with self.subTest(raw=raw[:100]):
                fixture = OfflineFixture()
                fixture.github.event["issue"]["body"] = raw
                self.hold(fixture)
                self.assertEqual(fixture.github.calls, [])

    def test_u005_keeps_the_owner_open_event_and_exact_approval(self):
        for key, value in (("user", {"id": 8}), ("state", "closed"), ("number", True),
                           ("pull_request", {}), ("title", "[MINIFISH READ] legacy")):
            with self.subTest(key=key):
                fixture = OfflineFixture()
                fixture.github.event["issue"][key] = value
                self.hold(fixture)
                self.assertEqual(fixture.github.calls, [])
        fixture = OfflineFixture()
        # JSON formatting may vary, but the reviewed raw Issue may not.
        changed = json.dumps(BODY, sort_keys=True, indent=2)
        fixture.github.issue["body"] = fixture.github.event["issue"]["body"] = changed
        self.assertEqual(self.hold(fixture)["outcome"]["reason"], "APPROVAL_REQUIRED")
        fixture.github.approve_event()
        self.assertEqual(fixture.run()["state"], "READY_FOR_INDEPENDENT_REVIEW")

    def test_github_run_metadata_must_match_the_trusted_run(self):
        for key, value in (("head_sha", "0" * 40), ("run_attempt", 2), ("id", "9001"),
                           ("actor", {"id": 9}), ("repository", {"full_name": "different/repo"})):
            with self.subTest(key=key):
                fixture = OfflineFixture()
                fixture.github.run_record[key] = value
                self.assertEqual(self.hold(fixture)["outcome"]["reason"], "RUN_READBACK_MISMATCH")

    def test_fixture_hash_is_checked_before_any_git_or_worker_call(self):
        fixture = OfflineFixture()
        with patch.object(phase3, "FIXTURE", b"altered fixture"):
            self.assertEqual(self.hold(fixture)["outcome"]["reason"], "FIXTURE_HASH_MISMATCH")
        self.assertEqual(fixture.github.calls, [])

    def test_review_history_has_exact_owner_and_digest(self):
        for key, value in (("comment", "bad"), ("state", "rejected"), ("user", {"id": 9}), ("environments", [])):
            with self.subTest(key=key):
                fixture = OfflineFixture()
                fixture.github.history[0][key] = value
                self.assertEqual(self.hold(fixture)["outcome"]["reason"], "APPROVAL_REQUIRED")
                self.assertEqual(fixture.probe_calls, [])

    def test_relock_requires_complete_git_objects_and_matching_parent_and_tree(self):
        for problem in ("truncated", "missing_entry", "incomplete_blob", "wrong_parent", "changed_execution_tree"):
            with self.subTest(problem=problem):
                fixture = OfflineFixture()
                fake = fixture.github
                if problem in ("truncated", "missing_entry"):
                    path = next(p for p in fake.git if p.startswith("/git/trees/"))
                    fake.git[path].update({"truncated": True} if problem == "truncated" else {"tree": []})
                elif problem == "incomplete_blob":
                    path = next(p for p in fake.git if p.startswith("/git/blobs/"))
                    fake.git[path]["size"] += 1
                elif problem == "wrong_parent":
                    fake.git["/git/commits/" + fake.relock]["parents"] = [{"sha": fake.base}]
                else:
                    fake.git["/git/commits/" + fake.execution]["tree"] = {"sha": "d" * 40}
                self.hold(fixture)
                self.assertIsNone(fixture.manager.park_request)

    def test_ref_absence_requires_complete_unambiguous_http(self):
        for response in (wire(302, {"location": "/elsewhere"}), GitHubResponse(404, b"{}", 12),
                         GitHubResponse(404, b'{"key":1,"key":2}', 17), wire(403, {})):
            with self.subTest(response=response):
                fixture = OfflineFixture()
                fixture.github.ref_override = response
                self.hold(fixture)

    def test_preclaim_checks_phase3_safety_before_creating_ref(self):
        for fault in ("unit_present", "work_area_present", "root", "missing_accessor"):
            with self.subTest(fault=fault):
                fixture = OfflineFixture()
                fixture.capability_faults["preclaim_p1"] = fault
                self.hold(fixture)
                self.assertEqual([c["phase"] for c in fixture.probe_calls], ["preclaim_p1"])
                self.assertIsNone(fixture.manager.park_request)

    def test_formal_p1_rechecks_capability_before_park(self):
        fixture = OfflineFixture()
        fixture.capability_faults["formal_p1"] = "unit_present"
        report = self.hold(fixture, claims=1)
        self.assertEqual(report["outcome"]["status"], "UNKNOWN_STOP")
        self.assertEqual([c["phase"] for c in fixture.probe_calls], ["preclaim_p1", "formal_p1"])
        self.assertIsNone(fixture.manager.park_request)

    def test_main_checks_bracket_the_claim(self):
        fixture = OfflineFixture()
        fixture.github.main_before = fixture.github.execution
        self.hold(fixture)
        fixture = OfflineFixture()
        fixture.github.main_after = fixture.github.execution
        self.hold(fixture, claims=1)
        self.assertIsNone(fixture.manager.park_request)

    def test_claim_ack_loss_consumes_the_mock_right_without_retry(self):
        fixture = OfflineFixture()
        fixture.github.claim_reply = "lost"
        self.assertEqual(self.hold(fixture, claims=1)["outcome"]["reason"], "CLAIM_UNCONFIRMED")
        self.assertEqual(self.hold(fixture, claims=1)["outcome"]["reason"], "CLAIM_CONFLICT_OR_REJECTED")
        self.assertIsNone(fixture.manager.park_request)

    def test_claim_rejects_wrong_ack_or_absent_readback(self):
        for fault in ("wrong_sha", "no_readback"):
            with self.subTest(fault=fault):
                fixture = OfflineFixture()
                if fault == "wrong_sha":
                    fixture.github.claim_reply = wire(201, fixture.github.ref(CLAIM_PATH, fixture.github.execution))
                else:
                    fixture.github.ref_override = wire(404, {"message": "Not Found"})
                self.hold(fixture, claims=1)
                self.assertIsNone(fixture.manager.park_request)

    def test_issue_edits_fail_at_the_next_gate(self):
        for issue_read, claims, reads in ((1, 0, 0), (2, 0, 0), (3, 1, 0), (4, 1, 1)):
            with self.subTest(issue_read=issue_read):
                fixture = OfflineFixture()
                fixture.github.issue_edits[issue_read] = {"body": "changed"}
                self.hold(fixture, claims=claims, reads=reads)

    def test_no_release_when_effective_policy_or_parked_process_is_wrong(self):
        for group, key, value in (("service", "PrivateNetwork", "no"), ("service", "KillMode", "process"),
                                  ("service", "RuntimeMaxUSec", "infinity"), ("process", "uid", 0),
                                  ("cgroup", "procs", "41\n42\n"), ("barrier", "released", True)):
            with self.subTest(key=key):
                fixture = OfflineFixture()
                fixture.manager.changes["parked"] = lambda sample: sample[group].update({key: value})
                self.hold(fixture, claims=1)
                self.assertIsNone(fixture.manager.release_request)
                self.assertEqual(fixture.manager.reads, ["parked", "terminal"])

    def test_no_release_if_admission_changes_or_ages_out(self):
        for change in (lambda sample: sample["service"].update(InvocationID="3" * 32),
                       lambda sample: sample["process"].update(starttime=501),
                       lambda sample: sample.update(observed_ns=25_000_000_000)):
            with self.subTest(change=change):
                fixture = OfflineFixture()
                fixture.manager.changes["before_release"] = change
                self.hold(fixture, claims=1)
                self.assertIsNone(fixture.manager.release_request)

    def test_work_result_must_match_independent_fixed_source_and_work_id(self):
        for key, value in (("title", "Example Domain alternate"), ("run_id", "run_0000000000000000"),
                           ("observed_url", "https://example.com/redirect"), ("job_id", "issue_913")):
            with self.subTest(key=key):
                fixture = OfflineFixture()
                fixture.report_changes[key] = value
                report = self.hold(fixture, claims=1, reads=1)
                self.assertIn("independent_witness", report["evidence"])
                self.assertEqual(report["outcome"]["reason"], "INDEPENDENT_RESULT_UNCONFIRMED")

    def test_no_return_on_partial_stale_or_nonzero_terminal_evidence(self):
        changes = (lambda e: e.update(binding_sha256="f" * 64), lambda e: e.pop("admission_sha256"),
                   lambda e: e["service"].update(InvocationID="2" * 32),
                   lambda e: e["service"].update(MainPID="41"), lambda e: e["release"].update(count=2),
                   lambda e: e.update(observed_ns=3_000_000_000),
                   lambda e: e["service"].update(ActiveState="failed", Result="timeout"),
                   lambda e: e["cgroup"].update(exists=True, procs="", events=None),
                   lambda e: e["cgroup"].update(exists=True, procs="41\n", events="populated 1\n"),
                   lambda e: e["cgroup"].update(path="/other"),
                   lambda e: e["terminal_processes"].pop("42"),
                   lambda e: e["terminal_processes"].update({"42": 501}),
                   lambda e: e["cleanup"].update(stop_unit=1))
        for change in changes:
            with self.subTest(change=change):
                fixture = OfflineFixture()
                fixture.manager.changes["terminal"] = change
                fixture.report_changes["stop"] = "PASS"
                outcome = self.hold(fixture, claims=1, reads=1)["outcome"]
                self.assertEqual(outcome["status"], "UNKNOWN_STOP")

    def test_empty_cgroup_with_ordered_same_invocation_timeout_is_verified(self):
        fixture = OfflineFixture()

        def timeout(evidence):
            evidence["service"].update(ActiveState="failed", Result="timeout")
            evidence["cgroup"].update(exists=True, procs="", events="populated 0\nfrozen 0\n")
            evidence["observed_ns"] = 32_000_000_000

        fixture.manager.changes["terminal"] = timeout
        self.assertEqual(fixture.run()["state"], "READY_FOR_INDEPENDENT_REVIEW")

    def test_lost_work_response_still_checks_stop_and_holds_the_result(self):
        fixture = OfflineFixture()
        fixture.report_lost = True
        report = self.hold(fixture, claims=1, reads=1)
        self.assertIn("independent_witness", report["evidence"])
        self.assertEqual(fixture.manager.reads, ["parked", "before_release", "terminal"])

    def test_return_requires_unambiguous_ack_and_exact_readback_without_retry(self):
        for fault in ("lost", "bad_ack", "wrong_body", "wrong_issue", "wrong_actor"):
            with self.subTest(fault=fault):
                fixture = OfflineFixture()
                fake = fixture.github
                if fault == "lost":
                    fake.comment_reply = "lost"
                elif fault == "bad_ack":
                    fake.comment_reply = wire(200, {"id": COMMENT})
                else:
                    field, value = {"wrong_body": ("body", "changed"), "wrong_issue": ("issue_url", "/elsewhere"),
                                    "wrong_actor": ("user", {"login": "other"})}[fault]
                    respond = fake.respond

                    def change_readback(method, path, payload):
                        record = respond(method, path, payload)
                        return wire(200, {**json.loads(record.body), field: value}) if path == COMMENT_PATH else record

                    fake.respond = change_readback
                self.assertEqual(self.hold(fixture, claims=1, returns=1, reads=1)["outcome"]["status"],
                                 "RETURN_UNCONFIRMED")


if __name__ == "__main__":
    unittest.main()
