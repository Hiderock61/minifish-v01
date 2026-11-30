"""Single-run, owner-approved admission for the Phase 2 synthetic-only precheck.

This module does not run Chromium or the synthetic workload. It can print a
review-bound approval string (prepare) or verify GitHub's owner review and
create a fixed, immutable claim tag once (claim). Any uncertainty is a STOP.
"""

import base64
import hashlib
from http.client import HTTPException, HTTPSConnection
import json
import os
from pathlib import Path
import re
import subprocess
import sys

REPO = "Hiderock61/minifish-v01"
OWNER_ID = 113356792
ENVIRONMENT = "mf2-method-c-claim-qa"
WORKFLOW = ".github/workflows/minifish-phase2-precheck.yml"
REF = "refs/tags/minifish-method-c/claimed/phase2-precheck-01"
MAIN = "refs/heads/main"
BINDING = "locked-main-child-v1"
SCOPE = "ONE synthetic P1/P2/P3 precheck only; no Chromium or external web job"
MAIN_GUARD = (
    b"github.repository == 'Hiderock61/minifish-v01' && github.ref == 'refs/heads/main'"
    b" && github.event_name == 'workflow_dispatch' && github.run_attempt == 1"
)
TREE_TYPES = {"040000": "tree", "100644": "blob", "100755": "blob",
              "120000": "blob", "160000": "commit"}
SAFETY_POLICY = {
    "version": "safety-property-v0.1",
    "runner_environment": "github-hosted",
    "image_os": "ubuntu24",
    "os_id": "ubuntu",
    "os_version": "24.04",
    "p1": "Unprivileged runner, PID 1 systemd, noninteractive root probe, writable "
          "cgroup v2, loaded system.slice, absent target unit and free work areas; "
          "record image version and kernel as audit evidence",
    "p2": "Read back effective service settings and verify the sole unprivileged "
          "barrier process in its dedicated cgroup before releasing synthetic work",
    "service": {
        "Type": "exec", "User": "nobody", "Group": "nogroup",
        "Restart": "no", "RuntimeMaxSec": "30s", "TimeoutStartSec": "5s",
        "TimeoutStopSec": "3s", "KillMode": "control-group", "SendSIGKILL": "yes",
        "Delegate": "no", "ProtectControlGroups": "yes", "PrivateNetwork": "yes",
        "NoNewPrivileges": "yes", "ProtectSystem": "strict", "ProtectHome": "yes",
        "PrivateTmp": "yes", "TasksMax": "4", "UMask": "0077",
    },
    "p3": "After both surrogate deaths, observe timeout of the same systemd invocation, "
          "an empty or removed cgroup, no surviving workload identities and successful cleanup",
}


class Hold(Exception):
    pass


def require(test, message):
    if not test:
        raise Hold(message)


def is_sha(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) is not None


def fixed_context(env):
    """Use only GitHub-controlled identity + validated dispatch inputs."""
    require(env.get("GITHUB_REPOSITORY") == REPO, "repository mismatch")
    require(env.get("GITHUB_REF") == MAIN, "main required")
    require(env.get("GITHUB_EVENT_NAME") == "workflow_dispatch", "manual event required")
    require(env.get("GITHUB_RUN_ATTEMPT") == "1", "rerun denied")
    require(env.get("GITHUB_ACTOR_ID") == str(OWNER_ID), "owner must start run")
    run_id = env.get("GITHUB_RUN_ID", "")
    require(bool(re.fullmatch(r"[0-9]{1,20}", run_id)) and int(run_id) > 0,
            "invalid run ID")
    source = env.get("GITHUB_SHA", "")
    workflow_sha = env.get("ACTUAL_WORKFLOW_SHA", "")
    approved_sha = env.get("APPROVED_WORKFLOW_SHA", "")
    require(is_sha(source) and source == workflow_sha == approved_sha, "source/workflow identity mismatch")
    relock = env.get("APPROVED_RELOCK_SHA")
    require(is_sha(relock) and relock != source, "invalid or identical relock SHA")
    return {
        "repository": REPO,
        "environment": ENVIRONMENT,
        "workflow": WORKFLOW,
        "run_id": int(run_id),
        "run_attempt": 1,
        "workflow_sha": source,
        "claim_sha": relock,
        "claim_binding": BINDING,
        "safety_policy": SAFETY_POLICY,
        "claim_ref": REF,
        "scope": SCOPE,
    }


