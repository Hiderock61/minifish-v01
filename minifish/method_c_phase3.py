"""Connect the Method C gates for one public title read.

The caller supplies the GitHub transports and Factory B adapter. The independent
observer must read the outer monitor's evidence, separate from worker output.
There is no live entrypoint or default transport in this module.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
import json
import re

from .command_tower import MiniFishCommandTower
from .execution_right import ApprovedReadJob, run_approved_read_job
from .issue_contract import readonly_issue_payload
from .owner_approval import approved_job_from_review, review_message
from .public_sites import site_for_url

REPOSITORY = "Hiderock61/minifish-v01"
OWNER_ID = 113356792
ENVIRONMENT = "mf2-method-c-claim-qa"
TITLE_PREFIX = "[MINIFISH 2 READ]"
CLAIM_PREFIX = "refs/tags/minifish-method-c/claimed/"
MAIN_REF = "refs/heads/main"
RESULT_AUTHOR = "github-actions[bot]"
RESULT_CHECKS = ("runner_completed", "url_match", "title_match", "body_has_content", "single_guarded_done")
INPUT_CONTRACT = "U005-title-read-offline-v1"
SOURCE = "fixed_offline_data"
SAFETY_POLICY = "safety-property-v0.1"
SAFETY_POLICY_SHA256 = "c16ed2976920c7ec4e05b6d5e06cd91cef8a740d91bb5a8f01f05c140f4ae110"
FIRST_URL = "https://example.com/"
FIRST_GOAL = "公開タイトルを読む"
FIXTURE = (b'{"url":"https://example.com/","title":"Example Domain",'
           b'"text_excerpt":"Fixed offline data for the single public title read."}')
FIXTURE_SHA256 = sha256(FIXTURE).hexdigest()


@dataclass(frozen=True)
class ReadRun:
    run_id: int
    attempt: int
    execution_sha: str
    relock_sha: str


@dataclass(frozen=True)
class Phase3Ports:
    verify_relock: Callable[[ReadRun], dict]
    read_ref: Callable[[str], tuple[int, object]]
    create_ref: Callable[[dict], tuple[int, object]]
    admit: Callable[[dict], dict]
    run_contained: Callable[[dict, dict, dict], dict]
    inspect: Callable[[dict], dict]
    post_comment: Callable[[int, str], int]
    read_comment: Callable[[int], dict]


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return sha256(canonical(value).encode("ascii")).hexdigest()


def strict_json(raw):
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON field")
            result[key] = value
        return result

    def invalid_constant(_value):
        raise ValueError("invalid JSON constant")

    return json.loads(raw, object_pairs_hook=unique_object, parse_constant=invalid_constant)


def is_sha(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) is not None


def is_owner(user):
    return isinstance(user, dict) and type(user.get("id")) is int and user["id"] == OWNER_ID


def parse_owned_read(event: dict):
    """Validate the existing U005 Issue contract before a job can be claimed."""
    issue = event.get("issue")
    repository = event.get("repository")
    if (not isinstance(repository, dict) or repository.get("full_name") != REPOSITORY
            or event.get("action") != "opened" or not is_owner(event.get("sender"))
            or not isinstance(issue, dict) or not is_owner(issue.get("user"))
            or issue.get("state") != "open" or "pull_request" in issue):
        raise ValueError("ISSUE_AUTHORITY_REQUIRED")
    number = issue.get("number")
    title = issue.get("title")
    if (type(number) is not int or not 0 < number < 10**20
            or not isinstance(title, str) or not title.startswith(TITLE_PREFIX + " ")
            or len(title) > 256 or not title.isprintable() or not title[len(TITLE_PREFIX):].strip()):
        raise ValueError("INVALID_PHASE3_ISSUE")
    # Retain all established READ restrictions behind an explicitly distinct Issue prefix.
    legacy = {**issue, "title": "[MINIFISH READ]" + title[len(TITLE_PREFIX):]}
    readonly_issue_payload(legacy)
    data = strict_json(issue["body"])
    if data != {"mode": "read_only", "url": FIRST_URL, "goal": FIRST_GOAL}:
        raise ValueError("FIRST_JOB_SCOPE_MISMATCH")
    job = ApprovedReadJob(f"issue_{number}", number, data["goal"], data["url"])
    decision = MiniFishCommandTower.preflight_public_readonly(job.job_id, job.goal, job.url)
    if decision.state != "PASS":
        raise ValueError(decision.reason)
    return legacy, job


def prepare_read(event: dict, run: ReadRun):
    """Derive the exact approval for the closed, reviewer-gated route."""
    if (type(run.run_id) is not int or not 0 < run.run_id < 10**20 or type(run.attempt) is not int or run.attempt != 1
            or not is_sha(run.execution_sha) or not is_sha(run.relock_sha) or run.execution_sha == run.relock_sha):
        raise ValueError("INVALID_RUN_IDENTITY")
    legacy, job = parse_owned_read(event)
    issue = event["issue"]
    number, title = issue["number"], issue["title"]
    scope = canonical({
        "purpose": "one title read from fixed offline data in Factory B, with independent verification and STOP",
        "input_contract": INPUT_CONTRACT, "source": SOURCE,
        "fixture_sha256": FIXTURE_SHA256,
        "private_network": "yes",
        "safety_policy": SAFETY_POLICY,
        "safety_policy_sha256": SAFETY_POLICY_SHA256,
        "issue_sha256": digest({"number": number, "title": title, "body": issue["body"]}),
        "environment": ENVIRONMENT,
        "claim_sha": run.relock_sha,
        "claim_ref": CLAIM_PREFIX + job.job_id,
    })
    context = {"repository": REPOSITORY, "run_id": run.run_id, "source_sha": run.execution_sha, "scope": scope}
    binding = {
        "repository": REPOSITORY, "issue_number": number, "job_id": job.job_id,
        "run_id": run.run_id, "run_attempt": run.attempt, "workflow_sha": run.execution_sha,
        "claim_sha": run.relock_sha, "claim_ref": CLAIM_PREFIX + job.job_id,
        "input_contract": INPUT_CONTRACT, "fixture_sha256": FIXTURE_SHA256,
        "approval": review_message(job, **context),
    }
    return legacy, job, context, binding


def ref_matches(response, ref, sha):
    status, data = response
    obj = data.get("object") if isinstance(data, dict) else None
    return (status == 200 and isinstance(obj, dict) and data.get("ref") == ref
            and obj.get("type") == "commit" and obj.get("sha") == sha)


def verify_relock_proof(proof, run):
    """Validate the bound result of the caller's Git parent, tree and lock proof."""
    if not isinstance(proof, dict):
        return False
    base_sha, locked_tree = proof.get("base_sha"), proof.get("locked_tree_sha")
    return (is_sha(base_sha) and base_sha not in (run.execution_sha, run.relock_sha)
            and is_sha(locked_tree)
            and proof.get("workflow_sha") == run.execution_sha and proof.get("claim_sha") == run.relock_sha
            and proof.get("execution_parents") == [base_sha] and proof.get("relock_parents") == [run.execution_sha]
            and proof.get("baseline_tree_sha") == locked_tree and proof.get("relock_tree_sha") == locked_tree
            and proof.get("only_execution_lock_guards_changed") is True)


