"""base-apps/rb3-songs: what the manifests must keep true for the service to be safe (§T.156, §V.114)."""
import hashlib
import ipaddress
import re
import subprocess
import sys
import threading

import yaml

from conftest import REPO, rb3

APP = REPO / "base-apps" / "rb3-songs"


def one(kind, name, path=None):
    files = [REPO / path] if path else sorted(APP.glob("*.yaml"))
    found = [d for f in files for d in yaml.safe_load_all(f.read_text())
             if d and d["kind"] == kind and d["metadata"]["name"] == name]
    assert len(found) == 1, f"{kind}/{name}: {len(found)}"
    return found[0]


def pod():
    return one("Deployment", "rb3-songs")["spec"]["template"]["spec"]


def container(name):
    return next(c for c in pod()["containers"] if c["name"] == name)


# ---- 2.1 the worker token


def test_the_token_reaches_the_secret_through_its_own_vault_role():
    vault = one("SecretStore", "vault-rb3-songs")["spec"]["provider"]["vault"]
    auth = vault["auth"]["kubernetes"]
    assert (vault["path"], auth["role"], auth["serviceAccountRef"]["name"]) == ("k8s-secrets", "rb3-songs", "eso-rb3-songs")
    one("ServiceAccount", "eso-rb3-songs")
    spec = one("ExternalSecret", "rb3-songs-worker")["spec"]
    assert spec["secretStoreRef"] == {"name": "vault-rb3-songs", "kind": "SecretStore"}
    assert spec["data"] == [{"secretKey": "worker-token", "remoteRef": {"key": "rb3-songs", "property": "worker-token"}}]


# ---- 2.2 the pod


def local_yaml():
    return one("ConfigMap", "rb3-songs-mcp")["data"]["local.yaml"]


def test_the_rollout_never_runs_two_pods_on_the_database():
    spec = one("Deployment", "rb3-songs")["spec"]
    assert spec["replicas"] == 1 and spec["strategy"] == {"type": "Recreate"}
    pvc = one("PersistentVolumeClaim", "rb3-songs-data")
    assert pvc["metadata"]["annotations"]["argocd.argoproj.io/sync-options"] == "Prune=false,Delete=false"  # §V.19


def test_both_containers_share_the_database_and_mount_the_whole_code_configmap():
    volumes = {v["name"]: v for v in pod()["volumes"]}
    assert volumes["data"]["persistentVolumeClaim"]["claimName"] == "rb3-songs-data"
    assert volumes["code"]["configMap"] == {"name": "rb3-songs-code"}
    for name in ("worker", "mcp"):
        mounts = {m["name"]: m for m in container(name)["volumeMounts"]}
        assert mounts["data"]["mountPath"] == "/data"
        assert mounts["code"] == {"name": "code", "mountPath": "/opt/rb3-songs", "readOnly": True}


def test_only_the_worker_holds_the_token():
    env = {e["name"]: e for e in container("worker")["env"]}
    assert env["WORKER_TOKEN"]["valueFrom"]["secretKeyRef"] == {"name": "rb3-songs-worker", "key": "worker-token"}
    assert "rb3-songs-worker" not in yaml.dump(container("mcp"))
    assert {e["name"]: e.get("value") for e in container("mcp")["env"]}["SONG_LIMIT"] == "7500"


def test_containers_are_locked_down():
    assert pod()["securityContext"]["runAsNonRoot"] is True and pod()["automountServiceAccountToken"] is False
    for c in pod()["containers"] + pod()["initContainers"]:
        assert c["securityContext"] == {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                        "capabilities": {"drop": ["ALL"]}}, c["name"]
        assert c["resources"]["limits"]["memory"], c["name"]


