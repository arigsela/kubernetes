# Renovate

**Status:** living. Written 2026-10-05 with Phase 2 of `docs/plans/cve-remediation-automation-implementation-plan.md`. Config: `renovate.json5`. Workflow: `.github/workflows/renovate.yaml`.

Renovate keeps this repo's pinned versions current by opening PRs. Most CVEs in upstream images are fixed by upgrading, so this is the main route by which those fixes reach the cluster (`docs/platform/vulnerability-management.md`). Renovate itself never merges. Since 2026-10-13 its `review:skip` PRs (docs-only or image-tag bumps outside the deny list, every check green) are merged by the promotion workflow, and since 2026-12-27 so are digest-only bumps and patch bumps of CI's Terraform and Go (`ci/.tool-versions`), under `.github/promotion-policy.yaml` (`docs/platform/promotion.md`); everything else you merge.

## How it runs

- **When:** Mondays 05:00 UTC (the morning after the Sunday image scan), plus on demand. The cadence is the workflow's cron, not a `schedule` in the config, so a manual run acts immediately.
- **As whom:** the GitHub App `arigsela-renovate` (owned by the user `arigsela`, installed on this repo only). Repository permissions: Contents, Pull requests, Issues, Workflows and **Commit statuses** read and write; Checks and Metadata read. The workflow mints a short-lived token from it. Repo settings hold `RENOVATE_APP_ID` and `RENOVATE_APP_CLIENT_ID` (Actions variables) and `RENOVATE_APP_PRIVATE_KEY` (Actions secret).
- **Version:** pinned in two places: `renovate-version` in the workflow and the `renovate@<version>` used by the `renovate-config-validate` CI job. Renovate updates both in one `renovate/renovate` PR (a regex manager plus a `renovate` group), so they can't drift.

## What it updates

| Manager | Where | What |
|---|---|---|
| `kubernetes` | `base-apps/**/*.yaml` | Container images, **pinned by digest** (`tag@sha256:…`) |
| `argocd` | `base-apps/*.yaml` | Helm chart `targetRevision` (HTTP and OCI repos) and git-source tags |
| `crossplane` | `base-apps/crossplane-*/`, `tests/composition/functions.yaml` | Provider and Function packages (plain tags, no digest); the test copy is the Function `crossplane render` runs in CI |
| `github-actions` | `.github/workflows/` | Actions, pinned to a commit SHA with a version comment |
| `custom.regex` | lines marked `# renovate:` | The Atlantis image tag in `base-apps/atlantis.yaml` (inline Helm values), the Argo CD chart in `terraform/modules/argocd/variables.tf` and the agentgateway release in `scripts/build-agentgateway-image.sh` |
| `custom.regex` | copies of tracked images | `repository`/`tag` pairs in the inline Helm values of `base-apps/opentelemetry-operator.yaml`; the `AWS_CLI` and `PY_LAYER` constants in `base-apps/crossplane-compositions/composition-tenant.yaml` and the digest-pinned images in its goldens (`tests/composition/xtenant/**/expected.yaml`); `ALPINE` in `tests/model-gateway/` |

**Deliberately not updated:**
- **Our own ECR images** (`852893458518.dkr.ecr.*`): no CI rebuilds yet, and looking them up needs AWS credentials. This is a plan follow-up.
- **`base-apps/postgresql/agent-audit-cronjob.yaml`:** generated, so CI fails on drift. Its image comes from `scripts/gen-agent-audit-cronjob.py`.
- **`rancher/k3s-upgrade`:** the system-upgrade-controller appends the k3s version as the tag, so a digest pin would break upgrades. k3s follows `base-apps/system-upgrade-controller/runbook.md`.
- **Terraform providers, Ansible collections, CI Python pins:** manual for now.
- **`tests/**`, `docs/**`, `templates/**`:** fixtures and quoted examples. Exception: `tests/composition/` and `tests/model-gateway/` are not ignored, and only the file patterns in the table above read them.

## What the PRs look like

