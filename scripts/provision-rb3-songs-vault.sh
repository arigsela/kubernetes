#!/usr/bin/env bash
# Vault provisioning for the RB3 song worker's token (§T.156). --help has the steps.
set -euo pipefail
usage() {
  cat <<'USAGE'
scripts/provision-rb3-songs-vault.sh [--rotate]

Writes, and never prints the token:
  k8s-secrets/rb3-songs   worker-token, 64 hex characters; kept on a re-run, replaced by --rotate
  policy rb3-songs        read k8s-secrets/data/rb3-songs
  role   rb3-songs        kubernetes auth: SA eso-rb3-songs in rb3-songs, ttl 1h

  kubectl port-forward -n vault svc/vault 8200:8200 &
  export VAULT_ADDR=http://127.0.0.1:8200
  vault login -method=oidc
  scripts/provision-rb3-songs-vault.sh

Run it BEFORE merging base-apps/rb3-songs/secret-store.yaml: a SecretStore whose Vault role does
not exist fails the whole app sync. Reading the token, and the steps after --rotate:
base-apps/rb3-songs/runbook.md.
USAGE
}
MOUNT=k8s-secrets
KEY=rb3-songs
rotate=0
while (($#)); do
  case "$1" in
    --rotate) rotate=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done
: "${VAULT_ADDR:?set VAULT_ADDR (kubectl port-forward -n vault svc/vault 8200:8200; http://127.0.0.1:8200)}"
if ! vault token lookup >/dev/null 2>&1; then
  echo "not logged in to Vault: run 'vault login -method=oidc' or export VAULT_TOKEN" >&2
  exit 2
fi
# Prints yes or no; anything that is not the expected JSON is an error, never a "no".
has_token() { python3 -c 'import json,sys; print("yes" if (json.load(sys.stdin)["data"]["data"] or {}).get("worker-token") else "no")'; }
errors=$(mktemp); trap 'rm -f "$errors"' EXIT
verb=put; have=no
if out=$(vault kv get -mount="$MOUNT" -format=json "$KEY" 2>"$errors"); then
  verb=patch
  have=$(has_token <<<"$out" 2>/dev/null) || { echo "cannot parse Vault's answer for $MOUNT/$KEY; nothing written" >&2; exit 2; }
elif ! grep -qi "no value found\|not found" "$errors"; then
  echo "cannot read $MOUNT/$KEY (not a 'not found'): $(cat "$errors")" >&2; exit 2
fi
result=kept
if [[ "$have" == no ]] || ((rotate)); then
  # On stdin, so the token is in no process list; $(...) drops the newline, which would break auth.
  token=$(openssl rand -hex 32)
  printf '{"worker-token":"%s"}' "$token" | vault kv "$verb" -mount="$MOUNT" "$KEY" - >/dev/null
  result=generated
fi
vault policy write rb3-songs - >/dev/null <<POLICY
path "$MOUNT/data/$KEY" { capabilities = ["read"] }
POLICY
vault write auth/kubernetes/role/rb3-songs \
  bound_service_account_names=eso-rb3-songs \
  bound_service_account_namespaces=rb3-songs \
  policies=rb3-songs ttl=1h >/dev/null
echo "rb3-songs: policy and role written; worker token $result"
