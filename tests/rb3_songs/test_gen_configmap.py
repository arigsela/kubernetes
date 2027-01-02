"""base-apps/rb3-songs/*code-configmap.yaml are generated from scripts/; CI fails on drift."""
import shutil
import subprocess
import sys

import pytest
import yaml

from conftest import REPO

GEN = REPO / "scripts" / "gen-rb3-songs-configmap.py"
APP = "base-apps/rb3-songs"
SERVICE = ("rb3_songs.py", "rb3_songs_search.py")
PAGE = ("rb3_songs_page.py", "kagent_a2a.py", "rb3-songs-page/index.html", "rb3-songs-page/page.js", "rb3-songs-page/page.css")
PODS = {"rb3-songs": ("code-configmap.yaml", "deployment.yaml", SERVICE),
        "rb3-songs-page": ("page-code-configmap.yaml", "page-deployment.yaml", PAGE)}


def gen(root, *args):
    return subprocess.run([sys.executable, str(GEN), "--repo-root", str(root), *args], capture_output=True, text=True)


def test_generated_configmap_is_in_sync():
    result = gen(REPO, "--check")
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("app", PODS)
def test_configmap_carries_its_sources_verbatim(app):
    out, _, sources = PODS[app]
    doc = yaml.safe_load((REPO / APP / out).read_text())
    assert doc["metadata"] == {"name": f"{app}-code", "namespace": "rb3-songs", "labels": {"app": app}}
    assert doc["data"] == {name.rpartition("/")[2]: (REPO / "scripts" / name).read_text() for name in sources}


@pytest.mark.parametrize("app,changed", [(app, name) for app in PODS for name in PODS[app][2]])
def test_check_fails_on_drift_until_regenerated(tmp_path, app, changed):
    (tmp_path / "scripts" / "rb3-songs-page").mkdir(parents=True)
    (tmp_path / APP).mkdir(parents=True)
    for _, name, _ in PODS.values():
        shutil.copy(REPO / APP / name, tmp_path / APP / name)
    deployment = tmp_path / APP / PODS[app][1]
    (other,) = [tmp_path / APP / PODS[name][1] for name in PODS if name != app]
    for name in SERVICE + PAGE:
        shutil.copy(REPO / "scripts" / name, tmp_path / "scripts" / name)
    assert gen(tmp_path, "--check").returncode == 1
    assert gen(tmp_path).returncode == 0
    assert gen(tmp_path, "--check").returncode == 0
    before, others = deployment.read_text(), other.read_text()
    source = tmp_path / "scripts" / changed
    source.write_text(source.read_text() + "# changed\n")
    assert gen(tmp_path, "--check").returncode == 1
    assert gen(tmp_path).returncode == 0
    assert deployment.read_text() != before, "a code change must change checksum/code, or the pod keeps the old code"
    assert other.read_text() == others, "a change to one pod's code must not restart the other"
    deployment.write_text(before)
    assert gen(tmp_path, "--check").returncode == 1, "a stale checksum alone is drift too"
