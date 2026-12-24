#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if ! command -v docker >/dev/null 2>&1; then
  echo "Docker is required to start the bank sidecars." >&2
  exit 1
fi

PICSOU_TAG="${PICSOU_TAG:-latest}"

generate_key() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 32
  else
    python3 -c 'import secrets; print(secrets.token_hex(32))'
  fi
}

DEFAULT_KEY="${FOLIO_SIDECAR_KEY:-${APP_SIDECAR_API_KEY:-}}"
if [[ -z "$DEFAULT_KEY" ]]; then
  DEFAULT_KEY="$(generate_key)"
fi

export APP_SIDECAR_API_KEY="${APP_SIDECAR_API_KEY:-$DEFAULT_KEY}"
export FOLIO_SIDECAR_KEY="${FOLIO_SIDECAR_KEY:-$DEFAULT_KEY}"
export FOLIO_CREDIT_AGRICOLE_KEY="${FOLIO_CREDIT_AGRICOLE_KEY:-$DEFAULT_KEY}"
export FOLIO_REVOLUT_KEY="${FOLIO_REVOLUT_KEY:-$DEFAULT_KEY}"
export FOLIO_TR_KEY="${FOLIO_TR_KEY:-$DEFAULT_KEY}"

CA_PORT="${FOLIO_CREDIT_AGRICOLE_PORT:-8001}"
REVOLUT_PORT="${FOLIO_REVOLUT_PORT:-8002}"
TR_PORT="${FOLIO_TR_PORT:-8003}"
export FOLIO_CREDIT_AGRICOLE_URL="${FOLIO_CREDIT_AGRICOLE_URL:-http://127.0.0.1:${CA_PORT}}"
export FOLIO_REVOLUT_URL="${FOLIO_REVOLUT_URL:-http://127.0.0.1:${REVOLUT_PORT}}"
export FOLIO_TR_URL="${FOLIO_TR_URL:-http://127.0.0.1:${TR_PORT}}"

ensure_sidecar_image() {
  local image="$1"
  local remote="$2"

  if docker image inspect "$image" >/dev/null 2>&1; then
    return 0
  fi
  docker pull "$remote"
  docker tag "$remote" "$image"
}

ensure_sidecar_image picsou-ca "ghcr.io/cloeille/picsou-finance/credit-agricole-auth:${PICSOU_TAG}"
ensure_sidecar_image picsou-revolut "ghcr.io/cloeille/picsou-finance/revolut-auth:${PICSOU_TAG}"
ensure_sidecar_image picsou-tr "ghcr.io/cloeille/picsou-finance/tr-auth:${PICSOU_TAG}"

CA_CONTAINER="folio-sidecar-credit-agricole"
REVOLUT_CONTAINER="folio-sidecar-revolut"
TR_CONTAINER="folio-sidecar-trade-republic"

cleanup() {
  docker rm -f "$CA_CONTAINER" "$REVOLUT_CONTAINER" "$TR_CONTAINER" >/dev/null 2>&1 || true
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

docker rm -f "$CA_CONTAINER" "$REVOLUT_CONTAINER" "$TR_CONTAINER" >/dev/null 2>&1 || true

docker run -d --name "$CA_CONTAINER" \
  -p "127.0.0.1:${CA_PORT}:8001" \
  -e APP_SIDECAR_API_KEY="$FOLIO_CREDIT_AGRICOLE_KEY" \
  picsou-ca >/dev/null

docker run -d --name "$REVOLUT_CONTAINER" --init --shm-size=512m \
  -p "127.0.0.1:${REVOLUT_PORT}:8002" \
  -e APP_SIDECAR_API_KEY="$FOLIO_REVOLUT_KEY" \
  -v folio_revolut_profiles:/data/revolut-profiles \
  picsou-revolut >/dev/null

docker run -d --name "$TR_CONTAINER" --init --shm-size=512m \
  -p "127.0.0.1:${TR_PORT}:8001" \
  -e APP_SIDECAR_API_KEY="$FOLIO_TR_KEY" \
  picsou-tr >/dev/null

echo "Sidecars started: CA ${FOLIO_CREDIT_AGRICOLE_URL}, Revolut ${FOLIO_REVOLUT_URL}, Trade Republic ${FOLIO_TR_URL}"
python3 app.py "$@"
