#!/usr/bin/env python3
"""Generate base-apps/rb3-songs/code-configmap.yaml from scripts/rb3_songs.py and
rb3_songs_search.py.

    ./scripts/gen-rb3-songs-configmap.py            # regenerate
    ./scripts/gen-rb3-songs-configmap.py --check    # CI: fail if stale

The alert-demo pattern (gen-alert-demo-configmap.py): the pod runs the tested files from a
ConfigMap on a plain python image. There is no Deployment yet; when it lands, this generator also
has to keep its checksum/code annotation, so a code change rolls the pod.
"""
from __future__ import annotations

import argparse
import difflib
import sys
from pathlib import Path

import yaml

SOURCES = {"rb3_songs.py": "scripts/rb3_songs.py", "rb3_songs_search.py": "scripts/rb3_songs_search.py"}
OUT = "base-apps/rb3-songs/code-configmap.yaml"

HEADER = """\
---
# GENERATED, do not edit. Source: scripts/rb3_songs.py, rb3_songs_search.py (§T.156, tests/rb3_songs*/).
# Regenerate: ./scripts/gen-rb3-songs-configmap.py
"""


class _Literal(str):
    pass


def _literal(dumper, data):
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="|")


yaml.add_representer(_Literal, _literal)


def render(repo: Path) -> str:
    data = {key: _Literal((repo / path).read_text()) for key, path in SOURCES.items()}
    doc = {"apiVersion": "v1", "kind": "ConfigMap",
           "metadata": {"name": "rb3-songs-code", "namespace": "rb3-songs", "labels": {"app": "rb3-songs"}},
           "data": data}
    return HEADER + yaml.dump(doc, sort_keys=False, width=10_000, allow_unicode=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="exit 1 if the committed ConfigMap is stale")
    ap.add_argument("--repo-root", default=".")
    args = ap.parse_args(argv)
    path = Path(args.repo_root).resolve() / OUT
    want = render(Path(args.repo_root).resolve())
    have = path.read_text() if path.exists() else ""
    if have == want:
        print(f"{OUT} in sync")
        return 0
    if args.check:
        sys.stdout.writelines(difflib.unified_diff(have.splitlines(True), want.splitlines(True),
                                                   fromfile=OUT, tofile=OUT + " (regenerated)"))
        print(f"stale: {OUT}; run scripts/gen-rb3-songs-configmap.py", file=sys.stderr)
        return 1
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(want)
    print(f"wrote {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
