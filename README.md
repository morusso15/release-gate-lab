# Release Gate

**A deployment gate that requires human approval for the exact container image it runs.**

A publisher can stage an image in a private registry. A separate approver signs its OCI manifest digest, deployment target, policy revision, and sequence. Release Gate verifies the approval, rejects replays, and deploys by digest through rootless Docker Compose. It then checks the running image ID against the manifest's config digest and tests HTTP health.

[Run the fixture demo](#run-the-fixture-demo) · [Follow the real Docker lab](docs/learner-guide.md) · [Read the CLI contract](spec/release-gate.md)

## How it works

```mermaid
flowchart LR
    P["Publisher"] -->|"Stages image"| R["Private registry"]
    A["Human approver"] -->|"Signs exact target, digest, policy and sequence"| G["Release Gate"]
    R -->|"Supplies manifest and config digest"| G
    G <-->|"Checks and records sequence"| S["SQLite ledger"]
    G -->|"Deploys approved digest"| D["Rootless Docker Compose"]
    D -->|"Reports running image ID"| G
    G -->|"Checks health"| H["Application endpoint"]
```

The signer, worker, operator-owned policy, and host administrators are trusted. The publisher's registry access is separate from the signing key and deployment worker. This lab covers one Compose service and single-platform images. HTTP health establishes application responsiveness.

## What the gate proved

These results come from an assisted rehearsal on a fresh, isolated Debian amd64 guest using real Docker.

| Action | Gate result | Independently observed runtime |
| --- | --- | --- |
| Apply signed v1 | `runtime_verified` | Expected v1 image, HTTP healthy |
| Publish v2 | Staged in registry | v1 container and image unchanged |
| Apply unsigned v2 | `signature_unreadable` | v1 unchanged |
| Apply v2 with altered signed bytes | `bad_signature` | v1 unchanged |
| Apply untouched signed v2 | `runtime_verified` | Receipt matched the manifest, config digest, and observed container. HTTP healthy |
| Replay the same v2 approval | `replayed_request` | v2 unchanged. Ledger remained at sequence 2 |

Earlier live drills verified fresh-approval rollback and recovery after an interrupted rollout. See the [verification report](docs/verification.md) for the lab setup, recovery results, and benchmark.

## Run the fixture demo

Use Python 3.11+, OpenSSH with signing support (`ssh-keygen -Y`), curl, a writable temporary directory, and permission to bind loopback ports. From the repository root:

```bash
PYTHONPATH=python/src python3 -B tests/integration/run.py --python
PYTHONPATH=python/src python3 -B tests/integration/recovery_restore.py
```

Expect **13 integration checks and 4 recovery checks**. The fixtures use real OpenSSH signatures and SQLite with simulated Docker. To run the actual deployment on a disposable Debian amd64 guest, start with the [learner guide](docs/learner-guide.md). It includes the rootless Docker image-store prerequisite.

To check both controllers on Debian, install `libsqlite3-dev`, `pkg-config`, and `build-essential`. Use Rustup with the pinned toolchain:

```bash
(cd rust && cargo build --release --locked)
PYTHONPATH=python/src python3 -B tests/integration/run.py --both rust/target/release/release-gate
```

## Why Python remains the demo default

The paired live benchmark recorded **460 correct outcomes in 460 trials**. Rust was faster on read and refusal paths. Across 30 warm rollout pairs, the wall-clock medians were 10.71 s for Python and 10.65 s for Rust, a 52.50 ms difference (0.49%). Docker apply accounted for about 98% of rollout time. Cold rollout was outside the measured scope. See the [benchmark procedure](bench/README.md) and [sanitized results](docs/verification.md#paired-benchmark).

## Repository map

| Path | What it contains |
| --- | --- |
| [`python/`](python/) and [`rust/`](rust/) | Controllers that implement the shared contract |
| [`spec/`](spec/) and [`state/`](state/) | Approval schema, CLI contract, and replay ledger schema |
| [`deploy/`](deploy/) and [`fixtures/`](fixtures/) | Compose deployment, runtime evidence collector, and demo app |
| [`tests/`](tests/) and [`bench/`](bench/) | Shared acceptance fixtures, recovery checks, and benchmark harness |
