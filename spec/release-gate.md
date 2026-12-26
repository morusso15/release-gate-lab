# Release gate contract v1

## Commands

Use the same arguments with either `python3 -m release_gate` or the Rust `release-gate` binary. Supply the installed bundle root and the one worker-owned state directory for the target.

```bash
release-gate --bundle BUNDLE --state-dir STATE status [--initialize]
release-gate --bundle BUNDLE --state-dir STATE validate APPROVAL SIGNATURE
release-gate --bundle BUNDLE --state-dir STATE apply APPROVAL SIGNATURE
release-gate --bundle BUNDLE --state-dir STATE reconcile [--acknowledge REQUEST_ID]
```

`status --initialize` creates the ledger for a new installation. Run it once when setting up a fresh target. Recover a missing operational database from reviewed state before taking new approvals. Ordinary `status` reports the installation UUID, its creation timestamp, the high-water mark, unresolved request ID, last persisted receipt, SQLite version, and current policy hash. It reads the ledger. To observe Docker, use `reconcile`.

`validate` verifies the signature and envelope, relevant policy and timestamps, and the visible ledger. This call grants no durable authorization. `apply` independently verifies the files, stages the image, consumes the valid sequence and calls Docker. `reconcile` reads Docker and app health for an unresolved request or the last verified deployment. With no history it returns `no_previous_release`. `--acknowledge REQUEST_ID` records an operator-reviewed, non-verified outcome for that unresolved request and unlocks new, higher-sequence approvals. The Docker observation must be available. If the requested image and health now match, reconcile records verified recovery.

## Signed envelope

The JSON schema is in [approval.schema.json](approval.schema.json). Each file is read once with a 16 KiB limit. Verify the original JSON bytes in OpenSSH against the bundle’s allowed signers, principal `release-approver`, and namespace `lab-release-v1` before parsing. Whitespace is significant to the signature. Use UTF-8, exact fields, distinct decoded keys, a canonical lowercase non-nil UUID, and decimal JSON integers without a decimal point or exponent. Sequence is a positive signed 64-bit integer. Both digest fields use `sha256:` and exactly 64 lowercase hex characters.

The target and repository must equal the operator policy. `platform` must be `linux/amd64`. Timestamps use Gregorian UTC seconds `YYYY-MM-DDTHH:MM:SSZ` with years 1970–9999 and no fractional or leap seconds. A window lasts 1–1,800 seconds and is inclusive at issue and exclusive at expiry. Check the clock during verification and again around the pending commit immediately before Docker mutation. The guest and Mac must synchronize their clocks.

Start policy hash input with the ASCII bytes `release-gate-policy-v1` followed by LF. In order, append records for `policy/target.json`, `deploy/compose.yaml`, and `policy/allowed_signers`. A record is the eight-byte unsigned big-endian byte count of the ASCII relative name, the name, the eight-byte unsigned big-endian byte count of the contents, and the exact contents. The revision is the SHA-256 digest with its algorithm prefix. The administrator owns the entire installed bundle. Any change to one of these three files invalidates outstanding approvals.

## Mutation and recovery

Use one worker and one state directory per target with local filesystem locking. `apply` and `reconcile` take an exclusive nonblocking lock. The mutating Docker client inherits that lock to cover a controller exit while the client still runs. Keep Docker changes outside the short SQLite transactions. The first transaction consumes the request ID and sequence, writes a pending event, and records signer, manifest, image config ID and approval hash. Completion writes a second event and updates the attempt. Failed or interrupted attempts keep the sequence consumed. An unresolved attempt blocks new apply operations. A fresh, higher-sequence approval can roll back to an earlier digest. Before acknowledging an unknown result, confirm the earlier client and daemon-side work have finished. Acknowledgment never changes Docker.

Fetch the signed registry manifest by digest from IPv4 loopback. Require HTTP 200, hash the bytes, accept an OCI or Docker v2 image manifest, and reject image indexes. Its config digest identifies the expected local image. Pull `repository@digest` for `linux/amd64`, inspect the local image and confirm ID and platform. Render the fixed Compose template and confirm the project, single service, platform and reference. Use the explicit Docker Unix socket, an empty disposable Docker configuration, an empty Compose env file and the captured template. Mutate only the named service with `up -d --pull never --no-build --no-deps`.

After mutation, list containers by the two exact Compose labels, including stopped containers. Require one container and inspect its full ID, labels, running state, and `.Image`. Accept only exact expected config ID equality. Independently poll the fixed IPv4 loopback health endpoint for HTTP 200. Each poll allows at most one second, with up to 250 ms between attempts and a policy-set overall window. Reinspect the container after the health attempt and require stable identity. Every Docker, curl and signature subprocess has a deadline. Docker may continue already submitted daemon work after a client failure.

## Receipts and exits

Every syntactically valid invocation emits one JSON object on standard output. CLI syntax errors print usage and exit 2. Receipt version 1 uses these keys.

| Field | Value |
| --- | --- |
| `receipt_version`, `command`, `timestamp` | Version 1, the CLI command, and UTC seconds |
| `target`, `policy_revision`, `request_id`, `manifest_digest` | Values known from trusted local policy or a verified, well-formed envelope |
| `stage` | `rejected`, `pending`, `verified`, `failed`, `needs_reconciliation`, or null for a successful read without runtime evidence |
| `reason` | A stable identifier in the table below |
| `expected_image_id`, `observed_image_id`, `container_id` | Digest or full container ID when known |
| `health` | `not_checked`, `passed`, or `failed` |
| `timings_ms` | Available monotonic spans. `receipt_commit` measures completion on CLI output only |
| `observed_reason` | The measurement supporting an operator acknowledgment, when present |

Unknown IDs are null. Receipts omit raw approval contents, key material, subprocess output and health response bodies. Apply and reconcile record outcomes in SQLite when the ledger is available. Busy or inaccessible state can result in an output-only receipt.

| Exit | Reasons |
| --- | --- |
| 0 | `status_ok`, `approval_valid`, `no_previous_release`, `runtime_verified`, `recovered_verified`, `operator_acknowledged` |
| 2 | `approval_unreadable`, `signature_unreadable`, `bad_signature`, `invalid_approval`, `unsupported_schema`, `wrong_target`, `wrong_repository`, `wrong_platform`, `policy_revision_mismatch`, `invalid_lifetime`, `not_yet_valid`, `expired`, `replayed_request`, `sequence_not_increasing`, `acknowledgment_mismatch`, `manifest_digest_mismatch`, `unsupported_manifest`, `invalid_manifest` |
| 3 | `policy_unavailable`, `state_not_initialized`, `state_directory_unsafe`, `state_schema_unsupported`, `state_target_mismatch`, `state_unavailable`, `target_busy`, `signature_verifier_failed`, `insufficient_storage`, `registry_unavailable`, `pull_failed`, `image_inspect_failed`, `local_image_mismatch`, `image_platform_mismatch`, `compose_config_invalid` |
| 4 | `reconciliation_required`, `compose_failed`, `container_count`, `container_inspect_failed`, `container_not_running`, `runtime_image_mismatch`, `runtime_changed`, `unhealthy`, `completion_unrecorded` |

`apply_pending` is a ledger event emitted inside the consume transaction. A controller switch or state restore requires a reviewed backup, a high-water check against the latest external receipt, and verified actual runtime before re-enabling apply.
