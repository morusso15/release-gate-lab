# Live recovery check

Use a disposable clone of the demo VM with a different private IP. Keep the original VM idle. This check deliberately interrupts the controller and stops the clone’s demo container in the second case. Run each case with Python and Rust after the basic Proxmox flow passes.

## 0. Verify the clone baseline

Check [host capacity](proxmox.md#1-check-capacity-on-the-proxmox-host) before creating a full clone with a new VM ID. Verify the clone has a unique MAC address and a private IP different from the original. If the guest uses a static address, boot the clone with its virtual NIC disconnected and change the address through the console before reconnecting it. Use the clone's Proxmox console to verify the VM ID and address before starting the drill.

On the clone, verify that both controllers can read the copied ledger, its high-water mark matches the last verified receipt on the original, and no request is unresolved. Reconcile and capture an independent healthy v1 runtime snapshot. Verify the registry's storage mount and access to both fixed manifests before modifying the clone's policy. Draft the recovery approvals only after installing the fixture and reading the resulting clone policy revision.

## 1. Install the interruption fixture on the clone

Use the root Bash session and functions from the [runbook](proxmox.md). Keep a backup of the demo policy and review the clone’s status and runtime.

```bash
gate status
gate reconcile
cp -a "$BUNDLE/policy/target.json" "$EVIDENCE/recovery-original-policy.json"
install -d -m 0700 -o release-worker -g release-worker /var/lib/release-gate-recovery
install -m 0755 "$BUNDLE/deploy/recovery-docker-fixture.sh" /usr/local/bin/release-gate-recovery-docker
sed -i 's|"/usr/bin/docker"|"/usr/local/bin/release-gate-recovery-docker"|' "$BUNDLE/policy/target.json"
gate status | jq '{high_water,policy_revision}'
```

The policy revision changes. Use the Mac signing and intake procedure from the runbook. Choose either v1 or v2 with a digest different from the current image and a sequence greater than the reported high-water mark. In the blocks below, set `release` to the file’s name without the extension. Use a fresh approval for every test.

## 2. Recover the exact image after a controller kill

```bash
release='NAME_OF_FRESH_SIGNED_APPROVAL'
put "$release.json" "$release.json.sig"
control=/var/lib/release-gate-recovery
rm -f "$control/resume" "$control/controller-pid"
touch "$control/arm"
gate apply "$INBOX/$release.json" "$INBOX/$release.json.sig" > "$EVIDENCE/$release.apply.json" &
job=$!
for (( i=0; i<150; i++ )); do
  [[ -s "$control/controller-pid" ]] && break
  sleep 0.2
done
test -s "$control/controller-pid"
gate status | jq -e '.latest_receipt.stage == "pending" and .unresolved_request_id != null'
pid=$(cat "$control/controller-pid")
ps -p "$pid" -o user=,args=
```

Confirm the PID belongs to this clone’s running release controller. The fixture reaches the marker after actual Compose up returns and holds the lock for up to 30 seconds. In the same shell, kill the identified controller and let its waiting Docker client exit.

```bash
kill -KILL "$pid"
touch "$control/resume"
wait "$job" || true
worker flock -w 10 "$STATE/target.lock" true
rm -f "$control/arm"
gate reconcile | tee "$EVIDENCE/$release.reconcile.json" | \
  jq -e '.reason == "recovered_verified" and .health == "passed" and .observed_image_id == .expected_image_id'
gate status | jq -e '.unresolved_request_id == null'
```

Reconcile should recover the exact image with a healthy response. Confirm that the high-water sequence stayed consumed.

## 3. Resolve an interrupted attempt with a stopped app

Start with another fresh approval for the other digest. Repeat Step 2 until the PID is killed and the Docker client has exited. Before running reconcile, stop exactly the clone’s demo service.

```bash
running=$(dockerw container ls --quiet --no-trunc \
  --filter label=com.docker.compose.project=releasegate --filter label=com.docker.compose.service=app)
[[ "$running" =~ ^[0-9a-f]{64}$ ]] && dockerw container stop "$running"
gate reconcile > "$EVIDENCE/$release.reconcile-stopped.json"
test "$?" -eq 4
jq -e '.reason == "container_not_running" and .stage == "needs_reconciliation"' \
  "$EVIDENCE/$release.reconcile-stopped.json"
REQUEST=$(gate status | jq -er .unresolved_request_id)
gate reconcile --acknowledge "$REQUEST"
```

Expect an operator-acknowledged failure and a consumed sequence. Restore the clone’s app with a freshly signed higher-sequence approval.

## 4. Restore a consistent ledger copy on the clone

Wait until there is a verified release and no unresolved request. Keep apply paused throughout this test. Restore into a separate directory and use the selected controller for status and runtime reconciliation.

```bash
gate status > "$EVIDENCE/before-backup.json"
jq -e '.unresolved_request_id == null' "$EVIDENCE/before-backup.json"
sqlite3 "$STATE/gate.sqlite" ".backup $EVIDENCE/recovery-test.sqlite"
test "$(sqlite3 "$EVIDENCE/recovery-test.sqlite" 'PRAGMA integrity_check')" = ok
PROBE=$(mktemp -d /var/lib/release-gate-restore.XXXXXX)
chown release-worker:release-worker "$PROBE"
install -o release-worker -g release-worker -m 0600 "$EVIDENCE/recovery-test.sqlite" "$PROBE/gate.sqlite"
restored() { worker env PYTHONPATH="$BUNDLE/python/src" /usr/bin/python3 -B -m release_gate \
  --bundle "$BUNDLE" --state-dir "$PROBE" "$@"; }
# For Rust use this function instead:
# restored() { worker /usr/local/bin/release-gate-rust --bundle "$BUNDLE" --state-dir "$PROBE" "$@"; }
restored status > "$EVIDENCE/restored-status.json"
diff -u <(jq '{installation_id,high_water,unresolved_request_id}' "$EVIDENCE/before-backup.json") \
        <(jq '{installation_id,high_water,unresolved_request_id}' "$EVIDENCE/restored-status.json")
restored reconcile | jq -e '.stage == "verified" and .health == "passed"'
```

Compare the restored high-water sequence with the latest independent receipt before using a restored ledger operationally. If the receipts show a later sequence, keep apply paused and recover that history before resuming.

When all cases are complete, restore the original policy on the clone and run `gate reconcile` against the restored bundle. File a gap in the sprint record if the live result differs from the shared fixture.
