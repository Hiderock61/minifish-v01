"""Closed Phase 3 route. All external I/O is supplied explicitly by the harness."""

from collections.abc import Callable
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from pathlib import Path
import runpy

from . import method_c_phase3 as phase3
from . import method_c_phase3_monitor as monitor
from .method_c_phase3_monitor import Hold, require


REPO_URL = "https://api.github.com/repos/" + phase3.REPOSITORY
PHASE2_SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"
PROBE_ACCESSORS = {"env", "read_text", "lstat", "is_file", "is_dir", "geteuid", "command"}


@dataclass(frozen=True)
class GitHubResponse:
    status: int
    body: bytes
    length: int


@dataclass(frozen=True)
class FactoryCommands:
    probe_accessors: Callable[[str], dict]
    park: Callable[[dict], None]
    release_once: Callable[[dict, dict, bytes], dict]


def run_offline(event, run: phase3.ReadRun, *, github, factory: FactoryCommands, observe) -> dict:
    """Run the single fixed-data contract with a distinct manager witness source.

    github(method, repository_relative_path, JSON_bytes_or_None) is a local
    transport. observe(unit, stage) reads the manager, cgroup and process
    witnesses from outside the worker. No method opens a socket, starts a
    service or instantiates a browser without an injected implementation.
    """
    route = _ClosedRoute(run, github, factory, observe)
    return route.execute(deepcopy(event))


