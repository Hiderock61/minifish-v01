"""Run the adopted U005 task once from an authenticated GitHub Issue event."""

from collections.abc import Callable
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys

from .execution_right import run_approved_read_job
from .diff24_preflight import SECRET_NAME, check_before, load_archive
from .method_c_phase3 import (
    CLAIM_PREFIX, FIRST_URL, MAIN_REF, OWNER_ID, REPOSITORY, canonical,
    comment_matches, digest, is_owner, is_sha, parse_owned_read, ref_matches, strict_json,
)
from .public_sites import site_for_url


POLICY = "U005-example-title-delegated-v1"
WORKFLOW = ".github/workflows/minifish-method-c-live.yml"
DELEGATED_APP = {"id": 1144995, "slug": "chatgpt-codex-connector"}


def require(test, reason):
    if not test:
        raise ValueError(reason)


def verified_stop(stop, run_id):
    unit = stop.get("unit", "")
    if not isinstance(unit, str) or not re.fullmatch(rf"mf2-live-{run_id}-[0-9a-f]{{12}}\.service", unit):
        return False
    invocation = stop.get("invocation_id", "")
    group = "/system.slice/" + unit
    parked, terminal, stopped = (stop.get(key, {}) for key in ("parked", "terminal", "stopped"))
    released, observed = stop.get("released_at_ns"), stop.get("observed_at_ns")
    return (isinstance(invocation, str) and re.fullmatch(r"[0-9a-f]{32}", invocation)
            and invocation == parked.get("InvocationID") == terminal.get("InvocationID")
            and parked.get("PrivateNetwork") == "yes" and parked.get("ControlGroup") == stop.get("cgroup") == group
            and stop.get("pids_max") == 1 and parked.get("KillMode") == "control-group"
            and terminal.get("Result") == "success" and terminal.get("MainPID") == "0"
            and stopped.get("ActiveState") == "inactive" and stopped.get("MainPID") in (None, "0")
            and type(released) is int and type(observed) is int and 0 < released < observed
            and stop.get("cgroup_population") in ("empty", "removed")
            and stop.get("members") == stop.get("survivors") == stop.get("cleanup_faults") == [])


def run_once(event, *, run_id: int, source_sha: str, request: Callable, preflight: Callable,
             factory: Callable, equipment_archive: bytes | None = None) -> dict:
    """Use a create-only claim and publish only after the outer observer proves STOP."""
    require(type(run_id) is int and 0 < run_id < 10**20 and is_sha(source_sha), "RUN_IDENTITY")
    legacy, job = parse_owned_read(event)
    issue = event["issue"]
    issue_path = f"/issues/{job.issue_number}"
    claim = CLAIM_PREFIX + job.job_id
    tag_path = "/git/ref/" + claim.removeprefix("refs/")
    diff24_receipt = None

    def current_issue_matches():
        code, actual = request("GET", issue_path)
        app = actual.get("performed_via_github_app") if isinstance(actual, dict) else None
        return (code == 200 and isinstance(actual, dict) and is_owner(actual.get("user"))
                and isinstance(app, dict) and all(app.get(k) == v for k, v in DELEGATED_APP.items())
                and type(actual.get("number")) is int and actual.get("state") == "open"
                and "pull_request" not in actual
                and actual.get("repository_url") == f"https://api.github.com/repos/{REPOSITORY}"
                and all(actual.get(key) == issue[key] for key in ("number", "title", "body")))

    def main_matches():
        return ref_matches(request("GET", "/git/ref/heads/main"), MAIN_REF, source_sha)

    def acquire(payload):
        nonlocal diff24_receipt
        if not current_issue_matches():
            return 0, None
        try:
            preflight()
        except Exception as error:
            reason = str(error)
            print("MF2_LIVE_PREFLIGHT_HOLD " + (reason if re.fullmatch(r"[A-Z_]{1,100}", reason)
                                                  else type(error).__name__), flush=True)
            return 0, None
        if request("GET", tag_path)[0] != 404:
            return 409, None
        if not main_matches():
            return 0, None
        # run_approved_read_job has already checked the trusted approval and
        # exact purpose; the live Issue, hardware and new claim were checked
        # above. Diff24 is an additional mandatory veto, not authorization.
        try:
            diff24_receipt = check_before(equipment_archive, goal_match=True,
                                         permission=True, ready=True)
        except Exception as error:
            reason = str(error)
            print("MF2_DIFF24_PREFLIGHT_HOLD " + (reason if re.fullmatch(r"[A-Z_]{1,100}", reason)
                                                  else type(error).__name__), flush=True)
            return 0, None
        print("MF2_DIFF24_PREFLIGHT " + canonical(diff24_receipt), flush=True)
        if not current_issue_matches() or not main_matches():
            return 0, None
        try:
            code, body = request("POST", "/git/refs", payload)
            if code == 201 and not ref_matches(request("GET", tag_path), claim, source_sha):
                return 0, None
            return code, body
        finally:
            require(main_matches(), "MAIN_CHANGED_DURING_CLAIM")

    def perform(_payload):
        require(diff24_receipt is not None, "DIFF24_PREFLIGHT_REQUIRED")
        require(current_issue_matches(), "ISSUE_CHANGED_BEFORE_EXECUTION")
        try:
            observation = factory()
        except Exception as error:
            reason = str(error)
            print("MF2_LIVE_FACTORY_HOLD " + (reason if re.fullmatch(r"[A-Z_]{1,100}", reason)
                                               else type(error).__name__), flush=True)
            return {"status": "HOLD", "reason": "FACTORY_OR_STOP_UNCONFIRMED"}
        stop = observation.get("stop", {})
        title = observation.get("title")
        site = site_for_url(FIRST_URL)
        require(observation.get("url") == site.url and title == site.title_contains
                and type(observation.get("web_fetches")) is int and observation["web_fetches"] == 1
                and re.fullmatch(r"[0-9a-f]{64}", observation.get("source_sha256", "")), "RESULT_UNCONFIRMED")
        require(verified_stop(stop, run_id), "INDEPENDENT_STOP_UNCONFIRMED")
        result = {"title": title, "url": site.url, "source_sha256": observation["source_sha256"]}
        receipt = {
            "policy": POLICY, "repository": REPOSITORY, "job_id": job.job_id,
            "issue_number": job.issue_number, "issue_sha256": digest({k: issue[k] for k in ("number", "title", "body")}),
            "request_account_id": OWNER_ID, "authorization": "predelegated_scope",
            "request_app": DELEGATED_APP,
            "execution_actor": "github-actions[bot]", "run_id": run_id, "run_attempt": 1,
            "source_sha": source_sha, "claim_ref": claim, "result": result, "web_fetches": 1,
            "diff24_preflight": diff24_receipt,
            "result_sha256": digest(result), "stop_sha256": digest(stop), "stop": stop,
        }
        print("MF2_LIVE_STOP_VERIFIED " + canonical(receipt), flush=True)
        require(current_issue_matches(), "ISSUE_CHANGED_BEFORE_RETURN")
        body = "MINIFISH_PHASE4_RESULT\n\n```json\n" + canonical(receipt) + "\n```"
        try:
            code, posted = request("POST", issue_path + "/comments", {"body": body})
        except Exception:
            return {"status": "RETURN_UNCONFIRMED", "receipt": receipt}
        cid = posted.get("id") if isinstance(posted, dict) else None
        if (code != 201 or type(cid) is not int or cid <= 0
                or not comment_matches(posted, cid, job.issue_number, body)):
            return {"status": "RETURN_UNCONFIRMED", "receipt": receipt}
        try:
            code, readback = request("GET", f"/issues/comments/{cid}")
        except Exception:
            return {"status": "RETURN_UNCONFIRMED", "receipt": receipt}
        if code != 200 or not comment_matches(readback, cid, job.issue_number, body):
            return {"status": "RETURN_UNCONFIRMED", "receipt": receipt}
        return {"status": "RETURN_VERIFIED", "receipt": receipt, "comment_id": cid}

    return run_approved_read_job(legacy, approval=job, source_sha=source_sha,
                                 create_ref=acquire, run_job=perform)


