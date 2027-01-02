"""base-apps/rb3-songs: what the manifests must keep true for the service to be safe (§T.156, §V.114)."""
import hashlib
import re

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
