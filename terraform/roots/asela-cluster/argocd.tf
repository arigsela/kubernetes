# APPLY BEFORE YOU MERGE. Terraform in this repo is applied by the in-cluster
# Atlantis while the PR is still OPEN - merging is the LAST step, not the
# trigger. Nothing applies on merge.
#
#   1. open the PR; Atlantis autoplans (atlantis.yaml, when_modified **/*.tf)
#   2. wait for `atlantis/plan: asela-cluster` to finish
#   3. run the "Terraform Apply (gated)" Action with the PR number, or comment
#      `atlantis apply` - the Action just posts that comment behind the
#      terraform-apply Environment's required-reviewer gate
#   4. confirm `atlantis/apply` went green, THEN merge
#
# Merging first silently strands the change: Atlantis deletes the saved
# plan.tfplan and the workspace locks within seconds of the PR closing, and
# .github/workflows/terraform-apply.yaml refuses to run on a non-OPEN PR. Git
# then says one thing and the cluster another, with no failed check anywhere to
# tell you - the PR is green and merged, it just never took effect. Recovering
# means opening a fresh PR that touches a .tf file to re-trigger autoplan.
#
# Learned the hard way on PR #547 (admin.enabled=false merged unapplied, so
# password login stayed live), which is what this very block is fixing.
# Happened again on PR #581 (Argo CD v3.5.3 merged while the cluster stayed on
# v3.5.0-rc2); the PR that added this line re-planned and applied it.

module "argocd" {
  source    = "../../modules/argocd"
  enabled   = true
  namespace = "argo-cd"

