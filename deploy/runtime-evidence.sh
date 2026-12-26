#!/usr/bin/env bash
set -euo pipefail
socket=$1
expected_config=$2
expected_version=$3

[[ "$socket" =~ ^unix:///run/user/[0-9]+/docker\.sock$ ]]
[[ "$expected_config" =~ ^sha256:[0-9a-f]{64}$ ]]
[[ "$expected_version" == v1 || "$expected_version" == v2 ]]
docker_worker() { /usr/bin/docker --host "$socket" "$@"; }

containers=$(docker_worker container ls --all --no-trunc --quiet \
  --filter label=com.docker.compose.project=releasegate \
  --filter label=com.docker.compose.service=app)
[[ "$containers" =~ ^[0-9a-f]{64}$ ]]
info=$(docker_worker container inspect \
  --format '{{.Id}} {{.Image}} {{.State.Running}}' "$containers")
read -r id image running <<< "$info"
[[ "$id" == "$containers" && "$image" == "$expected_config" && "$running" == true ]]
version=$(curl --disable --noproxy '*' --fail --silent --show-error --max-time 4 http://127.0.0.1:18080/)
health=$(curl --disable --noproxy '*' --fail --silent --show-error --max-time 4 http://127.0.0.1:18080/healthz)
[[ "$version" == "release-demo $expected_version" && "$health" == ok ]]
printf 'container_id=%s\nimage_id=%s\napp=%s\nhealth=%s\n' "$id" "$image" "$version" "$health"