def approval_message(manifest):
    canonical = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("ascii")
    return "MF2 APPROVE " + hashlib.sha256(canonical).hexdigest()


def check_checkout(manifest):
    try:
        result = subprocess.run(
            ["git", "--no-optional-locks", "status", "--porcelain=v2", "--branch", "--untracked-files=all"],
            cwd=os.environ["GITHUB_WORKSPACE"],
            check=True, capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as err:
        raise Hold("checkout SHA unavailable") from err
    lines = result.stdout.splitlines()
    identity = [line for line in lines if line.startswith("# branch.oid ")]
    require(identity == ["# branch.oid " + manifest["workflow_sha"]], "checkout SHA mismatch")
    require(all(line.startswith("# ") for line in lines), "checkout contains local changes")


def check_history(history, message):
    require(isinstance(history, list), "approval history missing")
    selected = []
    for item in history:
        require(isinstance(item, dict) and isinstance(item.get("environments"), list),
                "invalid review record")
        for env in item["environments"]:
            require(isinstance(env, dict) and isinstance(env.get("name"), str),
                    "invalid approval environment")
            if env["name"] == ENVIRONMENT:
                selected.append(item)
    require(len(selected) == 1, "missing or ambiguous environment review")
    review = selected[0]
    require(review.get("state") == "approved", "not approved")
    require(isinstance(review.get("user"), dict)
            and type(review["user"].get("id")) is int
            and review["user"]["id"] == OWNER_ID, "wrong approver")
    require(review.get("comment") == message, "approval comment mismatch")


def ref_matches(result, ref, sha):
    obj = result.get("object") if isinstance(result, dict) else None
    return (isinstance(obj, dict) and result.get("ref") == ref
            and obj.get("type") == "commit" and obj.get("sha") == sha)


def log_claim_response(response, payload, body=None, problem=None):
    request_id = response.getheader("X-GitHub-Request-Id", "")
    permissions = response.getheader("X-Accepted-GitHub-Permissions", "")
    permission = r"[a-z][a-z_]*=(?:read|write|admin)"
    if not re.fullmatch(r"[A-Fa-f0-9:]{1,128}", request_id):
        request_id = None
    if len(permissions) > 256 or not re.fullmatch(rf"{permission}(?:[,;] *{permission})*", permissions):
        permissions = None
    body = body if isinstance(body, dict) else {}
    obj = body.get("object")
    obj = obj if isinstance(obj, dict) else {}
    if problem is None and response.status != 201:
        messages = [body.get("message", "")]
        errors = body.get("errors")
        if isinstance(errors, list):
            messages.extend(error.get("message", "") for error in errors[:8] if isinstance(error, dict))
        message = "\n".join(value[:512] for value in messages if isinstance(value, str)).casefold()
        if "workflow" in message and ("permission" in message or "scope" in message):
            problem = "workflow_permission"
        elif "resource not accessible by integration" in message:
            problem = "integration_permission"
        elif "rule violation" in message or "ruleset" in message or "protected tag" in message:
            problem = "ref_policy"
        elif "reference already exists" in message:
            problem = "reference_exists"
        else:
            problem = {401: "authentication", 403: "forbidden", 409: "conflict", 422: "validation"}.get(
                response.status, "http_error"
            )
    if problem is None and not ref_matches(body, payload["ref"], payload["sha"]):
        problem = "ack_mismatch"
    print("PHASE2_CLAIM_HTTP " + json.dumps({
        "status": response.status, "request_id": request_id, "accepted_permissions": permissions,
        "error_class": problem, "ref_matches": body.get("ref") == payload["ref"],
        "type_matches": obj.get("type") == "commit", "sha_matches": obj.get("sha") == payload["sha"],
    }, sort_keys=True), flush=True)


def github_request(method, endpoint, payload=None):
    """One request, GitHub only, no redirects or retries; bounded response."""
    connection = HTTPSConnection("api.github.com", timeout=10)
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": "Bearer " + os.environ["GH_TOKEN"],
        "Content-Type": "application/json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "MiniFish-Phase2-Precheck",
    }
    try:
        connection.request(method, "/repos/" + REPO + endpoint,
                           body=None if payload is None else json.dumps(payload),
                           headers=headers)
        response = connection.getresponse()
        observe = method == "POST" and endpoint == "/git/refs"
        length = response.length
        problem = "body_read"
        try:
            data = response.read(262145)
            problem = "body_length"
            require(len(data) <= 262144 and (length is None or len(data) == length),
                    "incomplete or oversized GitHub response")
            problem = "invalid_json"
            result = json.loads(data) if data else None
        except (Hold, ValueError, OSError, HTTPException):
            if observe:
                log_claim_response(response, payload, problem=problem)
            raise
        if observe:
            log_claim_response(response, payload, result)
        return response.status, result
    finally:
        connection.close()


