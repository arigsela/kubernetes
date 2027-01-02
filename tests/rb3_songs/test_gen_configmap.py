"""base-apps/rb3-songs/code-configmap.yaml is generated from scripts/rb3_songs*.py; CI fails on drift."""
import shutil
import subprocess
import sys

import pytest
import yaml

from conftest import REPO

GEN = REPO / "scripts" / "gen-rb3-songs-configmap.py"
OUT = "base-apps/rb3-songs/code-configmap.yaml"
DEPLOYMENT = "base-apps/rb3-songs/deployment.yaml"
SCRIPTS = ("rb3_songs.py", "rb3_songs_search.py")


def gen(root, *args):
    return subprocess.run([sys.executable, str(GEN), "--repo-root", str(root), *args], capture_output=True, text=True)


def test_generated_configmap_is_in_sync():
    result = gen(REPO, "--check")
    assert result.returncode == 0, result.stdout + result.stderr


def test_configmap_carries_both_scripts_verbatim():
    doc = yaml.safe_load((REPO / OUT).read_text())
    assert doc["metadata"] == {"name": "rb3-songs-code", "namespace": "rb3-songs", "labels": {"app": "rb3-songs"}}
    assert doc["data"] == {name: (REPO / "scripts" / name).read_text() for name in SCRIPTS}


@pytest.mark.parametrize("changed", SCRIPTS)
def test_check_fails_on_drift_until_regenerated(tmp_path, changed):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "base-apps" / "rb3-songs").mkdir(parents=True)
    deployment = tmp_path / DEPLOYMENT
    shutil.copy(REPO / DEPLOYMENT, deployment)
    for name in SCRIPTS:
        shutil.copy(REPO / "scripts" / name, tmp_path / "scripts" / name)
    assert gen(tmp_path, "--check").returncode == 1
    assert gen(tmp_path).returncode == 0
    assert gen(tmp_path, "--check").returncode == 0
    before = deployment.read_text()
    source = tmp_path / "scripts" / changed
    source.write_text(source.read_text() + "# changed\n")
    assert gen(tmp_path, "--check").returncode == 1
    assert gen(tmp_path).returncode == 0
    assert deployment.read_text() != before, "a code change must change checksum/code, or the pod keeps the old code"
    deployment.write_text(before)
    assert gen(tmp_path, "--check").returncode == 1, "a stale checksum alone is drift too"
