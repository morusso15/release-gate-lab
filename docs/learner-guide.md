# Learner guide: staging is not authorization

The publisher stages a candidate; the approver signs the exact envelope; the worker verifies and applies. A manifest digest identifies the approved registry artifact. Its config digest identifies the Docker image expected in the running container. Check both, then check HTTP health independently.

## Local exercise (no Docker or lab access)

From the checkout root, use Python 3.11+, OpenSSH with `ssh-keygen -Y`, curl and a writable temporary directory and permission to bind loopback ports:

```bash
PYTHONPATH=python/src python3 -B tests/integration/run.py --python
PYTHONPATH=python/src python3 -B tests/integration/recovery_restore.py
```

The same commands run on macOS and Linux. Expect 13 and 4 tests respectively. Read `test_publisher_and_approved_rollout` in `tests/integration/run.py` alongside the output. The fixture starts from v1, stages v2 without a runtime mutation, rejects unauthorized changes, then checks manifest, actual image identity and health after a valid signature. OpenSSH and SQLite are real; Docker and registry contents are simulated. A refusal is a pass only if the runtime snapshot stays unchanged.

## Operator exercise (fresh disposable lab only)

1. Confirm the guest identity, network isolation and registry endpoint before setup. Use a fresh Debian amd64 guest and lab-only images, signing keys and ledger. Keep the registry and app bound to guest loopback. Stop if the target or registry belongs to an existing deployment. Record the Docker inventory before setup. Then run [setup and publisher checks, steps 1–5](proxmox.md). Capture capacity, restricted forward success, denied shell and app forwarding, and denied direct registry access. Use separate publisher and approver keys. Never transfer the private signing key.
2. Run [step 6](proxmox.md#6-establish-v1-through-a-signed-deployment). On a new ledger, initialize; on an existing ledger, inspect status and reconcile instead. Draft a request for the current policy revision and a sequence above current high-water. Have the approver read and sign exact bytes; submit only envelope and signature with intake. Record `approval_valid`, `runtime_verified`, and an independent v1 snapshot of container ID, image ID, HTTP version and health.
3. Run [step 7](proxmox.md#7-publish-v2-and-prove-v1-stays-running). Capture v2 manifest and config digests. Compare the v1 snapshot after publish, after unsigned refusal (`signature_unreadable`), and after altering a signed envelope (`bad_signature`). Both IDs must remain unchanged on all three checks.
4. Run [step 8](proxmox.md#8-apply-the-exact-v2-approval-and-replay-it). Submit the untouched signed envelope. Expect `runtime_verified`, both image IDs equal to the v2 config digest, receipt and independent snapshot container IDs equal, `release-demo v2`, and `health=ok`. Replay the exact input; expect `replayed_request` and unchanged v2 IDs. A fresh higher-sequence v1 approval, not a replay or ledger reset, is the rollback.
5. Capture a redacted evidence matrix (step, code, reason, manifest/config match, before/after IDs, HTTP version and health, high-water). On `needs_reconciliation`, pause applies and use the recovery runbook. For teardown, run Compose down with the exact lab project, Compose file and digest environment used for apply. Compare the container, network, volume and image lists before and after. Remove only lab-owned resources.

See the [verification report](verification.md) for the assisted clean-checkout Docker rehearsal and targeted teardown results.

On the verified Debian 13 amd64 VM, rootless setup needed `sudo modprobe nf_tables`. Before approving any fixture, confirm that the worker reports `name=rootless` and that `docker image inspect` reports the config digest as its image ID for the exact manifest reference. Fresh Docker 29 can default to the containerd image store, which reported the manifest digest as its image ID in the rehearsal. On a fresh disposable worker, set `{"features":{"containerd-snapshotter":false}}` in the worker's `~/.config/docker/daemon.json`, restart the worker's Docker unit, and re-pull the exact fixture manifest. Preserve any existing daemon settings and stop if the worker's image ID still differs. The verified configuration used the classic `overlay2` image store.