class _ClosedRoute:
    def __init__(self, run, github, factory, observe):
        self.run = run
        self.github = github
        self.factory = factory
        self.observe = observe
        self.timeline = []
        self.evidence = {"timeline": self.timeline}
        self.claim_sent = False
        self.comment_sent = False
        self.factory_request = None
        self.release_request = None
        self.before_release = None

    def execute(self, event):
        try:
            _, job, context, self.binding = phase3.prepare_read(event, self.run)
            require(sha256(phase3.FIXTURE).hexdigest() == self.binding["fixture_sha256"], "FIXTURE_HASH_MISMATCH")
            self.contract = runpy.run_path(str(PHASE2_SCRIPTS / "method_c_phase2_gate.py"))
            self.probe = runpy.run_path(str(PHASE2_SCRIPTS / "method_c_phase2_preclaim_p1.py"))["verify"]
            self.issue = event["issue"]
            self.issue_path = f"/issues/{job.issue_number}"
            self.unit = f"mf2-p3-{self.run.run_id}-{self.run.attempt}.service"
            self.evidence["run"] = asdict(self.run)
            self.evidence["binding"] = self.binding
            self.evidence["approval_contract"] = {**context, "scope": phase3.strict_json(context["scope"]),
                                                   "job": asdict(job), "message": self.binding["approval"]}
            self._require_current_issue()
            run_path = f"/actions/runs/{self.run.run_id}"
            self._verify_run(self._get(run_path))
            history = self._get(run_path + "/approvals")
            ports = phase3.Phase3Ports(
                self._guard("relock_and_preclaim", self._verify_relock), self._read_ref, self._create_ref,
                self._guard("admission", self._admit), self._guard("release", self._release),
                self._guard("independent_stop", self._inspect), self._post_comment, self._read_comment,
            )
            outcome = phase3.execute_read(event, self.run, review_history=history, ports=ports)
        except Exception as error:
            reason = str(error) if isinstance(error, Hold) else "INVALID_OR_INCOMPLETE_INPUT"
            outcome = {"status": "BLOCKED", "reason": reason}
        self.timeline.append({"event": "route_closed", "status": outcome["status"]})
        state = "READY_FOR_INDEPENDENT_REVIEW" if outcome["status"] == "RETURN_VERIFIED" else "HOLD"
        return {"source": phase3.SOURCE, "state": state, "outcome": outcome, "evidence": self.evidence}

    def _guard(self, event, operation):
        def checked(*args):
            try:
                return operation(*args)
            except Exception as error:
                reason = str(error) if isinstance(error, Hold) else type(error).__name__
                self.timeline.append({"event": event, "status": "HOLD", "reason": reason})
                raise
        return checked

    def _request(self, method, path, value=None):
        body = phase3.canonical(value).encode("ascii") if value is not None else None
        record = {"event": "github_fixture", "method": method, "path": path}
        if body is not None:
            record["request_sha256"] = sha256(body).hexdigest()
        self.timeline.append(record)
        try:
            response = self.github(method, path, body)
            record["status"] = response.status
            require(type(response.status) is int and 100 <= response.status <= 599
                    and type(response.length) is int and isinstance(response.body, bytes)
                    and 0 < response.length == len(response.body) <= 262144, "GITHUB_RESPONSE_INCOMPLETE")
            record["response_sha256"] = sha256(response.body).hexdigest()
            return response.status, phase3.strict_json(response.body.decode("utf-8"))
        except Exception as error:
            record["error"] = str(error) if isinstance(error, Hold) else type(error).__name__
            raise

    def _get(self, path):
        status, value = self._request("GET", path)
        require(status == 200, "GITHUB_READ_UNCONFIRMED")
        return value

    def _require_current_issue(self):
        current = self._get(self.issue_path)
        require(current.get("repository_url") == REPO_URL and "pull_request" not in current
                and phase3.is_owner(current.get("user")) and current.get("state") == "open"
                and type(current.get("number")) is int
                and all(current.get(key) == self.issue[key] for key in ("number", "title", "body")),
                "ISSUE_SNAPSHOT_MISMATCH")

    def _verify_run(self, record):
        require(type(record.get("id")) is int and record["id"] == self.run.run_id
                and type(record.get("run_attempt")) is int and record["run_attempt"] == 1
                and record.get("head_sha") == self.run.execution_sha and record.get("head_branch") == "main"
                and record.get("repository", {}).get("full_name") == phase3.REPOSITORY
                and phase3.is_owner(record.get("actor")), "RUN_READBACK_MISMATCH")

    def _verify_relock(self, run):
        self._verify_capabilities("preclaim_p1")
        proof = self.contract["prove_relock"]({"workflow_sha": run.execution_sha, "claim_sha": run.relock_sha},
                                              self._request)
        self.evidence["relock"] = proof
        return {**proof, "workflow_sha": run.execution_sha, "claim_sha": run.relock_sha,
                "execution_parents": [proof["base_sha"]], "relock_parents": [run.execution_sha],
                "baseline_tree_sha": proof["locked_tree_sha"], "relock_tree_sha": proof["locked_tree_sha"],
                "only_execution_lock_guards_changed": True}

    def _verify_capabilities(self, phase):
        policy = self.contract["SAFETY_POLICY"]
        require(policy["version"] == phase3.SAFETY_POLICY and phase3.digest(policy) == phase3.SAFETY_POLICY_SHA256
                and policy["service"]["PrivateNetwork"] == "yes", "SAFETY_POLICY_MISMATCH")
        manifest = {**self.binding, "safety_policy": policy}
        accessors = self.factory.probe_accessors(phase)
        require(isinstance(accessors, dict) and accessors.keys() == PROBE_ACCESSORS
                and isinstance(accessors["env"], dict)
                and all(callable(accessors[key]) for key in PROBE_ACCESSORS - {"env"}),
                "P1_FIXTURE_ACCESSORS_INCOMPLETE")
        worker_name = self.unit.removesuffix(".service")
        previous_name = f"mf2-p2-{self.run.run_id}-{self.run.attempt}"
        temp = Path(accessors["env"].get("RUNNER_TEMP", ""))
        work_areas = {f"/run/{previous_name}": f"/run/{worker_name}",
                      str(temp / "mf2-phase2-evidence"): str(temp / "mf2-phase3-evidence")}

        # Keep the Phase 2 probe intact, but check this route's own unit and work areas.
        def lstat(path):
            return accessors["lstat"](work_areas.get(path, path))

        def command(argv):
            if argv[-1] == previous_name + ".service":
                argv = [*argv[:-1], self.unit]
            return accessors["command"](argv)

        result = self.probe(manifest, **{**accessors, "lstat": lstat, "command": command})
        self.evidence["safety_policy"] = policy
        self.evidence[phase] = {**result, "binding_sha256": phase3.digest(self.binding)}
        self.timeline.append({"event": phase, "status": result["capability"]})

    def _read_ref(self, ref):
        require(ref in (phase3.MAIN_REF, self.binding["claim_ref"]), "REF_OUT_OF_SCOPE")
        if ref == self.binding["claim_ref"] and not self.claim_sent:
            self._require_current_issue()
        return self._request("GET", "/git/ref/" + ref.removeprefix("refs/"))

    def _create_ref(self, value):
        require(not self.claim_sent and value == {"ref": self.binding["claim_ref"], "sha": self.run.relock_sha},
                "CLAIM_OUT_OF_SCOPE_OR_REPEATED")
        self.claim_sent = True
        return self._request("POST", "/git/refs", value)

    def _admit(self, binding):
        self._verify_capabilities("formal_p1")
        require(binding == self.binding and self.factory_request is None, "INVALID_FACTORY_REQUEST")
        binding_sha = phase3.digest(binding)
        request = {"unit": self.unit, "cgroup": "/system.slice/" + self.unit, "binding_sha256": binding_sha,
                   "worker_run_id": "run_" + binding_sha[:16], "fixture_sha256": phase3.FIXTURE_SHA256,
                   "properties": dict(self.contract["SAFETY_POLICY"]["service"])}
        self.factory_request = request
        self.evidence["factory_request"] = request
        self.timeline.append({"event": "park_barrier"})
        self.factory.park(deepcopy(request))
        readback = self._observe("parked")
        self.parked = monitor.parked(readback, request, window_ns=12_000_000_000)
        admission = {"binding_sha256": binding_sha, "invocation_id": self.parked.invocation_id,
                     "p1": "PASS", "p2": "PASS", "private_network": True, "barrier_parked": True,
                     "cgroup": request["cgroup"]}
        self.evidence["admission"] = admission
        self.timeline.append({"event": "admission_verified", "sha256": phase3.digest(admission)})
        return admission

    def _release(self, payload, binding, admission):
        require(self.release_request is None and binding == self.binding
                and admission == self.evidence["admission"], "RELEASE_OUT_OF_SCOPE_OR_REPEATED")
        self._require_current_issue()
        fresh = monitor.parked(self._observe("before_release"), self.factory_request, window_ns=16_000_000_000)
        require(fresh.observed_ns >= self.parked.observed_ns
                and replace(fresh, observed_ns=self.parked.observed_ns) == self.parked, "P2_CHANGED_AFTER_ADMISSION")
        require(sha256(phase3.FIXTURE).hexdigest() == binding["fixture_sha256"], "FIXTURE_HASH_MISMATCH")
        request = {**self.factory_request, "admission_sha256": phase3.digest(admission),
                   "invocation_id": fresh.invocation_id, "job_id": binding["job_id"]}
        self.release_request = request
        self.before_release = fresh
        self.evidence["release_request"] = request
        self.timeline.append({"event": "release_once", "admission_sha256": request["admission_sha256"]})
        return self.factory.release_once(deepcopy(request), deepcopy(payload), phase3.FIXTURE)

    def _observe(self, stage):
        self.timeline.append({"event": "outer_manager_observation", "stage": stage})
        observation = deepcopy(self.observe(self.factory_request["unit"], stage))
        self.evidence[stage] = observation
        return observation

    def _inspect(self, binding):
        if self.factory_request is None:
            return None
        observation = self._observe("terminal")
        require(self.release_request is not None and binding == self.binding, "RELEASE_UNCONFIRMED")
        stop = monitor.stopped(observation, self.release_request, self.before_release)
        require(sha256(phase3.FIXTURE).hexdigest() == binding["fixture_sha256"], "FIXTURE_HASH_MISMATCH")
        fixture = phase3.strict_json(phase3.FIXTURE)
        expected = {"job_id": binding["job_id"], "run_id": self.release_request["worker_run_id"],
                    "url": fixture["url"], "title": fixture["title"]}
        evidence = {"binding_sha256": phase3.digest(binding), "stop": stop,
                    "result_verdict": "PASS", "result_sha256": phase3.digest(expected)}
        self.evidence["independent_witness"] = evidence
        self.timeline.append({"event": "independent_stop_checked", "sha256": phase3.digest(evidence)})
        return evidence

    def _post_comment(self, issue_number, body):
        require(not self.comment_sent and issue_number == self.binding["issue_number"], "RETURN_OUT_OF_SCOPE_OR_REPEATED")
        self._require_current_issue()
        self.comment_sent = True
        status, value = self._request("POST", self.issue_path + "/comments", {"body": body})
        comment_id = value.get("id") if isinstance(value, dict) else None
        require(status == 201 and type(comment_id) is int and comment_id > 0
                and phase3.comment_matches(value, comment_id, issue_number, body), "RETURN_ACK_UNCONFIRMED")
        return comment_id

    def _read_comment(self, comment_id):
        value = self._get(f"/issues/comments/{comment_id}")
        self.evidence["comment_readback"] = value
        return value