def read_git_object(request, collection, sha):
    status, item = request("GET", f"/git/{collection}/{sha}")
    require(status == 200 and isinstance(item, dict) and item.get("sha") == sha,
            "Git object missing or inconsistent: " + collection)
    return item


def commit_parent(commit):
    parents = commit.get("parents")
    require(isinstance(parents, list) and len(parents) == 1 and isinstance(parents[0], dict)
            and is_sha(parents[0].get("sha")), "expected exactly one commit parent")
    return parents[0]["sha"]


def commit_tree(commit):
    tree = commit.get("tree")
    require(isinstance(tree, dict) and is_sha(tree.get("sha")), "commit tree SHA unavailable")
    return tree["sha"]


def git_object_sha(kind, data):
    header = f"{kind} {len(data)}\0".encode("ascii")
    return hashlib.sha1(header + data, usedforsecurity=False).hexdigest()


def tree_sha(entries):
    # Git sorts raw names with a slash suffix for directories.
    def order(name):
        return name + (b"/" if entries[name][0] == "040000" else b"")

    data = b"".join(
        entries[name][0].lstrip("0").encode("ascii") + b" " + name + b"\0" + bytes.fromhex(entries[name][1])
        for name in sorted(entries, key=order)
    )
    return git_object_sha("tree", data)


def checked_tree(request, sha):
    item = read_git_object(request, "trees", sha)
    require(item.get("truncated") is False and isinstance(item.get("tree"), list), "incomplete Git tree")
    entries = {}
    for entry in item["tree"]:
        require(isinstance(entry, dict), "invalid Git tree entry")
        name, mode, kind, oid = (entry.get(k) for k in ("path", "mode", "type", "sha"))
        require(isinstance(name, str) and name and "/" not in name and "\0" not in name
                and isinstance(mode, str) and mode in TREE_TYPES and TREE_TYPES[mode] == kind
                and is_sha(oid), "invalid Git tree entry")
        name = name.encode("utf-8")
        require(name not in entries, "duplicate Git tree entry")
        entries[name] = (mode, oid)
    require(tree_sha(entries) == sha, "Git tree hash mismatch")
    return entries


def opened_workflow(locked):
    lines = locked.splitlines(keepends=True)
    for job, guard in ((b"prepare", MAIN_GUARD), (b"claim", b"needs.prepare.result == 'success' && " + MAIN_GUARD)):
        heading = b"  " + job + b":\n"
        condition = b"    if: ${{ false && " + guard + b" }}\n"
        require(lines.count(heading) == lines.count(condition) == 1, "expected baseline lock missing or ambiguous")
        job_start, guard_line = lines.index(heading), lines.index(condition)
        require(job_start < guard_line and all(line.startswith(b"    ") or line == b"\n"
                for line in lines[job_start + 1:guard_line]), "baseline lock belongs to another job")
        lines[guard_line] = condition.replace(b"false && ", b"", 1)
    return b"".join(lines)


