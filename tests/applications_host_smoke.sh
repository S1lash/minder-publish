#!/usr/bin/env bash
# On a disposable Ubuntu x86-64 host, run from a fresh source checkout with a signed runsc archive.
set -Eeuo pipefail

phase="check disposable host and checkout"
trap 'printf "Applications smoke failed during %s near line %s\n" "$phase" "$LINENO" >&2' ERR

begin() {
  phase=$1
  printf '\nApplications smoke will %s\n' "$phase"
}

test "$#" -eq 1
runsc_package=$(realpath "$1")
test -f "$runsc_package"
test ! -e .env
test ! -e /etc/minder-publish-runner
test ! -e /opt/minder-publish-runner
test ! -e /var/lib/minder-publish-runner
if sudo docker volume inspect minder-publish_publish-data >/dev/null 2>&1; then
  echo "The host smoke test needs a disposable host with no Publish volume." >&2
  exit 1
fi

scratch=$(mktemp -d)
host=publish.example.com
control="https://$host"
api="$control/api/v1/apps"
run_admin() { sudo python3 /opt/minder-publish-runner/deploy/runner_admin.py "$@"; }
compose() {
  sudo docker compose -f compose.yaml -f "$scratch/loopback.yaml" "$@"
}
with_apps() {
  compose --env-file .env --env-file /etc/minder-publish-runner/compose.env \
    -f deploy/applications/compose.applications.yaml "$@"
}
cat > "$scratch/loopback.yaml" <<'YAML'
services:
  proxy:
    ports: !override ["127.0.0.1:443:8443"]
YAML

cleanup() {
  local status=$?
  trap - ERR EXIT
  set +e
  if test "$status" -ne 0; then
    compose ps --all
  fi
  compose down --volumes >/dev/null
  if test -f /opt/minder-publish-runner/deploy/runner_admin.py; then
    run_admin disable
  fi
  rm -rf -- "$scratch"
  exit "$status"
}
trap cleanup EXIT

request() {
  local target=$1
  shift
  curl --silent --show-error --max-time 100 --noproxy '*' \
    --cacert "$scratch/fullchain.pem" --resolve "$target:443:127.0.0.1" "$@"
}

owner() {
  request "$host" --fail-with-body -b "$scratch/owner.cookies" -H "Origin: $control" \
    -H "X-CSRF-Token: $csrf" "$@"
}

expect_status() {
  local expected=$1 label=$2 actual
  shift 2
  actual=$("$@" --output /dev/null --write-out '%{http_code}')
  printf '%s returned HTTP %s, expected %s\n' "$label" "$actual" "$expected"
  test "$actual" = "$expected"
}

expect_applications() {
  local expected=$1 actual
  actual=$(owner "$control/api/v1/capabilities" |
    jq -r 'if (.data.applications | type) == "boolean" then .data.applications else "missing" end')
  printf 'Applications capability is %s, expected %s\n' "$actual" "$expected"
  test "$actual" = "$expected"
}

begin 'build and start the standard files and sites service'
cp .env.example .env
python3 deploy/publish/render_config.py --env-file .env --output deploy/publish/nginx.conf
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 2 \
  -subj "/CN=$host" -addext "subjectAltName=DNS:$host,DNS:*.$host" \
  -keyout "$scratch/privkey.pem" -out "$scratch/fullchain.pem"
sudo install -d -m 0750 -o 101 -g 101 deploy/publish/tls
sudo install -m 0400 -o 101 -g 101 "$scratch/fullchain.pem" deploy/publish/tls/fullchain.pem
sudo install -m 0400 -o 101 -g 101 "$scratch/privkey.pem" deploy/publish/tls/privkey.pem
compose build
password=$(openssl rand -hex 24)
printf '%s\n' "$password" | compose run --rm --no-deps -T app bootstrap --username owner --password-stdin
compose up -d --wait --wait-timeout 100
begin 'verify HTTPS and sign in as the owner'
expect_status 200 'Control health check' request "$host" "$control/healthz"
login=$(printf '{"username":"owner","password":"%s"}' "$password" |
  request "$host" --fail -c "$scratch/owner.cookies" -H "Origin: $control" \
    -H 'Content-Type: application/json' --data-binary @- "$control/api/v1/auth/login")
