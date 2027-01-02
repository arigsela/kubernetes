"""The page's pod: in the mesh on its own, and with nothing worth stealing (§V.116)."""
import yaml

from conftest import ORIGIN, REPO

APP = REPO / "base-apps" / "rb3-songs"


def one(kind, name):
    found = [d for f in sorted(APP.glob("*.yaml")) for d in yaml.safe_load_all(f.read_text())
             if d and d["kind"] == kind and d["metadata"]["name"] == name]
    assert len(found) == 1, f"{kind}/{name}: {len(found)}"
    return found[0]


def template(name="rb3-songs-page"):
    return one("Deployment", name)["spec"]["template"]


def test_only_the_pages_pod_is_in_the_mesh():
    assert template()["metadata"]["labels"]["istio.io/dataplane-mode"] == "ambient"
    assert "istio.io/dataplane-mode" not in template("rb3-songs")["metadata"]["labels"]


def test_the_pod_holds_a_short_lived_token_and_no_other_secret_or_data():
    spec = template()["spec"]
    assert spec["serviceAccountName"] == "rb3-songs-page" and spec["automountServiceAccountToken"] is False
    volumes = {v["name"]: v for v in spec["volumes"]}
    assert volumes == {
        "code": {"name": "code", "configMap": {"name": "rb3-songs-page-code"}},
        "kagent-token": {"name": "kagent-token", "projected": {"sources": [{"serviceAccountToken": {
            "audience": "kagent", "expirationSeconds": 3600, "path": "token"}}]}}}
    (container,) = spec["containers"]
    assert all("valueFrom" not in e for e in container["env"]) and "envFrom" not in container
    assert all(m["readOnly"] for m in container["volumeMounts"])
    assert container["securityContext"] == {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                            "capabilities": {"drop": ["ALL"]}}
    assert spec["securityContext"]["runAsNonRoot"] is True


def test_the_settings_match_the_rest_of_the_app():
    (container,) = template()["spec"]["containers"]
    env = {e["name"]: e["value"] for e in container["env"]}
    (host,) = one("HTTPRoute", "rb3-songs-page")["spec"]["hostnames"]
    (jobs,) = one("Service", "rb3-songs-jobs")["spec"]["ports"]
    assert env["PUBLIC_ORIGIN"] == ORIGIN == f"https://{host}"
    assert env["JOBS_URL"] == f"http://rb3-songs-jobs.rb3-songs.svc.cluster.local:{jobs['port']}/jobs"
    assert container["image"] == template("rb3-songs")["spec"]["containers"][0]["image"]
    spec = one("Service", "rb3-songs-page")["spec"]
    assert spec["selector"].items() <= template()["metadata"]["labels"].items()
    assert str(spec["ports"][0]["targetPort"]) == env["PORT"]


def test_one_replica_because_the_limits_are_in_memory():
    spec = one("Deployment", "rb3-songs-page")["spec"]
    assert spec["replicas"] == 1 and spec["strategy"] == {"type": "Recreate"}


def test_the_pod_reaches_dns_the_job_list_and_the_waypoint_only():
    spec = one("NetworkPolicy", "rb3-songs-page")["spec"]
    assert spec["podSelector"]["matchLabels"] == {"app": "rb3-songs-page"}
    assert sorted(spec["policyTypes"]) == ["Egress", "Ingress"]
    namespace = "kubernetes.io/metadata.name"
    assert spec["ingress"] == [{"from": [{"namespaceSelector": {"matchLabels": {namespace: "istio-ingress"}}}],
                                "ports": [{"port": 8080, "protocol": "TCP"}, {"port": 15008, "protocol": "TCP"}]}]
    dns, jobs, waypoint = spec["egress"]
    assert {p["port"] for p in dns["ports"]} == {53}
    assert jobs == {"to": [{"podSelector": {"matchLabels": {"app": "rb3-songs"}}}],
                    "ports": [{"port": 8081, "protocol": "TCP"}]}
    # Not 8083: outside the mesh the pod must fail, not reach the controller unchecked.
    assert waypoint == {"to": [{"namespaceSelector": {"matchLabels": {namespace: "kagent"}}, "podSelector": {
        "matchLabels": {"gateway.networking.k8s.io/gateway-name": "kagent-waypoint"}}}],
        "ports": [{"port": 15008, "protocol": "TCP"}]}