def prove_relock(manifest, request):
    execution_sha, relock_sha = manifest["workflow_sha"], manifest["claim_sha"]
    execution = read_git_object(request, "commits", execution_sha)
    relock = read_git_object(request, "commits", relock_sha)
    base_sha = commit_parent(execution)
    require(base_sha not in (execution_sha, relock_sha)
            and commit_parent(relock) == execution_sha, "relock is not the direct child of execution")
    base = read_git_object(request, "commits", base_sha)
    root = commit_tree(base)
    require(commit_tree(relock) == root, "relock tree differs from locked baseline")

    # Reconstruct the only allowed execution tree from validated locked objects.
    # The root comparison also rejects any unrelated path or mode change.
    directories = []
    tree = checked_tree(request, root)
    for folder in (b".github", b"workflows"):
        mode, oid = tree.get(folder, (None, None))
        require(mode == "040000", "workflow directory not found in locked tree")
        directories.append((tree, folder))
        tree = checked_tree(request, oid)
    filename = WORKFLOW.rsplit("/", 1)[1].encode("ascii")
    mode, locked_blob = tree.get(filename, (None, None))
    require(mode == "100644", "locked workflow must be a regular file")
    blob = read_git_object(request, "blobs", locked_blob)
    content = blob.get("content")
    require(blob.get("encoding") == "base64" and isinstance(content, str), "locked workflow content unavailable")
    locked = base64.b64decode(content.replace("\n", ""), validate=True)
    require(type(blob.get("size")) is int and len(locked) == blob["size"]
            and git_object_sha("blob", locked) == locked_blob, "incomplete or mismatched locked workflow blob")
    open_blob = git_object_sha("blob", opened_workflow(locked))
    tree[filename] = (mode, open_blob)
    reconstructed = tree_sha(tree)
    for parent, folder in reversed(directories):
        parent[folder] = ("040000", reconstructed)
        reconstructed = tree_sha(parent)
    require(commit_tree(execution) == reconstructed, "execution tree differs beyond the two lock removals")
    return {"base_sha": base_sha, "locked_tree_sha": root, "execution_tree_sha": reconstructed,
            "locked_workflow_blob": locked_blob, "open_workflow_blob": open_blob}


def require_main(request, sha):
    status, observed = request("GET", "/git/ref/heads/main")
    require(status == 200 and ref_matches(observed, MAIN, sha), "main does not match the approved relock SHA")


def check_claim_evidence(manifest, encoded, checksum):
    require(hashlib.sha256(encoded.encode("ascii")).hexdigest() == checksum, "claim evidence checksum mismatch")
    evidence = json.loads(encoded)
    require(isinstance(evidence, dict), "claim evidence missing")
    relock_sha = manifest["claim_sha"]
    expected = {
        "run_id": manifest["run_id"], "approval": approval_message(manifest),
        "workflow_sha": manifest["workflow_sha"], "claim_sha": relock_sha,
        "binding": BINDING, "claim_ref": manifest["claim_ref"],
        "main_before": relock_sha, "main_after": relock_sha, "tag_readback_sha": relock_sha,
    }
    require(all(evidence.get(key) == value for key, value in expected.items()), "claim evidence binding mismatch")
    for field in ("base_sha", "locked_tree_sha", "execution_tree_sha", "locked_workflow_blob", "open_workflow_blob"):
        require(is_sha(evidence.get(field)), "incomplete Git proof in claim evidence")
    return evidence


def check_preclaim_evidence(manifest, evidence):
    require(isinstance(evidence, dict), "missing preclaim evidence")
    policy = manifest["safety_policy"]
    require(evidence.get("approval") == approval_message(manifest)
            and evidence.get("run_id") == manifest["run_id"]
            and evidence.get("workflow_sha") == manifest["workflow_sha"],
            "preclaim evidence identity mismatch")
    require(evidence.get("capability") == "PASS"
            and evidence.get("runner_environment") == policy["runner_environment"]
            and evidence.get("image_os") == policy["image_os"]
            and evidence.get("unit_empty") is True
            and evidence.get("work_area_empty") is True,
            "preclaim capability evidence incomplete")
    for field in ("image_version", "kernel", "systemd"):
        value = evidence.get(field)
        require(isinstance(value, str) and value.strip() and value.isprintable(),
                "missing or malformed preclaim evidence: " + field)


