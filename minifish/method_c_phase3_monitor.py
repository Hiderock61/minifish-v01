"""Verify Factory B evidence from the outer manager, independently of the job."""

from dataclasses import dataclass
import re


class Hold(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise Hold(reason)


@dataclass(frozen=True)
class Parked:
    invocation_id: str
    pid: int
    starttime: int
    started_ns: int
    observed_ns: int


READBACK_KEYS = {
    "RuntimeMaxSec": "RuntimeMaxUSec",
    "TimeoutStartSec": "TimeoutStartUSec",
    "TimeoutStopSec": "TimeoutStopUSec",
}


def population(events):
    if not isinstance(events, str):
        return None
    values = [line.split() for line in events.splitlines() if line.split()[:1] == ["populated"]]
    if values == [["populated", "0"]]:
        return "0"
    if values == [["populated", "1"]]:
        return "1"
    return None


def parked(evidence, request, *, window_ns):
    require(evidence["binding_sha256"] == request["binding_sha256"], "P2_BINDING_MISMATCH")
    state, group = evidence["service"], evidence["cgroup"]
    invocation = state["InvocationID"]
    expected = request["properties"]
    require(state["Id"] == request["unit"] and state["ControlGroup"] == request["cgroup"]
            and state["LoadState"] == "loaded" and state["ActiveState"] == "active"
            and isinstance(invocation, str) and re.fullmatch(r"[0-9a-f]{32}", invocation)
            and expected["PrivateNetwork"] == "yes"
            and all(state.get(READBACK_KEYS.get(key, key)) == value for key, value in expected.items()),
            "P2_EFFECTIVE_POLICY_UNCONFIRMED")

    identity, barrier = evidence["process"], evidence["barrier"]
    pid, starttime, uid = identity["pid"], identity["starttime"], identity["uid"]
    require(type(pid) is int and pid > 1 and state["MainPID"] == str(pid)
            and type(starttime) is int and starttime > 0
            and type(uid) is int and uid > 0 and type(evidence["service_uid"]) is int and uid == evidence["service_uid"]
            and identity["cgroup"] == "0::" + request["cgroup"]
            and group["path"] == request["cgroup"] and group["exists"] is True
            and group["procs"].split() == [str(pid)] and population(group["events"]) == "1"
            and type(barrier["owner_uid"]) is int and barrier["owner_uid"] == 0
            and type(barrier["mode"]) is int and barrier["mode"] == 0o755 and barrier["released"] is False,
            "P2_PARKED_BARRIER_UNCONFIRMED")
    started, observed = evidence["started_ns"], evidence["observed_ns"]
    require(type(started) is int and type(observed) is int and 0 < started <= observed < started + window_ns,
            "P2_ADMISSION_WINDOW_UNCONFIRMED")
    return Parked(invocation, pid, starttime, started, observed)


def stopped(evidence, release, before):
    require(evidence["binding_sha256"] == release["binding_sha256"]
            and evidence["admission_sha256"] == release["admission_sha256"], "P3_BINDING_MISMATCH")
    state, event = evidence["service"], evidence["release"]
    invocation = before.invocation_id
    require(state["Id"] == release["unit"] and state["InvocationID"] == invocation
            and (state["ActiveState"], state["Result"]) in (("inactive", "success"), ("failed", "timeout"))
            and state["MainPID"] == "0" and event["InvocationID"] == invocation
            and event["fixture_sha256"] == release["fixture_sha256"]
            and event["exclusive_create"] is True and type(event["count"]) is int and event["count"] == 1,
            "P3_INVOCATION_OR_RELEASE_UNCONFIRMED")
    released, observed = event["at_ns"], evidence["observed_ns"]
    require(type(released) is int and type(observed) is int
            and before.observed_ns <= released < before.started_ns + 16_000_000_000 and released < observed,
            "P3_EVENT_ORDER_UNCONFIRMED")
    if state["Result"] == "timeout":
        runtime_ns = int(release["properties"]["RuntimeMaxSec"].removesuffix("s")) * 1_000_000_000
        require(observed >= before.started_ns + runtime_ns, "P3_MANAGER_TIMEOUT_TOO_EARLY")

    group = evidence["cgroup"]
    removed = group["exists"] is False and group["procs"] is None and group["events"] is None
    empty = (group["exists"] is True and isinstance(group["procs"], str)
             and not group["procs"].strip() and population(group["events"]) == "0")
    require(group["path"] == release["cgroup"] and (removed or empty), "P3_CGROUP_NOT_EMPTY")
    observed_pids, after = evidence["observed_processes"], evidence["terminal_processes"]
    require(isinstance(observed_pids, dict) and isinstance(after, dict)
            and str(before.pid) in observed_pids and observed_pids[str(before.pid)] == before.starttime
            and observed_pids.keys() == after.keys()
            and all(re.fullmatch(r"[1-9][0-9]*", pid) and type(start) is int and start > 0
                    and (after[pid] is None or (type(after[pid]) is int and after[pid] > 0 and after[pid] != start))
                    for pid, start in observed_pids.items()), "P3_RESIDUAL_PROCESS_OR_MISSING_IDENTITY")
    cleanup = evidence["cleanup"]
    require(isinstance(cleanup, dict) and cleanup.keys() == {"close_barrier", "stop_unit", "remove_gate"}
            and all(type(value) is int and value == 0 for value in cleanup.values()), "P3_CLEANUP_UNCONFIRMED")
    return {
        "admission_sha256": release["admission_sha256"],
        "admitted": {"contained_before_release": True, "invocation_id": invocation, "released_at_ns": released},
        "terminal": {"invocation_id": invocation, "result": state["Result"], "observed_at_ns": observed,
                     "main_pid": 0, "observed_cgroup": release["cgroup"],
                     "cgroup_population": "removed" if removed else "empty", "members": [], "survivors": []},
        "cleanup_faults": [],
    }