def test_the_worker_probe_passes_with_the_token_and_fails_without(store):
    probe = container("worker")["readinessProbe"]
    assert probe["timeoutSeconds"] >= 5  # a python start takes up to 2.2 s on these nodes
    server = rb3.make_server(store, "probe-token", 0, host="127.0.0.1")
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    try:
        for token, ok in (("probe-token", True), ("wrong", False)):
            env = {"PORT": str(server.server_port), "WORKER_TOKEN": token}
            command = [sys.executable, *probe["exec"]["command"][1:]]
            result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=20)
            assert (result.returncode == 0) is ok, result.stderr
    finally:
        server.shutdown()
        server.server_close()


def test_agentgateway_serves_exactly_the_scripts_tools():
    route = yaml.safe_load(local_yaml())["binds"][0]["listeners"][0]["routes"][0]
    allow = route["policies"]["mcpAuthorization"]["rules"][0]["allow"]
    assert sorted(re.findall(r'"([a-z_]+)"', allow)) == sorted(tool["name"] for tool in rb3.TOOLS)
    stdio = route["backends"][0]["mcp"]["targets"][0]["stdio"]
    assert stdio == {"cmd": "python3", "args": ["/opt/rb3-songs/rb3_songs.py", "mcp"]}


def test_a_config_change_rolls_the_pod():
    notes = one("Deployment", "rb3-songs")["spec"]["template"]["metadata"]["annotations"]
    want = hashlib.sha256(local_yaml().encode()).hexdigest()
    assert notes["checksum/config"] == want, f"recompute checksum/config: {want}"


def test_images_match_the_other_tool_servers():
    path = "base-apps/kagent/taskboard-telemetry-mcp.yaml"
    theirs = one("Deployment", "taskboard-telemetry-mcp", path)["spec"]["template"]["spec"]
    assert pod()["initContainers"][0]["image"] == theirs["initContainers"][0]["image"]
    assert {c["image"] for c in pod()["containers"]} == {theirs["containers"][0]["image"]}


def test_who_may_reach_the_pod_and_what_it_may_reach():
    spec = one("NetworkPolicy", "rb3-songs")["spec"]
    assert spec["podSelector"]["matchLabels"] == one("Deployment", "rb3-songs")["spec"]["selector"]["matchLabels"]
    assert sorted(spec["policyTypes"]) == ["Egress", "Ingress"]

    def rules(side, peers):
        own = {"matchLabels": {"kubernetes.io/metadata.name": "(own)"}}  # a podSelector alone
        return {(peer.get("namespaceSelector", own)["matchLabels"]["kubernetes.io/metadata.name"],
                 ",".join(peer.get("podSelector", {}).get("matchLabels", {}).values()), port["port"])
                for rule in spec[side] for peer in rule[peers] if "ipBlock" not in peer for port in rule["ports"]}

    # Without its pod label, a peer is a whole namespace, and the tools on 3000 have no login.
    assert rules("ingress", "from") == {("istio-ingress", "", 8080), ("ate-system", "atenet-egress", 3000),
                                        ("kagent", "kagent,controller", 3000), ("logging", "prometheus", 15020),
                                        ("(own)", "rb3-songs-page", 8081)}  # the job list has no login either
    assert rules("egress", "to") == {("kube-system", "kube-dns", 53), ("tracing", "otel-collector", 4317)}


def test_the_search_reaches_public_https_and_nothing_internal():
    """A NetworkPolicy cannot name rhythmverse.co, so the rule is every public address on 443."""
    spec = one("NetworkPolicy", "rb3-songs")["spec"]
    (rule,) = [r for r in spec["egress"] if any("ipBlock" in peer for peer in r["to"])]
    assert rule["ports"] == [{"port": 443, "protocol": "TCP"}]
    (peer,) = rule["to"]
    assert peer["ipBlock"]["cidr"] == "0.0.0.0/0"
    blocked = [ipaddress.ip_network(net) for net in peer["ipBlock"]["except"]]

    def reachable(address):
        return not any(ipaddress.ip_address(address) in net for net in blocked)

    for internal in ("10.42.1.7", "10.43.0.1", "10.0.1.50", "172.16.0.1", "172.31.255.1", "192.168.1.1",
                     "169.254.169.254", "100.64.0.1", "127.0.0.1", "0.0.0.0"):
        assert not reachable(internal), internal
    assert reachable("1.1.1.1") and reachable("172.32.0.1")