csrf=$(jq -er .data.csrf_token <<< "$login")
begin 'check Applications are disabled for the signed-in owner'
expect_status 401 'Signed-out capabilities request' request "$host" "$control/api/v1/capabilities"
expect_applications false
expect_status 404 'Unavailable application catalog after legacy routing' request "$host" --location \
  -b "$scratch/owner.cookies" "$api"

begin 'verify the host and prepare the public runner'
sudo python3 deploy/applications/runner_admin.py preflight
df -h /var/lib
sudo python3 deploy/applications/runner_admin.py prepare --runsc-deb "$runsc_package"
begin 'enable Applications and verify the runner connection'
run_admin start
with_apps up -d --wait --wait-timeout 100
run_admin verify
expect_applications true

runner_identity=/etc/minder-publish-runner/identity
runner_url=$(sudo jq -er .url "$runner_identity/control/control.json")
if sudo curl --silent --max-time 5 --cacert "$runner_identity/ca.crt" "$runner_url/v1/ready" >/dev/null; then
  echo "Unexpected response from the runner without a client certificate." >&2
  exit 1
fi

begin 'build two Linux image archives and launch the first approved build'
mkdir "$scratch/build"
cat > "$scratch/build/Dockerfile" <<'DOCKERFILE'
FROM scratch
COPY service /service
USER 10001:10001
EXPOSE 8080
ENTRYPOINT ["/service"]
DOCKERFILE
for release in 1 2; do
  cc -static -Wall -Wextra -Werror -O2 "-DREVISION=$release" tests/fixtures/application_host_counter.c \
    -o "$scratch/build/service"
  sudo docker build --platform linux/amd64 --provenance=false --sbom=false \
    -t "minder-publish-acceptance:$release" "$scratch/build"
  sudo docker image save --platform linux/amd64 "minder-publish-acceptance:$release" \
    > "$scratch/counter-$release.tar"
  tar -xOf "$scratch/counter-$release.tar" manifest.json | jq -e 'length == 1'
  tar -xOf "$scratch/counter-$release.tar" index.json | jq -e '.manifests | length == 1'
  tar -tf "$scratch/counter-$release.tar" > "$scratch/archive-$release.txt"
  grep -Fxq oci-layout "$scratch/archive-$release.txt"
  grep -Fxq manifest.json "$scratch/archive-$release.txt"
done

draft=$(printf '{"request_id":"%s","name":"Acceptance counter","storage_mib":24}' "$(openssl rand -hex 16)" |
  owner -H 'Content-Type: application/json' --data-binary @- "$api/drafts")
id=$(jq -er .data.id <<< "$draft")
stage_revision() {
  local release=$1 version=${2:-} archive digest
  local headers=()
  archive="$scratch/counter-$release.tar"
  digest=$(sha256sum "$archive")
  digest=${digest%% *}
  if test -n "$version"; then
    headers=(-H "X-Publish-Expected-Version: $version")
  fi
  owner -X PUT -H 'Content-Type: application/octet-stream' -H "X-Publish-Request-Id: $(openssl rand -hex 16)" \
    "${headers[@]}" --data-binary "@$archive" "$api/$id/images/sha256:$digest"
}
start_revision() {
  jq -c '.data | {revision_id:.id,digest,expected_version:.app.version}' |
    owner -H 'Content-Type: application/json' --data-binary @- "$api/$id/start"
}
first_staged=$(stage_revision 1)
first=$(start_revision <<< "$first_staged")
private_docker() { sudo docker --host unix:///run/minder-publish-runner/docker.sock "$@"; }
sandbox=$(private_docker ps -q)
test -n "$sandbox"
private_docker inspect "$sandbox" | jq -e 'length == 1 and (.[0].HostConfig |
  .Runtime == "runsc" and .NetworkMode == "none"
  and .Privileged == false and .ReadonlyRootfs == true and .Memory > 0 and .PidsLimit > 0)'
