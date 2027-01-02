#!/usr/bin/env python3
"""Generate base-apps/rb3-songs/code-configmap.yaml from scripts/rb3_songs.py and rb3_songs_search.py, and
page-code-configmap.yaml from scripts/rb3_songs_page.py, kagent_a2a.py and rb3-songs-page/.

    ./scripts/gen-rb3-songs-configmap.py            # regenerate
    ./scripts/gen-rb3-songs-configmap.py --check    # CI: fail if stale

The alert-demo pattern (gen-alert-demo-configmap.py): the pod runs the tested files from a
ConfigMap on a plain python image. The generator also keeps each Deployment's checksum/code
annotation, so a code change rolls that pod. Two ConfigMaps, so a page change never restarts the worker API.
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import re
import sys
from pathlib import Path

import yaml

APP = "base-apps/rb3-songs"
# One row per pod: ConfigMap file, its name, the app label, the Deployment file, the sources.
TARGETS = [
    (f"{APP}/code-configmap.yaml", "rb3-songs-code", "rb3-songs", f"{APP}/deployment.yaml",
     ["scripts/rb3_songs.py", "scripts/rb3_songs_search.py"]),
    (f"{APP}/page-code-configmap.yaml", "rb3-songs-page-code", "rb3-songs-page", f"{APP}/page-deployment.yaml",
     ["scripts/rb3_songs_page.py", "scripts/kagent_a2a.py", "scripts/rb3-songs-page/index.html",
      "scripts/rb3-songs-page/page.js", "scripts/rb3-songs-page/page.css"]),
]

HEADER = """\
---
# GENERATED, do not edit. Source: {sources} (§T.156, tests/rb3_songs*/).
# Regenerate: ./scripts/gen-rb3-songs-configmap.py
"""


class _Literal(str):
    pass


def _literal(dumper, data):
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="|")


yaml.add_representer(_Literal, _literal)


def render(repo: Path, name: str, app: str, sources: list[str]) -> str:
    data = {Path(path).name: _Literal((repo / path).read_text()) for path in sources}
    doc = {"apiVersion": "v1", "kind": "ConfigMap",
           "metadata": {"name": name, "namespace": "rb3-songs", "labels": {"app": app}},
           "data": data}
    header = HEADER.format(sources=", ".join([sources[0], *(path.removeprefix("scripts/") for path in sources[1:])]))
    return header + yaml.dump(doc, sort_keys=False, width=10_000, allow_unicode=True)


def render_deployment(repo: Path, deployment: str, configmap: str) -> str:
    """The Deployment with checksum/code set to the sha256 of the ConfigMap's data."""
    data = json.dumps(yaml.safe_load(configmap)["data"], sort_keys=True).encode()
    text, count = re.subn(r'(checksum/code: )"[0-9a-f]*"', rf'\g<1>"{hashlib.sha256(data).hexdigest()}"',
                          (repo / deployment).read_text())
    if count != 1:
        raise SystemExit(f"{deployment}: expected one checksum/code annotation, found {count}")
    return text


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="exit 1 if the committed manifests are stale")
    ap.add_argument("--repo-root", default=".")
    args = ap.parse_args(argv)
    repo = Path(args.repo_root).resolve()
    wanted, stale = {}, []
    for out, name, app, deployment, sources in TARGETS:
        wanted[out] = render(repo, name, app, sources)
        wanted[deployment] = render_deployment(repo, deployment, wanted[out])
    for rel, want in wanted.items():
        path = repo / rel
        have = path.read_text() if path.exists() else ""
        if have == want:
            print(f"{rel} in sync")
        elif args.check:
            sys.stdout.writelines(difflib.unified_diff(have.splitlines(True), want.splitlines(True),
                                                       fromfile=rel, tofile=rel + " (regenerated)"))
            stale.append(rel)
        else:
            path.write_text(want)
            print(f"wrote {rel}")
    if stale:
        print(f"stale: {', '.join(stale)}; run scripts/gen-rb3-songs-configmap.py", file=sys.stderr)
    return 1 if stale else 0


if __name__ == "__main__":
    raise SystemExit(main())
