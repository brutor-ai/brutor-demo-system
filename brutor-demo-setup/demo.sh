#!/usr/bin/env bash
# demo.sh: orchestrate the Brutor Demo System (DESIGN.md section 5.6).
#
# Runs against Brutor Agent Control Community Edition (or Enterprise), started
# from its download with Docker Compose.
#
#   ./demo.sh up          start SPIRE and register the agents' workload
#                         identities, build + start the MCP servers and the
#                         fraud agent, wait for their /health, run setup.py,
#                         start the screening agent
#   ./demo.sh spire       start SPIRE only: server (its bundle endpoint and the
#                         OIDC Discovery Provider on https, their certificates
#                         signed by the running Brutor Agent Control's
#                         installation CA; federated with the gateway's trust
#                         domain brutor.local), agent (attested with a
#                         one-time join token), and the registration entries
#                         of the two agents. First checks that the gateway's
#                         mutual-TLS listener answers on core:8443 (Brutor
#                         Agent Control started with ./docker-start.sh --with-spire
#                         --with-mtls) and stops when it does not
#   ./demo.sh provision   run setup.py only
#   ./demo.sh start       start (or restart) the screening agent
#   ./demo.sh status      curl the four /health endpoints + verify.py --brief
#   ./demo.sh logs [svc]  follow container logs
#   ./demo.sh down        stop the containers (keeps volumes; --volumes removes them)
#   ./demo.sh run-one [APP-id]
#                         process exactly one pending application on the running
#                         agent (default: the first id from applications_list_pending)
#   ./demo.sh approve [ID ...] | --all [--wait SECONDS] | --reject ID [...]
#                         held decisions, decided as the administrator through
#                         the Control Plane (approve.py): no arguments lists
#                         them, --all approves every pending one (unattended
#                         runs), --reject hands the application to manual
#                         review. The same decision as Mission Control ->
#                         Approvals in the Admin Console
#   ./demo.sh resolve     run one agent tick now, so decisions are applied
#                         without waiting for the next scheduled tick
#   ./demo.sh generate N  add N synthetic applications to the origination mock
#   ./demo.sh copied-key  ask the Control Plane for an API key bound to each
#                         agent (copied_key.py): an agent bound to pop or mtls
#                         takes none, so every request must be refused
#   ./demo.sh hooks-scene ENTERPRISE EDITION ONLY: the runtime hooks scene
#                         (verify.py --runtime-hooks): the agent's own write_file
#                         refused outside /letters/, a decline letter held, approved
#                         as the administrator, then written; the run timeline and
#                         the hook decisions read back
#   ./demo.sh consumption-scene
#                         the run policy that consumes the fraud screener's outcome
#                         (verify.py --consumption): a fresh screening passes, a stale
#                         one, a changed application and a forged verdict are refused,
#                         then audit, backtest and propose
#   ./demo.sh required-hooks-scene ENTERPRISE EDITION ONLY (verify.py --required-hooks):
#                         an agent without hooks refused when the AI System requires
#                         them; a delegate that joins its caller's run through hooks
#                         admitted, the same delegate without hooks refused
#   ./demo.sh acs-scene   ENTERPRISE EDITION ONLY (verify.py --acs): the customer's ACS
#                         manifests on a hooked letter, the agent's final output (a phone
#                         number redacted by a transform) and a gateway tool call; a stand-in
#                         for the customer's classifier endpoint must receive no request
#   ./demo.sh acs-dotnet-scene ENTERPRISE EDITION ONLY (verify.py --acs-dotnet): the same
#                         letters written from the .NET agent (BRUTOR_DOTNET_PACKAGES:
#                         the folder with the Brutor .nupkg files until nuget.org has them)
#   ./demo.sh fraud [--ttl SECONDS] [--hooks 0|1]
#                         recreate the fraud screener with another verdict lifetime
#                         or with / without runtime hooks (the scenes do it themselves)
#   ./demo.sh requeue APP-id [APP-id ...] | --all-skipped
#                         put applications the agent handed off to manual review
#                         (status needs_manual_review) back in the queue and
#                         clear them from the agent's skip list; --all-skipped
#                         re-queues every application on the agent's skip list
#
# Runtime hooks (Enterprise Edition): set BRUTOR_RUNTIME_HOOKS_WHEEL to the
# brutor-runtime-hooks wheel (the brutor-agent-auth wheel beside it) and
# BRUTOR_DEMO_RUNTIME_HOOKS=1 in .env; `start` builds the agent with them.
#
# Any extra arguments after `up` / `provision` are passed to setup.py
# (for example: ./demo.sh up --residency). `--portal-approver` is the
# Enterprise Edition variant: it also creates the underwriter as a User Portal
# user, and stops at once on a Community Edition gateway.

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$HERE"

