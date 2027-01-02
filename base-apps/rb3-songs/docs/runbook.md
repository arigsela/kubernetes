---
type: "Kubernetes App Runbook"
title: "RB3 song requests — Runbook"
description: "Operational runbook for rb3-songs: first deploy, worker access failures, the worker token, stuck jobs, and the family's request page."
app: rb3-songs
catalog_entity: rb3-songs
kind: runbook
namespace: rb3-songs
last_reviewed: 2027-01-02
status: stable
tags: [python, sqlite, mcp, agentgateway]
sources:
  - base-apps/rb3-songs/deployment.yaml
  - base-apps/rb3-songs/secret-store.yaml
  - base-apps/rb3-songs/external-secret.yaml
  - base-apps/istio-ingress/authorizationpolicy.yaml
  - base-apps/wan-ip-monitor/cronjob.yaml
  - scripts/rb3_songs.py
  - scripts/rb3_songs_search.py
  - scripts/rb3_songs_page.py
  - base-apps/rb3-songs/page-deployment.yaml
  - base-apps/rb3-songs/page-network-policy.yaml
  - base-apps/kagent/authorization-policy.yaml
  - scripts/provision-rb3-songs-vault.sh
  - scripts/simulate-rb3-worker.py
---

# RB3 song requests — Runbook

Logs are one JSON line per event, with no token and no requester name:
`kubectl -n rb3-songs logs deploy/rb3-songs -c worker`. The `mcp` container also logs agentgateway's
own request lines. The request page is `deploy/rb3-songs-page`; its lines never hold what someone wrote.

## Failure modes

### Symptom: the worker gets 403
- **Check:** the request did not come from the home WAN address. Compare `curl https://checkip.amazonaws.com`
  on the PC with the `arigsela.com/wan-ip` annotation in `base-apps/istio-ingress/authorizationpolicy.yaml`.
- **Fix:** turn off a VPN on the PC. After an ISP rotation, merge the pull request `wan-ip-monitor` opened.

### Symptom: the worker gets 401
- **Check:** the PC's token is not the one in Vault, or the pod started before the last rotation.
- **Fix:** copy the token again ("Read the worker token"), and restart the pod if the token was rotated.

### Symptom: the worker gets 404 on every call
- **Check:** the path. Only `/worker/...` reaches the worker API; any other path goes to the request page,
  which answers 404 `There is nothing here.`

### Symptom: the name does not resolve, or the connection times out
- **Check:** `dig +short rb3-songs.arigsela.com` against the current WAN address.
- **Fix:** create the Route 53 A record if it is missing. `wan-ip-monitor` keeps an existing record
  current but never creates one.

### Symptom: the worker gets 503
- **Check:** `kubectl -n rb3-songs get pods,externalsecret`. A rollout has a short gap by design.
  `CreateContainerConfigError` means the Secret `rb3-songs-worker` does not exist yet.
  `ImagePullBackOff` on a new namespace means the ECR credentials have not arrived ("First deploy").
  The two containers share one readiness, so an unready `mcp` container also takes the API away.
- **Fix:** if the ExternalSecret or SecretStore is not Ready, run `scripts/provision-rb3-songs-vault.sh`.

### Symptom: a job keeps going back to `queued`, or is `failed` with "went silent"
- **Check:** the worker on the PC stopped reporting for 30 minutes. The third silence fails the job.
- **Fix:** look at the worker's own log on the PC, then request the song again.

### Symptom: a tool call fails with HTTP 504 `request timeout`
- **Check:** the call ran longer than `backendRequestTimeout` in `mcp-config.yaml` (300 s).
- **Fix:** find out why the call is slow. agentgateway's default is 10 s, so do not remove the setting.

### Symptom: searches fail but everything else works
- **Check:** what the tool answered. If RhythmVerse refused a request, searching stays off on purpose:
  see "Allow searches again after RhythmVerse refused one".
- **Check:** if it could not connect, the site may be down, or the HTTPS rule in `network-policy.yaml`
  may be missing. Internal addresses are blocked there.

### Symptom: the `mcp` container is OOM-killed
- **Check:** how many MCP sessions are open: `kubectl -n rb3-songs top pod --containers`, at about
  30 MiB each.
- **Fix:** make sure the client closes its sessions, then raise the limit.

### Symptom: the page says "Sorry, something went wrong"
- **Check:** `kubectl -n rb3-songs logs deploy/rb3-songs-page`. A `broken` line names the error.
  - `URLError` or a connection error: the pod is not in the mesh, or its mesh state is stale after a node
    reboot. `kubectl -n rb3-songs get pod -l app=rb3-songs-page -o jsonpath='{.items[*].metadata.annotations}'`
    must show `ambient.istio.io/redirection: enabled`.
  - `HTTP 403`: the waypoint refused the page's account (`base-apps/kagent/authorization-policy.yaml`).
  - `state` is `TASK_STATE_FAILED`: the agent itself failed; see `base-apps/kagent/runbook.md`.
