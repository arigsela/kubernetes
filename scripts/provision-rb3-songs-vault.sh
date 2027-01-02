#!/usr/bin/env bash
# RB3 song requests: Vault provisioning for the worker token (§T.156). Same shape as
# scripts/provision-hk-demo-vault.sh. Idempotent; --rotate replaces the token.
#   k8s-secrets/rb3-songs        worker-token: 64 hex characters, generated HERE, never printed
#   policy rb3-songs             read k8s-secrets/data/rb3-songs
#   role   rb3-songs             kubernetes auth: SA eso-rb3-songs in rb3-songs, ttl 1h
#
#   kubectl port-forward -n vault svc/vault 8200:8200 &
#   export VAULT_ADDR=http://127.0.0.1:8200
#   vault login -method=oidc            # Dex; or export VAULT_TOKEN=<token>
#   scripts/provision-rb3-songs-vault.sh
# Run it BEFORE merging base-apps/rb3-songs/secret-store.yaml: a SecretStore whose Vault role
# does not exist fails the whole rb3-songs app sync.
# The Windows worker holds the same token. Reading it, and what to do after --rotate:
# base-apps/rb3-songs/runbook.md.
set -euo pipefail
MOUNT=k8s-secrets
KEY=rb3-songs
rotate=0
while (($#)); do
  case "$1" in
    --rotate) rotate=1; shift ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done
: "${VAULT_ADDR:?set VAULT_ADDR (kubectl port-forward -n vault svc/vault 8200:8200; http://127.0.0.1:8200)}"
if ! vault token lookup >/dev/null 2>&1; then
  echo "not logged in to Vault: run 'vault login -method=oidc' or export VAULT_TOKEN" >&2
  exit 2
fi
has_token() { python3 -c 'import json,sys; sys.exit(0 if (json.load(sys.stdin)["data"]["data"] or {}).get("worker-token") else 1)'; }
verb=put; have=0
if out=$(vault kv get -mount="$MOUNT" -format=json "$KEY" 2>&1); then
  verb=patch
  has_token <<<"$out" && have=1
elif ! grep -qi "no value found\|not found" <<<"$out"; then
  echo "cannot read $MOUNT/$KEY (not a 'not found'): $out" >&2; exit 2   # never rotate on a transient error
fi
result=kept
if ((have == 0 || rotate == 1)); then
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
