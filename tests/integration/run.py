#!/usr/bin/env python3
"""Black-box conformance checks with real OpenSSH, HTTP and SQLite."""

import argparse
import fcntl
import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
OCI = "application/vnd.oci.image.manifest.v1+json"
INDEX = "application/vnd.oci.image.index.v1+json"
DOCKER_V2 = "application/vnd.docker.distribution.manifest.v2+json"
IMAGE1 = "sha256:" + "1" * 64
IMAGE2 = "sha256:" + "2" * 64
CONTROLLERS = {}


def sha(content):
    return "sha256:" + hashlib.sha256(content).hexdigest()


def version_manifest(image):
    return json.dumps({
        "schemaVersion": 2, "mediaType": OCI, "layers": [],
        "config": {"digest": image, "mediaType": "application/vnd.oci.image.config.v1+json"},
    }).encode()


def utc(value):
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


class GateContract(unittest.TestCase):
    def setUp(self):
        self.files = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.db_path = self.files / "state" / "gate.sqlite"
        self.manifest1, self.manifest2 = version_manifest(IMAGE1), version_manifest(IMAGE2)
        self.v1, self.v2 = sha(self.manifest1), sha(self.manifest2)
        self.manifests = {self.v1: (OCI, self.manifest1)}
        self.fake_state(
            images={self.v1: IMAGE1, self.v2: IMAGE2}, mutations=0, container="0" * 63 + "1",
            actual_image=IMAGE1,
        )
        self.requests = []
        test = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                test.requests.append(self.path)
                if self.path == "/healthz":
                    self.send_response(503 if test.runtime().get("unhealthy") else 200)
                    self.end_headers()
                    return
                prefix = "/v2/release-demo/manifests/"
                value = test.manifests.get(self.path.removeprefix(prefix))
                if not self.path.startswith(prefix) or value is None:
                    self.send_error(404)
                    return
                media, body = value
                self.send_response(200)
                self.send_header("Content-Type", media)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_port
        self.repository = f"127.0.0.1:{port}/release-demo"
        for folder in ("deploy", "policy", "state"):
            (self.files / "bundle" / folder).mkdir(parents=True)
        bundle = self.files / "bundle"
        for file in ("deploy/compose.yaml", "state/001_initial.sql"):
            shutil.copyfile(ROOT / file, bundle / file)
        docker = self.files / "docker-fixture"
        docker.write_text("#!" + sys.executable + "\n" + (ROOT / "tests/integration/fake_docker.py").read_text())
        docker.chmod(0o700)
        policy = json.loads((ROOT / "policy/target.json").read_bytes())
        policy.update(repository=self.repository, docker_binary=str(docker),
                      docker_host="unix:///tmp/disposable-docker.sock",
                      health_url=f"http://127.0.0.1:{port}/healthz", health_timeout_ms=400,
                      minimum_free_bytes=0)
        (bundle / "policy/target.json").write_text(json.dumps(policy))
        for name in ("approver", "other"):
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", self.files / name], check=True)
        public = (self.files / "approver.pub").read_text().split()
        (bundle / "policy/allowed_signers").write_text(
            'release-approver namespaces="lab-release-v1" ' + " ".join(public[:2]) + "\n"
        )
        self.prefix = ["--bundle", bundle, "--state-dir", self.files / "state"]
        self.gate("status", code=3, reason="state_not_initialized")
        status = self.gate("status", "--initialize", reason="status_ok")
        self.revision = status["policy_revision"]
        self.installation_id = status["installation_id"]
        expected = bytearray(b"release-gate-policy-v1\n")
        for name in ("policy/target.json", "deploy/compose.yaml", "policy/allowed_signers"):
            data = (bundle / name).read_bytes()
            for field in (name.encode(), data):
                expected.extend(len(field).to_bytes(8, "big") + field)
        self.assertEqual(self.revision, sha(expected))
        self.initial = self.identity()

    def fake_state(self, **changes):
        control = self.files / "docker.json"
        content = json.loads(control.read_text()) if control.exists() else {}
        control.write_text(json.dumps(content | changes))

    def runtime(self):
        return json.loads((self.files / "docker.json").read_text())

    def identity(self):
        state = self.runtime()
        return state["container"], state["actual_image"], state["mutations"]

    def publish_v2(self):
        self.manifests[self.v2] = OCI, self.manifest2
        self.assertEqual(len(self.manifests), 2)

    def gate(self, *args, code=0, reason, implementation=None):
        cli = CONTROLLERS[implementation or self.implementation]
        output = subprocess.run([*cli, *self.prefix, *args], capture_output=True, timeout=15)
        self.assertEqual(output.returncode, code, (output.args, output.stdout, output.stderr))
        record = json.loads(output.stdout)
        self.assertEqual(record["reason"], reason, record)
        self.assertEqual(record["receipt_version"], 1)
        return record

    def make(self, sequence=1, candidate=None, *, changes=None, inject="", key="approver",
             issued_delta=-5, expires_delta=300, namespace="lab-release-v1"):
        now = datetime.now(timezone.utc)
        data = dict(schema_version=1, request_id=str(uuid4()), sequence=sequence,
                    target="lab/release-demo", repository=self.repository, manifest_digest=candidate or self.v2,
                    platform="linux/amd64", policy_revision=self.revision,
                    issued_at=utc(now + timedelta(seconds=issued_delta)),
                    expires_at=utc(now + timedelta(seconds=expires_delta)))
        data.update(changes or {})
        path = self.files / f"{uuid4()}.json"
        path.write_text("{" + inject + json.dumps(data)[1:] + "\n")
        signature = path.with_suffix(".json.sig")
        if key:
            subprocess.run(["ssh-keygen", "-Y", "sign", "-f", self.files / key, "-n", namespace, path],
                           check=True, capture_output=True)
        return path, signature

    def reject(self, pair, reason, code=2):
        before = self.identity()
        result = self.gate("apply", *pair, code=code, reason=reason)
        self.assertEqual(self.identity(), before)
        self.assertEqual(result["stage"], "rejected" if code != 4 else "needs_reconciliation")

    def test_publisher_and_approved_rollout(self):
        self.publish_v2()
        self.assertEqual(self.identity(), self.initial)
        self.reject(self.make(key=None), "signature_unreadable")
        file, signature = self.make()
        signed = file.read_bytes()
        file.write_bytes(signed.replace(self.v2.encode(), self.v1.encode()))
        self.reject((file, signature), "bad_signature")
        self.assertEqual(self.requests, [])
        file.write_bytes(signed)
        self.gate("validate", file, signature, reason="approval_valid")
        self.assertEqual(self.identity(), self.initial)
        self.assertEqual(self.requests, [])
        observed = self.gate("apply", file, signature, reason="runtime_verified")
        self.assertEqual(observed["manifest_digest"], self.v2)
        self.assertEqual(observed["observed_image_id"], IMAGE2)
        self.assertEqual(observed["expected_image_id"], IMAGE2)
        self.assertEqual(observed["health"], "passed")
        self.assertEqual(observed["container_id"], self.identity()[0])
        self.assertNotEqual(self.identity()[0], self.initial[0])
        self.assertEqual(self.identity()[2], 1)
        self.reject((file, signature), "replayed_request")
        self.reject(self.make(), "sequence_not_increasing")
        rollback = self.gate("apply", *self.make(2, self.v1), reason="runtime_verified")
        self.assertEqual(rollback["observed_image_id"], IMAGE1)
        status = self.gate("status", reason="status_ok")
        self.assertEqual(status["high_water"], 2)
        self.assertEqual(status["installation_id"], self.installation_id)
        with sqlite3.connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT approval_sha256, signer FROM attempts WHERE sequence=1").fetchone(),
                             (sha(signed), "release-approver"))
        for other in CONTROLLERS:
            status = self.gate("status", reason="status_ok", implementation=other)
            self.assertEqual(status["installation_id"], self.installation_id)
            self.assertEqual(status["high_water"], 2)
            self.gate("validate", file, signature, code=2, reason="replayed_request", implementation=other)

    def test_shared_approval_fixtures(self):
        cases = json.loads((ROOT / "tests/contract/approval-cases.json").read_text())
        for case in cases:
            with self.subTest(case=case["name"]):
                pair = self.make(changes=case.get("set"), inject=case.get("inject", ""),
                                 issued_delta=case.get("issued_delta", -5),
                                 expires_delta=case.get("expires_delta", 300))
                self.reject(pair, case["reason"])
        self.gate("validate", *self.make(2**63 - 1, issued_delta=-60, expires_delta=1740), reason="approval_valid")
        self.assertEqual(self.requests, [])

    def test_wrong_signer_and_namespace(self):
        self.reject(self.make(key="other"), "bad_signature")
        self.reject(self.make(namespace="different"), "bad_signature")
        path, signature = self.make()
        path.write_bytes(b" " * 16385)
        self.reject((path, signature), "approval_unreadable")
        (self.files / "linked").symlink_to(path)
        self.reject((self.files / "linked", signature), "approval_unreadable")

    def test_registry_missing_hash_mismatch_and_index(self):
        self.reject(self.make(), "registry_unavailable", code=3)
        self.manifests[self.v2] = OCI, self.manifest1
        self.reject(self.make(), "manifest_digest_mismatch")
        index = json.dumps({"schemaVersion": 2, "mediaType": INDEX, "manifests": []}).encode()
        candidate = sha(index)
        self.manifests[candidate] = INDEX, index
        self.reject(self.make(candidate=candidate), "unsupported_manifest")
        duplicate = self.manifest2[:-1] + b', "annotations":{"note":"a","note":"b"}}'
        candidate = sha(duplicate)
        self.manifests[candidate] = OCI, duplicate
        self.reject(self.make(candidate=candidate), "invalid_manifest")
        self.assertEqual(self.gate("status", reason="status_ok")["high_water"], 0)

    def test_docker_v2_single_image_manifest(self):
        image = json.loads(self.manifest2)
        image["mediaType"] = DOCKER_V2
        image["config"]["mediaType"] = "application/vnd.docker.container.image.v1+json"
        raw = json.dumps(image).encode()
        candidate = sha(raw)
        self.manifests[candidate] = DOCKER_V2, raw
        self.fake_state(images={candidate: IMAGE2}, variant="v1")
        result = self.gate("apply", *self.make(candidate=candidate), reason="runtime_verified")
        self.assertEqual(result["expected_image_id"], IMAGE2)

    def test_pull_identity_and_platform(self):
        self.publish_v2()
        self.fake_state(images={self.v1: IMAGE1, self.v2: IMAGE1})
        self.reject(self.make(), "local_image_mismatch", code=3)
        self.fake_state(images={self.v1: IMAGE1, self.v2: IMAGE2}, architecture="arm64")
        self.reject(self.make(), "image_platform_mismatch", code=3)
        self.fake_state(architecture="amd64", variant="v3")
        self.reject(self.make(), "image_platform_mismatch", code=3)

    def test_expiry_is_rechecked_after_pull(self):
        self.publish_v2()
        self.fake_state(pull_delay=2.1)
        self.reject(self.make(expires_delta=2), "expired")
        self.assertEqual(self.gate("status", reason="status_ok")["high_water"], 0)

    def test_wrong_runtime_and_operator_decision(self):
        self.publish_v2()
        self.fake_state(force_image=IMAGE1)
        receipt = self.gate("apply", *self.make(), code=4, reason="runtime_image_mismatch")
        self.assertEqual(receipt["stage"], "failed")
        self.assertEqual(receipt["observed_image_id"], IMAGE1)
        self.reject(self.make(2), "reconciliation_required", code=4)
        self.gate("reconcile", code=4, reason="runtime_image_mismatch")
        self.gate("reconcile", "--acknowledge", str(uuid4()), code=2, reason="acknowledgment_mismatch")
        self.gate("reconcile", "--acknowledge", receipt["request_id"], reason="operator_acknowledged")
        self.reject(self.make(), "sequence_not_increasing")

    def test_unhealthy_runtime_then_recovery(self):
        self.publish_v2()
        self.fake_state(unhealthy=True)
        failed = self.gate("apply", *self.make(), code=4, reason="unhealthy")
        self.assertEqual(failed["health"], "failed")
        self.assertEqual(failed["observed_image_id"], IMAGE2)
        self.fake_state(unhealthy=False)
        recovered = self.gate("reconcile", reason="recovered_verified")
        self.assertEqual(recovered["health"], "passed")
        self.assertEqual(recovered["container_id"], failed["container_id"])

    def test_multiple_runtime_containers(self):
        self.publish_v2()
        self.fake_state(extra_container=True)
        self.gate("apply", *self.make(), code=4, reason="container_count")
        self.gate("reconcile", code=4, reason="container_count")

    def test_failed_compose_with_unclear_outcome(self):
        self.publish_v2()
        self.fake_state(docker_unreachable=True, compose_fails=True)
        failed = self.gate("apply", *self.make(), code=4, reason="compose_failed")
        self.assertIsNone(failed["observed_image_id"])
        self.gate("reconcile", "--acknowledge", failed["request_id"], code=4, reason="container_inspect_failed")
        self.fake_state(docker_unreachable=False)
        self.gate("reconcile", reason="recovered_verified")

    def interruption(self, exact):
        self.publish_v2()
        self.fake_state(pause=True, **({} if exact else {"force_image": IMAGE1}))
        command = [*CONTROLLERS[self.implementation], *self.prefix, "apply", *self.make()]
        proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        marker = self.files / "release-pause"
        try:
            deadline = time.monotonic() + 12
            while self.identity()[2] == 0:
                self.assertIsNone(proc.poll())
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)
            self.reject(self.make(2), "target_busy", code=3)
            self.gate("reconcile", code=3, reason="target_busy")
            status = self.gate("status", reason="status_ok")
            self.assertEqual(status["latest_receipt"]["stage"], "pending")
            self.assertEqual(status["high_water"], 1)
            proc.kill()
            proc.wait(timeout=5)
            # The detached mutating Docker client inherits the target lock.
            self.gate("reconcile", code=3, reason="target_busy")
        finally:
            marker.touch()
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=5)
        with (self.files / "state" / "target.lock").open("r") as lock:
            deadline = time.monotonic() + 5
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.02)
                else:
                    break
        if exact:
            self.gate("reconcile", reason="recovered_verified")
        else:
            self.gate("reconcile", code=4, reason="runtime_image_mismatch")
            self.reject(self.make(2), "reconciliation_required", code=4)
        self.assertEqual(self.identity()[2], 1)

    def test_interruption_after_exact_image(self):
        self.interruption(exact=True)

    def test_interruption_after_ambiguous_image(self):
        self.interruption(exact=False)


def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--python", action="store_true")
    group.add_argument("--rust", type=Path)
    group.add_argument("--both", type=Path, metavar="RUST_BINARY")
    args = parser.parse_args()
    if args.python or args.both:
        CONTROLLERS["python"] = [sys.executable, "-B", "-m", "release_gate"]
    if args.rust or args.both:
        CONTROLLERS["rust"] = [str((args.rust or args.both).resolve())]
    suite = unittest.TestSuite()
    for implementation in CONTROLLERS:
        name = implementation.title() + "Contract"
        implementation_cases = type(name, (GateContract,), {"implementation": implementation})
        suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(implementation_cases))
    return not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful()


if __name__ == "__main__":
    sys.exit(main())