def claim(manifest, *, out, request=github_request):
    check_checkout(manifest)
    approval = approval_message(manifest)
    status, reviews = request("GET", "/actions/runs/" + str(manifest["run_id"]) + "/approvals")
    require(status == 200, "approval history GET unavailable")
    check_history(reviews, approval)

    # Read-only P1 prerequisite check after owner approval, BEFORE any tag lookup/POST.
    # Prevent import-generated __pycache__ writes before the preclaim helper loads.
    sys.dont_write_bytecode = True
    from method_c_phase2_preclaim_p1 import PreclaimHold, verify
    try:
        evidence = verify(manifest)
    except PreclaimHold as err:
        print("PHASE2_PRECLAIM_P1_HOLD run_id=" + str(manifest["run_id"])
              + " sha=" + manifest["workflow_sha"]
              + " capability=HOLD reason=" + str(err), file=sys.stderr)
        raise Hold("preclaim P1: " + str(err)) from None
    evidence["approval"] = approval
    check_preclaim_evidence(manifest, evidence)
    encoded = json.dumps(evidence, sort_keys=True, separators=(",", ":"))
    out.write("preclaim_evidence=" + encoded + "\n")
    out.flush()
    print("PHASE2_PRECLAIM_P1_PASS " + encoded, flush=True)

    relock_sha = manifest["claim_sha"]
    proof = prove_relock(manifest, request)
    ref_path = "/git/ref/" + REF.removeprefix("refs/")
    status, _ = request("GET", ref_path)
    require(status == 404, "tag exists or absence cannot be established")
    require_main(request, relock_sha)

    # One and only one create request. The trailing reads never authorize a retry.
    try:
        try:
            status, result = request("POST", "/git/refs", {"ref": REF, "sha": relock_sha})
        except Exception as err:
            print("PHASE2_CLAIM_TRANSPORT " + type(err).__name__, flush=True)
            try:
                request("GET", ref_path)
            except Exception:
                pass
            raise Hold("claim response lost; no retry; check ref READ ONLY") from err
        require(status == 201 and ref_matches(result, REF, relock_sha), "claim not acknowledged; no retry")
        status, observed = request("GET", ref_path)
        require(status == 200 and ref_matches(observed, REF, relock_sha), "claim readback unavailable; no retry")
    finally:
        require_main(request, relock_sha)
    proof.update({
        "run_id": manifest["run_id"], "approval": approval,
        "workflow_sha": manifest["workflow_sha"], "claim_sha": relock_sha,
        "binding": BINDING, "claim_ref": REF,
        "main_before": relock_sha, "main_after": relock_sha, "tag_readback_sha": relock_sha,
    })
    encoded = json.dumps(proof, sort_keys=True, separators=(",", ":"))
    checksum = hashlib.sha256(encoded.encode("ascii")).hexdigest()
    out.write(f"claim_evidence={encoded}\nclaim_evidence_sha256={checksum}\n")
    out.flush()
    print("PHASE2_CLAIM_BINDING " + encoded, flush=True)
    out.write("acquired=true\n")
    out.flush()


def main():
    try:
        require(len(sys.argv) == 2 and sys.argv[1] in ("prepare", "claim"), "invalid command")
        manifest = fixed_context(os.environ)
        if sys.argv[1] == "prepare":
            check_checkout(manifest)
            with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as out:
                print("## Single-run Phase 2 synthetic precheck review\n", file=out)
                print("Run: " + str(manifest["run_id"]), file=out)
                print("Execution SHA: " + manifest["workflow_sha"], file=out)
                print("Relocked main SHA (fixed tag target): " + manifest["claim_sha"], file=out)
                print("Fixed tag: " + manifest["claim_ref"], file=out)
                print("Scope: " + SCOPE + "\n", file=out)
                print("Safety policy (runner image version is audit evidence):\n\n```json", file=out)
                print(json.dumps(manifest["safety_policy"], indent=2, sort_keys=True), file=out)
                print("```\n", file=out)
                print("Approve with exact comment: " + approval_message(manifest) + "", file=out)
        else:
            with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="ascii") as out:
                claim(manifest, out=out)
            print("PHASE2_CLAIM_ACCEPTED run_id=" + str(manifest["run_id"]))
    except (Hold, OSError, ValueError, KeyError, HTTPException) as err:
        print("PHASE2_CLAIM_HOLD: " + str(err), file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
