---
type: "Kubernetes App Guide"
title: "PostgreSQL"
description: "Shared PostgreSQL + pgvector instance (root, kagent_v1, substrate, the read-only kagent 0.10 archive; no backup) + 2-instance CNPG cluster for donetick and beacon (daily S3 backups)"
app: postgresql
catalog_entity: postgresql
kind: docs
namespace: postgresql
last_reviewed: 2026-10-11
status: stable
tags: [database, stateful, pgvector, cnpg]
sources:
  - base-apps/postgresql.yaml
  - base-apps/postgresql/deployments.yaml
  - base-apps/postgresql/services.yaml
  - base-apps/postgresql/pvc.yaml
  - base-apps/postgresql/secret-store.yaml
  - base-apps/postgresql/external-secrets.yaml
  - base-apps/postgresql/external-secrets-kagent.yaml
  - base-apps/postgresql/init-kagent-db.yaml
  - base-apps/postgresql/external-secrets-kagent-v1.yaml
  - base-apps/postgresql/init-kagent-v1-db.yaml
  - base-apps/postgresql/external-secrets-substrate.yaml
  - base-apps/postgresql/substrate-db-secret-store.yaml
  - base-apps/postgresql/init-substrate-db.yaml
  - base-apps/postgresql/cnpg-cluster.yaml
  - base-apps/postgresql/cnpg-scheduled-backup.yaml
  - base-apps/postgresql/external-secrets-cnpg-backup.yaml
  - base-apps/postgresql/donetick-database.yaml
  - base-apps/postgresql/external-secrets-donetick.yaml
  - base-apps/postgresql/init-kagent-audit-role.yaml
  - base-apps/postgresql/init-agent-audit-web-role.yaml
  - base-apps/postgresql/external-secrets-kagent-audit.yaml
  - base-apps/postgresql/external-secrets-agent-audit-web-db.yaml
  - base-apps/postgresql/agent-audit-cronjob.yaml
  - base-apps/postgresql/beacon-database.yaml
  - base-apps/postgresql/init-beacon-roles.yaml
  - base-apps/postgresql/external-secrets-beacon-db.yaml
  - base-apps/postgresql/beacon-db-secret-store.yaml
  - scripts/gen-agent-audit-cronjob.py
  - scripts/agent-kpis.py
  - base-apps/cnpg-system.yaml
  - docs/troubleshooting/cnpg-managed-roles-inert.md
  - scripts/pg-backup.sh
---

# postgresql

## What it is
Two separate PostgreSQL instances share this namespace:

1. A shared, plain PostgreSQL instance — a single-replica `Deployment` (`deployments.yaml`) on image `pgvector/pgvector:0.8.7-pg18-bookworm` (pinned by digest; Postgres 18 with the `pgvector` extension available, on Debian 12 so glibc 2.36: the Debian release stays in the tag because changing it changes text collation, see the runbook), giving other apps a single Postgres server that also supports vector columns. Address: `postgresql.postgresql.svc.cluster.local:5432`. Consumers include kagent 1.0 (`kagent_v1`), Agent Substrate (`substrate`), the agent-audit CronJobs and agent-audit-web (read-only), Backstage (`base-apps/backstage/configmaps.yaml`) and, per the header of `cnpg-cluster.yaml`, n8n (n8n's DB host comes from Vault, so git can't confirm it).
2. A CloudNativePG-managed cluster `postgresql-cluster` (`cnpg-cluster.yaml`, Postgres 16.4, **2 instances** since 2026-09-30), which backs **donetick** at `postgresql-cluster-rw.postgresql.svc.cluster.local:5432` (`base-apps/donetick/configmap.yaml`). It was created 2025-12-03 by a since-deleted Argo CD Application (`postgresql-cnpg`) and adopted into this app on 2026-07-15. Unlike the plain Deployment, it has daily S3 backups (below). Its bootstrap database/owner is `n8n` (historical). The `chores_tracker` database and `chores_user` role inside it are **orphaned**: chores-tracker was removed on 2026-08-01, they were created by hand, and they aren't declared in Git. They still take up space and are still in every backup.

## How it's deployed
**Plain instance.** `deployments.yaml` defines one `Deployment` (`replicas: 1`) scheduled onto `node.kubernetes.io/workload: application` nodes, running as the `postgres` container user (`securityContext.runAsUser/runAsGroup/fsGroup: 999`). Data lives on `/var/lib/postgresql/data` (`PGDATA=/var/lib/postgresql/data/pgdata`), backed by the `postgresql-pvc` `PersistentVolumeClaim` (`pvc.yaml`: `storageClassName: local-path`, `10Gi`, `ReadWriteOnce`). `local-path` binds the volume to whichever node first mounts it, so this Postgres pod is effectively pinned to one node — there is no failover if that node or its disk is lost. The `postgresql` `Service` (`services.yaml`, `ClusterIP`, port `5432`) is the in-cluster address.

