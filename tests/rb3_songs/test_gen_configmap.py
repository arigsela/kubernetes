"""base-apps/rb3-songs/code-configmap.yaml is generated from scripts/rb3_songs.py; CI fails on drift."""
import shutil
import subprocess
import sys

import yaml

from conftest import REPO

GEN = REPO / "scripts" / "gen-rb3-songs-configmap.py"
OUT = "base-apps/rb3-songs/code-configmap.yaml"


def gen(root, *args):
    return subprocess.run([sys.executable, str(GEN), "--repo-root", str(root), *args], capture_output=True, text=True)


def test_generated_configmap_is_in_sync():
    result = gen(REPO, "--check")
    assert result.returncode == 0, result.stdout + result.stderr


def test_configmap_carries_the_script_verbatim():
    doc = yaml.safe_load((REPO / OUT).read_text())
    assert doc["metadata"] == {"name": "rb3-songs-code", "namespace": "rb3-songs", "labels": {"app": "rb3-songs"}}
    assert doc["data"] == {"rb3_songs.py": (REPO / "scripts" / "rb3_songs.py").read_text()}


def test_check_fails_on_drift_until_regenerated(tmp_path):
    (tmp_path / "scripts").mkdir()
    source = tmp_path / "scripts" / "rb3_songs.py"
    shutil.copy(REPO / "scripts" / "rb3_songs.py", source)
    assert gen(tmp_path, "--check").returncode == 1
    assert gen(tmp_path).returncode == 0
    assert gen(tmp_path, "--check").returncode == 0
    source.write_text(source.read_text() + "# changed\n")
    assert gen(tmp_path, "--check").returncode == 1
