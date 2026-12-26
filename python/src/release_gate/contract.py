import hashlib
import json
import os
import re
import stat
from datetime import datetime, timezone

PRINCIPAL = "release-approver"
NAMESPACE = "lab-release-v1"
PLATFORM = "linux/amd64"
POLICY_FILES = ("policy/target.json", "deploy/compose.yaml", "policy/allowed_signers")
MAX_APPROVAL = 16384
MAX_SIGNATURE = 16384
MAX_I64 = 2**63 - 1
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
UTC = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")


class GateError(Exception):
    def __init__(self, reason, code=2):
        super().__init__(reason)
        self.reason = reason
        self.code = code


def now():
    return datetime.now(timezone.utc)


def timestamp():
    return now().strftime("%Y-%m-%dT%H:%M:%SZ")


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def is_digest(value):
    return isinstance(value, str) and DIGEST.fullmatch(value) is not None


def strict_json(data):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate object key")
            result[key] = value
        return result

    def reject_constant(value):
        raise ValueError(value)

    return json.loads(data.decode("utf-8"), object_pairs_hook=unique, parse_constant=reject_constant)


def read_regular(path, limit):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        mode = os.fstat(f.fileno())
        if not stat.S_ISREG(mode.st_mode) or mode.st_size > limit:
            raise ValueError("expected a bounded regular file")
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ValueError("file too large")
    return data


def _valid_policy(policy):
    if not isinstance(policy, dict):
        return False
    patterns = {
        "target": r"[a-z0-9-]+/[a-z0-9-]+",
        "repository": r"127\.0\.0\.1:[1-9][0-9]{0,4}/[a-z0-9]+(?:-[a-z0-9]+)*",
        "docker_binary": r"/[A-Za-z0-9_./ -]+",
        "docker_host": r"unix:///[A-Za-z0-9_./-]+",
        "project": r"[a-z0-9][a-z0-9_-]*",
        "service": r"[a-z0-9][a-z0-9_-]*",
        "health_url": r"http://127\.0\.0\.1:[1-9][0-9]{0,4}/healthz",
    }
    if set(policy) != set(patterns) | {"health_timeout_ms", "minimum_free_bytes"}:
        return False
    if any(not isinstance(policy[key], str) or not re.fullmatch(pattern, policy[key])
           for key, pattern in patterns.items()):
        return False
    health_port = policy["health_url"].removeprefix("http://").split(":")[1].split("/")[0]
    registry_port = policy["repository"].split(":")[1].split("/")[0]
    timeout = policy["health_timeout_ms"]
    free = policy["minimum_free_bytes"]
    return (int(health_port) <= 65535 and int(registry_port) <= 65535
            and type(timeout) is int and 50 <= timeout <= 60000
            and type(free) is int and 0 <= free <= MAX_I64
            and "REPLACE_WITH_WORKER_UID" not in policy["docker_host"])


def load_bundle(root):
    try:
        files = {name: read_regular(root / name, 65536) for name in POLICY_FILES}
        policy = strict_json(files[POLICY_FILES[0]])
        if not _valid_policy(policy) or not all(files.values()):
            raise ValueError("invalid policy")
    except (OSError, ValueError, RecursionError) as error:
        raise GateError("policy_unavailable", 3) from error
    framed = bytearray(b"release-gate-policy-v1\n")
    for name, data in files.items():
        encoded = name.encode("ascii")
        framed.extend(len(encoded).to_bytes(8, "big") + encoded)
        framed.extend(len(data).to_bytes(8, "big") + data)
    return policy, digest(framed), files


def parse_utc(value):
    if not UTC.fullmatch(value):
        raise ValueError("expected UTC seconds")
    parsed = datetime.fromisoformat(value)
    if parsed.year < 1970:
        raise ValueError("pre-epoch timestamp")
    return parsed


def parse_approval(raw):
    strings = {
        "request_id", "target", "repository", "manifest_digest", "platform",
        "issued_at", "expires_at", "policy_revision",
    }
    try:
        data = strict_json(raw)
        if not isinstance(data, dict) or set(data) != strings | {"schema_version", "sequence"}:
            raise ValueError("invalid keys")
        if any(not isinstance(data[key], str) or any(0xD800 <= ord(c) <= 0xDFFF for c in data[key])
               for key in strings):
            raise ValueError("invalid string")
        if type(data["schema_version"]) is not int or type(data["sequence"]) is not int:
            raise ValueError("invalid integer")
        if not -MAX_I64 - 1 <= data["schema_version"] <= MAX_I64:
            raise ValueError("invalid schema version integer")
        if not 0 < data["sequence"] <= MAX_I64:
            raise ValueError("invalid sequence")
        if not UUID.fullmatch(data["request_id"]) or data["request_id"] == "00000000-0000-0000-0000-000000000000":
            raise ValueError("invalid request UUID")
        if not data["target"] or not data["repository"]:
            raise ValueError("empty destination")
        if not is_digest(data["manifest_digest"]) or not is_digest(data["policy_revision"]):
            raise ValueError("invalid digest")
        issued = parse_utc(data["issued_at"])
        expires = parse_utc(data["expires_at"])
    except (ValueError, RecursionError) as error:
        raise GateError("invalid_approval") from error
    if data["schema_version"] != 1:
        raise GateError("unsupported_schema")
    return data, issued, expires


def check_time(issued, expires):
    if not 0 < (expires - issued).total_seconds() <= 1800:
        raise GateError("invalid_lifetime")
    current = now()
    if current < issued:
        raise GateError("not_yet_valid")
    if current >= expires:
        raise GateError("expired")