**CNPG cluster** (`cnpg-cluster.yaml`; the comments there are the design record):
- `instances: 2`, a primary plus one streaming replica. Placement: `nodeSelector: node.kubernetes.io/workload: application` (both workers, never the control plane) with **required** pod anti-affinity on `kubernetes.io/hostname`, so the two instances always sit on different workers. Each instance has its own 20Gi `local-path` volume bound to its node. The operator never moves a volume; it promotes the instance that lives elsewhere.
- **Replication is asynchronous** (CNPG default). A planned switchover loses nothing. An unplanned primary crash fails over to the replica and can lose the last transactions that hadn't streamed yet.
- **Drains:** the operator's primary PDB (minAvailable 1) blocks evicting the primary directly. With a replica available, the operator switches the primary to the other worker and the database stays up through a worker drain/reboot (e.g. `ansible/playbooks/patch.yml`). With `instances: 1` that PDB made every drain of the primary's node fail, which is why the second instance was added.
- `smartShutdownTimeout: 30`: shutdown waits at most 30s for clients (donetick's pooled connections never leave on their own), then disconnects them. The 180s default turned an operator upgrade into a ~3m outage.
- Services the operator creates: `postgresql-cluster-rw` (primary; what donetick uses), plus `-ro`/`-r` for replicas. To find the primary pod, use `kubectl -n postgresql get pods -l cnpg.io/cluster=postgresql-cluster,cnpg.io/instanceRole=primary`.
- **Superuser access is on** since 2026-10-18 (`enableSuperuserAccess: true`, added for beacon §T.15): the operator generates Secret `postgresql-cluster-superuser` and sets the `postgres` password from it. Before that the password was NULL, no Job could create a role here, and every role was made by hand with `kubectl exec ... psql -U postgres` (donetick, `chores_user`). `init-beacon-roles.yaml` is the first Sync hook that logs in with it. Turning it off removes the Secret and blanks the password again; roles already made stay.

## Databases it provisions
- **Primary/root database** (plain instance) — `deployments.yaml` sets `POSTGRES_DB`/`POSTGRES_USER`/`POSTGRES_PASSWORD` from the `postgresql-credentials` Secret's `database-name`/`n8n-user`/`n8n-password` keys. Despite the `n8n-*` key naming (a holdover from this credential's original consumer), this user is the server's effective root/admin login, used by the init Jobs below to create further roles and databases.
- **`kagent_v1` database** (plain instance), kagent 1.0's: prepared by `init-kagent-v1-db.yaml` (Sync hook, wave 1, credentials from `kagent-v1-db-credentials`, the `v1-*` properties of Vault key `kagent-db`). kagent 1.0 neither creates its database nor installs pgvector, so the Job does, with the identities `kagent install` makes for its bundled database: database `kagent_v1` (CONNECT revoked from PUBLIC), NOLOGIN role `kagent_owner` with the login user as a NOINHERIT member, a second NOLOGIN role `kagent_readwrite` with its own NOINHERIT login (`v1-readwrite-user`; kagent#3160: the owner migrates, the read/write login serves every runtime query), schema `kagent` owned by `kagent_owner` with `kagent_readwrite` granted USAGE and the owner's default privileges (tables, sequences, routines, types), `CREATE` on `public` revoked, and USAGE on schema `extensions` for both roles. The controller runs its migrations as `kagent_owner` in schema `kagent` and refuses to start without pgvector there. Existing objects are not regranted: the database is recreated empty at the cutover. Sessions, events, approvals and long-term memory live here. A role or schema that exists with the wrong attributes fails the Job loudly.
- **`substrate` database** (plain instance), Agent Substrate's: prepared by `init-substrate-db.yaml` (Sync hook, wave 1, credentials from `substrate-db-credentials`, Vault key `substrate-db` through store `vault-substrate`) with upstream's own setup SQL: NOLOGIN roles `substrate_owner`/`substrate_readwrite`, schema `substrate`, NOINHERIT logins `substrate_owner_user`/`substrate_readwrite_user`. ate-api-server runs its own migrations. See `base-apps/substrate/docs.md`.
- **`kagent` database** (plain instance), kagent 0.10's: a **read-only archive** since the kagent 1.0 cutover on 2026-10-11 (`ALTER DATABASE kagent SET default_transaction_read_only = on`, set by hand, not from git). It is kept for audit history: `scripts/agent-audit.py --source v010`, the suspended `agent-audit-archive` CronJob and agent-audit-web read it. Its off-cluster dump from the cutover is `s3://mysql-backups-asela-cluster/pg/pgvector-kagent-archive-20261011T194718Z.sql.gz`. `init-kagent-db.yaml` still keeps its `kagent` owner role (password from `kagent-db-credentials`, the 0.10 properties of Vault key `kagent-db`) and would recreate the database empty if it were missing. Its `CREATE EXTENSION` and the audit-role Jobs' re-grants in this database are refused in a read-only transaction; the Jobs run psql without `ON_ERROR_STOP`, so they still succeed, and the grants made before the switch stay in force.
- All `init-*` Jobs are Argo CD **Sync hooks** (`HookSucceeded` delete policy, `ttlSecondsAfterFinished: 300`), idempotent and safe to re-run.
- **Read-only audit roles**: `kagent_audit_ro` (the agent-audit CronJobs below) and `kagent_audit_web_ro` (the `agent-audit-web` UI), each created by its own Sync-hook Job (`init-kagent-audit-role.yaml`, `init-agent-audit-web-role.yaml`) with identical SQL (`tests/agent-audit/test_audit_role_jobs.py` keeps it identical): revoke everything, then grant `CONNECT`/`USAGE`/`SELECT` only, in **both** kagent databases. In the archive (`kagent`, schema `public`) the default privileges name the database owner; in `kagent_v1` (schema `kagent`) they name `kagent_owner`, which owns every table the controller's migrations create. The `kagent_v1` grants are skipped, not failed, while that database or its Vault property is missing, and a clean-database kagent bump drops them with the schema: the next `postgresql` sync restores them. Separate roles so either consumer's credential can be revoked alone.
- **`donetick` database** (CNPG cluster) — declared through CloudNativePG's `Database` CRD (`donetick-database.yaml`, `databaseReclaimPolicy: retain` so an Argo prune can't drop it). Its `donetick` role is declared in `cnpg-cluster.yaml` (`spec.managed.roles`) with a `kubernetes.io/basic-auth` password Secret from `external-secrets-donetick.yaml`. **That role declaration is not enforced.** The operator never reconciled it, so the role was created by hand on 2026-08-03, and a Vault password rotation does **not** reach Postgres until that's fixed. See `docs/troubleshooting/cnpg-managed-roles-inert.md`. (The older `n8n` managed role points at an Opaque Secret and is an example of what not to copy.)