COMPOSE_FILE="$HERE/docker-compose.yml"
PYTHON="${PYTHON:-python3}"

# The demo's SPIFFE trust domain (spire/server.conf) and the agents' workload
# identities: <value of the io.brutor.demo.workload label> <user id> <SPIFFE ID>.
# setup.py registers the same SPIFFE IDs as the agent identities' subjects.
SPIRE_TRUST_DOMAIN="borealis.example"
SPIRE_NODE_ID="spiffe://$SPIRE_TRUST_DOMAIN/brutor-demo/node"
SPIRE_WORKLOADS=(
  "screening-agent 10101 spiffe://$SPIRE_TRUST_DOMAIN/brutor-demo/screening-agent"
  "fraud-screener-agent 10102 spiffe://$SPIRE_TRUST_DOMAIN/brutor-demo/fraud-screener-agent"
  "dotnet-letters 10103 spiffe://$SPIRE_TRUST_DOMAIN/brutor-demo/dotnet-letters"
)
# The gateway's trust domain (the package's SPIRE) and its mutual-TLS listener.
# The demo's SPIRE federates with it (spire/server.conf); the workloads below
# are registered with -federatesWith it, so their Workload API returns its
# bundle, against which the fraud screener verifies the gateway's certificate.
GATEWAY_TRUST_DOMAIN="brutor.local"
GATEWAY_SPIFFE_ID="spiffe://$GATEWAY_TRUST_DOMAIN/brutor-core"
GATEWAY_MTLS_ADDRESS="core:8443"
SPIRE_FEDERATED_WORKLOADS=("fraud-screener-agent")

# Settings that .env may give: derived again once need_env has loaded it.
derive_settings() {
  NETWORK="${BRUTOR_NETWORK:-brutor-network}"
  COMPOSE=(docker compose -f "$COMPOSE_FILE")
  # SPIRE's workload attestor: docker (default; the SPIRE Agent reads the Docker
  # socket) or unix (the fallback without it; spire/README.md).
  SPIRE_WORKLOAD_ATTESTOR="${SPIRE_WORKLOAD_ATTESTOR:-docker}"
  case "$SPIRE_WORKLOAD_ATTESTOR" in
    docker) ;;
    unix) COMPOSE+=(-f "$HERE/spire/docker-compose.unix-attestor.yml") ;;
    *) printf 'SPIRE_WORKLOAD_ATTESTOR must be docker or unix, not %s\n' "$SPIRE_WORKLOAD_ATTESTOR" >&2; exit 1 ;;
  esac
  APPLICATIONS_URL="${APPLICATIONS_HOST_URL:-http://127.0.0.1:${APPLICATIONS_HOST_PORT:-3014}}"
  BUREAU_URL="${BUREAU_HOST_URL:-http://127.0.0.1:${BUREAU_HOST_PORT:-3015}}"
  FRAUD_URL="${FRAUD_HOST_URL:-http://127.0.0.1:${FRAUD_HOST_PORT:-9200}}"
  SCREENING_URL="${SCREENING_HOST_URL:-http://127.0.0.1:${SCREENING_HOST_PORT:-9201}}"
}
derive_settings

log()  { printf '\033[1m%s\033[0m\n' "$*"; }
ok()   { printf '  \033[32m✓\033[0m %s\n' "$*"; }
warn() { printf '  \033[33m⚠\033[0m %s\n' "$*"; }
die()  { printf '  \033[31m✗\033[0m %s\n' "$*" >&2; exit 1; }

need_env() {
  if [[ ! -f "$HERE/.env" ]]; then
    warn ".env not found; copying .env.example. Set OPENAI_API_KEY before provisioning."
    cp "$HERE/.env.example" "$HERE/.env"
  fi
  # Export .env so compose interpolation and setup.py both see it. A value that
  # is already exported in the shell wins over the file, so an operator can keep
  # OPENAI_API_KEY out of the file entirely (the template ships it empty, and a
  # plain `source` would blank the exported key). .demo.env is exported as well,
  # file wins there: the fraud service maps BRUTOR_API_KEY from
  # ${FRAUD_BRUTOR_API_KEY}, and compose interpolates from the shell, not from
  # env_file entries.
  load_env_file "$HERE/.env" keep
  if [[ -s "$HERE/.demo.env" ]]; then
    load_env_file "$HERE/.demo.env" override
  fi
  derive_settings
}

