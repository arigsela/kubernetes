---
type: "Kubernetes App Guide"
title: "RB3 song requests"
description: "Song request queue for Rock Band 3 Deluxe: an HTTP API the gaming PC's worker polls (home network and bearer token only), MCP tools for an agent, and the family's request page (home network only)"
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
  - base-apps/rb3-songs/page-deployment.yaml
  - base-apps/rb3-songs/page-httproute.yaml
  - base-apps/rb3-songs/page-network-policy.yaml
  - base-apps/rb3-songs/network-policy.yaml
  - base-apps/rb3-songs/httproute.yaml
  - base-apps/rb3-songs/external-secret.yaml
  - base-apps/istio-ingress/authorizationpolicy.yaml
  - base-apps/kagent/authorization-policy.yaml
  - scripts/rb3_songs.py
  - scripts/rb3_songs_search.py
  - scripts/rb3_songs_page.py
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
only caller of the MCP tools. The family asks it through the page at `https://rb3-songs.arigsela.com/`.

## Architecture & data flow

The service is one pod, two containers, one SQLite file (`/data/rb3-songs.db`) on a `local-path` volume.
The request page is a second pod ("The request page" below).

| Container | Runs | Reached by |
|---|---|---|
| `worker` | `rb3_songs.py worker`, the HTTP API on 8080 | the Windows worker, through the Gateway at `https://rb3-songs.arigsela.com/worker/*`; its second port, 8081, is the read-only job list for the request page |
| `mcp` | agentgateway on 3000, which starts `rb3_songs.py mcp` for each MCP session | agents, through `http://rb3-songs-mcp.rb3-songs.svc.cluster.local:3000/mcp`; it has no public route |

The worker's four calls and the job JSON are described at the top of `scripts/rb3_songs.py`. They
are shared word for word with the worker's own document on the PC, so a change goes to both.

Three layers protect the worker API:

1. The Gateway admits this host from the home WAN address only. The other restricted hosts also
   admit three remote addresses; this one does not.
2. The worker's HTTPRoute forwards `/worker` paths only; every other path goes to the request page.
3. Every call needs the bearer token, `/worker/health` included.

The MCP Service has no authentication. The NetworkPolicy admits only Substrate's egress (the
agents' calls) and the kagent controller (tool discovery).

### The request page

`rb3-songs-page` (`scripts/rb3_songs_page.py`) serves one form, the agent's answer and the recent jobs.
It is its own pod because the service's pod holds the worker token, the database and the download links.

- **No login** (owner's choice), so the page can do little. For the whole house together: 300 characters a
  request, 10 requests in 10 minutes, 2 agent calls at a time. Every device arrives from one address, so a
  limit per device is not possible. A POST from another website is refused (`Origin` and JSON type).
- **One agent.** The pod calls kagent with its own projected token. `rb3-songs-page-one-agent` in
  `base-apps/kagent/authorization-policy.yaml` refuses that account everything but a POST to
  `/agents/kagent/rb3-song-request`. It has one rule for the pod's mesh identity and one for its token. The
  token rule names port 8083, because on a connection the waypoint handles as TCP, a DENY ignores the
  HTTP-only fields and would refuse every caller. Only this pod joins the mesh, by a pod label. Its egress is the kagent
  waypoint, the job list and DNS, so outside the mesh it cannot reach kagent at all.
- **A turn can take minutes.** The POST returns an id at once, a thread calls the agent, and the browser
  polls. Sending the same submit twice calls the agent once.
- **The job list** is `GET /jobs` on the `worker` container's port 8081. It has no token, so the NetworkPolicy
  admits only the page's pod. It gives id, title, artist, status, message and times, with every URL
  replaced, because a worker's message can quote a download link.

## Where config lives

| What | Where |
|---|---|
| Code | `scripts/rb3_songs.py`, and `scripts/rb3_songs_search.py` for the RhythmVerse search; `scripts/gen-rb3-songs-configmap.py` writes `code-configmap.yaml` and the Deployment's `checksum/code` |
| Request page | `scripts/rb3_songs_page.py` and `scripts/rb3-songs-page/`, with `scripts/kagent_a2a.py`; the same generator writes `page-code-configmap.yaml` and the page's `checksum/code` |
| The page's limits | the constants at the top of `scripts/rb3_songs_page.py` |
| The agent's daily budget | `rb3-song-request` in `base-apps/model-gateway/budgets.yaml` |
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
- **The page keeps everything in memory.** A restart forgets answers on their way and open conversations;
  the jobs are safe in the service. Keep it at one replica, or each replica has its own limits.
- **Open connections are not capped in the service.** The memory limit and the home-only
  allow-list bound them.
