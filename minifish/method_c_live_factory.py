"""One fixed HTTPS read and isolated title extraction on a systemd runner."""

from hashlib import sha256
from html.parser import HTMLParser
from http.client import HTTPSConnection
import json
import os
from pathlib import Path
import pwd
import re
import ssl
import subprocess
import sys
import time
from uuid import uuid4


URL = "https://example.com/"
MAX_BYTES = 64 * 1024
PYTHON = "/usr/bin/python3"
CONTROL = "/usr/bin/systemctl"
CGROUP_ROOT = Path("/sys/fs/cgroup")
PROPERTIES = {
    "Type": "exec", "User": "nobody", "Group": "nogroup", "Restart": "no",
    "RuntimeMaxSec": "30s", "TimeoutStartSec": "5s", "TimeoutStopSec": "3s",
    "KillMode": "control-group", "SendSIGKILL": "yes", "Delegate": "no",
    "ProtectControlGroups": "yes", "PrivateNetwork": "yes", "NoNewPrivileges": "yes",
    "ProtectSystem": "strict", "ProtectHome": "yes", "PrivateTmp": "yes",
    "RestrictNamespaces": "yes", "TasksMax": "1", "UMask": "0077", "RemainAfterExit": "yes",
}
READBACK_KEYS = {key: key.replace("Sec", "USec") for key in ("RuntimeMaxSec", "TimeoutStartSec", "TimeoutStopSec")}


class FactoryHold(RuntimeError):
    """The outer monitor could not establish a safe, verified completion."""


def _require(condition, code):
    if not condition:
        raise FactoryHold(code)


def _fetch():
    connection = HTTPSConnection("example.com", timeout=5, context=ssl.create_default_context())
    try:
        connection.request("GET", "/", headers={"Accept": "text/html", "Accept-Encoding": "identity",
                                               "Connection": "close", "User-Agent": "MiniFish/2 title read"})
        response = connection.getresponse()
        _require(response.status == 200 and response.headers.get_content_type() == "text/html"
                 and response.headers.get_content_charset() in (None, "utf-8", "us-ascii")
                 and response.getheader("Content-Encoding") in (None, "identity"), "ORIGIN_RESPONSE_INVALID")
        body = response.read(MAX_BYTES + 1)
        _require(0 < len(body) <= MAX_BYTES, "ORIGIN_BODY_SIZE_INVALID")
        declared = response.getheader("Content-Length")
        _require(declared is None or (declared.isascii() and declared.isdecimal() and int(declared) == len(body)),
                 "ORIGIN_BODY_INCOMPLETE")
        return body
    finally:
        connection.close()


class _Titles(HTMLParser):
    def __init__(self):
        super().__init__()
        self.values = []
        self.in_title = False

    def handle_starttag(self, tag, _attributes):
        if tag == "title":
            _require(not self.in_title, "HTML_TITLE_INVALID")
            self.in_title = True
            self.values.append("")
        elif self.in_title:
            raise FactoryHold("HTML_TITLE_INVALID")

    def handle_endtag(self, tag):
        if tag == "title":
            _require(self.in_title, "HTML_TITLE_INVALID")
            self.in_title = False

    def handle_data(self, data):
        if self.in_title:
            self.values[-1] += data


def _title(body):
    parser = _Titles()
    parser.feed(body.decode("utf-8", errors="strict"))
    parser.close()
    _require(not parser.in_title and len(parser.values) == 1, "HTML_TITLE_INVALID")
    title = " ".join(parser.values[0].split())
    _require(title == "Example Domain", "HTML_TITLE_UNEXPECTED")
    return title


def _worker(directory):
    marker = directory / "release"
    while not marker.is_file():
        time.sleep(0.05)
    body = (directory / "origin.html").read_bytes()
    _require(0 < len(body) <= MAX_BYTES, "WORKER_BODY_SIZE_INVALID")
    print(json.dumps({"title": _title(body), "source_sha256": sha256(body).hexdigest()}), flush=True)


