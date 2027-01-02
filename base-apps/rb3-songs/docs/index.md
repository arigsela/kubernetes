---
type: "Kubernetes App Guide"
title: "RB3 song requests"
description: "Song request queue for Rock Band 3 Deluxe: an HTTP API the gaming PC's worker polls (home network and bearer token only) and MCP tools for an agent, in one pod on one SQLite file"
app: rb3-songs
catalog_entity: rb3-songs
kind: docs
namespace: rb3-songs
last_reviewed: 2027-01-02
status: stable
tags: [python, sqlite, mcp, agentgateway]
sources:
  - base-apps/rb3-songs.yaml
  - base-apps/rb3-songs/deployment.yaml
  - base-apps/rb3-songs/mcp-config.yaml
  - base-apps/rb3-songs/network-policy.yaml
  - base-apps/rb3-songs/httproute.yaml
  - base-apps/rb3-songs/external-secret.yaml
  - base-apps/istio-ingress/authorizationpolicy.yaml
  - scripts/rb3_songs.py
  - scripts/rb3_songs_search.py
  - scripts/gen-rb3-songs-configmap.py
  - scripts/provision-rb3-songs-vault.sh
  - scripts/simulate-rb3-worker.py
  - docs/plans/rb3dx-song-requests-implementation-plan.md
---

# RB3 song requests

## What it is

A family member asks for a Rock Band 3 song, a job is queued here, and a worker on the Windows
gaming PC takes the job, installs the song and reports back. The cluster never connects to the PC:
the worker polls. Plan and owner decisions: `docs/plans/rb3dx-song-requests-implementation-plan.md`.

The kagent agent `rb3-song-request` (`base-apps/kagent/agent-templates/rb3-song-request.yaml`) is the
only caller of the MCP tools. The family's request page is a later phase.

## Architecture & data flow

One pod, two containers, one SQLite file (`/data/rb3-songs.db`) on a `local-path` volume:

| Container | Runs | Reached by |
|---|---|---|
| `worker` | `rb3_songs.py worker`, the HTTP API on 8080 | the Windows worker, through the Gateway at `https://rb3-songs.arigsela.com/worker/*` |
| `mcp` | agentgateway on 3000, which starts `rb3_songs.py mcp` for each MCP session | agents, through `http://rb3-songs-mcp.rb3-songs.svc.cluster.local:3000/mcp`; it has no public route |

The worker's four calls and the job JSON are described at the top of `scripts/rb3_songs.py`. They
are shared word for word with the worker's own document on the PC, so a change goes to both.

Three layers protect the worker API:

1. The Gateway admits this host from the home WAN address only. The other restricted hosts also
   admit three remote addresses; this one does not.
2. The HTTPRoute forwards `/worker` paths only.
3. Every call needs the bearer token, `/worker/health` included.

The MCP Service has no authentication. The NetworkPolicy admits only Substrate's egress (the
agents' calls) and the kagent controller (tool discovery).

## Where config lives

| What | Where |
|---|---|
| Code | `scripts/rb3_songs.py`, and `scripts/rb3_songs_search.py` for the RhythmVerse search; `scripts/gen-rb3-songs-configmap.py` writes `code-configmap.yaml` and the Deployment's `checksum/code` |
| Worker token | Vault `k8s-secrets/rb3-songs`, property `worker-token`; created by `scripts/provision-rb3-songs-vault.sh` |
| Song limit | `SONG_LIMIT` on the `mcp` container |
| Tools an agent can see | the allow rule in `mcp-config.yaml`; a new tool stays hidden until it is listed there |
| Who may connect, and where the pod may connect | `network-policy.yaml` |
| Host allow-list | the `rb3-songs` rule in `base-apps/istio-ingress/authorizationpolicy.yaml` |

## Gotchas & tribal knowledge

- **A file marked EU is never queued.** `create_job` turns a file whose name marks it EU and not US into a `needs_manual` job.
- **Keep it at one replica.** Both containers write one SQLite file. The Deployment has one replica and
  uses `Recreate`, so each rollout has a short gap; the worker should retry.
- **The data is not backed up.** The worker can upload its library again; the job history would be
  lost. Argo CD keeps the volume when its manifest or the Application is removed.
- **Each open MCP session is a Python process** of about 30 MiB. It ends when the client closes the
  session, so clients need `terminateOnClose: true`. The 512Mi limit holds about 14 sessions.
- **A tool call may take up to 300 s** (`mcp-config.yaml`). An agent's `RemoteMCPServer` needs a
  `timeout` to match, or the agent gives up first.
- **`/data` must stay writable and support file locks.** SQLite needs both, and the search code keeps
  a lock file beside the database.
- **Egress is DNS, the trace collector, and HTTPS to public addresses.** The last one is for the
  RhythmVerse search. A NetworkPolicy cannot match a host name, so it does not limit the pod to that
  site; the code does.
- **The code directory is the whole ConfigMap.** A Python file added to the generator
  appears next to `rb3_songs.py` with no other manifest change.
- **Open connections are not capped in the service.** The memory limit and the home-only
  allow-list bound them.