sandbox_pid=$(private_docker inspect --format '{{.State.Pid}}' "$sandbox")
sudo grep -Eq '(^|/)minder-publish-apps\.slice(/|$)' "/proc/$sandbox_pid/cgroup"
short_url=$(jq -er .data.short_url <<< "$first")
open_url=$(jq -er .data.open_url <<< "$first")
origin="https://a-$id.$host"
app_host=${origin#https://}
expect_status 404 'Signed-out private application link' request "$host" "$short_url"

open_app() {
  local ticket
  ticket=$(owner "$open_url" | sed -n 's/.*name="ticket" value="\([^"]*\)".*/\1/p')
  test -n "$ticket"
  request "$app_host" --fail -c "$scratch/viewer.cookies" -H "Origin: $control" \
    --data-urlencode "ticket=$ticket" "$origin/__mp/app/session" >/dev/null
  request "$app_host" --fail -b "$scratch/viewer.cookies" "$origin/__mp/app/landing" >/dev/null
}
begin 'open the owner link and write persistent data'
open_app
request "$app_host" --fail -b "$scratch/viewer.cookies" -H "Origin: $origin" -X POST "$origin/" |
  grep -Fx 'revision=1 value=41'
begin 'update the application and verify the link and persisted data'
next_staged=$(stage_revision 2 "$(jq -er .data.version <<< "$first")")
next=$(start_revision <<< "$next_staged")
test "$(jq -er .data.short_url <<< "$next")" = "$short_url"
test "$(jq -er .data.open_url <<< "$next")" = "$open_url"
open_app
request "$app_host" --fail -b "$scratch/viewer.cookies" "$origin/" | grep -Fx 'revision=2 value=41'
owner "$api" | jq -e '.data.usage.capacity.slots.used == 1 and .data.usage.capacity.storage_mib.used == 24'
begin 'delete the application and release its storage and slot'
owner -X DELETE -H "X-Publish-Expected-Version: $(jq -er .data.version <<< "$next")" "$api/$id" |
  jq -e '.data.status == "deleted"'
owner "$api" | jq -e '.data.usage.capacity.slots.used == 0 and .data.usage.capacity.storage_mib.used == 0'
expect_status 404 'Deleted application link' request "$host" -b "$scratch/owner.cookies" "$short_url"

begin 'disable Applications and confirm file and site mode'
compose up -d --wait --wait-timeout 100
run_admin disable
expect_applications false
expect_status 404 'Unavailable application catalog after legacy routing' request "$host" --location \
  -b "$scratch/owner.cookies" "$api"
expect_status 200 'Control health check' request "$host" "$control/healthz"

begin 'renew the private identity and verify the new pins'
prior_pin=$(sudo jq -er .peer_sha256 "$runner_identity/control/control.json")
renewal=$(run_admin renew)
printf '%s\n' "$renewal"
backup=$(sed -n 's/^Previous identity preserved at //p' <<< "$renewal")
test -n "$backup"
test "$(sudo jq -er .peer_sha256 "$runner_identity/control/control.json")" != "$prior_pin"
run_admin start
with_apps up -d --wait --wait-timeout 100
run_admin verify
expect_applications true
begin 'restore the previous private identity and verify the rollback'
compose up -d --wait --wait-timeout 100
run_admin disable
run_admin restore-identity --from-backup "$backup"
test "$(sudo jq -er .peer_sha256 "$runner_identity/control/control.json")" = "$prior_pin"
run_admin start
with_apps up -d --wait --wait-timeout 100
run_admin verify
expect_applications true