def _root(*argv, input_bytes=None, timeout=5, check=True):
    return subprocess.run(["/usr/bin/sudo", "-n", "--", *map(str, argv)], input=input_bytes, check=check,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
                          env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"})


def _manager(unit):
    fields = ["LoadState", "ActiveState", "SubState", "Result", "InvocationID", "ControlGroup", "MainPID",
              "ExecMainPID", "ExecMainStatus", "ReadWritePaths", *[READBACK_KEYS.get(key, key) for key in PROPERTIES]]
    result = _root(CONTROL, "show", "--no-pager", "--property=" + ",".join(fields), unit, check=False)
    values = dict(line.split("=", 1) for line in result.stdout.decode("utf-8").splitlines() if "=" in line)
    _require(bool(values.get("LoadState")) and (result.returncode == 0 or values["LoadState"] == "not-found"),
             "MANAGER_READBACK_INVALID")
    return values


def _kernel_population(path):
    try:
        events = (path / "cgroup.events").read_text().splitlines()
        members = sorted(int(pid) for pid in (path / "cgroup.procs").read_text().split())
    except FileNotFoundError:
        _require(not path.exists(), "CGROUP_STATE_INCOMPLETE")
        return "removed", []
    values = [line.split() for line in events if line.startswith("populated ")]
    _require(values in ([["populated", "0"]], [["populated", "1"]]), "CGROUP_STATE_INVALID")
    return ("empty" if values == [["populated", "0"]] else "populated"), members


def _process_start(pid):
    try:
        fields = (Path("/proc") / str(pid) / "stat").read_text().rsplit(") ", 1)[1].split()
    except FileNotFoundError:
        return None
    return int(fields[19])


def _put(path, body, mode):
    _root("/usr/bin/tee", path, input_bytes=body)
    _root("/usr/bin/chmod", mode, path)


def preflight(run_id: int, work_dir: Path) -> dict:
    """Check the runner's monitor capabilities without claiming or starting work."""
    _require(type(run_id) is int and 0 < run_id < 10**20, "FACTORY_RUN_INVALID")
    work_dir = work_dir.resolve(strict=True)
    uid = os.geteuid()
    _require(work_dir.is_dir() and uid > 0 and Path("/proc/1/comm").read_text().strip() == "systemd"
             and "pids" in (CGROUP_ROOT / "cgroup.controllers").read_text().split()
             and not (os.statvfs(CGROUP_ROOT).f_flag & os.ST_RDONLY), "FACTORY_SYSTEMD_P1_HOLD")
    _require(_root("/usr/bin/id", "-u").stdout.strip() == b"0", "FACTORY_ROOT_PROBE_FAILED")
    _require(_manager("system.slice")["LoadState"] == "loaded", "FACTORY_SYSTEM_SLICE_UNAVAILABLE")
    return {"runner_uid": uid, "pid1": "systemd", "cgroup_v2": True, "pids_controller": True, "system_slice": "loaded"}


def execute(run_id: int, work_dir: Path, *, broker_fetch=None) -> dict:
    """Return the verified title and outer STOP evidence after one live read."""
    p1 = preflight(run_id, work_dir)
    work_dir = work_dir.resolve(strict=True)
    stem = f"mf2-live-{run_id}-{uuid4().hex[:12]}"
    unit, directory = stem + ".service", Path("/run") / stem
    group = "/system.slice/" + unit
    cg_path = CGROUP_ROOT / group.lstrip("/")
    script = directory / "worker.py"
    source = directory / "origin.html"
    marker = directory / "release"
    output = directory / "result.json"
    _require(_manager(unit)["LoadState"] == "not-found" and not cg_path.exists(), "FACTORY_UNIT_EXISTS")

    started = False
    created = False
    cleanup_faults = []
    result = None
    worker_identity = None
    try:
        _root("/usr/bin/mkdir", "-m", "0755", "--", directory)
        created = True
        _require(directory.stat().st_uid == 0 and (directory.stat().st_mode & 0o777) == 0o755,
                 "FACTORY_DIRECTORY_UNSAFE")
        _put(script, Path(__file__).read_bytes(), "0444")
        _put(output, b"", "0600")
        start = time.monotonic()
        started = True
        _root("/usr/bin/systemd-run", "--quiet", "--unit=" + unit, "--slice=system.slice",
              *[f"--property={key}={value}" for key, value in PROPERTIES.items()],
              "--property=StandardOutput=file:" + str(output), "--property=StandardError=null",
              "--property=ReadWritePaths=" + str(output),
              PYTHON, "-I", "-S", "-B", script, "--worker", directory)
        parked = _manager(unit)
        _require(parked.get("ActiveState") == "active" and parked.get("SubState") == "running"
                 and parked.get("ControlGroup") == group
                 and all(parked.get(READBACK_KEYS.get(key, key)) == value for key, value in PROPERTIES.items())
                 and parked.get("ReadWritePaths") == str(output)
                 and bool(re.fullmatch(r"[a-f0-9]{32}", parked.get("InvocationID", ""))), "FACTORY_SYSTEMD_P2_HOLD")
        pid = int(parked.get("MainPID", "0"))
        _require(pid > 1 and not marker.exists(), "FACTORY_BARRIER_INVALID")
        proc = Path("/proc") / str(pid)
        started_at_ticks = _process_start(pid)
        worker_identity = pid, started_at_ticks
        _require(started_at_ticks is not None and _kernel_population(cg_path) == ("populated", [pid])
                 and (cg_path / "pids.max").read_text().strip() == "1"
                 and (proc / "cgroup").read_text().strip() == "0::" + group
                 and proc.stat().st_uid == pwd.getpwnam("nobody").pw_uid > 0,
                 "FACTORY_PROCESS_IDENTITY_INVALID")

        # No ambient credentials, redirects, proxy, subprocess tree or retries reach the fixed origin.
        if broker_fetch is None:
            try:
                broker = subprocess.run([PYTHON, "-I", "-S", "-B", str(Path(__file__).resolve()), "--fetch"],
                                        cwd=work_dir, env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"},
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=8, check=True)
            except subprocess.TimeoutExpired as err:
                raise FactoryHold("FACTORY_BROKER_TIMEOUT") from err
            except (OSError, subprocess.SubprocessError) as err:
                raise FactoryHold("FACTORY_BROKER_HOLD") from err
            body = broker.stdout
        else:
            body = broker_fetch()
        _require(isinstance(body, bytes) and 0 < len(body) <= MAX_BYTES, "BROKER_BODY_SIZE_INVALID")
        expected = {"title": _title(body), "source_sha256": sha256(body).hexdigest()}
        _put(source, body, "0444")
        invocation = parked["InvocationID"]
        latest = _manager(unit)
        _require(time.monotonic() - start < 19 and latest.get("InvocationID") == invocation
                 and latest.get("MainPID") == str(pid) and _process_start(pid) == started_at_ticks
                 and (cg_path / "pids.max").read_text().strip() == "1"
                 and _kernel_population(cg_path) == ("populated", [pid]), "FACTORY_BARRIER_STALE")
        released_at_ns = time.monotonic_ns()
        _root(PYTHON, "-I", "-S", "-B", "-c",
              "import os,sys; os.close(os.open(sys.argv[1],os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o444))", marker)

        deadline = start + 28
        while True:
            terminal = _manager(unit)
            _require(terminal.get("InvocationID") == invocation, "FACTORY_INVOCATION_CHANGED")
            if terminal.get("ActiveState") == "active" and terminal.get("SubState") == "exited":
                break
            _require(terminal.get("ActiveState") in ("active", "activating") and time.monotonic() < deadline,
                     "FACTORY_WORKER_DID_NOT_COMPLETE")
            time.sleep(0.1)
        observed_at_ns = time.monotonic_ns()
        _require(terminal.get("Result") == "success" and terminal.get("MainPID") == "0"
                 and terminal.get("ExecMainStatus") == "0"
                 and terminal.get("ExecMainPID") == str(pid), "FACTORY_WORKER_RESULT_INVALID")
        _require(output.stat().st_uid == 0 and output.stat().st_size <= 4096, "FACTORY_RESULT_FILE_INVALID")
        reported = json.loads(_root("/usr/bin/cat", output).stdout)
        _require(reported == expected and observed_at_ns > released_at_ns, "FACTORY_INDEPENDENT_RESULT_MISMATCH")
        result = {**expected, "url": URL, "web_fetches": int(broker_fetch is None), "stop": {
            "invocation_id": invocation, "unit": unit, "cgroup": group, "parked": parked,
            "terminal": terminal, "released_at_ns": released_at_ns, "observed_at_ns": observed_at_ns,
            "worker_pid": pid, "worker_start_ticks": started_at_ticks, "pids_max": 1, "preflight": p1,
        }}
    except (OSError, ValueError, subprocess.SubprocessError) as err:
        raise FactoryHold("FACTORY_HOST_IO_HOLD") from err
    finally:
        if started:
            try:
                _root(CONTROL, "stop", unit, timeout=6)
                stopped = _manager(unit)
                population, members = _kernel_population(cg_path)
                _require(population in ("empty", "removed") and not members
                         and stopped.get("ActiveState") == "inactive" and stopped.get("MainPID") in (None, "0"),
                         "FACTORY_CGROUP_NOT_EMPTY")
                survivors = []
                if worker_identity is not None:
                    observed_pid, start_ticks = worker_identity
                    if start_ticks is not None and _process_start(observed_pid) == start_ticks:
                        survivors.append(observed_pid)
                _require(not survivors, "FACTORY_WORKER_SURVIVED")
                if result is not None:
                    result["stop"].update(stopped=stopped, cgroup_population=population, members=members,
                                          survivors=survivors, cleanup_faults=cleanup_faults)
            except (FactoryHold, OSError, ValueError, subprocess.SubprocessError):
                cleanup_faults.append("unit_stop_unverified")
        if created and not cleanup_faults:
            try:
                _root("/usr/bin/rm", "-f", "--", script, source, marker, output)
                _root("/usr/bin/rmdir", "--", directory)
                _require(not directory.exists(), "FACTORY_DIRECTORY_REMAINS")
            except (FactoryHold, OSError, subprocess.SubprocessError):
                cleanup_faults.append("work_directory_cleanup_unverified")
        if cleanup_faults:
            raise FactoryHold("FACTORY_CLEANUP_HOLD:" + ",".join(cleanup_faults)) from None
    return result


if __name__ == "__main__":
    if sys.argv[1:] == ["--fetch"]:
        sys.stdout.buffer.write(_fetch())
    elif len(sys.argv) == 3 and sys.argv[1] == "--worker":
        _worker(Path(sys.argv[2]))
    else:
        raise SystemExit(2)
