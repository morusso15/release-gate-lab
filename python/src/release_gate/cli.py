import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from .contract import (
    MAX_APPROVAL, MAX_SIGNATURE, NAMESPACE, POLICY_FILES, PRINCIPAL, GateError,
    check_time, digest, load_bundle, parse_approval, read_regular, timestamp,
)
from .runtime import Docker, manifest, run
from .store import Store, locked, prepare


def arguments():
    parser = argparse.ArgumentParser(prog="release-gate", allow_abbrev=False)
    parser.add_argument("--bundle", required=True, type=Path)
    parser.add_argument("--state-dir", required=True, type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    status = commands.add_parser("status", allow_abbrev=False)
    status.add_argument("--initialize", action="store_true")
    for name in ("validate", "apply"):
        command = commands.add_parser(name, allow_abbrev=False)
        command.add_argument("approval", type=Path)
        command.add_argument("signature", type=Path)
    reconcile = commands.add_parser("reconcile", allow_abbrev=False)
    reconcile.add_argument("--acknowledge", metavar="REQUEST_ID")
    return parser.parse_args()


def receipt(command):
    return dict(
        receipt_version=1, command=command, timestamp=timestamp(), stage="rejected",
        reason="state_unavailable", request_id=None, target=None, policy_revision=None, manifest_digest=None,
        expected_image_id=None, observed_image_id=None, container_id=None,
        health="not_checked", timings_ms={},
    )


def update(record, stage, reason):
    record.update(timestamp=timestamp(), stage=stage, reason=reason)


@contextmanager
def measure(record, name):
    start = time.monotonic_ns()
    try:
        yield
    finally:
        record["timings_ms"][name] = (time.monotonic_ns() - start) // 1000 / 1000


def authenticate(args, job, policy, revision, record):
    with measure(record, "signature"):
        try:
            raw = read_regular(args.approval, MAX_APPROVAL)
        except (OSError, ValueError) as error:
            raise GateError("approval_unreadable") from error
        try:
            signature = read_regular(args.signature, MAX_SIGNATURE)
        except (OSError, ValueError) as error:
            raise GateError("signature_unreadable") from error
        signature_path = job / "approval.sig"
        signature_path.write_bytes(signature)
        try:
            code, _ = run(["ssh-keygen", "-Y", "verify", "-f", str(job / "allowed_signers"),
                           "-I", PRINCIPAL, "-n", NAMESPACE, "-s", str(signature_path)],
                          timeout=5, stdin=raw)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise GateError("signature_verifier_failed", 3) from error
        if code:
            raise GateError("bad_signature")
    with measure(record, "policy"):
        request, issued, expires = parse_approval(raw)
        record.update(request_id=request["request_id"], manifest_digest=request["manifest_digest"])
        checks = (
            (request["target"] == policy["target"], "wrong_target"),
            (request["repository"] == policy["repository"], "wrong_repository"),
            (request["platform"] == "linux/amd64", "wrong_platform"),
            (request["policy_revision"] == revision, "policy_revision_mismatch"),
        )
        for allowed, reason in checks:
            if not allowed:
                raise GateError(reason)
        check_time(issued, expires)
        approval_hash = digest(raw)
    return request, issued, expires, approval_hash


def seen(record, observation):
    record.update(observed_image_id=observation.image, container_id=observation.container,
                  health=observation.health)


def finish(store, record, resolved):
    start = time.monotonic_ns()
    store.finish(record, resolved)
    record["timings_ms"]["receipt_commit"] = (time.monotonic_ns() - start) // 1000 / 1000


def apply(args, policy, revision, store, job, record, lock_fd):
    request, issued, expires, approval_hash = authenticate(args, job, policy, revision, record)
    store.preflight(request)
    if shutil.disk_usage(args.state_dir).free < policy["minimum_free_bytes"]:
        raise GateError("insufficient_storage", 3)
    reference = policy["repository"] + "@" + request["manifest_digest"]
    docker = Docker(policy, job)
    with measure(record, "resolve"):
        expected = manifest(policy, request["manifest_digest"])
        record["expected_image_id"] = expected
        docker.stage(reference, expected)
        docker.render(reference)
    with store.write():
        store.preflight(request)
        check_time(issued, expires)
        update(record, "pending", "apply_pending")
        store.consume(request, record, approval_hash, PRINCIPAL)
    try:
        check_time(issued, expires)
    except GateError as error:
        update(record, "rejected", error.reason)
        finish(store, record, True)
        return error.code
    try:
        with measure(record, "docker_apply"):
            docker.apply(reference, lock_fd)
    except GateError:
        with measure(record, "runtime_check"):
            seen(record, docker.inspect())
        update(record, "needs_reconciliation", "compose_failed")
        finish(store, record, False)
        return 4
    with measure(record, "runtime_check"):
        observation = docker.observe(expected)
    seen(record, observation)
    verified = observation.reason == "runtime_verified"
    update(record, "verified" if verified else "failed", observation.reason)
    finish(store, record, verified)
    return 0 if verified else 4


def reconcile(args, store, docker, record):
    pending = store.unresolved()
    acknowledge = args.acknowledge
    if acknowledge is not None and (pending is None or pending["request_id"] != acknowledge):
        raise GateError("acknowledgment_mismatch")
    item = pending or store.last_verified()
    if not item:
        update(record, None, "no_previous_release")
        return 0
    record.update(request_id=item["request_id"], manifest_digest=item["manifest_digest"],
                  expected_image_id=item["expected_image_id"])
    with measure(record, "runtime_check"):
        observation = docker.observe(item["expected_image_id"])
    seen(record, observation)
    if observation.reason == "runtime_verified":
        update(record, "verified", "recovered_verified" if pending else "runtime_verified")
        if pending:
            finish(store, record, True)
        else:
            store.event(record)
        return 0
    if acknowledge is not None and observation.reason != "container_inspect_failed":
        update(record, "failed", "operator_acknowledged")
        record["observed_reason"] = observation.reason
        finish(store, record, True)
        return 0
    update(record, "needs_reconciliation", observation.reason)
    if pending:
        finish(store, record, False)
    else:
        # Preserve the verified history and guard future applies on observed drift.
        with store.write():
            store.db.execute("UPDATE attempts SET resolved = 0 WHERE request_id = ?", (item["request_id"],))
            store.event(record)
    return 4


def execute(args, record):
    policy, revision, files = load_bundle(args.bundle)
    record["target"] = policy["target"]
    record["policy_revision"] = revision
    initialize = getattr(args, "initialize", False)
    if initialize:
        prepare(args.state_dir)
    elif not args.state_dir.exists():
        raise GateError("state_not_initialized", 3)
    else:
        prepare(args.state_dir)
    mutating = initialize or args.command in ("apply", "reconcile")
    if mutating:
        with locked(args.state_dir) as lock_fd:
            return process(args, record, policy, revision, files, initialize, lock_fd)
    return process(args, record, policy, revision, files, initialize, None)


def process(args, record, policy, revision, files, initialize, lock_fd):
    store = Store(args.state_dir, initialize)
    try:
        migration = read_regular(args.bundle / "state/001_initial.sql", 65536).decode("utf-8") if initialize else None
        store.open_for(policy["target"], migration)
        if args.command == "status":
            record.update(store.status(), sqlite_version=sqlite3.sqlite_version)
            update(record, None, "status_ok")
            return 0
        with tempfile.TemporaryDirectory(prefix="job-", dir=args.state_dir) as folder:
            job = Path(folder)
            (job / "compose.yaml").write_bytes(files[POLICY_FILES[1]])
            (job / "allowed_signers").write_bytes(files[POLICY_FILES[2]])
            try:
                if args.command == "reconcile":
                    return reconcile(args, store, Docker(policy, job), record)
                if args.command == "apply":
                    return apply(args, policy, revision, store, job, record, lock_fd)
                request, _, _, _ = authenticate(args, job, policy, revision, record)
                store.preflight(request)
                update(record, None, "approval_valid")
                return 0
            except GateError as error:
                update(record, "needs_reconciliation" if error.code == 4 else "rejected", error.reason)
                if args.command in ("apply", "reconcile"):
                    store.event(record)
                return error.code
            except (OSError, sqlite3.Error, ValueError) as error:
                if record["stage"] in ("pending", "failed", "verified", "needs_reconciliation"):
                    update(record, "needs_reconciliation", "completion_unrecorded")
                    return 4
                raise GateError("state_unavailable", 3) from error
    finally:
        store.db.close()


def main():
    os.umask(0o077)
    args = arguments()
    args.bundle = args.bundle.absolute()
    args.state_dir = args.state_dir.absolute()
    record = receipt(args.command)
    try:
        code = execute(args, record)
    except GateError as error:
        update(record, "needs_reconciliation" if error.code == 4 else "rejected", error.reason)
        code = error.code
    except (OSError, sqlite3.Error, ValueError):
        update(record, "rejected", "state_unavailable")
        code = 3
    print(json.dumps(record, separators=(",", ":")))
    return code