load_env_file() {
  # $1 = file, $2 = keep (existing non-empty shell value wins) | override
  local file="$1" mode="$2" line key val
  while IFS= read -r line || [[ -n "$line" ]]; do
    [[ "$line" =~ ^[[:space:]]*# ]] && continue
    [[ -z "${line//[[:space:]]/}" ]] && continue
    [[ "$line" == *=* ]] || continue
    key="${line%%=*}"; val="${line#*=}"
    key="${key//[[:space:]]/}"
    val="${val%\"}"; val="${val#\"}"
    if [[ "$mode" == "keep" && -n "${!key:-}" ]]; then continue; fi
    export "$key=$val"
  done < "$file"
}

need_network() {
  if ! docker network inspect "$NETWORK" >/dev/null 2>&1; then
    die "docker network '$NETWORK' does not exist. Start Brutor Agent Control first (./docker-start.sh in its folder creates the network). If your stack's network has another name, set BRUTOR_NETWORK in .env (docker network ls)."
  fi
}

need_demo_env() {
  # compose refuses to start the screening agent without .demo.env; the other
  # services tolerate its absence but read it when present.
  [[ -f "$HERE/.demo.env" ]] || : > "$HERE/.demo.env"
}

wait_health() {
  local name="$1" url="$2" tries="${3:-60}"
  local i
  for ((i = 1; i <= tries; i++)); do
    if curl -fsS --max-time 3 "$url/health" >/dev/null 2>&1; then
      ok "$name healthy ($url/health)"
      return 0
    fi
    sleep 2
  done
  die "$name did not become healthy at $url/health after $((tries * 2))s"
}

wait_url() {
  local name="$1" url="$2" tries="${3:-60}" i
  shift $(( $# < 3 ? $# : 3 ))
  for ((i = 1; i <= tries; i++)); do
    if curl -fsS --max-time 3 -o /dev/null "$@" "$url" 2>/dev/null; then
      ok "$name answers ($url)"
      return 0
    fi
    sleep 2
  done
  die "$name did not answer at $url after $((tries * 2))s"
}

check_health() {
  local name="$1" url="$2"
  local code
  code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 "$url/health" 2>/dev/null || true)"
  if [[ "$code" == "200" ]]; then ok "$name $url/health 200"; else warn "$name $url/health ${code:-unreachable}"; fi
}

cmd_provision() {
  need_env
  local extra=()
  if [[ "${EU_STRICT_RESIDENCY:-0}" == "1" ]]; then extra+=(--residency); fi
  log "Provisioning through the Control Plane (${CP_URL:-http://localhost:5050})"
  "$PYTHON" "$HERE/setup.py" ${extra[@]+"${extra[@]}"} "$@"
}

spire_server() {
  "${COMPOSE[@]}" exec -T brutor-demo-spire-server /opt/spire/bin/spire-server "$@"
}

# The demo's two HTTPS endpoints (the SPIRE Server's bundle endpoint, which the
# gateway fetches its trust bundle from, and the OIDC Discovery Provider) have
# certificates signed by the installation CA of the running Brutor Agent
# Control, which the gateway already trusts (BRUTOR_EXTRA_CA_FILE): no restart,
# no CA of the demo's own to hand over. The signing is that installation's own
# install-ca module, from its own Control Plane image, run with --existing-ca
# against its CA volume (docker-compose.yml, brutor-demo-spire-certs); the
# CA's key never leaves that volume. Both are found from the Control Plane
# container on $NETWORK and its Compose labels, whatever the project is called
# (Community or Enterprise package).
need_install_ca() {
  local plane project volume
  plane="$(docker ps --filter "network=$NETWORK" --filter "label=com.docker.compose.service=control-plane" \
    --format '{{.ID}}' | head -n 1)"
  [[ -n "$plane" ]] || die "no running Brutor Agent Control Control Plane on the docker network '$NETWORK'. Start Brutor Agent Control first (./docker-start.sh --with-spire --with-mtls in its folder)."
  project="$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$plane")"
  volume="$(docker volume ls -q --filter "label=com.docker.compose.project=$project" \
    --filter "label=com.docker.compose.volume=install_ca" | head -n 1)"
  [[ -n "$volume" ]] || die "Brutor Agent Control ($project) has no installation CA volume (install_ca). The demo's SPIRE serves https under that CA: use a release whose package has the install-ca job."
  export BRUTOR_INSTALL_CA_IMAGE BRUTOR_INSTALL_CA_VOLUME
  BRUTOR_INSTALL_CA_IMAGE="$(docker inspect -f '{{.Image}}' "$plane")"
  BRUTOR_INSTALL_CA_VOLUME="$volume"
}

spire_certificates() {
  need_install_ca
  log "Signing the bundle endpoint's and the OIDC Discovery Provider's certificates with Brutor Agent Control's installation CA"
  mkdir -p "$HERE/spire/runtime/install-ca"
  local out before after
  before="$(ca_fingerprint)"
  if ! out="$("${COMPOSE[@]}" --profile certificate run --rm --no-deps brutor-demo-spire-certs 2>&1)"; then
    printf '%s\n' "$out" >&2
    die "the certificates were not signed (above). An 'unrecognized arguments: --existing-ca' means a Brutor Agent Control build older than the demo needs."
  fi
  after="$(ca_fingerprint)"
  [[ -n "$after" ]] || die "Brutor Agent Control's installation CA certificate was not written to spire/runtime/install-ca/ca.crt"
  # The SPIRE Server trusts the package's bundle endpoint by this CA alone
  # (SSL_CERT_FILE), read once per process: a new CA needs a new process.
  CA_CHANGED=0
  [[ "$before" == "$after" ]] || CA_CHANGED=1
  ok "${out##*$'\n'} (CA volume $BRUTOR_INSTALL_CA_VOLUME)"
}

ca_fingerprint() {
  local ca="$HERE/spire/runtime/install-ca/ca.crt"
  [[ -s "$ca" ]] || return 0
  if command -v shasum >/dev/null 2>&1; then shasum -a 256 "$ca" | cut -d' ' -f1; else sha256sum "$ca" | cut -d' ' -f1; fi
}

# The mutual-TLS scene needs the gateway's mTLS listener (Brutor Agent Control
# started with ./docker-start.sh --with-spire --with-mtls). A TLS 1.3 handshake to
# core:8443 from inside the docker network, with the Control Plane's own image
# (no network but $NETWORK, a read-only root, no capability, nobody's uid):
# the listener must answer and present the gateway's SPIFFE ID. The server is
# not verified here (the fraud screener verifies it against its federated
# bundle on every connection); this only says whether the listener is there.
# Never skipped: without it the demo stops here, naming the command.
need_mtls_listener() {
  need_install_ca
  log "Checking the gateway's mutual-TLS listener ($GATEWAY_MTLS_ADDRESS)"
  local out
  if ! out="$(docker run --rm --network "$NETWORK" --read-only --cap-drop ALL \
      --security-opt no-new-privileges:true --user 65534:65534 --entrypoint python \
      "$BRUTOR_INSTALL_CA_IMAGE" -I -c "$MTLS_PREFLIGHT" "$GATEWAY_MTLS_ADDRESS" "$GATEWAY_SPIFFE_ID" 2>&1)"; then
    die "no mutual-TLS listener at $GATEWAY_MTLS_ADDRESS on the docker network '$NETWORK' (${out##*$'\n'}). The demo's fraud screener presents its X.509-SVID there: start Brutor Agent Control with ./docker-start.sh --with-spire --with-mtls (in its folder), then run this again."
  fi
  ok "${out##*$'\n'}"
}

# argv: host:port, the SPIFFE ID the gateway's certificate must carry.
MTLS_PREFLIGHT='
import socket, ssl, sys
from cryptography import x509
host, _, port = sys.argv[1].rpartition(":")
want = sys.argv[2]
context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
context.minimum_version = ssl.TLSVersion.TLSv1_3
context.check_hostname = False
context.verify_mode = ssl.CERT_NONE
try:
    with socket.create_connection((host, int(port)), timeout=10) as raw:
        with context.wrap_socket(raw, server_hostname=host) as tls:
            der = tls.getpeercert(binary_form=True)
except OSError as exc:
    sys.exit(f"{type(exc).__name__}: {exc}")
cert = x509.load_der_x509_certificate(der)
try:
    uris = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(
        x509.UniformResourceIdentifier)
except x509.ExtensionNotFound:
    uris = []
if uris != [want]:
    sys.exit(f"the listener answers, but its certificate names {uris or "no SPIFFE ID"}, not {want}")
print(f"the gateway answers TLS 1.3 at {sys.argv[1]} as {want}")
'

# The fraud screener's entry federates with the gateway's trust domain, and
# SPIRE refuses such an entry until it holds that domain's bundle: wait for
# the first fetch from the package's bundle endpoint.
wait_federated_bundle() {
  local deadline=$((SECONDS + 90))
  log "Waiting for the bundle of $GATEWAY_TRUST_DOMAIN (https://spire-server:8444, the package's SPIRE)"
  until spire_server bundle list -id "spiffe://$GATEWAY_TRUST_DOMAIN" -format pem >/dev/null 2>&1; do
    if (( SECONDS >= deadline )); then
      "${COMPOSE[@]}" logs --tail 5 brutor-demo-spire-server >&2 || true
      die "the demo's SPIRE Server has no bundle of $GATEWAY_TRUST_DOMAIN after 90 s (its log above): Brutor Agent Control must run with ./docker-start.sh --with-spire --with-mtls on the docker network '$NETWORK', and its bundle endpoint https://spire-server:8444 must verify under the installation CA in $HERE/spire/runtime/install-ca/ca.crt (BRUTOR_PACKAGE_CA_FILE)."
    fi
    sleep 2
  done
  ok "federated with $GATEWAY_TRUST_DOMAIN"
}

cmd_spire() {
  need_env
  need_network
  need_mtls_listener
  spire_certificates
  log "Starting SPIRE: server and OIDC Discovery Provider"
  if [[ "$CA_CHANGED" == "1" ]]; then
    # A new installation CA: a new server process, so it trusts the new CA.
    "${COMPOSE[@]}" up -d --wait --force-recreate brutor-demo-spire-server
  fi
  "${COMPOSE[@]}" up -d --wait brutor-demo-spire-server brutor-demo-spire-oidc
  # Verified against the installation CA, as the gateway verifies it.
  wait_url "brutor-demo-spire-oidc" "https://localhost:${SPIRE_OIDC_HOST_PORT:-9208}/keys" 60 \
    --cacert "$HERE/spire/runtime/install-ca/ca.crt"
  # The agent trusts the server by its CA bundle (public), not by a first contact.
  mkdir -p "$HERE/spire/runtime"
  spire_server bundle show -format pem > "$HERE/spire/runtime/bundle.pem"
  if [[ "$(docker inspect -f '{{.State.Health.Status}}' brutor-demo-spire-agent 2>/dev/null || true)" == "healthy" ]]; then
    # Already attested: it renews its own identity from its data volume. Brought
    # up again so a changed configuration (SPIRE_WORKLOAD_ATTESTOR) applies.
    "${COMPOSE[@]}" up -d --wait brutor-demo-spire-agent
    ok "brutor-demo-spire-agent attested"
  else
    log "Attesting the SPIRE Agent with a one-time join token"
    # The token stays in this shell; it is single-use and expires in 10 minutes.
    local token
    token="$(spire_server token generate -spiffeID "$SPIRE_NODE_ID" -ttl 600 | sed -n 's/^Token: //p')"
    [[ -n "$token" ]] || die "spire-server generated no join token"
    SPIRE_JOIN_TOKEN="$token" "${COMPOSE[@]}" up -d --force-recreate --wait brutor-demo-spire-agent
    token=""
    ok "brutor-demo-spire-agent attested as $SPIRE_NODE_ID"
  fi
  wait_federated_bundle
  log "Registering the agents' workload identities ($SPIRE_WORKLOAD_ATTESTOR attestor)"
  local w label uid id selector entry note
  local federates
  for w in "${SPIRE_WORKLOADS[@]}"; do
    read -r label uid id <<<"$w"
    if [[ "$SPIRE_WORKLOAD_ATTESTOR" == "unix" ]]; then
      selector="unix:uid:$uid"
    else
      selector="docker:label:io.brutor.demo.workload:$label"
    fi
    federates=""
    note=""
    if [[ " ${SPIRE_FEDERATED_WORKLOADS[*]} " == *" $label "* ]]; then
      federates="spiffe://$GATEWAY_TRUST_DOMAIN"
      note=", federates with $GATEWAY_TRUST_DOMAIN"
    fi
    entry="$(spire_server entry show -spiffeID "$id" -selector "$selector" || true)"
    if grep -q "^Entry ID" <<<"$entry"; then
      if [[ -n "$federates" ]] && ! grep -Eq "^FederatesWith +: +$GATEWAY_TRUST_DOMAIN$" <<<"$entry"; then
        spire_server entry update -entryID "$(sed -n 's/^Entry ID *: *//p' <<<"$entry" | head -n 1)" \
          -parentID "$SPIRE_NODE_ID" -spiffeID "$id" -selector "$selector" -federatesWith "$federates" >/dev/null \
          || die "could not federate $id with $GATEWAY_TRUST_DOMAIN"
        ok "$id ($selector) now federates with $GATEWAY_TRUST_DOMAIN"
      else
        ok "$id ($selector)$note"
      fi
    elif [[ -n "$federates" ]]; then
      spire_server entry create -parentID "$SPIRE_NODE_ID" -spiffeID "$id" -selector "$selector" \
        -federatesWith "$federates" >/dev/null || die "could not register $id"
      ok "$id ($selector) registered$note"
    else
      spire_server entry create -parentID "$SPIRE_NODE_ID" -spiffeID "$id" -selector "$selector" >/dev/null \
        || die "could not register $id"
      ok "$id ($selector) registered"
    fi
  done
}

cmd_up() {
  need_env
  need_network
  need_demo_env
  cmd_spire
  log "Building and starting the MCP servers and the fraud agent"
  "${COMPOSE[@]}" up -d --build applications-mcp credit-bureau-mcp fraud-screener-agent
  log "Waiting for health"
  wait_health "applications-mcp" "$APPLICATIONS_URL"
  wait_health "credit-bureau-mcp" "$BUREAU_URL"
  wait_health "fraud-screener-agent" "$FRAUD_URL"
  cmd_provision "$@"
  # The fraud agent read .demo.env at start; restart it so it runs with the
  # credential setup.py wrote there (BRUTOR_CREDENTIAL).
  log "Restarting the fraud agent with .demo.env"
  need_env   # re-export: .demo.env now holds BRUTOR_CREDENTIAL
  "${COMPOSE[@]}" up -d --force-recreate fraud-screener-agent
  wait_health "fraud-screener-agent" "$FRAUD_URL"
  cmd_start
}

# The agent image installs the runtime hooks extra from the wheels staged in
# its wheels/ directory (git-ignored): BRUTOR_RUNTIME_HOOKS_WHEEL and the
# brutor-agent-auth wheel beside it. Without the variable nothing is staged and
# the image is the Community one; BRUTOR_DEMO_RUNTIME_HOOKS=1 then stops the
# agent at start, as it must.
stage_runtime_hooks_wheels() {
  # Both agents: the screening agent writes the letters, the fraud screener joins its caller's run.
  local dirs=("$HERE/../brutor-demo-screening-agent/wheels" "$HERE/../brutor-demo-fraud-screener-agent/wheels")
  local dir wheel="${BRUTOR_RUNTIME_HOOKS_WHEEL:-}" auth
  for dir in "${dirs[@]}"; do rm -f "$dir"/*.whl; done
  if [[ -z "$wheel" ]]; then
    [[ "${BRUTOR_DEMO_RUNTIME_HOOKS:-0}" == "1" ]] \
      && die "BRUTOR_DEMO_RUNTIME_HOOKS=1 needs BRUTOR_RUNTIME_HOOKS_WHEEL (the brutor-runtime-hooks wheel)"
    return 0
  fi
  [[ -f "$wheel" && "$(basename "$wheel")" == brutor_runtime_hooks-*.whl ]] \
    || die "BRUTOR_RUNTIME_HOOKS_WHEEL is not a brutor-runtime-hooks wheel: $wheel"
  for dir in "${dirs[@]}"; do
    cp "$wheel" "$dir/"
    for auth in "$(dirname "$wheel")"/brutor_agent_auth-*.whl; do
      [[ -f "$auth" ]] && cp "$auth" "$dir/"
    done
  done
  ok "runtime hooks: $(basename "$wheel") staged for both agent images"
}

cmd_start() {
  need_env
  need_network
  [[ -s "$HERE/.demo.env" ]] || die ".demo.env is empty; run ./demo.sh provision first"
  stage_runtime_hooks_wheels
  if [[ "${BRUTOR_DEMO_RUNTIME_HOOKS:-0}" == "1" ]]; then
    log "Rebuilding the fraud screener with runtime hooks (it joins its caller's run)"
    "${COMPOSE[@]}" up -d --build --no-deps --force-recreate fraud-screener-agent
    wait_health "fraud-screener-agent" "$FRAUD_URL"
  fi
  log "Starting the screening agent"
  "${COMPOSE[@]}" --profile agent up -d --build --no-deps screening-agent
  wait_health "screening-agent" "$SCREENING_URL" 45
  log "First tick runs at start; one run per pending application. Watch: ./demo.sh logs screening-agent"
}

cmd_status() {
  need_env
  log "Containers"
  "${COMPOSE[@]}" --profile agent ps || true
  log "Health"
  check_health "applications-mcp" "$APPLICATIONS_URL"
  check_health "credit-bureau-mcp" "$BUREAU_URL"
  check_health "fraud-screener-agent" "$FRAUD_URL"
  check_health "screening-agent" "$SCREENING_URL"
  log "Gateway view"
  "$PYTHON" "$HERE/verify.py" --brief || true
}

cmd_logs() {
  "${COMPOSE[@]}" --profile agent logs -f --tail=200 "$@"
}

# One JSON-RPC tools/call against the applications MCP (stateless streamable
# HTTP, json_response on, so no initialize handshake is needed; same shape as
# brutor-demo-applications-mcp/smoke.sh). Prints the response body.
mcp_call() {
  local tool="$1" args="${2:-}"
  [[ -n "$args" ]] || args='{}'
  curl -sS --fail --max-time 10 -X POST "$APPLICATIONS_URL/mcp" \
    -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
    -d "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/call\",\"params\":{\"name\":\"$tool\",\"arguments\":$args}}"
}

first_pending_id() {
  # The tool returns the JSON array as one text item; the id pattern is
  # APP-<yyyymmdd>-<seq>, so a grep on the raw body is enough (no jq needed).
  # Skip applications the agent already holds for an underwriter (the agent
  # refuses them anyway); the store lives in the agent container's /data.
  local body held id
  body="$(mcp_call applications_list_pending '{"limit":50}' 2>/dev/null || true)"
  held="$(docker exec brutor-demo-screening-agent cat /data/pending_approvals.json 2>/dev/null \
          | grep -o 'APP-[0-9]\{8\}-[0-9]\{1,\}' | sort -u || true)"
  for id in $(printf '%s' "$body" | grep -o 'APP-[0-9]\{8\}-[0-9]\{1,\}'); do
    if ! printf '%s\n' "$held" | grep -qx "$id"; then
      printf '%s' "$id"
      return 0
    fi
  done
  return 0
}

cmd_run_one() {
  local app_id="${1:-}"
  need_env   # the applications server's host URL (APPLICATIONS_HOST_URL) is in .env
  docker inspect -f '{{.State.Running}}' brutor-demo-screening-agent 2>/dev/null | grep -q true \
    || die "brutor-demo-screening-agent is not running; ./demo.sh start first"
  if [[ -z "$app_id" ]]; then
    app_id="$(first_pending_id)"
    [[ -n "$app_id" ]] || die "no pending application at $APPLICATIONS_URL/mcp; try ./demo.sh generate 1"
    log "Screening the first pending application $app_id"
  else
    log "Screening $app_id"
  fi
  # One process, one run: `--application` never starts the health server, so
  # it does not collide with the scheduler already running in the container.
  docker exec brutor-demo-screening-agent python -m screening_agent --application "$app_id"
}

cmd_copied_key() {
  need_env
  "$PYTHON" "$HERE/copied_key.py" "$@"
}

cmd_approve() {
  need_env
  "$PYTHON" "$HERE/approve.py" "$@"
}

cmd_resolve() {
  need_running brutor-demo-screening-agent
  log "One tick now: the agent polls its held decisions and applies what was decided"
  # `--once` runs one whole tick in its own process and exits (it never starts
  # the health server): held decisions are polled first, then up to
  # MAX_PER_TICK pending applications are screened, as on a scheduled tick.
  docker exec brutor-demo-screening-agent python -m screening_agent --once
}

cmd_generate() {
  local count="${1:-1}"
  [[ "$count" =~ ^[0-9]+$ && "$count" -ge 1 ]] || die "usage: ./demo.sh generate N (N >= 1)"
  docker inspect -f '{{.State.Running}}' brutor-demo-applications-mcp 2>/dev/null | grep -q true \
    || die "brutor-demo-applications-mcp is not running; ./demo.sh up first"
  log "Adding $count synthetic application(s)"
  docker exec brutor-demo-applications-mcp python -m applications_mcp.generate --count "$count"
  ok "the next tick (or ./demo.sh run-one) picks them up"
}

need_running() {
  docker inspect -f '{{.State.Running}}' "$1" 2>/dev/null | grep -q true \
    || die "$1 is not running; ./demo.sh up first"
}

cmd_requeue() {
  [[ $# -ge 1 ]] || die "usage: ./demo.sh requeue APP-id [APP-id ...] | --all-skipped"
  need_running brutor-demo-applications-mcp
  need_running brutor-demo-screening-agent
  local ids=() out id
  if [[ "$1" == "--all-skipped" ]]; then
    [[ $# -eq 1 ]] || die "--all-skipped takes no ids"
    log "Clearing the agent's skip list"
    out="$(docker exec brutor-demo-screening-agent python -m screening_agent --requeue-all-skipped)"
    printf '%s\n' "$out"
    for id in $(printf '%s\n' "$out" | grep 'released from the skip list' | grep -o 'APP-[0-9]\{8\}-[0-9]\{1,\}'); do
      ids+=("$id")
    done
    if [[ ${#ids[@]} -eq 0 ]]; then
      ok "nothing was skipped"
      return 0
    fi
  else
    for id in "$@"; do
      [[ "$id" =~ ^APP-[0-9]{8}-[0-9]+$ ]] || die "not an application id: $id"
      ids+=("$id")
    done
    log "Clearing the agent's skip list"
    docker exec brutor-demo-screening-agent python -m screening_agent --requeue "${ids[@]}"
  fi
  log "Moving them back to received in the origination system"
  # Exit 1 means an id was not found; the rest were still re-queued.
  docker exec brutor-demo-applications-mcp python -m applications_mcp.requeue "${ids[@]}" || true
  ok "the next tick screens them again (./demo.sh logs screening-agent)"
}

cmd_hooks_scene() {
  need_env
  need_running brutor-demo-screening-agent
  log "Runtime hooks scene (Enterprise Edition)"
  "$PYTHON" "$HERE/verify.py" --runtime-hooks "$@"
}

cmd_consumption_scene() {
  need_env
  need_running brutor-demo-screening-agent
  log "Consumption scene: the recommendation consumes the screening"
  "$PYTHON" "$HERE/verify.py" --consumption "$@"
}

cmd_required_hooks_scene() {
  need_env
  need_running brutor-demo-screening-agent
  log "Required hooks scene (Enterprise Edition)"
  "$PYTHON" "$HERE/verify.py" --required-hooks "$@"
}

cmd_acs_scene() {
  need_env
  need_running brutor-demo-screening-agent
  # The stand-in for the customer's classifier endpoint (classifier.lending.example): it counts what
  # connects, and the scene requires that nothing did. Started here, so the count is of this scene.
  log "Starting the stand-in classifier endpoint"
  "${COMPOSE[@]}" up -d classifier-standin
  wait_health "classifier-standin" "${CLASSIFIER_STANDIN_URL:-http://127.0.0.1:${CLASSIFIER_HOST_PORT:-3016}}"
  log "Customer ACS manifests scene (Enterprise Edition)"
  "$PYTHON" "$HERE/verify.py" --acs "$@"
}

# The .NET agent's image restores the Brutor packages from packages/ (git-ignored):
# BRUTOR_DOTNET_PACKAGES is the folder that holds Brutor.RuntimeHooks, Brutor.AgentAuth and
# Brutor.AgentAuth.Spiffe .nupkg files. Without it the image restores from nuget.org.
stage_dotnet_packages() {
  local dir="$HERE/../brutor-demo-dotnet-letters/packages" src="${BRUTOR_DOTNET_PACKAGES:-}"
  rm -f "$dir"/*.nupkg
  [[ -z "$src" ]] && return 0
  [[ -d "$src" ]] || die "BRUTOR_DOTNET_PACKAGES is not a folder: $src"
  cp "$src"/*.nupkg "$dir/" || die "no .nupkg files in $src"
  ok ".NET packages staged for the image: $(cd "$dir" && ls *.nupkg | tr '\n' ' ')"
}

cmd_acs_dotnet_scene() {
  need_env
  stage_dotnet_packages
  log "Building the .NET letters agent"
  "${COMPOSE[@]}" --profile dotnet build dotnet-letters
  log "Customer ACS manifests scene from .NET (Enterprise Edition)"
  "$PYTHON" "$HERE/verify.py" --acs-dotnet "$@"
}

# Recreate the fraud screener with another verdict lifetime and / or with or without
# runtime hooks; the values are the compose variables FRAUD_VERDICT_TTL_SECONDS and
# FRAUD_RUNTIME_HOOKS. Without options it recreates it as .env says.
cmd_fraud() {
  need_env
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --ttl)   export FRAUD_VERDICT_TTL_SECONDS="${2:?--ttl SECONDS}"; shift 2 ;;
      --hooks) export FRAUD_RUNTIME_HOOKS="${2:?--hooks 0|1}"; shift 2 ;;
      *) die "usage: ./demo.sh fraud [--ttl SECONDS] [--hooks 0|1]" ;;
    esac
  done
  log "Recreating the fraud screener (verdict lifetime ${FRAUD_VERDICT_TTL_SECONDS:-600} s, hooks ${FRAUD_RUNTIME_HOOKS:-${BRUTOR_DEMO_RUNTIME_HOOKS:-0}})"
  "${COMPOSE[@]}" up -d --force-recreate --no-deps fraud-screener-agent
  wait_health "fraud-screener-agent" "$FRAUD_URL"
}

cmd_down() {
  local args=()
  if [[ "${1:-}" == "--volumes" ]]; then args+=(--volumes); fi
  "${COMPOSE[@]}" --profile agent down ${args[@]+"${args[@]}"}
  if [[ "${1:-}" == "--volumes" ]]; then
    rm -f "$HERE/spire/runtime/bundle.pem" "$HERE/spire/runtime/install-ca/ca.crt"
  fi
  ok "stopped${1:+ (volumes removed)}"
}

usage() {
  sed -n '2,67p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

case "${1:-}" in
  up)        shift; cmd_up "$@" ;;
  spire)     shift; cmd_spire ;;
  copied-key) shift; cmd_copied_key "$@" ;;
  provision) shift; cmd_provision "$@" ;;
  start)     shift; cmd_start ;;
  status)    shift; cmd_status ;;
  logs)      shift; cmd_logs "$@" ;;
  down)      shift; cmd_down "$@" ;;
  run-one)   shift; cmd_run_one "${1:-}" ;;
  approve)   shift; cmd_approve "$@" ;;
  resolve)   shift; cmd_resolve ;;
  generate)  shift; cmd_generate "${1:-}" ;;
  requeue)   shift; cmd_requeue "$@" ;;
  hooks-scene) shift; cmd_hooks_scene "$@" ;;
  consumption-scene) shift; cmd_consumption_scene "$@" ;;
  required-hooks-scene) shift; cmd_required_hooks_scene "$@" ;;
  acs-scene) shift; cmd_acs_scene "$@" ;;
  acs-dotnet-scene) shift; cmd_acs_dotnet_scene "$@" ;;
  fraud) shift; cmd_fraud "$@" ;;
  ""|-h|--help|help) usage ;;
  *) usage; die "unknown command: $1" ;;
esac
