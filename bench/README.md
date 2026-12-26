# Python and Rust benchmark

Run after both controllers pass the shared suite, the live release and replay flow, and the [recovery check](../docs/recovery.md). Use a disposable Debian amd64 clone with the same resource settings, a rootless daemon, and the original registry artifacts. Run during quiet host load and record the Proxmox host load at the start and end.

From the root guest shell in the [runbook](../docs/proxmox.md), use the same Python interpreter and locked Rust release binary used for live parity. Set the pinned toolchain version and both manifest digests. The output path must be unused and writable by the worker.

```bash
RUST_VERSION='rustc 1.90.0 (paste the full rustc --version output from the builder)'
V1='PASTE_V1_MANIFEST_DIGEST'
V2='PASTE_V2_MANIFEST_DIGEST'
RESULTS="/home/release-worker/release-bench-$(date -u +%Y%m%dT%H%M%SZ)"
worker /usr/bin/python3 -B "$BUNDLE/bench/run.py" \
  --bundle "$BUNDLE" --rust /usr/local/bin/release-gate-rust \
  --v1 "$V1" --v2 "$V2" --output "$RESULTS" \
  --vm-details 'Debian 13 amd64, 2 vCPU, 3072 MiB, 16 GiB VirtIO SCSI' \
  --rust-toolchain "$RUST_VERSION" --seed 271126 --read-pairs 50 --warm-pairs 30 \
  --confirm-isolated-vm
```

The harness uses a separate `releasebench` Compose project on port 28080, a separate temporary ledger and a temporary benchmark-only key. Both implementations receive the same settings, CLI scenarios, tools, and image content. Every measured warm release starts from a verified v1 baseline and uses a fresh v2 approval. Baseline setup time remains outside the measurement. A rejection trial independently compares the before and after container and image IDs. A failed pair is recorded and stops the run for review.

Output includes `environment.json`, `trials.jsonl`, and `summary.json`. Report status, validation and the two rejection workloads separately from warm rollout. Use medians, ranges, p95 where available, correctness counts, stage medians, and the paired Python-minus-Rust differences. Repeat after a failed run and retain its raw result. Cold rollout is unmeasured in this harness. To add it, use a dedicated Docker data store with the candidate layers absent and time the same path, with reset outside the timed trial. Keep the recovery test evidence alongside the report.

Keep Python as the demo default unless Rust passes the same live acceptance and failure tests and reduces the warm median by at least 15% and 100 ms consistently, or a documented operational tradeoff warrants switching. No benchmark result is available from Sprint 1’s macOS fixture tests.
