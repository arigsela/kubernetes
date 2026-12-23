---
type: "Kubernetes App Runbook"
title: "model gateway — Runbook"
description: "Operational runbook for the model gateway: a blocked agent, raising a budget, reading spend, the gateway down, Postgres trouble, key rotation."
app: model-gateway
catalog_entity: model-gateway
kind: runbook
namespace: model-gateway
last_reviewed: 2026-10-23
status: draft
tags: [agents, llm-gateway, agentgateway, cost]
sources:
  - base-apps/model-gateway/budgets.yaml
  - base-apps/model-gateway/deployment.yaml
  - base-apps/model-gateway/service.yaml
  - base-apps/model-gateway/configmap.yaml
  - base-apps/postgresql/init-model-gateway-db.yaml
  - scripts/gen-model-budgets.py
  - scripts/provision-model-gateway-vault.sh
---

# model gateway — Runbook

Logs: `kubectl -n model-gateway logs deploy/model-gateway` (one access line per request: listener
`front` then `llm`, `http.status`, and for a refusal `reason=RateLimit`).

## An agent is blocked ("Agent blocked by its daily budget")

Its runs fail with `429 … budget_exceeded`. Other groups are unaffected.

1. Is it a loop or a busy day? Grafana, Agents → Agent Platform: the group's runs, tokens and cost.
2. The day's spend as the gateway counts it:
   `kubectl -n model-gateway port-forward deploy/model-gateway 15000:15000` then
   `curl -s localhost:15000/api/budgets/status` (one entry per group: used, remaining, exceeded,
   window). The admin port listens on 127.0.0.1 in the pod only.
3. To let it continue today, raise its budget (below). Otherwise it resumes at 00:00 UTC.

## Raise or lower a budget

Edit `base-apps/model-gateway/budgets.yaml`, run `scripts/gen-model-budgets.py --write`, open a pull
request. After the merge the config checksum rolls the pods; the new limit applies to today's count
(the count is kept, only the limit changes). There is no other override.

## The gateway is down ("Model gateway down")

Every group with `gateway: true` fails its model calls.

- `kubectl -n model-gateway get pods,events`. ImagePullBackOff on a new namespace: `ecr-auth` copies
  `ecr-registry` into it every 15 minutes; wait.
- CrashLoopBackOff: `kubectl -n model-gateway logs deploy/model-gateway --previous`. "failed to
  connect postgres database": see Postgres below. "environment variable not found": a group in
  `budgets.yaml` has no Vault key yet; run `scripts/provision-model-gateway-vault.sh`. "migration N
  was previously applied but is missing": an older agentgateway on a database a newer one migrated;
  see "Upgrade or roll back agentgateway" below.
- ExternalSecrets not Ready (`kubectl -n model-gateway get externalsecret`): the Vault script has not
  run, or the role was changed.
- Emergency: point a group back at the reference ModelConfig (`anthropic-claude-<model>`) in its
  AgentTemplates until the gateway is back (only while `kagent-anthropic` still exists in kagent,
  spec §4).

## Every call fails 503 "invalid peer certificate"

Since agentgateway 1.7 the caller only sees `503 upstream connection failed`; the gateway's log
line carries the cause (`invalid peer certificate: UnknownIssuer`).

The gateway cannot verify api.anthropic.com. The image is FROM scratch; the trust store is the
CA bundle the `ca-bundle` init container copies from the pinned alpine into `/etc/ssl/certs`
(`SSL_CERT_FILE`). Check the init container ran (`kubectl -n model-gateway describe pod`) and
that the alpine pin still carries `/etc/ssl/certs/ca-certificates.crt`. Local proof check 14
tests both cases against the real API.

## Postgres trouble

The gateway needs Postgres to start, not to serve: a running replica keeps enforcing on its own
counts and logs `failed to flush budget usage` every 5 seconds. A replica that restarts during the
outage cannot start. The day's counts that were not flushed are lost on a restart: the group can
spend up to its budget again that day.

## Rotate a virtual key

1. `scripts/provision-model-gateway-vault.sh --rotate <group>`.
2. External Secrets updates the kagent Secret and the gateway's env Secret within an hour (or
   annotate the ExternalSecrets with `force-sync` in a pull request).
3. The gateway reads its env once, at start: bump `model-gateway.homelab/keys-rotated-at` in
   `deployment.yaml` to today's date in a pull request, so the pods restart on the new key. Until
   then the group's calls are refused 401 (the egress already sends the new key).

The budget counter is keyed by the key's hash, so a new key starts its group's day at zero.

## The request log grows

`request-log-retention` (daily, 03:17 UTC) deletes `request_logs` rows older than 30 days. A failed
run: `kubectl -n model-gateway logs job/<name>`; the table only grows a few MB a day.

## Upgrade or roll back agentgateway

The gateway runs the MCP adapters' image (`scripts/build-agentgateway-image.sh`), so a bump moves
both. Before merging one:

1. Run the local proof on the new image (`tests/model-gateway/proof/run-proof.sh`) and record it
   next to `results-2026-12-23.md`.
2. Dump the database. The plain `postgresql` instance has no scheduled backup:
   `kubectl -n postgresql exec deploy/postgresql -- sh -c 'pg_dump -U "$POSTGRES_USER" -d model_gateway -Fc' > model_gateway-$(date -u +%Y%m%dT%H%M%SZ).dump`

agentgateway migrates its request log when it starts, before the pod is Ready, and records each
step in `_agentgateway_request_log_migrations`. 1.7.0 added steps 2 and 3: five nullable analytics
columns on `request_logs`, filled from the existing rows. The old pod keeps serving during the
rollout, but an older agentgateway refuses to start on a database that holds a step it does not know
("migration 2 was previously applied but is missing in the resolved migrations"). Reverting the
image alone therefore crash-loops the gateway. To go back from 1.7 to 1.6, revert the pull request
and remove the two steps (the columns can stay; a later 1.7 start records the steps again):

```bash
kubectl -n postgresql exec deploy/postgresql -- sh -c \
  'psql -U "$POSTGRES_USER" -d model_gateway -c "DELETE FROM _agentgateway_request_log_migrations WHERE version IN (2, 3)"'
```

All of this was run locally on 2026-11-02 (`tests/model-gateway/proof/results-2026-11-02.md`).

Going back from 1.8.1 to 1.7.0 needs no SQL: reverting the pull request is enough. 1.8 adds a table,
`_agentgateway_budget_migrations`, which 1.7.0 ignores (run locally on 2026-12-23,
`tests/model-gateway/proof/results-2026-12-23.md`).
