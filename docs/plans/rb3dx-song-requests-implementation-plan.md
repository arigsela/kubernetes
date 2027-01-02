# RB3DX song requests: cluster side

> Approved 2027-01-02. Run each phase with the implement-task skill, in a worktree.

**Goal:** a family member asks for a song, a job is queued for the Windows worker, and its status is reported back.
**Done when:** the handover's three cases work: a song with a PS3 `.pkg` ends `installed` and plays, an owned song is reported as owned, and a song with no PS3 version becomes `needs_manual` with a link.

## RhythmVerse search limits
One request at a time and at most one every 5 seconds, cached results, an honest User-Agent, no login. If the site answers with a block, a CAPTCHA or a sign-in, stop and report it; never work around it. Until search works, a song the family does not own becomes `needs_manual` with a RhythmVerse link.

## Where the repo differs from the handover
- kagent is 1.1.0 on `api.kagent.dev/v1alpha3`: an agent is an `AgentTemplate` + `Harness` + `Agent`, not `type: Declarative`. A2A is at `/agents/kagent/<agent>`.
- The kagent UI is a bad family front door. All its users share one identity, and it exposes every agent, including `k8s-agent` and its approvals. Use it for your testing only.
- Our policy makes every `write` tool pause for approval, which conflicts with "no manual steps" (decision 1).

## Design
- **App:** new namespace `rb3-songs`, one pod, two containers sharing SQLite on a PVC: the worker API, and the MCP server behind agentgateway (as in `taskboard-telemetry-mcp`). Standard-library Python from a generated ConfigMap, so no ECR or Terraform.
- **Why SQLite:** one writer, little data, and the worker can re-upload the library. Postgres would add a role, Vault path and init job. Cost: job history is not backed up.
- **Exposure:** `rb3-songs.arigsela.com`, `/worker/*` only, allow-listed to the home WAN address only, plus the bearer token. This uses the existing internet-facing Gateway; MCP gets no route.
- **Safety:** `create_job` takes a candidate ID from a stored search, never a URL written by the model. Manual jobs are never claimable.

## Phase 1: Service code (PR 1, nothing deployed)
- **1.1 Store and worker API:** `scripts/rb3_songs.py`, with the handover's four endpoints and job JSON unchanged. Test: auth, 204 on empty, oldest first, two simultaneous claims, invalid status changes.
- **1.2 Recovery and limits:** requeue any active job silent for 30 minutes, `failed` after 3 attempts, refuse jobs past the song limit. Test with a fake clock.
- **1.3 MCP tools:** `check_library`, `create_job`, `get_job`, `list_jobs`. Before the first library upload, `check_library` answers "unknown", not "not installed". Test: name variants, duplicate requests.
- **1.4 Packaging:** ConfigMap generator with `--check`, `tests/rb3_songs/`, CI entry, `AGENTS.md` rows, SPEC task.

## Phase 2: Deploy (PR 2)
- **2.1 Secret:** `scripts/provision-rb3-songs-vault.sh`, SecretStore, ExternalSecret. You run the script before merge. Test: ExternalSecret is Ready.
- **2.2 App:** `base-apps/rb3-songs.yaml` and manifests, NetworkPolicy, agent-docs files. Test: yamllint, kubeconform, validators; the PVC survives a pod restart.
- **2.3 Host:** listener, Certificate, ReferenceGrant, HTTPRoute, allow-list rule, `MANAGED_HOSTNAMES`. You add the Route 53 A record. Test: 200 from home with the token, 401 without, 403 from a phone off Wi-Fi.
- **2.4 Handoff:** simulate the worker with `curl`, including an 8,000-song upload, then give the Windows session the address and where to get the token.

## Phase 3: Agent (PR 3)
- **3.1 Registration:** `RemoteMCPServer` in `kagent`, tools classified in the capability taxonomy and pinned to this server, policy regenerated. Test: `agent-capability`, `agent-identity` and `admission-policies` suites.
- **3.2 Agent `rb3-song-request`:** Haiku 5.5 through the model gateway (new group, $1 a day), `kagent-stateless` harness, the handover's rules as its prompt, only these tools. You provision its gateway key.
- **3.3 Evaluation:** corpus for owned, vague, inexact and no-PS3 requests. Test: `eval/rb3-song-request` is green, then live runs with `ask-hk --agent kagent/rb3-song-request`.

## Phase 4: RhythmVerse search (starts now, beside Phase 1)
- **4.1** find the JSON calls the site's own page makes by watching it in a headless browser, then write `search_rhythmverse` within the limits above. Prefer a plain HTTP client at runtime; use headless Chromium in the cluster only if the JSON calls cannot be made without it. Test against saved responses.
- **4.2** Ranking rules and end-to-end run with the real worker.

## Phase 5: Family front door (PR 5)
- **5.1** One-page form on the home network that calls the agent as its own service account and shows job status. n8n notifications stay optional. Test: a request from a phone on Wi-Fi.

## Risks
- The worker contract lives in two docs; any change goes to both.
- An agent change that fails its eval is held from the dispatcher and Slack, not from the UI or A2A.

## Owner decisions (2027-01-02)
1. `create_job` runs without approval, classified `propose` and pinned to the `rb3-songs` server.
2. Kids' requests need no adult approval for now.
3. Song limit: 7,500, adjusted after the first library upload shows the real count.
4. RhythmVerse search goes ahead within the limits above.
