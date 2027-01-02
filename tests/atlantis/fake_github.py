"""A GitHub stand-in for the Atlantis tests: the REST calls, git over HTTPS, and a control port.

Runs inside a container that the Atlantis container reaches as github.com and api.github.com.
It records every comment and commit status Atlantis writes, and relays signed webhooks to it.
"""
import gzip
import hashlib
import hmac
import json
import os
import re
import ssl
import subprocess
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO_DIR = "/srv/repo"
OWNER, NAME = "arigsela", "kubernetes"
SECRET = os.environ["WEBHOOK_SECRET"].encode()
PULLS = json.load(open("/srv/pulls.json"))
LOG = []
LOCK = threading.Lock()


def record(kind, **fields):
    with LOCK:
        LOG.append({"kind": kind, **fields})


def repo(owner=OWNER):
    return {
        "id": 1, "name": NAME, "full_name": f"{owner}/{NAME}", "private": False,
        "owner": {"login": owner}, "default_branch": "main",
        "html_url": f"https://github.com/{owner}/{NAME}",
        "clone_url": f"https://github.com/{owner}/{NAME}.git",
    }


def pull(num):
    p = PULLS[str(num)]
    return {
        "number": int(num), "state": "open", "draft": False, "merged": False, "mergeable": True,
        "mergeable_state": "clean", "title": f"pr {num}", "body": "",
        "html_url": f"https://github.com/{OWNER}/{NAME}/pull/{num}",
        "user": {"login": p["author"]},
        "head": {"ref": p["branch"], "sha": p["sha"], "repo": repo(p.get("head_owner", OWNER))},
        "base": {"ref": "main", "sha": p["base_sha"], "repo": repo()},
    }


def deliver(event, payload):
    body = json.dumps(payload).encode()
    req = urllib.request.Request("http://atlantis:4141/events", data=body, headers={
        "Content-Type": "application/json", "X-GitHub-Event": event, "X-GitHub-Delivery": "test",
        "X-Hub-Signature-256": "sha256=" + hmac.new(SECRET, body, hashlib.sha256).hexdigest()})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode()


class Base(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def body(self):
        if "chunked" in self.headers.get("Transfer-Encoding", ""):
            data = b""
            while size := int(self.rfile.readline().strip() or b"0", 16):
                data += self.rfile.read(size)
                self.rfile.readline()
            self.rfile.readline()
        else:
            data = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        return gzip.decompress(data) if self.headers.get("Content-Encoding") == "gzip" else data

    def reply(self, data, status=200, ctype="application/json"):
        data = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class GitHub(Base):
    def do_GET(self):
        path, _, query = self.path.partition("?")
        if path.endswith("/info/refs"):
            refs = subprocess.run(["git", "upload-pack", "--stateless-rpc", "--advertise-refs", REPO_DIR],
                                  capture_output=True, check=True).stdout
            return self.reply(b"001e# service=git-upload-pack\n0000" + refs,
                              ctype="application/x-git-upload-pack-advertisement")
        if m := re.fullmatch(r"/repos/[^/]+/[^/]+/pulls/(\d+)/files", path):
            files = [{"filename": f, "status": "modified"} for f in PULLS[m[1]]["files"]]
            return self.reply(files if "page=2" not in query else [])
        if m := re.fullmatch(r"/repos/[^/]+/[^/]+/pulls/(\d+)", path):
            return self.reply(pull(m[1]))
        if re.search(r"/(comments|reviews|statuses|labels)$", path):
            return self.reply([])
        if path.endswith("/status"):
            return self.reply({"state": "success", "statuses": []})
        if path.endswith("/check-runs"):
            return self.reply({"total_count": 0, "check_runs": []})
        record("unknown", path=self.path)
        return self.reply({"message": "Not Found"}, 404)

    def do_POST(self):
        data = self.body()
        path = self.path.partition("?")[0]
        if path.endswith("/git-upload-pack"):
            out = subprocess.run(["git", "upload-pack", "--stateless-rpc", REPO_DIR],
                                 input=data, capture_output=True).stdout
            return self.reply(out, ctype="application/x-git-upload-pack-result")
        payload = json.loads(data or b"{}")
        if m := re.fullmatch(r"/repos/[^/]+/[^/]+/issues/(\d+)/comments", path):
            record("comment", pull=int(m[1]), body=payload["body"])
            return self.reply({"id": len(LOG)}, 201)
        if "/statuses/" in path:
            record("status", sha=path.rsplit("/", 1)[1], context=payload["context"],
                   state=payload["state"], description=payload.get("description", ""))
            return self.reply({"id": len(LOG)}, 201)
        if path == "/graphql":
            return self.reply({"data": None, "errors": [{"message": "not served by the fake"}]})
        record("unknown", path=self.path)
        return self.reply({}, 201)


class Control(Base):
    def do_GET(self):
        with LOCK:
            self.reply(LOG)

    def do_POST(self):
        ask = json.loads(self.body())
        num, user = ask["pull"], {"login": ask["user"]}
        if ask["event"] == "comment":
            status, body = deliver("issue_comment", {
                "action": "created", "repository": repo(), "sender": user,
                "issue": {"number": num, "pull_request": {}}, "comment": {"id": 1, "body": ask["body"], "user": user}})
        else:
            status, body = deliver("pull_request", {
                "action": ask["event"], "number": num, "repository": repo(), "sender": user,
                "pull_request": {**pull(num), "state": "closed" if ask["event"] == "closed" else "open"}})
        self.reply({"status": status, "body": body})


if __name__ == "__main__":
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain("/srv/tls.crt", "/srv/tls.key")
    github = ThreadingHTTPServer(("", 443), GitHub)
    github.socket = tls.wrap_socket(github.socket, server_side=True)
    threading.Thread(target=github.serve_forever, daemon=True).start()
    ThreadingHTTPServer(("", 8080), Control).serve_forever()
