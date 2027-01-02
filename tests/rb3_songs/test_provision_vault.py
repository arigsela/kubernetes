"""scripts/provision-rb3-songs-vault.sh against a fake `vault` that records what it is given."""
import json
import os
import re
import subprocess

import pytest

from conftest import REPO

SCRIPT = REPO / "scripts" / "provision-rb3-songs-vault.sh"
FAKE = r'''#!/usr/bin/env python3
import json, os, pathlib, sys
state = pathlib.Path(os.environ["FAKE_DIR"])
args = sys.argv[1:]
with (state / "calls").open("a") as calls:
    calls.write(json.dumps(args) + "\n")
secret = state / "secret.json"
if args[:2] == ["token", "lookup"]:
    sys.exit(0)
if args[:2] == ["kv", "get"]:
    if (state / "broken").exists():
        sys.exit("Error making API request: connection refused")
    if (state / "warning").exists():
        print("WARNING! something about this server", file=sys.stderr)
    if (state / "garbled").exists():
        sys.exit(print("not json"))
    if not secret.exists():
        print("No value found at k8s-secrets/data/rb3-songs", file=sys.stderr)
        sys.exit(2)
    print(json.dumps({"data": {"data": json.loads(secret.read_text())}}))
elif args[:2] in (["kv", "put"], ["kv", "patch"]):
    assert args[-1] == "-", "the token must come on stdin, never as an argument"
    old = json.loads(secret.read_text()) if args[1] == "patch" else {}
    secret.write_text(json.dumps({**old, **json.load(sys.stdin)}))
elif args[:2] == ["policy", "write"]:
    (state / "policy").write_text(sys.stdin.read())
elif args[0] == "write":
    (state / "role").write_text(json.dumps(args[1:]))
else:
    sys.exit(f"unexpected: {args}")
'''


@pytest.fixture
def vault(tmp_path):
    (tmp_path / "bin").mkdir()
    fake = tmp_path / "bin" / "vault"
    fake.write_text(FAKE)
    fake.chmod(0o755)

    def run(*args):
        env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "FAKE_DIR": str(tmp_path),
               "VAULT_ADDR": "http://127.0.0.1:1"}
        return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env=env)

    run.dir = tmp_path
    run.secret = lambda: json.loads((tmp_path / "secret.json").read_text())
    return run


def test_first_run_writes_a_token_with_no_newline_and_never_shows_it(vault):
    result = vault()
    assert result.returncode == 0, result.stderr
    token = vault.secret()["worker-token"]
    assert re.fullmatch(r"[0-9a-f]{64}", token)
    assert token not in result.stdout + result.stderr + (vault.dir / "calls").read_text()


def test_policy_and_role_match_the_secret_store(vault):
    assert vault().returncode == 0
    assert (vault.dir / "policy").read_text().strip() == 'path "k8s-secrets/data/rb3-songs" { capabilities = ["read"] }'
    role = json.loads((vault.dir / "role").read_text())
    assert role[0] == "auth/kubernetes/role/rb3-songs"
    assert {"bound_service_account_names=eso-rb3-songs", "bound_service_account_namespaces=rb3-songs",
            "policies=rb3-songs"} <= set(role)


def test_a_second_run_keeps_the_token_and_rotate_replaces_only_it(vault):
    vault()
    first = vault.secret()["worker-token"]
    vault()
    assert vault.secret()["worker-token"] == first
    (vault.dir / "secret.json").write_text(json.dumps({"worker-token": first, "other": "kept"}))
    assert vault("--rotate").returncode == 0
    assert vault.secret()["worker-token"] != first and vault.secret()["other"] == "kept"


def test_a_read_error_never_writes(vault):
    (vault.dir / "broken").touch()
    result = vault("--rotate")
    assert result.returncode == 2 and "cannot read" in result.stderr
    assert not (vault.dir / "secret.json").exists()


def test_a_warning_or_an_unreadable_answer_never_replaces_the_token(vault):
    vault()
    first = vault.secret()["worker-token"]
    (vault.dir / "warning").touch()
    assert vault().returncode == 0 and vault.secret()["worker-token"] == first
    (vault.dir / "garbled").touch()
    assert vault().returncode == 2 and vault.secret()["worker-token"] == first