- **One PR per dependency.** A single-image bump changes one or two lines, so pr-triage labels it `review:skip`.
- **Every copy of one image moves in one PR.** Copies share a branch whichever manager found them: aws-cli moves `base-apps/beacon/jobs.yaml`, the tenant Composition and two goldens together; autoinstrumentation-python its nine copies. Those PRs touch more than two files, so promotion leaves them for you, but they arrive green instead of failing until the copies are moved by hand (#1045, #1052).
- **Groups for things that must move together:** `istio` (base, cni, istiod, ztunnel), `kagent-substrate`, `crossplane-aws` (provider family + s3 + iam), `opentelemetry-operator` (the chart and the operator image, which must be the chart's appVersion; a PR that moves the image past the chart waits for the chart), and Grafana's monorepo.
- **`kagent-substrate`** holds the five charts of kagent 1.0 and Agent Substrate (`base-apps/kagent.yaml`, `kagent-crds.yaml`, `substrate-crds.yaml`, `substrate-podcert.yaml`, `substrate.yaml`). It never opens a PR on its own: tick it on the Dependency Dashboard (`dependencyDashboardApproval`). A pre-release bump also gets the label `clean-db-migration`, because every kagent 1.0 alpha so far has needed empty databases. Renovate can't see the image digests pinned in those Helm values, and it does see the golang-adk image in `base-apps/kagent/harnesses/*.yaml`; a rule puts that image in the same `kagent-substrate` group behind the same approval (#749), so it can't arrive as a Harness-only PR. Follow "Bump kagent and Substrate" in `base-apps/kagent/runbook.md`.
- **Digest pinning arrives once, in four PRs**, so no single merge restarts everything: workloads (`renovate/pin-dependencies`), logging (`renovate/pin-image-digests-logging`), stateful Vault and PostgreSQL (`renovate/pin-image-digests-stateful`), and GitHub Actions (`renovate/pin-github-actions-digests`). Merge the stateful one in a quiet window. Every pinned workload restarts once.
- **Major versions** don't open a PR until you tick them on the **Dependency Dashboard** issue.
- **Terraform** (`terraform/**`) PRs carry the label `terraform-apply-first` and a note. Run Atlantis apply on the open PR, and merge only after `atlantis/apply` is green.
- Releases younger than 3 days wait (`minimumReleaseAge`), but only where the registry publishes a release date. GHCR, Quay, xpkg, OCI Helm and git tags don't, so their updates go through at once (`minimumReleaseAgeBehaviour: timestamp-optional`). At most 10 Renovate PRs are open at once.
- Every PR is labelled `renovate`, and commits use Conventional Commits (`chore(deps): …`).

## Weekly routine

1. Open the **Dependency Dashboard** issue. Tick any major update you want raised.
2. Work through the new PRs:
   - **`review:skip` image bumps:** usually already merged by promotion (`gh run list --workflow promote` shows the decision). So are digest-only bumps and `ci/.tool-versions` patch bumps, whatever their label. One still open is outside the policy (deny-listed path, too many files, a red check): the run's `reasons` say why; skim the release notes, approve and merge.
   - **Chart bumps:** run `/pr-explainer <n>`. It renders the chart at both versions and shows the Kubernetes resources that actually change.
3. **Merging** (the ones promotion left for you): Renovate's PRs are authored by the App, so **you can approve them yourself** and rebase-merge, with no `--admin` needed. If the App or the `okf-autosync` bot pushes after your approval, approve again (the ruleset requires approval of the latest push).

## Running it by hand

```bash
gh workflow run renovate.yaml --repo arigsela/kubernetes                               # real run
gh workflow run renovate.yaml --repo arigsela/kubernetes -f dryRun=full -f logLevel=debug   # log only
gh run list --workflow renovate.yaml --repo arigsela/kubernetes --limit 1
```

**Pause:** `gh workflow disable renovate.yaml --repo arigsela/kubernetes`. To resume, run `gh workflow enable` with the same arguments. Open PRs stay open.

## Changing the config

1. Validate: `npx --yes --package renovate@<version> renovate-config-validator --strict` (use the pinned version) from the repo root (Renovate 44 needs Node 24). CI runs the same check on any PR that touches `renovate.json5`.
2. Dry-run it locally against the checkout, read-only:

   ```bash
   docker run --rm -v "$PWD":/usr/src/app:ro -w /usr/src/app \
     -e LOG_LEVEL=debug -e LOG_FORMAT=json -e RENOVATE_BASE_DIR=/tmp/renovate \
     -e RENOVATE_CONFIG_FILE=/usr/src/app/renovate.json5 \
     -e RENOVATE_GITHUB_COM_TOKEN="$(gh auth token)" \
     ghcr.io/renovatebot/renovate:<version> --platform=local --dry-run=full > /tmp/renovate.jsonl
   ```

   Read the `packageFiles with updates` log entry; each update carries its `branchName`.

**Gotchas found while setting this up:**
- **Local mode loads `renovate.json5` as *global* config.** Preset values (for example `ignorePaths` from `config:recommended`) then beat the file's own values, unlike a real run. Don't depend on overriding a preset. Exclusions are `packageRules` with `enabled: false`, which behave the same either way.
- **`config:best-practices` digest-pins every docker-datasource dependency**, Crossplane packages and regex-managed tags included, and `pinDigests: false` overrides lost to it in the local run. So the config extends `config:recommended` and opts **into** pinning for Kubernetes images and Actions only.
- **`matchPackageNames` globs:** `**` only spans `/` as a whole path segment. `852893458518.dkr.ecr.**` matched nothing; use a regex (`/^852893458518\\.dkr\\.ecr\\./`).
- **`minimumReleaseAge` holds timestamp-less updates forever by default** (`minimumReleaseAgeBehaviour: timestamp-required`). The validator doesn't catch it. The first real dry run held 13 of 42 branches with `creation is disabled because internalChecksFilter was not met`; `timestamp-optional` fixes it.
- **The App needs *Commit statuses: Read and write*.** Renovate sets `renovate/stability-days` on each branch. With read-only it gets `403 integration-unauthorized` from `POST /statuses/<sha>` and aborts the whole run as `repository-changed` ("Repository has changed during renovation"), after creating at most one branch. Only a debug-level log shows the 403.
- **`config:recommended` caps new PRs at 2 an hour**, which would mean 2 per weekly run. `prHourlyLimit: 0` lifts that, and `prConcurrentLimit: 10` is the real brake.

## Key rotation

Once a year, or if the key leaks:
1. On the app's settings page, under **Private keys**, generate a new key.
2. Run `gh secret set RENOVATE_APP_PRIVATE_KEY --repo arigsela/kubernetes < /path/to/new.pem`.
3. Delete the old key on the same page.
4. Run the workflow once to confirm.
