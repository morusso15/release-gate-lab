# Proxmox runbook · Sprint 1 spike

Run this on a fresh, private Debian VM after the capacity check. The clock for the 90-minute spike starts once Debian, its tools, and the two fixture archives are available. This checkout was tested with real signatures and simulated deployment on macOS. Each guest observation below is pending.

## 1. Check capacity on the Proxmox host

Run from Proxmox Shell during normal use.

```bash
pvesm status --content images
lvs --units g -o vg_name,lv_name,lv_size,data_percent,metadata_percent
free -h
qm list
pvesh get /cluster/nextid
```

Select image storage with room for a 16 GiB disk, at least 8 GiB pool reserve, and your existing allowances for Immich and other guests. For LVM-thin, check both data and metadata and use the physical pool’s headroom. Verify the host can spare 3072 MiB during ordinary load. Pause here if space or memory is tight. [Proxmox storage CLI](https://github.com/proxmox/pve-docs/blob/master/generated/pvesm.1-synopsis.adoc)

Use **Create VM** in Proxmox. For the learner rehearsal, name it `release-gate-learner`. Choose the next unused VM ID, Debian 13 amd64, one socket and two cores, 3072 MiB fixed RAM, and a 16 GiB VirtIO SCSI disk. Use one VirtIO NIC on an isolated lab network with no route to the family LAN or live registry. Confirm how authorized management and publisher clients will reach it, and how dependencies will be staged, before connecting the NIC. Allow SSH from the approved private management and publisher IPs through the VM firewall. Check the effective firewall and keep the console available while testing SSH. Leave autostart off during the spike. Use a normal administrative account with sudo.

## 2. Prepare the Mac and transfer the bundle

In a Mac terminal, cd into the project directory containing this checkout’s `README.md`. Substitute the two values below. Use an existing admin SSH key where configured.

```bash
export PROJECT="$PWD"
export ADMIN='YOUR_ADMIN_USERNAME'
export VM_IP='YOUR_PRIVATE_VM_IP'
export LAB="$(mktemp -d)"
export APPROVER_KEY="$LAB/learner_approver"
chmod 700 "$LAB"
ssh-keygen -t ed25519 -f "$LAB/publisher_login" -C release-publisher
ssh-keygen -t ed25519 -f "$APPROVER_KEY" -C release-approver
cp "$APPROVER_KEY.pub" "$LAB/approver_sign.pub"
tar --exclude='./rust/target' --exclude='./.git' -C "$PROJECT" -czf - . |
  ssh "$ADMIN@$VM_IP" 'umask 077; mkdir -p ~/release-gate-upload; tar -xzf - -C ~/release-gate-upload'
scp "$LAB/publisher_login.pub" "$LAB/approver_sign.pub" "$ADMIN@$VM_IP:release-gate-upload/"
date -u
```

Give the signing key a passphrase when prompted. Keep the lab-only approval key with the approver through the exercise and include its local directory in the teardown inventory. The SSH test exercises the publisher’s guest identity. For separation on the workstation too, use separate Mac accounts or operators. Generate the publisher key in the publisher’s account, give the administrator only its public file for the transfer above, and run the tunnel and publication from that account. The two OCI archives and the manifest helper can be shared with the publisher. [OpenSSH signing](https://man.openbsd.org/ssh-keygen.1)

## 3. Install Docker and bring up private guest services

SSH as admin and enter a root Bash shell with `sudo -i`. Keep this admin session open through SSH testing. Install Engine 29.5 or newer from Docker’s official Debian repository. That release line supports loopback registry access in rootless mode. The Docker apt instructions give the current signing key and package source. Run the first two lines below before package installation to keep new services from starting with their package defaults. [Docker Debian installation](https://docs.docker.com/engine/install/debian/) · [Docker 29 release notes](https://docs.docker.com/engine/release-notes/29/)

```bash
systemctl mask docker.service docker.socket docker-registry.service
apt-get update
apt-get install -y ca-certificates curl openssh-server jq sqlite3 python3 \
  uidmap dbus-user-session systemd-timesyncd e2fsprogs docker-registry

install -d -m 0755 /etc/apt/keyrings
curl --fail --show-error --silent --location https://download.docker.com/linux/debian/gpg \
  --output /etc/apt/keyrings/docker.asc
chmod 0644 /etc/apt/keyrings/docker.asc
cat > /etc/apt/sources.list.d/docker.sources <<'EOF'
Types: deb
URIs: https://download.docker.com/linux/debian
Suites: trixie
Components: stable
Architectures: amd64
Signed-By: /etc/apt/keyrings/docker.asc
EOF
apt-get update
apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin \
  docker-compose-plugin docker-ce-rootless-extras

systemctl enable --now systemd-timesyncd
timedatectl show -p NTPSynchronized --value
date -u
systemctl is-active docker.service docker.socket
```

Expect synchronized time (`yes`), a Mac clock in agreement, and inactive system Docker service and socket. An inactive unit can make `systemctl is-active` exit nonzero.

```bash
adduser --disabled-password --gecos '' release-worker
adduser --disabled-password --gecos '' --shell /usr/sbin/nologin release-publisher
WUID=$(id -u release-worker)
SOCKET="unix:///run/user/$WUID/docker.sock"
BUNDLE=/opt/release-gate
STATE=/var/lib/release-gate
INBOX=/var/lib/release-gate-intake
UPLOAD="$(getent passwd "$SUDO_USER" | cut -d: -f6)/release-gate-upload"
test -f "$UPLOAD/deploy/compose.yaml"

install -d -m 0755 "$BUNDLE"
cp -a "$UPLOAD"/. "$BUNDLE"/
chown -R root:root "$BUNDLE"
chmod -R a+rX,go-w "$BUNDLE"
sed -i "s/REPLACE_WITH_WORKER_UID/$WUID/" "$BUNDLE/policy/target.json"
awk '{print "release-approver namespaces=\"lab-release-v1\" " $1 " " $2}' \
  "$UPLOAD/approver_sign.pub" > "$BUNDLE/policy/allowed_signers"
chmod 0644 "$BUNDLE/policy/allowed_signers"
install -d -m 0700 -o release-worker -g release-worker "$STATE"
install -d -m 0750 -o root -g release-worker "$INBOX"

grep '^release-worker:' /etc/subuid /etc/subgid
loginctl enable-linger release-worker
systemctl start "user@$WUID.service"
worker() { runuser -u release-worker -- env HOME=/home/release-worker \
  XDG_RUNTIME_DIR="/run/user/$WUID" DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$WUID/bus" "$@"; }
dockerw() { worker /usr/bin/docker --host "$SOCKET" "$@"; }
worker dockerd-rootless-setuptool.sh install
dockerw version
ENGINE_VERSION=$(dockerw version --format '{{.Server.Version}}')
dpkg --compare-versions "$ENGINE_VERSION" ge 29.5.0
dockerw info --format '{{json .SecurityOptions}}'
dockerw compose version
```

Expect a working Unix socket, `name=rootless` in security options, and an amd64 server. Use Docker’s rootless install troubleshooting if the user systemd bus is unavailable. [Rootless installation](https://docs.docker.com/engine/security/rootless/) · [Rootless troubleshooting](https://docs.docker.com/engine/security/rootless/troubleshoot/)

Create the registry’s dedicated 2 GiB filesystem. Run this setup block once. The formatter targets a new regular file created by this block.

```bash
test ! -e /var/lib/release-gate-registry.ext4 &&
  fallocate -l 2G /var/lib/release-gate-registry.ext4 &&
  mkfs.ext4 -q -F -m 0 /var/lib/release-gate-registry.ext4
# Proceed only if all three preceding commands succeeded.
chmod 0600 /var/lib/release-gate-registry.ext4
install -d -m 0755 /srv/release-gate-registry
printf '%s\n' '/var/lib/release-gate-registry.ext4 /srv/release-gate-registry ext4 loop,nodev,nosuid,noexec 0 0' >> /etc/fstab
systemctl daemon-reload
mount /srv/release-gate-registry
findmnt --mountpoint /srv/release-gate-registry
chown docker-registry:docker-registry /srv/release-gate-registry
chmod 0750 /srv/release-gate-registry

install -m 0644 "$BUNDLE/deploy/registry.yml" /etc/docker/registry/config.yml
install -D -m 0644 "$BUNDLE/deploy/docker-registry-override.conf" \
  /etc/systemd/system/docker-registry.service.d/release-gate.conf
systemctl unmask docker-registry.service
systemctl daemon-reload
systemctl start docker-registry.service
systemctl is-active docker-registry.service
ss -ltn '( sport = :5000 )'
curl --noproxy '*' -fsS http://127.0.0.1:5000/v2/
df -h "$STATE" /srv/release-gate-registry
```

Expect a native Distribution registry on `127.0.0.1:5000`, a successful `/v2/` response such as `{}`, and a separate 2 GiB registry filesystem. Keep at least 3 GiB free on the guest filesystem that holds the ledger and Docker data. The registry’s SSH access grants registry-wide upload on this disposable instance. The controller authorizes only the configured repository and digest. Registry deletion is disabled. [Debian registry package](https://packages.debian.org/trixie/amd64/docker-registry/filelist) · [Distribution configuration](https://distribution.github.io/distribution/about/configuration/)

## 4. Restrict and prove publisher access

On the VM as root, install just the publisher public key and add the Match rule at the end of `/etc/ssh/sshd_config`. Run this block once.

```bash
install -d -o release-publisher -g release-publisher -m 0700 /home/release-publisher/.ssh
awk '{print "restrict,port-forwarding,permitopen=\"127.0.0.1:5000\" " $1 " " $2}' \
  "$UPLOAD/publisher_login.pub" > /home/release-publisher/.ssh/authorized_keys
chown release-publisher:release-publisher /home/release-publisher/.ssh/authorized_keys
chmod 0600 /home/release-publisher/.ssh/authorized_keys
cp -a /etc/ssh/sshd_config /etc/ssh/sshd_config.before-release-gate
printf '\n' >> /etc/ssh/sshd_config
cat "$BUNDLE/deploy/sshd-publisher.conf" >> /etc/ssh/sshd_config
/usr/sbin/sshd -t
MAC_IP='YOUR_PRIVATE_MAC_IP'
/usr/sbin/sshd -T -C "user=release-publisher,addr=$MAC_IP,host=$MAC_IP" |
  grep -E '^(authenticationmethods|allowtcpforwarding|permitopen|permitlisten|maxsessions|allowstreamlocalforwarding|permittty) '
/usr/sbin/sshd -T -C "user=$SUDO_USER,addr=$MAC_IP,host=$MAC_IP" |
  grep -E '^(authenticationmethods|maxsessions) '
id release-publisher
runuser -u release-publisher -- test ! -r "$STATE"
runuser -u release-publisher -- test ! -r "$INBOX"
runuser -u release-publisher -- test ! -w "$BUNDLE/policy/target.json"
runuser -u release-publisher -- test ! -w "/run/user/$WUID/docker.sock"
systemctl reload ssh
```

Confirm both configurations before reloading. The publisher should show `publickey`, `local`, `127.0.0.1:5000`, `none`, and `maxsessions 0`. Its group list should exclude sudo and Docker. The admin should retain its prior session access. Open a fresh admin SSH session to prove login still works before closing the original. [OpenSSH server options](https://man.openbsd.org/sshd_config.5)

In a Mac terminal with the variables from Step 2, use the publisher key for these checks. The two `ssh` commands should fail. `-W` requests a real channel to the disallowed endpoint. For the second command, expect forwarding denied or administratively prohibited. Direct registry access from the LAN should fail, and the allowed tunnel should return HTTP 200.

```bash
ssh -i "$LAB/publisher_login" -o IdentitiesOnly=yes "release-publisher@$VM_IP" true
ssh -i "$LAB/publisher_login" -o IdentitiesOnly=yes \
  -W 127.0.0.1:18080 "release-publisher@$VM_IP" </dev/null
curl --noproxy '*' --max-time 3 -f "http://$VM_IP:5000/v2/"
ssh -i "$LAB/publisher_login" -o IdentitiesOnly=yes -o ExitOnForwardFailure=yes \
  -M -S "$LAB/publisher.sock" -fNT -L 127.0.0.1:15000:127.0.0.1:5000 "release-publisher@$VM_IP"
curl --noproxy '*' -fsS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:15000/v2/
```

Stop if any boundary check has an unexpected result. The guest SSH console remains available for correction.

## 5. Build the two fixture images and publish only v1

On the Mac, use Docker Desktop with Buildx and Skopeo (`brew install skopeo` if needed). The explicit OCI exporter emits an archive. The host-side Skopeo command reaches the SSH forward directly and selects the one amd64 image manifest. Keep each archive near or below 100 MiB.

```bash
docker buildx create --name release-gate-builder --driver docker-container
for version in v1 v2; do
  docker buildx build --builder release-gate-builder --platform linux/amd64 \
    --provenance=false --sbom=false --build-arg "DEMO_VERSION=$version" \
    --output "type=oci,dest=$LAB/release-$version.tar" "$PROJECT/fixtures/demo-app"
done
du -h "$LAB"/release-*.tar

publish() {
  skopeo --override-os linux --override-arch amd64 copy --preserve-digests \
    --dest-tls-verify=false "oci-archive:$LAB/release-$1.tar" "docker://127.0.0.1:15000/release-demo:$1"
  python3 "$PROJECT/tools/manifest_evidence.py" "$1" --port 15000
}
publish v1
```

Record v1’s single-manifest media type, manifest digest, and config digest. Stop if the result is an index. Verify the archive contains a single platform without attestations, and fix export or copy before signing. Keep the OCI archives and their registry digests for the demo. [Docker Buildx exporter flags](https://docs.docker.com/reference/cli/docker/buildx/build/) · [Skopeo copy](https://github.com/podman-container-tools/skopeo/blob/main/docs/skopeo-copy.1.md)

## 6. Establish v1 through a signed deployment

On the VM, in the root shell from Step 3, use these functions. The inbox is writable only by root. The worker can read the submitted files and run the chosen CLI. The worker’s code and policy are root-owned.

```bash
gate() { worker env PYTHONPATH="$BUNDLE/python/src" /usr/bin/python3 -B -m release_gate \
  --bundle "$BUNDLE" --state-dir "$STATE" "$@"; }

gate status --initialize
V1INFO=$(python3 "$BUNDLE/tools/manifest_evidence.py" v1)
V1=$(jq -r .manifest_digest <<< "$V1INFO")
C1=$(jq -r .expected_image_id <<< "$V1INFO")
REV=$(gate status | jq -er .policy_revision)
printf 'V1=%s\nC1=%s\nREV=%s\n' "$V1" "$C1" "$REV"

# Prove the installed rootless Engine can reach the loopback registry and stage the digest.
dockerw image pull --platform linux/amd64 "127.0.0.1:5000/release-demo@$V1"
dockerw image inspect --format '{{.Id}} {{.Os}}/{{.Architecture}}' "127.0.0.1:5000/release-demo@$V1"
worker env "GATE_IMAGE=127.0.0.1:5000/release-demo@$V1" /usr/bin/docker --host "$SOCKET" \
  compose --project-name releasegate --project-directory "$BUNDLE" --env-file /dev/null \
  --file "$BUNDLE/deploy/compose.yaml" config --format json | jq '.name,.services'
```

Expect the pull to work and report `C1 linux/amd64` with your actual C1 value. Check that rendered Compose targets `releasegate/app`, binds only IPv4 loopback, runs unprivileged, and pins v1 by digest. If the pull cannot reach loopback, check the installed Engine’s rootless version and settings before proceeding.

On the Mac, enter the exact values printed by the guest. Read the envelope before signing. The separate signing key stays on the Mac.

```bash
V1='PASTE_V1_MANIFEST_DIGEST'
REV='PASTE_POLICY_REVISION'
python3 "$PROJECT/tools/draft_approval.py" --digest "$V1" --policy-revision "$REV" \
  --sequence 1 "$LAB/approve-v1.json"
cat "$LAB/approve-v1.json"
ssh-keygen -Y sign -f "$APPROVER_KEY" -n lab-release-v1 "$LAB/approve-v1.json"
scp "$LAB/approve-v1.json" "$LAB/approve-v1.json.sig" "$ADMIN@$VM_IP:release-gate-upload/"
```

On the VM as root, submit and record v1.

```bash
put() {
  for file in "$@"; do
    install -o root -g release-worker -m 0640 "$UPLOAD/$file" "$INBOX/$file"
  done
}
put approve-v1.json approve-v1.json.sig
gate validate "$INBOX/approve-v1.json" "$INBOX/approve-v1.json.sig"
gate apply "$INBOX/approve-v1.json" "$INBOX/approve-v1.json.sig"
snapshot() { worker bash "$BUNDLE/deploy/runtime-evidence.sh" "$SOCKET" "$1" "$2"; }
umask 077
EVIDENCE=$(mktemp -d /root/release-gate-evidence.XXXXXX)
snapshot "$C1" v1 > "$EVIDENCE/01-v1-running.txt"
cat "$EVIDENCE/01-v1-running.txt"
```

Expect validate to return `approval_valid` and apply to return `runtime_verified` with expected and observed IDs equal to C1 and `health: passed`. The independent snapshot must show the actual container ID, `release-demo v1` and `health=ok`.

## 7. Publish v2 and prove v1 stays running

On the Mac, run `publish v2` in the publisher terminal from Step 5. No signed v2 file should have been submitted. Then run on the guest.

```bash
V2INFO=$(python3 "$BUNDLE/tools/manifest_evidence.py" v2)
V2=$(jq -r .manifest_digest <<< "$V2INFO")
C2=$(jq -r .expected_image_id <<< "$V2INFO")
test "$V2" != "$V1" && test "$C2" != "$C1"
python3 "$BUNDLE/tools/manifest_evidence.py" "$V1" --raw "$EVIDENCE/v1.manifest" > "$EVIDENCE/v1.json"
python3 "$BUNDLE/tools/manifest_evidence.py" "$V2" --raw "$EVIDENCE/v2.manifest" > "$EVIDENCE/v2.json"
snapshot "$C1" v1 > "$EVIDENCE/02-after-push.txt"
diff -u "$EVIDENCE/01-v1-running.txt" "$EVIDENCE/02-after-push.txt"
printf 'V2=%s\nC2=%s\nREV=%s\n' "$V2" "$C2" "$REV"
```

Expect both manifests to resolve by digest and `diff` to emit nothing. On the Mac, draft v2 and upload the unsigned JSON first.

```bash
V2='PASTE_V2_MANIFEST_DIGEST'
python3 "$PROJECT/tools/draft_approval.py" --digest "$V2" --policy-revision "$REV" \
  --sequence 2 "$LAB/approve-v2.json"
scp "$LAB/approve-v2.json" "$ADMIN@$VM_IP:release-gate-upload/"
```

On the VM, attempt unsigned apply and compare both IDs. Use a unique missing signature path.

```bash
put approve-v2.json
test ! -e "$INBOX/unsigned-v2.sig"
gate apply "$INBOX/approve-v2.json" "$INBOX/unsigned-v2.sig" > "$EVIDENCE/03-unsigned.json"
test "$?" -eq 2
jq -e '.reason == "signature_unreadable"' "$EVIDENCE/03-unsigned.json"
snapshot "$C1" v1 > "$EVIDENCE/03-after-unsigned.txt"
diff -u "$EVIDENCE/01-v1-running.txt" "$EVIDENCE/03-after-unsigned.txt"
```

On the Mac, confirm the digest, target, sequence, and policy revision with the approver. Sign the exact file and create a changed copy with the v1 digest.

```bash
cat "$LAB/approve-v2.json"
ssh-keygen -Y sign -f "$APPROVER_KEY" -n lab-release-v1 "$LAB/approve-v2.json"
sed "s/$V2/$V1/" "$LAB/approve-v2.json" > "$LAB/modified-v2.json"
scp "$LAB/approve-v2.json.sig" "$LAB/modified-v2.json" "$ADMIN@$VM_IP:release-gate-upload/"
```

On the VM, submit both files. An altered manifest digest must fail signature verification before any deployment work.

```bash
put approve-v2.json.sig modified-v2.json
gate apply "$INBOX/modified-v2.json" "$INBOX/approve-v2.json.sig" > "$EVIDENCE/04-altered.json"
test "$?" -eq 2
jq -e '.reason == "bad_signature"' "$EVIDENCE/04-altered.json"
snapshot "$C1" v1 > "$EVIDENCE/04-after-altered.txt"
diff -u "$EVIDENCE/01-v1-running.txt" "$EVIDENCE/04-after-altered.txt"
```

## 8. Apply the exact v2 approval and replay it

On the VM, verify the signed original, apply it and compare independently gathered evidence with the receipt. Keep the same operator-owned policy and target.

```bash
gate validate "$INBOX/approve-v2.json" "$INBOX/approve-v2.json.sig" > "$EVIDENCE/05-valid.json"
jq -e '.reason == "approval_valid"' "$EVIDENCE/05-valid.json"
gate apply "$INBOX/approve-v2.json" "$INBOX/approve-v2.json.sig" > "$EVIDENCE/06-applied.json"
jq -e --arg v2 "$V2" --arg c2 "$C2" \
  '.stage == "verified" and .manifest_digest == $v2 and .expected_image_id == $c2 and
   .observed_image_id == $c2 and .health == "passed"' "$EVIDENCE/06-applied.json"
snapshot "$C2" v2 > "$EVIDENCE/06-v2-running.txt"
grep -Fx "container_id=$(jq -r .container_id "$EVIDENCE/06-applied.json")" "$EVIDENCE/06-v2-running.txt"
test "$(head -n 1 "$EVIDENCE/01-v1-running.txt")" != "$(head -n 1 "$EVIDENCE/06-v2-running.txt")"

gate apply "$INBOX/approve-v2.json" "$INBOX/approve-v2.json.sig" > "$EVIDENCE/07-replay.json"
test "$?" -eq 2
jq -e '.reason == "replayed_request"' "$EVIDENCE/07-replay.json"
snapshot "$C2" v2 > "$EVIDENCE/07-after-replay.txt"
diff -u "$EVIDENCE/06-v2-running.txt" "$EVIDENCE/07-after-replay.txt"
gate reconcile
gate status
```

Expected evidence is a new v2 container, an observed Docker image ID equal to C2, `release-demo v2`, and `health=ok`. Replay must preserve both v2 IDs. If apply is unresolved, save the receipt, wait for Docker to settle and run `gate reconcile`. Confirm identity and health, or record the operator’s review of the actual runtime before using `reconcile --acknowledge REQUEST_ID`. A rollback requires a fresh v1 approval with a higher sequence.

## 9. Close the review, then prove real Rust parity

1. Record the capacity and access evidence, Compose/Engine versions, both manifest and config digests, and the before/after files. Run a higher-sequence signed v1 rollback and capture the real running identity and health.
2. Build Rust as the admin on Debian amd64. Install `build-essential pkg-config libsqlite3-dev` and Rustup, then run `cd ~/release-gate-upload/rust && cargo build --release --locked`. From the upload checkout root, run `PYTHONPATH=python/src python3 -B tests/integration/run.py --both rust/target/release/release-gate`. Install the reviewed resulting binary as `/usr/local/bin/release-gate-rust`, owned by root, mode 0755.
3. Export a consistent database backup with `sqlite3 "$STATE/gate.sqlite" ".backup $EVIDENCE/gate-before-switch.sqlite"` while neither controller is applying. Record `gate status` and `gate reconcile`. Redefine the guest function as `gate() { worker /usr/local/bin/release-gate-rust --bundle "$BUNDLE" --state-dir "$STATE" "$@"; }`. Check that installation ID and high-water mark agree.
4. Repeat Steps 6–8 using fresh filenames and higher sequences from `gate status`. Continue with the same inputs and evidence checks. The v1 and v2 OCI archives and registry manifests stay fixed. Follow the [live recovery check](recovery.md) on a disposable clone before comparing performance.
5. Enable `docker-registry.service` and Proxmox VM autostart only after the spike passes. Verify the services and reconcile the app after a reboot. Preserve the registry data, exact policy bundle, public signer, and a consistent database export. Keep the latest signed sequences and last known-good artifact outside the guest backup. Review receipts after 90 days and preserve replay history and the ledger high-water mark. During a restore, pause apply, compare the backup’s high-water mark to external receipts, recover any missing sequence history and reconcile live runtime before resuming.
6. Close the publisher tunnel on the Mac with `ssh -S "$LAB/publisher.sock" -O exit "release-publisher@$VM_IP"`. Run the [benchmarks](../bench/README.md) after both controllers pass live acceptance and failure recovery. Keep the AI proposal client on the backlog until that review is complete.