def public_observation(report, job):
    if not isinstance(report, dict) or report.get("status") != "PASS" or report.get("job_id") != job.job_id:
        return None
    site = site_for_url(job.url)
    title, worker_run = report.get("title"), report.get("run_id")
    checks = report.get("evidence_checks")
    zero_counts = ("api_calls", "paid_calls", "external_writes", "credential_access", "browser_actions_executed")
    if (site is None or report.get("route") != "public_read_only_v1" or report.get("site") != site.key
            or report.get("supervisor_pass") is not True or report.get("runner_status") != "COMPLETED"
            or type(report.get("steps")) is not int or report["steps"] != 1
            or not all(type(report.get(k)) is int and report[k] == 0 for k in zero_counts)
            or not isinstance(checks, dict) or not all(checks.get(k) is True for k in RESULT_CHECKS)
            or not isinstance(title, str) or not 1 <= len(title) <= 120 or not title.isprintable()
            or site.title_contains.casefold() not in title.casefold()
            or not isinstance(worker_run, str) or not re.fullmatch(r"run_[0-9a-f]{16}", worker_run)
            or report.get("observed_url") != job.url):
        return None
    return {"job_id": job.job_id, "run_id": worker_run, "title": title, "url": site.url}


def admission_verified(admission, binding):
    if not isinstance(admission, dict) or admission.get("binding_sha256") != digest(binding):
        return False
    identity = admission.get("invocation_id")
    cgroup = f"/system.slice/mf2-p3-{binding['run_id']}-{binding['run_attempt']}.service"
    return (isinstance(identity, str) and re.fullmatch(r"[0-9a-f]{32}", identity) is not None
            and admission.get("p1") == "PASS" and admission.get("p2") == "PASS"
            and admission.get("private_network") is True and admission.get("barrier_parked") is True
            and admission.get("cgroup") == cgroup)


