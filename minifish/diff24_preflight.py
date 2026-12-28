"""Run the privately supplied Diff24 Equipment original; advisory, never authority."""
import base64
import binascii
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory


ARCHIVE_SHA256 = "49e82de1a97033f8de0b0e989990d6432e816d0d6e0361a9acd9ed4f3a27fae4"
ARCHIVE_SIZE = 24620
SECRET_NAME = "MF2_DIFF24_EQUIPMENT_B64"
ENTRYPOINT = (
    "import sys; sys.path.insert(0,sys.argv[1]); "
    "import equipment; sys.exit(equipment.main())"
)


def load_archive(encoded):
    """Decode only the pinned private original; do not log the secret."""
    if not isinstance(encoded, str) or len(encoded) != 4 * ((ARCHIVE_SIZE + 2) // 3):
        raise ValueError("DIFF24_ARCHIVE_UNAVAILABLE")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise ValueError("DIFF24_ARCHIVE_UNAVAILABLE") from None
    if len(raw) != ARCHIVE_SIZE or sha256(raw).hexdigest() != ARCHIVE_SHA256:
        raise ValueError("DIFF24_ARCHIVE_MISMATCH")
    return raw


def pairs(items):
    obj = {}
    for key, value in items:
        if key in obj:
            raise ValueError("DIFF24_OUTPUT_INVALID")
        obj[key] = value
    return obj


def check_before(archive, *, goal_match, permission, ready):
    """Return a small receipt only when the original approves candidacy.

    The caller establishes purpose, permission, readiness and single-attempt
    admission independently. This device cannot grant authorization.
    """
    if not isinstance(archive, bytes) or len(archive) != ARCHIVE_SIZE:
        raise ValueError("DIFF24_ARCHIVE_UNAVAILABLE")
    if sha256(archive).hexdigest() != ARCHIVE_SHA256:
        raise ValueError("DIFF24_ARCHIVE_MISMATCH")
    if any(x is not None and type(x) is not bool for x in (goal_match, permission, ready)):
        raise ValueError("DIFF24_INPUT_INVALID")
    # Method C permits only a new, single-attempt logical job; retry policy is
    # enforced independently by the existing create-only claim.
    payload = {"mode": "before", "goal_match": goal_match, "permission": permission,
               "ready": ready, "failure_history": []}
    wire = json.dumps(payload, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), allow_nan=False).encode()
    try:
        with TemporaryDirectory(prefix="mf2-diff24-") as directory:
            path = Path(directory) / "equipment.zip"
            path.write_bytes(archive)
            path.chmod(0o600)
            completed = subprocess.run(
                [sys.executable, "-I", "-B", "-c", ENTRYPOINT, str(path)],
                input=wire, cwd=directory, capture_output=True, timeout=5,
                env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
            )
        if completed.returncode != 0 or not 0 < len(completed.stdout) <= 16384:
            raise ValueError("DIFF24_EXECUTION_FAILED")
        result = json.loads(completed.stdout, object_pairs_hook=pairs)
    except (OSError, subprocess.SubprocessError, UnicodeError, json.JSONDecodeError):
        raise ValueError("DIFF24_EXECUTION_FAILED") from None
    if not isinstance(result, dict):
        raise ValueError("DIFF24_OUTPUT_INVALID")
    expected = sha256(wire).hexdigest()
    if not (result.get("schema") == "diff24.equipment/0.1" and result.get("mode") == "before"
            and result.get("execution_authorized") is False
            and type(result.get("external_writes")) is int and result["external_writes"] == 0
            and result.get("input_sha256") == expected):
        raise ValueError("DIFF24_OUTPUT_INVALID")
    if (goal_match is not True or permission is not True or ready is not True
            or result.get("status") != "CANDIDATE"
            or result.get("next_action") != "EXECUTE_CANDIDATE"):
        raise ValueError("DIFF24_NOT_CANDIDATE")
    return {"schema": result["schema"], "mode": "before", "status": result["status"],
            "next_action": result["next_action"], "input_sha256": expected,
            "archive_sha256": ARCHIVE_SHA256, "execution_authorized": False,
            "external_writes": 0}
