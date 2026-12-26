#!/usr/bin/env python3
"""Run matched trials on a confirmed disposable Debian amd64 VM."""

import argparse
import json
import math
import os
import platform
import random
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from manifest_evidence import evidence

SHARED = ("policy/target.json", "deploy/compose.yaml", "state/001_initial.sql")
PROJECT = "releasebench"


def command(argv, *, timeout=30, env=None):
    return subprocess.run(argv, capture_output=True, check=True, timeout=timeout, env=env).stdout.decode().strip()


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n")


class Benchmark:
    def __init__(self, args, temp):
        self.args, self.temp = args, temp
        self.bundle = temp / "bundle"
        for file in SHARED:
            destination = self.bundle / file
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(args.bundle / file, destination)
        self.policy = json.loads((self.bundle / SHARED[0]).read_text())
        self.policy.update(target="lab/release-bench", project=PROJECT,
                           health_url="http://127.0.0.1:28080/healthz")
        if not self.policy["docker_host"].startswith("unix:///run/user/"):
            raise RuntimeError("expected an explicit rootless Docker socket")
        write_json(self.bundle / SHARED[0], self.policy)
        template = self.bundle / SHARED[1]
        source = template.read_text()
        if source.count("127.0.0.1:18080:8080") != 1:
            raise RuntimeError("expected the release demo port in the base template")
        template.write_text(source.replace("127.0.0.1:18080:8080", "127.0.0.1:28080:8080"))
        self.key = temp / "bench-key"
        command(["ssh-keygen", "-t", "ed25519", "-N", "", "-f", self.key])
        public = self.key.with_suffix(".pub").read_text().split()[:2]
        (self.bundle / "policy/allowed_signers").write_text(
            'release-approver namespaces="lab-release-v1" ' + " ".join(public) + "\n"
        )
        self.repository = self.policy["repository"]
        address, repo = self.repository.split("/")
        port = int(address.split(":")[1])
        self.v1, self.v2 = [evidence(port, digest, repo)[0] for digest in (args.v1, args.v2)]
        if (self.v1["manifest_digest"] == self.v2["manifest_digest"]
                or self.v1["expected_image_id"] == self.v2["expected_image_id"]):
            raise RuntimeError("choose distinct v1 and v2 fixture manifests")
        self.env = os.environ | {"PYTHONPATH": str(ROOT / "python/src")}
        self.controllers = {
            "python": [sys.executable, "-B", "-m", "release_gate"],
            "rust": [str(args.rust)],
        }
        self.rng = random.Random(args.seed)
        self.raw = args.output / "trials.jsonl"
        self.results = []

    def docker(self, *args):
        return command([self.policy["docker_binary"], "--host", self.policy["docker_host"], *args])

    def containers(self):
        return self.docker("container", "ls", "-aq", "--no-trunc", "--filter",
                           f"label=com.docker.compose.project={PROJECT}").splitlines()

    def identity(self):
        ids = self.containers()
        if len(ids) != 1:
            raise RuntimeError("expected exactly one disposable benchmark container")
        return self.docker("container", "inspect", "--format", "{{.Id}} {{.Image}} {{.State.Running}}", ids[0])

    def invoke(self, implementation, state, *args):
        argv = [*self.controllers[implementation], "--bundle", self.bundle, "--state-dir", state, *args]
        start = time.monotonic_ns()
        result = subprocess.run(argv, env=self.env, capture_output=True, timeout=255)
        duration = (time.monotonic_ns() - start) / 1e6
        try:
            receipt = json.loads(result.stdout)
        except (ValueError, UnicodeError):
            receipt = {"reason": "invalid_receipt"}
        return dict(exit_code=result.returncode, elapsed_ms=duration, receipt=receipt)

    def approve(self, folder, seq, candidate, revision):
        approval = folder / f"approval-{seq}.json"
        now = datetime.now(timezone.utc)
        write_json(approval, {
            "schema_version": 1, "request_id": str(uuid4()), "target": self.policy["target"],
            "repository": self.repository, "manifest_digest": candidate["manifest_digest"],
            "platform": "linux/amd64", "sequence": seq, "policy_revision": revision,
            "issued_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "expires_at": (now + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        })
        command(["ssh-keygen", "-Y", "sign", "-f", self.key, "-n", "lab-release-v1", approval])
        return approval, approval.with_suffix(".json.sig")

    def baseline(self, folder):
        state = folder / "state"
        result = self.invoke("python", state, "status", "--initialize")
        if result["exit_code"] != 0:
            raise RuntimeError(f"initialize failed: {result['receipt']['reason']}")
        revision = result["receipt"]["policy_revision"]
        v1 = self.approve(folder, 1, self.v1, revision)
        applied = self.invoke("python", state, "apply", *v1)
        actual = applied["receipt"]
        if (applied["exit_code"] != 0 or actual["reason"] != "runtime_verified"
                or actual["observed_image_id"] != self.v1["expected_image_id"]):
            raise RuntimeError(f"baseline failed: {actual['reason']}")
        if self.identity() != f"{actual['container_id']} {self.v1['expected_image_id']} true":
            raise RuntimeError("baseline identity did not match the receipt")
        return state, v1, self.approve(folder, 2, self.v2, revision), revision

    def save(self, row):
        self.results.append(row)
        with self.raw.open("a") as file:
            file.write(json.dumps(row, separators=(",", ":")) + "\n")

    def pair(self, scenario, index, work):
        order = list(self.controllers)
        self.rng.shuffle(order)
        for position, implementation in enumerate(order):
            row = dict(scenario=scenario, pair=index, position=position, implementation=implementation)
            try:
                row.update(work(implementation))
            except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                row.update(correct=False, setup_or_capture_failure=type(error).__name__)
                if isinstance(error, RuntimeError):
                    row["failure_reason"] = str(error)
            self.save(row)
        if any(not row["correct"] for row in self.results[-2:]):
            raise RuntimeError(f"{scenario} pair {index} failed. Inspect trials.jsonl before retrying.")

    def execute(self):
        security = json.loads(self.docker("info", "--format", "{{json .SecurityOptions}}"))
        if "name=rootless" not in security or self.containers():
            raise RuntimeError("use a rootless daemon with a fresh releasebench project")
        for artifact in (self.v1, self.v2):
            reference = f"{self.repository}@{artifact['manifest_digest']}"
            self.docker("image", "pull", "--platform", "linux/amd64", reference)
        folder = self.temp / "readonly"
        folder.mkdir()
        state, v1, v2, revision = self.baseline(folder)
        invalid = folder / "altered.json"
        invalid.write_bytes(v2[0].read_bytes() + b"\n")
        write_json(self.args.output / "environment.json", {
            "platform": platform.uname()._asdict(), "vm_details": self.args.vm_details,
            "start_load": os.getloadavg(), "python": sys.version, "rust_release_toolchain": self.args.rust_toolchain,
            "sqlite": {impl: self.invoke(impl, state, "status")["receipt"].get("sqlite_version")
                       for impl in self.controllers},
            "docker": json.loads(self.docker("version", "--format", "{{json .}}")),
            "compose": self.docker("compose", "version"), "docker_info": self.docker(
                "info", "--format", "{{.Driver}} cgroup={{.CgroupDriver}} {{.CgroupVersion}}"),
            "openssh": subprocess.run(["ssh", "-V"], capture_output=True, check=True).stderr.decode().strip(),
            "curl": command(["curl", "--version"]).splitlines()[0],
            "seed": self.args.seed, "v1": self.v1, "v2": self.v2, "policy_revision": revision,
            "cold_rollout": "unmeasured", "recovery": "use the acceptance evidence",
        })
        workloads = [
            ("status", ("status",), 0, "status_ok"),
            ("validate", ("validate", *v2), 0, "approval_valid"),
            ("invalid", ("apply", invalid, v2[1]), 2, "bad_signature"),
            ("replay", ("apply", *v1), 2, "replayed_request"),
        ]
        for scenario, argv, code, reason in workloads:
            for impl in self.controllers:
                for _ in range(3):
                    self.invoke(impl, state, *argv)

            def read_trial(impl):
                before = self.identity() if code == 2 else None
                result = self.invoke(impl, state, *argv)
                stable = before == self.identity() if before is not None else None
                return result | {"runtime_unchanged": stable, "correct": (
                    result["exit_code"] == code and result["receipt"].get("reason") == reason and stable is not False
                )}

            for index in range(1, self.args.read_pairs + 1):
                self.pair(scenario, index, read_trial)

        def warm_trial(impl):
            start = time.monotonic_ns()
            with tempfile.TemporaryDirectory(dir=self.temp) as path:
                state, _, v2, _ = self.baseline(Path(path))
                setup = (time.monotonic_ns() - start) / 1e6
                result = self.invoke(impl, state, "apply", *v2)
                receipt = result["receipt"]
                expected = self.v2["expected_image_id"]
                docker_match = self.identity() == f"{receipt.get('container_id')} {expected} true"
                return result | {"setup_ms": setup, "docker_match": docker_match, "correct": (
                    result["exit_code"] == 0 and receipt.get("stage") == "verified"
                    and receipt.get("manifest_digest") == self.v2["manifest_digest"]
                    and receipt.get("observed_image_id") == expected and receipt.get("health") == "passed"
                    and docker_match
                )}

        for index in range(1, self.args.warm_pairs + 1):
            self.pair("warm_rollout", index, warm_trial)
        reference = f"{self.repository}@{self.v2['manifest_digest']}"
        command([self.policy["docker_binary"], "--host", self.policy["docker_host"], "compose",
                 "--project-name", PROJECT, "--project-directory", self.bundle, "--env-file", "/dev/null",
                 "--file", self.bundle / SHARED[1], "down"], env=self.env | {"GATE_IMAGE": reference})


def distribution(values):
    if not values:
        return None
    values = sorted(values)
    report = {"n": len(values), "median_ms": statistics.median(values), "range_ms": [values[0], values[-1]]}
    if len(values) >= 20:
        report["p95_ms"] = values[math.ceil(0.95 * len(values)) - 1]
    return report


def summarize(rows):
    report = {}
    for scenario in dict.fromkeys(row["scenario"] for row in rows):
        cases = [row for row in rows if row["scenario"] == scenario]
        pairs = {row["pair"] for row in cases}
        successful, languages = {}, {}
        for impl in ("python", "rust"):
            subset = [row for row in cases if row["implementation"] == impl]
            successes = {row["pair"]: row for row in subset if row["correct"]}
            successful[impl] = successes
            stages = {}
            for row in successes.values():
                for stage, value in row["receipt"].get("timings_ms", {}).items():
                    stages.setdefault(stage, []).append(value)
            languages[impl] = {
                "correct": len(successes), "failed": len(subset) - len(successes),
                "elapsed": distribution([row["elapsed_ms"] for row in successes.values()]),
                "setup": distribution([row["setup_ms"] for row in successes.values() if "setup_ms" in row]),
                "stages": {stage: distribution(values) for stage, values in stages.items()},
            }
        deltas = [successful["python"][pair]["elapsed_ms"] - successful["rust"][pair]["elapsed_ms"]
                  for pair in pairs if all(pair in group for group in successful.values())]
        report[scenario] = {"implementations": languages, "paired_python_minus_rust_ms": distribution(deltas)}
    return report


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("--bundle", required=True, type=lambda p: Path(p).resolve())
    parser.add_argument("--rust", required=True, type=lambda p: Path(p).resolve())
    parser.add_argument("--v1", required=True)
    parser.add_argument("--v2", required=True)
    parser.add_argument("--output", required=True, type=lambda p: Path(p).resolve())
    parser.add_argument("--vm-details", required=True)
    parser.add_argument("--rust-toolchain", required=True)
    parser.add_argument("--seed", type=int, default=271126)
    parser.add_argument("--read-pairs", type=int, default=50)
    parser.add_argument("--warm-pairs", type=int, default=30)
    parser.add_argument("--confirm-isolated-vm", action="store_true")
    args = parser.parse_args()
    if (not args.confirm_isolated_vm or platform.system() != "Linux" or platform.machine() != "x86_64"
            or os.geteuid() == 0 or min(args.read_pairs, args.warm_pairs) < 1):
        parser.error("run as the worker in a confirmed disposable Linux amd64 VM, after live parity")
    if not all(value.startswith("sha256:") for value in (args.v1, args.v2)):
        parser.error("provide the exact fixture manifest digests")
    args.output.mkdir(mode=0o700)
    with tempfile.TemporaryDirectory(prefix="release-bench-", dir=args.output) as temp:
        bench = Benchmark(args, Path(temp))
        try:
            bench.execute()
        finally:
            write_json(args.output / "summary.json", summarize(bench.results))


if __name__ == "__main__":
    main()