  # Configure ArgoCD with node placement and Crossplane resource exclusions
  settings = {
    # Global node placement - applies to all ArgoCD components
    global = {
      # Argo CD's own public URL. The chart derives configs.cm `url` from this
      # (the argo-cd.config.cm.presets helper does
      # `url = printf "https://%s" .Values.global.domain`), and until now it was
      # left at the chart's placeholder default, so the live argocd-cm carried
      # url: https://argocd.example.com.
      #
      # That was inert while auth was local-admin-only, but OIDC builds
      # redirect_uri from `url`. A wrong value here does not fail loudly - Dex
      # rejects the callback as an unregistered redirect URI and the user sees a
      # generic login error, so set it before wiring OIDC, not after.
      #
      # Set via global.domain rather than overriding configs.cm.url directly so
      # the chart's other domain-derived values stay consistent with it.
      domain = "argocd.arigsela.com"
      # Chart 10.0.0 flipped global.networkPolicy.create false->true. Pinned back
      # to false so chart upgrades stay behavior-preserving (no NetworkPolicies
      # appear as a side effect). Enabling netpols should be a separate,
      # deliberate change.
      networkPolicy = {
        create = false
      }
      nodeSelector = {
        "node.kubernetes.io/workload" = "infrastructure"
      }
      tolerations = [
        {
          key    = "node-role.kubernetes.io/control-plane"
          effect = "NoSchedule"
        }
      ]
    }

    # Controller node placement
    controller = {
      nodeSelector = {
        "node.kubernetes.io/workload" = "infrastructure"
      }
      tolerations = [
        {
          key    = "node-role.kubernetes.io/control-plane"
          effect = "NoSchedule"
        }
      ]
      # Creates the argocd-application-controller-metrics Service, which exposes
      # argocd_app_info on :8082. Without this the metric does not exist at all —
      # the chart only renders that Service when controller.metrics.enabled.
      #
      # The scrape annotations are picked up by the EXISTING Prometheus
      # `kubernetes-service-endpoints` job (base-apps/logging/prometheus-config.yaml),
      # which keeps any Service annotated prometheus.io/scrape=true and honors
      # prometheus.io/port. So no Prometheus config change is needed here.
      #
      # Set in this `settings` map rather than as a `set` block in
      # modules/argocd/helm.tf: helm's set syntax requires escaping the dots in
      # annotation keys (cf. the `server.config.exec\\.enabled` line there).
      #
      # Consumed by the Argo CD tile on home.arigsela.com, which reads Prometheus
      # instead of the Argo CD API to avoid needing an apiKey account in argocd-cm.
      metrics = {
        enabled = true
        service = {
          annotations = {
            "prometheus.io/scrape" = "true"
            "prometheus.io/port"   = "8082"
          }
        }
      }
    }

    # Notifications to Slack (2026-10-15). The notifications controller already ran
    # (the chart enables it) with nothing configured. Three triggers, one default
    # subscription to #oncall-alerts, text-only messages so the Slack bridge
    # (base-apps/slack-bridge) can hand the message to an agent as context when the
    # owner mentions the bot in its thread. Same Slack app as n8n and the bridge; the
    # bot token comes from Vault on its own path (k8s-secrets/argo-cd, property
    # slack-bot-token) through base-apps/argo-cd/external-secret.yaml, so
    # secret.create is off: the chart stops rendering argocd-notifications-secret and
    # ESO owns a Secret of that name. Order: run scripts/provision-argocd-
    # notifications-vault.sh, atlantis apply (the Helm-owned Secret goes away), merge
    # (ESO creates it). Between apply and merge the controller logs a missing token
    # and sends nothing; nothing else is affected.
    #
    # oncePer is the OPERATION's revision (operationState.syncResult.revision, the
    # upstream catalog's key), never app.status.sync.revision: the latter is the HEAD
    # every app was compared against, so it moves on every commit for every app and
    # the first apply (2026-10-15) fired "synced" for ~40 untouched apps on one
    # commit (eight reached the channel). The success trigger also ignores an
    # operation that finished more than an hour ago: when the keys change (an edit
    # here, a controller starting with a fresh state annotation) old successes stay
    # quiet instead of replaying. With a
    # oncePer key a failed delivery is marked sent and never retried (the engine's
    # rule), so a Slack outage loses that revision's message; the Argo CD UI is the
    # record, this channel is the nudge.
    notifications = {
      secret = {
        create = false
      }
      notifiers = {
        "service.slack" = "token: $slack-token\n"
      }
      templates = {
        "template.app-sync-succeeded"  = <<-EOT
          message: |
            :white_check_mark: Argo CD synced *{{.app.metadata.name}}* to `{{.app.status.operationState.syncResult.revision | trunc 7}}` ({{.app.status.health.status}}). {{.context.argocdUrl}}/applications/{{.app.metadata.name}}
        EOT
        "template.app-sync-failed"     = <<-EOT
          message: |
            :x: Argo CD sync of *{{.app.metadata.name}}* ended {{.app.status.operationState.phase}} at `{{.app.status.operationState.syncResult.revision | trunc 7}}`: {{.app.status.operationState.message}}
            {{.context.argocdUrl}}/applications/{{.app.metadata.name}}
        EOT
        "template.app-health-degraded" = <<-EOT
          message: |
            :warning: Argo CD app *{{.app.metadata.name}}* is Degraded at `{{.app.status.sync.revision | trunc 7}}` (sync {{.app.status.sync.status}}).{{range $i, $c := .app.status.conditions}} {{$c.type}}: {{$c.message}}{{end}}
            {{.context.argocdUrl}}/applications/{{.app.metadata.name}}
        EOT
      }
      triggers = {
        "trigger.on-sync-succeeded"  = <<-EOT
          - description: A sync operation finished successfully in the last hour, once per synced revision.
            oncePer: app.status.operationState?.syncResult?.revision
            when: app.status.operationState != nil and app.status.operationState.phase in ['Succeeded'] and time.Parse(app.status.operationState.finishedAt).Add(1 * time.Hour).After(time.Now())
            send: [app-sync-succeeded]
        EOT
        "trigger.on-sync-failed"     = <<-EOT
          - description: A sync operation failed or errored, once per revision it tried.
            oncePer: app.status.operationState?.syncResult?.revision
            when: app.status.operationState != nil and app.status.operationState.phase in ['Error', 'Failed']
            send: [app-sync-failed]
        EOT
        "trigger.on-health-degraded" = <<-EOT
          - description: The app's health is Degraded, once per synced revision.
            oncePer: app.status.operationState?.syncResult?.revision
            when: app.status.health.status == 'Degraded'
            send: [app-health-degraded]
        EOT
      }
      # Every Application, no per-app annotation to forget.
      subscriptions = [
        {
          recipients = ["slack:oncall-alerts"]
          triggers   = ["on-sync-succeeded", "on-sync-failed", "on-health-degraded"]
        }
      ]
    }

    # Bundled Dex, DISABLED 2026-08-12. Argo CD now authenticates against the
    # standalone Dex in base-apps/dex (the one that already fronts GitHub for
    # Vault), so the chart's own Dex has nothing left to do - it had in fact
    # never had anything to do, since no dex.config was ever set. It ran unused
    # for 25+ days.
    #
    # Turning it off is not just tidiness: while dex.enabled is true the chart
    # sets the server.dex.server param, pointing Argo CD's /api/dex routes at
    # the bundled instance. Leaving both a configured external issuer and an
    # empty bundled one wired up is how you get a login that half-works and is
    # miserable to debug.
    #
    # This does NOT affect the local admin account, which is independent of Dex
    # either way - see configs.cm admin.enabled below.
    dex = {
      enabled = false
      nodeSelector = {
        "node.kubernetes.io/workload" = "infrastructure"
      }
      tolerations = [
        {
          key    = "node-role.kubernetes.io/control-plane"
          effect = "NoSchedule"
        }
      ]
    }

    # Redis node placement
    redis = {
      nodeSelector = {
        "node.kubernetes.io/workload" = "infrastructure"
      }
      tolerations = [
        {
          key    = "node-role.kubernetes.io/control-plane"
          effect = "NoSchedule"
        }
      ]
    }

    # Repo server node placement
    repoServer = {
      nodeSelector = {
        "node.kubernetes.io/workload" = "infrastructure"
      }
      tolerations = [
        {
          key    = "node-role.kubernetes.io/control-plane"
          effect = "NoSchedule"
        }
      ]
    }

    # Server node placement and config
    server = {
      nodeSelector = {
        "node.kubernetes.io/workload" = "infrastructure"
      }
      tolerations = [
        {
          key    = "node-role.kubernetes.io/control-plane"
          effect = "NoSchedule"
        }
      ]
      config = {
        # NOTE: this "resource.exclusions" is currently INEFFECTIVE. The module
        # passes config under the deprecated Helm `server.config.*` path, but the
        # argo-cd chart reads `configs.cm.*` — so the live argocd-cm uses the
        # chart's own default exclusions, not these.
        #
        # CORRECTED 2026-08-12: the parenthetical here used to claim that
        # migrating to configs.cm "would clobber those chart defaults, since the
        # value replaces rather than merges". That is WRONG and it is why this
        # block sat broken instead of being moved. Verified against chart 10.1.4:
        # the defaults live in the chart's own values.yaml under configs.cm, so
        # Helm deep-merges user values over them key-by-key, and the chart then
        # does `mergeOverwrite $preset $config` (templates/_helpers.tpl, the
        # argo-cd.config.cm helper). Adding a NEW key under configs.cm therefore
        # keeps every default intact - which is exactly what the configs.cm block
        # further down does for oidc.config.
        #
        # Only re-specifying THIS key would override the chart's default
        # exclusion list (Cilium, Kyverno, cert-manager, Lease, TokenReview...)
        # with just the two Crossplane groups below, which is a real behavior
        # change and the actual reason this is still parked here rather than a
        # one-line move. Same trap applies to the module's `exec.enabled = true`
        # in modules/argocd/helm.tf: also silently a no-op, live value is the
        # chart default `false`. Do not "fix" either by reflex - enabling pod
        # exec is a security decision, and narrowing resource.exclusions is a
        # performance one. Both deserve their own change.
        #
        # Chart 10.5.0+ removes that trap: configs.cm.resourceExclusionsAdditional
        # APPENDS to the chart's default list instead of replacing it, so these
        # two groups can move there without losing any default. Still a behavior
        # change (they start taking effect), so still its own PR.
        #
        # The agent-docs framework therefore does NOT rely on a
        # global backstage.io exclusion; each app's Argo CD Application instead
        # carries `spec.source.directory.exclude: catalog-info.yaml` (an in-band
        # guard that Argo CD honors at render time). See the agent-docs contract
        # README for the per-app requirement.
        "resource.exclusions" = <<-EOT
          - apiGroups:
            - platform.io
            kinds:
            - XMySQLDatabase
            clusters:
            - "*"
          - apiGroups:
            - mysql.sql.crossplane.io
            kinds:
            - User
            - Database
            - Grant
            clusters:
            - "*"
        EOT
      }
    }

    # SSO via the standalone Dex (base-apps/dex), added 2026-08-12.
    #
    # This block is under `configs`, NOT `server.config` above. That is the
    # whole trick: the chart reads configs.cm and ignores server.config
    # entirely, so anything added to the older block silently does nothing.
    # See the long note in server.config for how that was verified.
    configs = {
      cm = {
        # PUBLIC client + PKCE - there is no client secret anywhere, by design.
        # The matching Dex staticClient sets `public: true`; see the rationale
        # in base-apps/dex/configmap.yaml. Adding a clientSecret here would
        # break the flow rather than harden it.
        #
        # `issuer` must match Dex's own issuer EXACTLY (https://dex.arigsela.com)
        # or OIDC discovery fails the issuer check. Argo CD's server pod reaches
        # that public URL out through the router and back in via hairpin NAT,
        # arriving at the Gateway as the WAN address, which the ingress
        # allow-list accepts. Confirmed from a pod in the argo-cd namespace
        # before this change: discovery returned 200.
        #
        # CONSEQUENCE, worth knowing before the next ISP address rotation: SSO
        # login therefore depends on the WAN IP being correct in BOTH Route 53
        # and base-apps/istio-ingress/authorizationpolicy.yaml. When that
        # address next changes, Argo CD's login breaks along with everything
        # else until the allow-list catches up - and the admin account below is
        # how you get back in to fix it.
        "oidc.config" = <<-EOT
          name: Dex
          issuer: https://dex.arigsela.com
          clientID: argocd
          enablePKCEAuthentication: true
          requestedScopes:
            - openid
            - profile
            - email
        EOT

        # Local admin DISABLED 2026-08-12, once SSO was confirmed working end to
        # end. Username/password login is gone; Dex is now the only way into the
        # UI. Nothing automated depended on it - checked before flipping: no
        # `accounts.*` entries exist (admin was the only local account), no API
        # tokens, and nothing in this repo references argocd-initial-admin-secret
        # or does an `argocd login`. The home.arigsela.com tile reads Prometheus
        # rather than the Argo CD API precisely to avoid needing an account here.
        #
        # WHAT THIS COSTS: there is no longer a login that survives Dex being
        # down. SSO depends on GitHub, on Dex, and on the ingress allow-list, and
        # the WAN address rotation on this same day proved that last one is not
        # hypothetical - when the ISP moves the address, dex.arigsela.com stops
        # being reachable from the Argo CD pod and SSO stops with it.
        #
        # WHY THAT IS ACCEPTABLE: losing the UI is not losing control. Argo CD is
        # driven by git and the Applications are plain CRs, so kubectl still
        # manages everything without a UI session, and the allow-list fix that
        # restores SSO is itself a git push that syncs without anyone logging in.
        #
        # EMERGENCY RE-ENABLE, if you ever need the UI before SSO is repaired:
        #   kubectl -n argo-cd patch cm argocd-cm --type merge \
        #     -p '{"data":{"admin.enabled":"true"}}'
        # argocd-cm is Helm-managed, NOT synced by an Argo CD Application, so
        # selfHeal will not revert that patch - it holds until the next
        # `terraform apply` re-renders the chart. Treat it as a stopgap and land
        # the real fix in git. The admin password is still in the untouched
        # argocd-initial-admin-secret (unless it was rotated since install).
        "admin.enabled" = "false"

        # Upstream's v3.5.6 CronJob check, except that a failed last run is Healthy: Degraded
        # fails a sync that has hooks or several waves. Re-compare on an Argo CD upgrade.
        "resource.customizations.health.batch_CronJob" = <<-EOT
          hs = {}

          if obj.spec.suspend == true then
              -- Set to Healthy instead of Suspended until bug is resolved
              -- See https://github.com/argoproj/argo-cd/issues/24428
              hs.status = "Healthy"
              hs.message = "CronJob is Suspended"
              return hs
          end

          if obj.status ~= nil then
              if obj.status.lastScheduleTime ~= nil then

                  -- Job is running its first execution and has not yet reported any success
                  if obj.status.lastSuccessfulTime == nil then
                      -- Set to healthy even if it may be degraded, because we don't know
                      -- if it was not yet executed or if it never succeeded
                      hs.status = "Healthy"
                      hs.message = "The CronJob never completed successfully. It may not be healthy"
                      return hs
                  end


                  -- Job is progressing, so lastScheduleTime will always be greater than lastSuccessfulTime
                  -- Set to healthy since we do not know if it is Degraded
                  -- See https://github.com/argoproj/argo-cd/issues/24429
                  if obj.status.active ~= nil and table.getn(obj.status.active) > 0 then
                      hs.status = "Healthy"
                      hs.message = "The job is running. Its last execution may not have been successful"
                      return hs
                  end

              -- If the CronJob has no active jobs and the lastSuccessfulTime < lastScheduleTime
              -- then we know it failed the last execution
                  if obj.status.lastSuccessfulTime ~= nil and obj.status.lastSuccessfulTime < obj.status.lastScheduleTime then
                      hs.status = "Healthy"
                      hs.message = "The last run of this CronJob failed. Reported as Healthy so that it does not fail the sync"
                      return hs
                  end

                  hs.message = "CronJob has completed its last execution successfully"
                  hs.status = "Healthy"
                  return hs
              end

              -- There is no way to know if as CronJob missed its execution based on status
              -- so we assume Healthy even if a cronJob is not getting scheduled.
              -- https://kubernetes.io/docs/concepts/workloads/controllers/cron-jobs/#job-creation
              hs.message = "CronJob has not been scheduled yet"
              hs.status = "Healthy"
              return hs
          end

          hs.status = "Progressing"
          hs.message = "Waiting for CronJob"
          return hs
        EOT
      }

      # RBAC. Without this an SSO login SUCCEEDS and then lands with zero
      # permissions - an empty Argo CD showing no applications - which reads
      # like a broken migration rather than a missing grant.
      rbac = {
        # Deny by default: anyone who authenticates but matches no line below
        # gets nothing.
        "policy.default" = ""

        # The chart default is '[groups]', which CANNOT WORK here. Dex's GitHub
        # connector only emits groups for GitHub *orgs*, and this is a personal
        # account with no `orgs:` filter configured - see the comment in
        # base-apps/dex/configmap.yaml. So match on identity claims instead.
        "scopes" = "[email,preferred_username]"

        # Both claims are granted admin because which one Dex populates depends
        # on the GitHub account's email visibility: `email` is absent from the
        # token if the GitHub primary address is private, in which case
        # preferred_username (the login) is what arrives. Listing both means
        # the login works either way rather than depending on a setting in
        # GitHub that is not visible from this repo.
        "policy.csv" = <<-EOT
          g, arigsela@gmail.com, role:admin
          g, arigsela, role:admin
        EOT
      }

      # Git submodules off, added 2026-11-11 for CVE-2026-111760: a crafted
      # submodule can run code during a recursive clone (fixed in Git 2.56.1
      # and its backports, released 2026-11-10). When a source repo has a
      # .gitmodules file, the repo-server and the ApplicationSet controller
      # run `git submodule update --init --recursive`. No source here has one
      # (this repo, and kubernetes-sigs/gateway-api at v1.5.1), so turning
      # it off changes nothing we render. The argocd image installs Ubuntu's
      # git package, and every release so far (through v3.6.1) predates the
      # fix. Re-enable only if a source starts using submodules, and only on
      # an image with a patched Git. Both deployments carry a
      # checksum/cmd-params annotation, so applying this restarts them.
      params = {
        "reposerver.enable.git.submodule"               = "false"
        "applicationsetcontroller.enable.git.submodule" = "false"
      }
    }
  }
}

# Note: argocd_applicationsets (master-app) is no longer managed by Terraform.
# The master-app ArgoCD Application is managed directly via base-apps/ GitOps.