- **`beacon` database** (CNPG cluster) for beacon (`base-apps/beacon/`, app repo `arigsela/beacon`): `beacon-database.yaml` (`Database` CR, owner `beacon_owner`, `retain`). Its roles come from `init-beacon-roles.yaml` (Sync hook, **wave 0**: until 2027-01 a failed `agent-audit-risk` run, which is how that detector reports a high-risk session, made the CronJob Degraded and halted the sync before wave 1, beacon §B.7; the CronJob health check in `argocd.tf` ended that), which runs beacon's own image (`beacon-api bootstrap-roles`) as the CNPG superuser, so the role SQL has one copy, in the beacon repo. `beacon_owner` (LOGIN, CONNECTION LIMIT 3), `beacon_app` (LOGIN, LIMIT 20, `statement_timeout` 5s) and `beacon_system` (NOLOGIN); none has SUPERUSER or BYPASSRLS. Passwords from Vault key `beacon-db` (`external-secrets-beacon-db.yaml`, store `vault-beacon-db`, `scripts/provision-beacon-vault.sh`); the hook re-applies them on every sync, so a rotation reaches Postgres, and it skips (does not fail) while Vault has none. beacon's migrations run from its own app (`base-apps/beacon/jobs.yaml`).

## Agent-audit CronJobs
`agent-audit-cronjob.yaml` is **generated** by `scripts/gen-agent-audit-cronjob.py` from `scripts/agent-audit.py`, `scripts/agent-audit-risk.py`, `scripts/agent-kpis.py`, the capability taxonomy and `scripts/agent-audit-acknowledged.yaml`. CI fails on drift, so never edit it by hand. It holds a ConfigMap `agent-audit-code` and six CronJobs, all through the SELECT-only `kagent-audit-credentials`: four audit jobs and the two agent-KPI jobs below. The three scheduled ones read kagent 1.0 (`--source v1`: database `kagent_v1`, Secret key `audit-database-v1`, schema `kagent`). The fourth, `agent-audit-archive`, is the same summary against the 0.10 archive, **suspended**, with its own pod label so it never feeds the Grafana rules; run it with `kubectl create job -n postgresql --from=cronjob/agent-audit-archive <name>`. On kagent 1.0 an ungated call is judged per call (the gate never fired, or the call ran without an approved decision). The summary line also counts what it scanned and becomes a warning when it can't read the record, and both Grafana rules use `noDataState: Alerting`, so a check that stops reporting alerts too.
- `agent-audit-ungated` (07:00 UTC daily): runs `agent-audit.py --summary` over **all** of kagent 1.0's history and emits an argument-free JSON line to stdout (and on to Loki), which the Grafana rule "Agent invoked a gated tool with NO approval" reads. The Job **exits non-zero on open findings** (write/destructive tool calls with no approval request), so a failed Job is the alert. Findings that were triaged and fixed are listed in `scripts/agent-audit-acknowledged.yaml` (by session, agent and a `through` instant). They are counted as `acknowledged_invocations` but don't alert; a later call in the same session still does. That file holds the 15 calls of the k8s_agent `requireApproval` incident (2026-04-19 and 2026-07-09); without it the alert fired every day on those calls and would have hidden a new one.
- `agent-audit-export` (01:30 UTC daily): exports the last 25h of redacted records as JSONL to `s3://asela-agent-audit-record/` using `agent-audit-s3-creds` (from `base-apps/agent-audit-aws-infrastructure/`).
- `agent-audit-risk` (02:30 UTC daily): re-exports the same 25h window, scores every session with `scripts/agent-audit-risk.py` (rules first; Jev, the TypeSafe classifier pr-triage uses, for sessions with a gated call, a redacted argument or a Secret read; `review` when Jev is unsure or the 50-session cap is hit), uploads `dt=<date>/<time>-risk.jsonl` beside the export, and prints one argument-free summary line that the Grafana rule "Agent session scored high risk" reads. One rule answers before Jev: a `restarter` session whose only gated call is one approved pod delete (a dispatcher restart, or the same thing run by hand) scores `low` with reason `approved dispatcher restart`; it stays on `/risk`, it just no longer alerts (added 2026-10-15 after three approved restarts scored `high`). It **exits non-zero on a `high` session**. The rule also fires when Jev could not be reached (`jev_errors` above 0 in the summary line, severity `warning`), because a check that did not run must not look healthy. Redacted arguments of candidate sessions are sent to TypeSafe; that egress decision and its review are in the script header. The ConfigMap `agent-audit-code` carries this script too.
- `agent-kpis` (hourly at :05, §T.144): runs `scripts/agent-kpis.py` over the clock hour that just ended and prints argument-free JSON lines (`check: agent-kpi`) that the Grafana **Agent KPIs** dashboard reads from Loki (`{namespace="postgresql", app="agent-kpis"}`): how each agent task ended (kagent's task states), how long each gated call waited for its decision, which pull requests on the repo merged or closed and how long they took (GitHub's public API, unauthenticated, like the dispatcher's open-PR count), and an hourly roll-up (tool calls, gated calls, writes without an approval as `--ungated` judges them, sessions per caller). Callers are a class (person, dispatcher, slack, eval, ...), never an email or service account. Its own pod label (`app: agent-kpis`) keeps it out of the audit's Grafana rules. No retries (`backoffLimit: 0`): a retry after a partial print would count the hour twice, so a failed run loses its hour; a pod that cannot start within 50 minutes is skipped (`startingDeadlineSeconds`), so it never prints the next run's hour. Each pod waits 30 s after printing, because Alloy tails Running pods only. It exits non-zero when the database or GitHub did not answer, and says which in the roll-up line (`db`, `github`).
- `agent-kpis-backfill` (**suspended**): the same script over the 168 hours before the earliest hour the hourly job printed, so the dashboard opens on a week. Run it once after the first deploy: `kubectl create job -n postgresql --from=cronjob/agent-kpis-backfill agent-kpis-backfill-1`. It asks Loki what the stream already holds before printing, so it never prints an hour twice however late it runs: it ends at the hourly job's earliest hour (or the current hour if none ran yet), and it refuses, printing nothing and exiting 2, after a previous backfill, when Loki does not answer, or between :00 and :10 while an hourly run may still be printing.

## Credential flow (Vault)
Each consumer's credential comes through its **own** ESO `SecretStore` (Vault Kubernetes auth, `k8s-secrets` KV v2) and Vault key — only the instance's own credentials use the broad `vault-backend` store (`secret-store.yaml`, role `postgresql`):

| ExternalSecret file | Secret | SecretStore (Vault role) | Vault key |
|---|---|---|---|
| `external-secrets.yaml` | `postgresql-credentials` | `vault-backend` (`postgresql`) | `postgresql` |
| `external-secrets-cnpg-backup.yaml` | `postgresql-backup-credentials` | `vault-backend` (`postgresql`) | `postgresql-backup` |
| `external-secrets-kagent.yaml` | `kagent-db-credentials` (the 0.10 archive's owner role) | `vault-kagent-db` (`kagent-db`) | `kagent-db` (`db-user`, `db-password`, `db-name`) |
| `external-secrets-kagent-v1.yaml` | `kagent-v1-db-credentials` | `vault-kagent-db` (`kagent-db`) | `kagent-db` (`v1-db-name`, `v1-user`, `v1-password`, `v1-readwrite-user`, `v1-readwrite-password`) |
| `external-secrets-substrate.yaml` | `substrate-db-credentials` | `vault-substrate` (`substrate`) | `substrate-db` |
| `external-secrets-donetick.yaml` | `donetick-db-credentials` | `vault-donetick-db` (`donetick-db`) | `donetick-db` |
| `external-secrets-kagent-audit.yaml` | `kagent-audit-credentials` | `vault-kagent-audit-ro` (`kagent-audit-ro`) | `kagent-audit-ro` |
| `external-secrets-agent-audit-web-db.yaml` | `agent-audit-web-db-credentials` | `vault-agent-audit-web-db` (`agent-audit-web-db`) | `agent-audit-web-db` |
| `external-secrets-agent-audit-risk.yaml` | `agent-audit-risk-credentials` | `vault-agent-audit-risk` (`agent-audit-risk`) | `agent-audit-risk` |

`postgresql-credentials` carries `root-password`, `database-name`, `n8n-user`, `n8n-password`; `root-password` is synced but not referenced by any manifest here.

## Backups and data-loss scope
- **CNPG cluster: covered.** `cnpg-scheduled-backup.yaml` (`postgresql-daily-backup`, 02:00 UTC, `immediate: true`) takes a barman physical backup of the **whole** cluster, meaning every database in it (`donetick`, `n8n`, the orphaned `chores_tracker`) plus WAL archiving, to `s3://mysql-backups-asela-cluster/postgresql/` (`backup.retentionPolicy: 30d`, credentials `postgresql-backup-credentials`). `scripts/pg-backup.sh` adds an operator-independent `pg_dump`/`pg_dumpall` of the CNPG primary (insurance for when the operator itself is broken, since a barman restore needs a working operator).
- **Plain instance: not backed up.** Nothing in this directory (and nothing in `pg-backup.sh`, which only targets the CNPG cluster) backs up `postgresql-pvc`. Losing that PVC or its node loses the root DB, `kagent_v1` (kagent 1.0's sessions, memory and the audit source), `substrate` (Substrate's actor records; sessions are disposable), the `kagent` archive, and whatever else lives on it (Backstage, n8n). One-off dumps exist from 2026-10-11: the whole instance before the k3s 1.37 hop (`s3://mysql-backups-asela-cluster/pg/pgvector-postgresql-all-20261011T184229Z.sql.gz`) and the two archives at the kagent cutover (`pg/pgvector-{kagent,homelab_agent}-archive-20261011T194718Z.sql.gz`).
- Cluster-wide backup and restore order: `recovery/CLUSTER-RECOVERY.md`.

## Operator
The CNPG operator is its own Application, `base-apps/cnpg-system.yaml` (chart `cloudnative-pg`, release `cnpg`, namespace `cnpg-system`, on the control-plane node). Its comments hold the rules:
- **Upgrade one minor at a time.** CNPG doesn't support skipping operator minors; the history of steps is in the file.
- Each step rolls the Postgres pods. The "~30-60s of downtime per step" note there was written for `instances: 1`. With the replica the primary can be switched over instead of just restarted, but that path hasn't been exercised on an operator upgrade yet, so budget for a short blip.
- **Blocker before 1.31:** CNPG 1.31.0 removes the in-tree `barmanObjectStore` backup that `postgresql-cluster` uses. Migrate to the Barman Cloud Plugin before taking that minor, or scheduled backups stop.

## Gotchas & tribal knowledge
- The two instances have different backup stories (above). Don't assume "Postgres is backed up".
- Async replication: a failover after an unplanned primary crash can lose recent writes. Switchovers (drains, upgrades) don't.
- Adding a role via `spec.managed.roles` doesn't work on this cluster today (inert reconciler). Create it by hand and keep the declaration, per the troubleshooting doc.
- Changing the CNPG `affinity` restarts instances even though the docs don't list it (`cnpg-cluster.yaml` comments), and an instance can only schedule on the node that holds its volume.
- Sync-hook-only PRs (the `init-*` Jobs) don't trigger a sync on their own (runbook).