def stop_verified(evidence, binding, admission):
    if not isinstance(evidence, dict) or evidence.get("binding_sha256") != digest(binding):
        return False
    stop = evidence.get("stop")
    if not isinstance(stop, dict) or stop.get("admission_sha256") != digest(admission):
        return False
    admit, terminal = stop.get("admitted"), stop.get("terminal")
    if not isinstance(admit, dict) or not isinstance(terminal, dict):
        return False
    released, stopped = admit.get("released_at_ns"), terminal.get("observed_at_ns")
    return (admit.get("contained_before_release") is True
            and admit.get("invocation_id") == terminal.get("invocation_id") == admission["invocation_id"]
            and terminal.get("result") in ("success", "timeout")
            and type(released) is int and type(stopped) is int and 0 < released < stopped
            and terminal.get("main_pid") == 0 and type(terminal.get("main_pid")) is int
            and terminal.get("observed_cgroup") == admission["cgroup"]
            and terminal.get("cgroup_population") in ("empty", "removed")
            and terminal.get("members") == [] and terminal.get("survivors") == []
            and stop.get("cleanup_faults") == [])


def comment_matches(returned, comment_id, issue_number, body):
    actor = returned.get("user") if isinstance(returned, dict) else None
    return (isinstance(actor, dict) and actor.get("login") == RESULT_AUTHOR
            and type(returned.get("id")) is int and returned["id"] == comment_id
            and returned.get("issue_url") == f"https://api.github.com/repos/{REPOSITORY}/issues/{issue_number}"
            and returned.get("body") == body)


def execute_read(event: dict, run: ReadRun, *, review_history, ports: Phase3Ports) -> dict:
    """Run the joined route once. Release and publication both fail closed."""
    try:
        legacy, job, context, binding = prepare_read(event, run)
    except (AttributeError, KeyError, ValueError):
        # The legacy parser uses stable error codes; never expose arbitrary content.
        return {"status": "BLOCKED", "reason": "INVALID_PHASE3_INPUT"}
    approval = approved_job_from_review(
        job, history=review_history, reviewer_id=OWNER_ID, environment=ENVIRONMENT,
        run_attempt=run.attempt, **context,
    )

    def claim_ref(payload):
        if payload != {"ref": binding["claim_ref"], "sha": run.relock_sha}:
            return 0, None
        if not verify_relock_proof(ports.verify_relock(run), run):
            return 0, None
        if ports.read_ref(binding["claim_ref"])[0] != 404:
            return 409, None
        if not ref_matches(ports.read_ref(MAIN_REF), MAIN_REF, run.relock_sha):
            return 0, None
        try:
            status, response = ports.create_ref(payload)
            if status == 201 and (
                not ref_matches((200, response), binding["claim_ref"], run.relock_sha)
                or not ref_matches(ports.read_ref(binding["claim_ref"]), binding["claim_ref"], run.relock_sha)
            ):
                return 0, None
        finally:
            if not ref_matches(ports.read_ref(MAIN_REF), MAIN_REF, run.relock_sha):
                raise ValueError("relock readback mismatch")
        return status, response

    def run_and_return(payload):
        try:
            admission = ports.admit(dict(binding))
        except Exception:
            admission = None
        admitted = admission_verified(admission, binding)
        worker_result = None
        if admitted:
            try:
                worker_result = ports.run_contained(payload, dict(binding), dict(admission))
            except Exception:
                pass  # Still need readback from the independent stop observer.
        try:
            observed = ports.inspect(dict(binding))
        except Exception:
            observed = None
        if not admitted:
            return {"status": "UNKNOWN_STOP", "reason": "WORKER_ADMISSION_UNCONFIRMED"}
        if not stop_verified(observed, binding, admission):
            return {"status": "UNKNOWN_STOP", "reason": "INDEPENDENT_STOP_UNCONFIRMED"}
        result = public_observation(worker_result, job)
        if (result is None or observed.get("result_verdict") != "PASS"
                or observed.get("result_sha256") != digest(result)):
            return {"status": "BLOCKED", "reason": "INDEPENDENT_RESULT_UNCONFIRMED"}
        receipt = {"source": SOURCE, "binding": binding, "result": result, "stop": "VERIFIED",
                   "result_sha256": digest(result), "monitor_sha256": digest(observed)}
        body = "MINIFISH_PHASE3_RESULT\n\n```json\n" + canonical(receipt) + "\n```\n"
        try:
            comment_id = ports.post_comment(job.issue_number, body)
            if type(comment_id) is not int or comment_id <= 0:
                raise ValueError("missing comment ID")
            if not comment_matches(ports.read_comment(comment_id), comment_id, job.issue_number, body):
                raise ValueError("comment readback mismatch")
        except Exception:
            return {"status": "RETURN_UNCONFIRMED", "reason": "ISSUE_RESULT_NOT_ACKNOWLEDGED"}
        return {"status": "RETURN_VERIFIED", "comment_id": comment_id, "receipt": receipt}

    return run_approved_read_job(
        legacy, approval=approval, source_sha=run.relock_sha, create_ref=claim_ref, run_job=run_and_return,
    )
