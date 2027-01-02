"""Starts the Atlantis image we deploy, with the settings we deploy, against a fake GitHub."""
import json
import os
import subprocess
import time
import urllib.request
import uuid
from pathlib import Path

import pytest
import yaml

HERE = Path(__file__).parent
ROOT = HERE.parents[1]
SECRET = "test-webhook-secret"
TF_DIR = "terraform/roots/asela-cluster"
PYTHON_IMAGE = "python:3.14"

OWNER_TF, APP_YAML, APP_TF, OWN_STEPS, FORK, OWN_WORKFLOW, OWNER_YAML = range(1, 8)
PULLS = {
    OWNER_TF: {"author": "arigsela", "files": [f"{TF_DIR}/main.tf"]},
    APP_YAML: {"author": "arigsela-renovate[bot]", "files": ["base-apps/app.yaml"]},
    APP_TF: {"author": "arigsela-implementer[bot]", "files": [f"{TF_DIR}/main.tf"]},
    OWN_STEPS: {"author": "arigsela", "files": ["atlantis.yaml", f"{TF_DIR}/main.tf"]},
    FORK: {"author": "stranger", "files": [f"{TF_DIR}/main.tf"], "head_owner": "stranger"},
    OWNER_YAML: {"author": "arigsela", "files": ["base-apps/app.yaml"]},
    OWN_WORKFLOW: {"author": "arigsela", "files": ["atlantis.yaml", f"{TF_DIR}/main.tf"]},
}


def chart_values():
    app = yaml.safe_load((ROOT / "base-apps/atlantis.yaml").read_text())
    return yaml.safe_load(app["spec"]["source"]["helm"]["values"])


def run(*cmd, **kw):
    done = subprocess.run(cmd, capture_output=True, text=True, **kw)
    assert done.returncode == 0, f"{cmd}: {done.stderr or done.stdout}"
    return done.stdout.strip()


