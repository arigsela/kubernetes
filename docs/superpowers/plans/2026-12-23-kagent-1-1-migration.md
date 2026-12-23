# kagent 1.0.0-alpha14 → 1.1.0 (and Agent Substrate 0.5.0-alpha2 → 1.1.0) Migration Plan

**Status:** PR prepared and rehearsed 2026-12-23. Cutover not run. SPEC §T.154.
**Goal:** leave the alphas for the first stable line of kagent and the Substrate version it is built against, in one planned cutover.

**Cost:** agent sessions and long-term memory are reset (both projects rewrote their baseline database schema). Agents are down for the length of the cutover. The old databases are dumped first.

## What the PR changes

| Change | Why |
|---|---|
| Five charts to 1.1.0; every image re-pinned by digest | kagent 1.1.0's `go.mod` names Substrate v1.1.0 |
| `ateApi.authorization.bootstrapOwners`, `atenetRouter.ingressAllowedSPIFFEIDs`, `preview`, namespace label `ate.dev/api-access` | Substrate 1.x denies by default; these admit the kagent controller and nothing else |
| Router URL to `https://…:443`; `config.substrate.actorJwtIssuer` | The router is mTLS; actors prove who they are with tokens from the new `ate-idp-server` |
| MCP server URLs to `….svc.cluster.local` | A sandbox resolves only the full names in its egress policy |
| Our `rustfs` NetworkPolicy removed | The chart now ships the same one under the same name |
| `grafana-mcp` value removed | The chart no longer has that subchart |
| docs-checker rebuilt (arigsela/claude-agents `9001f39`), new digest in `byo-images` | The `byo` runtime contract changed; the old image does not start on 1.1.0 |

No Vault, Terraform or DNS change. The CA pools made by `scripts/provision-kagent-1-0-vault.sh` are accepted as they are.

## How it was rehearsed

Local k3s v1.37.1, real charts, our real values, Harnesses, ModelConfigs, templates and Agents, a scripted model server in place of the model gateway:

- `k8s-reader`, `skill-suggester`, `restarter` and `docs-checker` reach Ready.
- A question makes two model calls with a real tool call between them, and a follow-up works in the same session.
- `restarter` pauses `k8s_delete_resource` for approval (`ask-hk` exits 2) and `--reject` reaches the model as a rejection.
- docs-checker gets its config, calls its MCP server and the model, and returns a report.
- The virtual model key is injected at the egress for both runtimes; the sandbox never holds it.
- The controller writes only the status subresource, so `agent-definitions-from-git` still blocks nothing it needs.
- `agent-audit.py`'s event query returns the sessions of all four agents.
- 1.1.0 applied over the old objects: two objects are refused, handled in steps 6 and 7.

Not rehearsed: x86-64 nodes, ambient mesh and waypoint in front of the controller, the Istio Gateway route, ECR pulls, the real model gateway, and the restore of a dump.

## Cutover (owner)

Follow `base-apps/kagent/runbook.md`, "Bump kagent and Substrate". In short:

- [ ] 1. The PR is green. The docs-checker PR in arigsela/claude-agents is merged.
- [ ] 2. Run the final audit export. Dump `kagent_v1` and `substrate` off-cluster with checksums.
- [ ] 3. Drop `kagent_v1` and `substrate` (`WITH (FORCE)`).
- [ ] 4. Merge the PR.
- [ ] 5. Sync `admission-policies` first, so the new docs-checker digest is admitted.
- [ ] 6. When `substrate-crds` fails on `status.storedVersions`, delete the three `ate.dev` CRDs, then sync `substrate-crds`, `substrate`, `kagent`.
- [ ] 7. Delete the Job `rustfs-bucket-init` in `ate-system`, then sync `substrate` again.
- [ ] 8. With no `kagent-default` pods running, delete `/var/lib/ate/image-cache` on both workers.
- [ ] 9. Scale the controller to 0 and sync `postgresql` once, so the init Jobs recreate both databases empty. Restart `ate-api-server`.
- [ ] 10. Restart the Argo CD application controller if an app shows `field not declared in schema`.
- [ ] 11. Accept as in the runbook, step 6. Watch docs-checker's first golden boot: its imports took 23.5 s on these nodes on alpha14 and the limit is 30 s.

## Roll back

`git revert` the PR, delete the three `ate.dev` CRDs and the `rustfs-bucket-init` Job again (the traps work in both directions), and restore both dumps into freshly created databases.

## Afterwards

- Delete the unused PriorityClass `ate-node-critical` (the `substrate` app does not prune).
- Remove docs-checker's two old digests from `byo-images`.
- `atelet` inside the main chart is deprecated in favour of the `substrate-atelet` chart: move before the next Substrate minor.