- **Fix:** for a mesh problem, delete the page's pod. Nothing but open conversations is lost.

### Symptom: the page says "That's all the songs I can look up today"
- **Check:** the agent's daily budget is spent. It resets at 00:00 UTC.
- **Fix:** wait, or raise `rb3-song-request` in `base-apps/model-gateway/budgets.yaml`.

### Symptom: the page says "I can't see the song list right now"
- **Check:** the page cannot read `http://rb3-songs-jobs.rb3-songs.svc.cluster.local:8081/jobs`. The service's
  pod is restarting, or the 8081 rule in one of the two NetworkPolicies is missing.

## How-to

### Check the request page
In this order, after a deploy. The first step is the one with no precedent here: every other caller of
kagent puts its whole namespace in the mesh, this pod joins by its own label.

1. The pod is in the mesh: its annotations show `ambient.istio.io/redirection: enabled` (command above).
2. The list loads at `https://rb3-songs.arigsela.com/` from a phone on Wi-Fi, and the worker still gets 200
   on `/worker/health`.
3. Ask for a song the family owns. The answer says so, and no job appears.
4. Ask for something vague, then answer the agent's question: the second answer follows from the first.
5. The page's account is refused another agent. This must answer 403:

   ```bash
   kubectl -n rb3-songs exec deploy/rb3-songs-page -- python3 -c '
   import sys; sys.path.insert(0, "/opt/rb3-songs-page")
   import kagent_a2a as a
   a.send_message(a.IN_CLUSTER_BASE + "/agents/kagent/k8s-reader", "hi", user=None, token_file="/var/run/kagent/token")'
   ```

6. From a phone off Wi-Fi, the page answers 403.

### First deploy
In this order:

1. Run `scripts/provision-rb3-songs-vault.sh` (`--help` has the login steps). Without the Vault
   role, the whole app fails to sync.
2. Create the Route 53 A record `rb3-songs.arigsela.com`, pointing at the same address as
   `home.arigsela.com`.
3. Merge. Argo CD creates the app; the certificate can take a few minutes.
4. Once the namespace exists, give it the ECR credentials. They otherwise arrive within 15 minutes,
   which is long enough for the critical "deployment unavailable" alert:
   `kubectl create job -n kube-system --from=cronjob/ecr-credentials-sync ecr-sync-now`
5. From the home network, run the simulation below.

### Check the live host
`WORKER_TOKEN` must be set to the token from Vault. The first command changes nothing:

```bash
scripts/simulate-rb3-worker.py --url https://rb3-songs.arigsela.com
```

Before the real worker is connected, the same command with `--replace-library` also claims a job
and uploads 8,000 invented songs, then an empty list. After that run the worker has to upload its
real library, because an empty list makes every song read as not installed.

From a phone off Wi-Fi, `https://rb3-songs.arigsela.com/worker/health` must answer 403.

### Read the worker token
Logged in to Vault as the provisioning script describes. This copies it to the clipboard with no
trailing newline, which would break authentication:

```bash
vault kv get -mount=k8s-secrets -field=worker-token rb3-songs | tr -d '\n' | pbcopy
```

### Connect the Windows worker
The worker on the PC needs two settings: the address `https://rb3-songs.arigsela.com`, and the token
from "Read the worker token". Three rules for the worker itself:

- Every call sends `Authorization: Bearer <token>`, `GET /worker/health` included.
- Refuse a download whose host resolves to an internal address (loopback, private or link-local),
  and check again after each redirect. The link comes from a public website.
- Retry on a connection error or a 5xx answer: the API is briefly away during a rollout.

After connecting, have it upload its song list once. Until then `check_library` answers `unknown`.

### Allow searches again after RhythmVerse refused one
After a block, a CAPTCHA or a sign-in page, the service stops searching until a person has looked at
the site. Do not work around it. Open the site in a browser first, then:

```bash
kubectl -n rb3-songs exec deploy/rb3-songs -c mcp -- python3 /opt/rb3-songs/rb3_songs.py clear-block
```

The container already has the right `DB_PATH`.

### Rotate the worker token
1. `scripts/provision-rb3-songs-vault.sh --rotate`
2. Wait for the ExternalSecret to refresh (up to 1 hour), or annotate it:
   `kubectl -n rb3-songs annotate externalsecret rb3-songs-worker force-sync=$(date +%s) --overwrite`
3. Confirm the refresh: `kubectl -n rb3-songs get externalsecret rb3-songs-worker -o jsonpath='{.status.refreshTime}'`
   must be later than step 1. Then `kubectl -n rb3-songs rollout restart deploy/rb3-songs`, because
   the pod reads the token once at start.
4. Put the new token in the worker's settings on the PC. Until then the worker gets 401.

### Change the code
Edit `scripts/rb3_songs.py`, `scripts/rb3_songs_search.py`, `scripts/rb3_songs_page.py` or
`scripts/rb3-songs-page/`, run `scripts/gen-rb3-songs-configmap.py`, and commit the manifests it writes. The
changed checksum restarts that pod only.