def build_repo(path):
    """A repository with main and one branch per pull request."""
    git = lambda *a: run("git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                         "-c", "commit.gpgsign=false", *a, cwd=path)
    config = (ROOT / "atlantis.yaml").read_text()
    (path / TF_DIR).mkdir(parents=True)
    (path / "base-apps").mkdir()
    (path / "atlantis.yaml").write_text(config)
    (path / TF_DIR / "main.tf").write_text("# main\n")
    git("init", "-q", "-b", "main")
    git("add", "-A")
    git("commit", "-qm", "main")
    base = git("rev-parse", "HEAD")
    own_steps = yaml.safe_load(config)
    own_steps["workflows"] = {"mine": {"plan": {"steps": [{"run": "touch /tmp/branch-code-ran"}]}}}
    own_steps["projects"][0]["workflow"] = "mine"
    own_workflow = yaml.safe_load(config)
    own_workflow.pop("workflows", None)
    own_workflow["projects"][0]["workflow"] = "default"
    special = {OWN_STEPS: own_steps, OWN_WORKFLOW: own_workflow}
    pulls = {}
    for num, pull in PULLS.items():
        git("checkout", "-q", "-b", f"pr-{num}", "main")
        for name in pull["files"]:
            text = yaml.safe_dump(special[num]) if name == "atlantis.yaml" else f"# change {num}\n"
            (path / name).parent.mkdir(exist_ok=True)
            (path / name).write_text(text)
        git("add", "-A")
        git("commit", "-qm", f"pr {num}")
        pulls[num] = {**pull, "branch": f"pr-{num}", "sha": git("rev-parse", "HEAD"), "base_sha": base}
    git("checkout", "-q", "main")
    return pulls


class Atlantis:
    def __init__(self, name, port, pulls):
        self.name, self.url, self.pulls = name, f"http://127.0.0.1:{port}", pulls

    def log(self):
        with urllib.request.urlopen(self.url, timeout=10) as resp:
            return json.load(resp)

    def send(self, event, pull, user, body="", timeout=40):
        """Deliver one event and return what Atlantis wrote and ran because of it."""
        seen, calls = len(self.log()), len(self.calls())
        req = urllib.request.Request(self.url, data=json.dumps(
            {"event": event, "pull": pull, "user": user, "body": body}).encode())
        with urllib.request.urlopen(req, timeout=60) as resp:
            answer = json.load(resp)
        assert answer["status"] == 200, answer
        # Every command ends in a comment; an autoplan with no project ends in the apply status.
        end = time.time() + timeout
        while event != "closed" and time.time() < end and not any(
                e["kind"] == "comment" or e.get("context") == "atlantis/apply" for e in self.log()[seen:]):
            time.sleep(0.2)
        time.sleep(1 if event != "closed" else 0)
        entries = self.log()[seen:]
        return Result([e["body"] for e in entries if e["kind"] == "comment"],
                      [(e["context"], e["state"], e["description"]) for e in entries if e["kind"] == "status"],
                      self.calls()[calls:])

    def comment(self, pull, user, body):
        return self.send("comment", pull, user, body)

    def exec(self, *cmd):
        return subprocess.run(["docker", "exec", self.name, *cmd], capture_output=True, text=True).stdout

    def calls(self):
        return self.exec("cat", "/tmp/tofu-calls").splitlines()

    def exists(self, path):
        return subprocess.run(["docker", "exec", self.name, "test", "-e", path]).returncode == 0


class Result:
    def __init__(self, comments, statuses, calls):
        self.comments, self.statuses, self.calls = comments, statuses, calls
        self.text = "\n".join(comments)

    def ran(self, command):
        return [c for c in self.calls if c.split()[0] == command]

    def state(self, context):
        found = [s for c, s, _ in self.statuses if c == context]
        return found[-1] if found else None

    def __repr__(self):
        return f"comments={self.comments}\nstatuses={self.statuses}\ncalls={self.calls}"


@pytest.fixture(scope="session")
def atlantis(tmp_path_factory):
    """One Atlantis for the whole suite; its network has no way out."""
    tmp = tmp_path_factory.mktemp("atlantis")
    values = chart_values()
    image = f"{values['image']['repository']}:{values['image']['tag']}"
    repo = tmp / "repo"
    repo.mkdir()
    pulls = build_repo(repo)
    (tmp / "pulls.json").write_text(json.dumps(pulls))
    (tmp / "repos.yaml").write_text(values["repoConfig"])
    run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=github.com",
        "-addext", "subjectAltName=DNS:github.com,DNS:api.github.com",
        "-keyout", str(tmp / "tls.key"), "-out", str(tmp / "tls.crt"))
    tag = f"atlantis-test-{uuid.uuid4().hex[:8]}"
    fake, server = f"{tag}-github", f"{tag}-server"
    env = {
        "SSL_CERT_FILE": "/srv/tls.crt", "GIT_SSL_CAINFO": "/srv/tls.crt",
        "ATLANTIS_DEFAULT_TF_VERSION": values["defaultTFVersion"],
        "ATLANTIS_DEFAULT_TF_DISTRIBUTION": values["defaultTFDistribution"],
        "ATLANTIS_DATA_DIR": "/tmp/data", "ATLANTIS_PORT": "4141",
        "ATLANTIS_REPO_ALLOWLIST": values["orgAllowlist"], "ATLANTIS_REPO_CONFIG": "/srv/repos.yaml",
        "ATLANTIS_ATLANTIS_URL": values["atlantisUrl"], "ATLANTIS_GH_USER": values["github"]["user"],
        "ATLANTIS_GH_TOKEN": "test-token", "ATLANTIS_GH_WEBHOOK_SECRET": SECRET,
        **values.get("environment", {}),
    }
    try:
        run("docker", "network", "create", "--internal", tag)
        run("docker", "create", "--name", fake, "-e", f"WEBHOOK_SECRET={SECRET}", "-p", "127.0.0.1::8080",
            PYTHON_IMAGE, "sh", "-c", "git config --global --add safe.directory '*' && exec python -u /srv/fake.py")
        run("docker", "network", "connect", "--alias", "github.com", "--alias", "api.github.com", tag, fake)
        for src, dst in ((HERE / "fake_github.py", "fake.py"), (tmp / "pulls.json", "pulls.json"),
                         (tmp / "tls.crt", "tls.crt"), (tmp / "tls.key", "tls.key"), (repo, "repo")):
            run("docker", "cp", str(src), f"{fake}:/srv/{dst}")
        run("docker", "start", fake)
        flags = [x for k, v in env.items() for x in ("-e", f"{k}={v}")]
        run("docker", "create", "--name", server, "--network", tag, "--network-alias", "atlantis",
            *flags, image, "server")
        (tmp / "srv").mkdir()
        for name in ("tls.crt", "repos.yaml"):
            (tmp / "srv" / name).write_bytes((tmp / name).read_bytes())
            (tmp / "srv" / name).chmod(0o644)
        run("docker", "cp", f"{tmp / 'srv'}/.", f"{server}:/srv")
        stub = tmp / "tofu"
        stub.write_bytes((HERE / "stub_tofu.sh").read_bytes())
        stub.chmod(0o755)
        run("docker", "cp", str(stub), f"{server}:/usr/local/bin/tofu")
        run("docker", "start", server)
        port = run("docker", "port", fake, "8080").splitlines()[0].rsplit(":", 1)[1]
        for _ in range(120):
            if subprocess.run(["docker", "exec", server, "wget", "-qO-", "http://127.0.0.1:4141/healthz"],
                              capture_output=True).returncode == 0:
                break
            time.sleep(0.5)
        else:
            pytest.fail("Atlantis did not start: " + subprocess.run(
                ["docker", "logs", server], capture_output=True, text=True).stderr[-3000:])
        yield Atlantis(server, port, pulls)
        if log := os.environ.get("ATLANTIS_TEST_LOG"):
            done = subprocess.run(["docker", "logs", server], capture_output=True, text=True)
            Path(log).write_text(done.stdout + done.stderr)
    finally:
        subprocess.run(["docker", "rm", "-f", server, fake], capture_output=True)
        subprocess.run(["docker", "network", "rm", tag], capture_output=True)


@pytest.fixture
def clean(atlantis):
    """Close every pull request first, so no lock or saved plan carries over."""
    for num in PULLS:
        atlantis.send("closed", num, "arigsela")
    return atlantis