def main():
    from .method_c_live_factory import execute, preflight

    env = os.environ
    source = env.get("GITHUB_SHA", "")
    run = env.get("GITHUB_RUN_ID", "")
    require(env.get("GITHUB_REPOSITORY") == REPOSITORY and env.get("GITHUB_REF") == MAIN_REF
            and env.get("GITHUB_EVENT_NAME") == "issues" and env.get("GITHUB_RUN_ATTEMPT") == "1"
            and env.get("GITHUB_ACTOR_ID") == str(OWNER_ID) and env.get("GITHUB_TRIGGERING_ACTOR") == "Hiderock61"
            and env.get("RUNNER_ENVIRONMENT") == "github-hosted" and env.get("ImageOS") == "ubuntu24"
            and env.get("GITHUB_WORKFLOW_REF") == f"{REPOSITORY}/{WORKFLOW}@{MAIN_REF}"
            and is_sha(source) and env.get("GITHUB_WORKFLOW_SHA") == source
            and re.fullmatch(r"[1-9][0-9]{0,19}", run), "RUN_CONTEXT")
    root = Path(__file__).resolve().parents[1]
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    changes = subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=no"], cwd=root)
    require(head == source and not changes, "SOURCE_CHECKOUT")
    request = runpy.run_path(str(root / ".github/scripts/method_c_phase2_gate.py"))["github_request"]
    event = strict_json(Path(env["GITHUB_EVENT_PATH"]).read_bytes())
    work = Path(env["RUNNER_TEMP"])
    equipment_archive = load_archive(env.pop(SECRET_NAME, ""))
    outcome = run_once(event, run_id=int(run), source_sha=source, request=request,
                       preflight=lambda: preflight(int(run), work),
                       factory=lambda: execute(int(run), work),
                       equipment_archive=equipment_archive)
    print("MF2_LIVE_OUTCOME " + canonical(outcome), flush=True)
    return 0 if outcome["status"] == "RETURN_VERIFIED" else 1


if __name__ == "__main__":
    try:
        exit_code = main()
    except Exception as error:
        print("MF2_LIVE_HOLD " + type(error).__name__, file=sys.stderr, flush=True)
        exit_code = 1
    sys.exit(exit_code)