def test_each_service_reaches_its_containers_port():
    labels = one("Deployment", "rb3-songs")["spec"]["template"]["metadata"]["labels"]
    ports = {p["name"]: p["containerPort"] for c in pod()["containers"] for p in c["ports"]}
    for service, name in (("rb3-songs", "http"), ("rb3-songs-jobs", "jobs"), ("rb3-songs-mcp", "mcp")):
        spec = one("Service", service)["spec"]
        assert spec["selector"].items() <= labels.items(), service
        (port,) = spec["ports"]
        assert port["port"] == port["targetPort"] == ports[name]
    env = {e["name"]: e.get("value") for e in container("worker")["env"]}
    assert (env["PORT"], env["JOBS_PORT"]) == ("8080", "8081")
    assert yaml.safe_load(local_yaml())["binds"][0]["port"] == 3000


def test_a_slow_tool_call_is_not_cut_off():
    """agentgateway 1.8 ends a tool call after 10 s unless backendRequestTimeout is set; requestTimeout does not help."""
    route = yaml.safe_load(local_yaml())["binds"][0]["listeners"][0]["routes"][0]
    assert route["policies"]["timeout"] == {"backendRequestTimeout": "300s"}


# ---- 2.3 the host

HOST = "rb3-songs.arigsela.com"


def gateway():
    return one("Gateway", "main", "base-apps/istio-ingress/gateway.yaml")


def test_the_listener_uses_the_apps_own_certificate():
    (listener,) = [x for x in gateway()["spec"]["listeners"] if x.get("hostname") == HOST]
    assert (listener["name"], listener["protocol"], listener["port"]) == ("https-rb3-songs", "HTTPS", 443)
    assert listener["tls"]["certificateRefs"] == [{"kind": "Secret", "name": "rb3-songs-tls", "namespace": "rb3-songs"}]
    cert = one("Certificate", "rb3-songs-tls")["spec"]
    assert cert["secretName"] == "rb3-songs-tls" and cert["dnsNames"] == [HOST]
    grant = one("ReferenceGrant", "gateway-to-rb3-songs-tls")["spec"]
    assert grant["to"] == [{"group": "", "kind": "Secret", "name": "rb3-songs-tls"}]
    assert grant["from"] == [{"group": "gateway.networking.k8s.io", "kind": "Gateway", "namespace": "istio-ingress"}]


def test_only_the_worker_paths_and_the_page_have_a_route():
    routes = [d for f in APP.glob("*.yaml") for d in yaml.safe_load_all(f.read_text()) if d and d["kind"] == "HTTPRoute"]
    for spec in (route["spec"] for route in routes):
        assert spec["hostnames"] == [HOST] and [p["sectionName"] for p in spec["parentRefs"]] == ["https-rb3-songs"]
    # The longer prefix wins. Neither the tools (3000) nor the job list (8081) may appear here.
    assert sorted((m["path"]["type"], m["path"]["value"], b["name"], b["port"]) for route in routes
                  for r in route["spec"]["rules"] for m in r["matches"] for b in r["backendRefs"]) == [
        ("PathPrefix", "/", "rb3-songs-page", 8080), ("PathPrefix", "/worker", "rb3-songs", 8080)]


def test_the_host_admits_the_home_address_only():
    policy = one("AuthorizationPolicy", "gateway-allow", "base-apps/istio-ingress/authorizationpolicy.yaml")
    rules = [r for r in policy["spec"]["rules"] if any(HOST in t["operation"]["hosts"] for t in r["to"])]
    home = policy["metadata"]["annotations"]["arigsela.com/wan-ip"]
    assert rules == [{"to": [{"operation": {"hosts": [HOST, f"{HOST}:*"]}}],
                      "from": [{"source": {"ipBlocks": [f"{home}/32"]}}]}]
