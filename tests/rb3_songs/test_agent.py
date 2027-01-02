"""The song request agent: what it may call, what it runs on, and the lines its prompt must keep."""
from pathlib import Path
import importlib.util
import re

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
NAME = "rb3-song-request"
TOOLS = ["check_library", "search_rhythmverse", "create_job", "get_job", "list_jobs"]


def one(path, kind, name):
    docs = [d for d in yaml.safe_load_all((REPO / path).read_text()) if d]
    found = [d for d in docs if d["kind"] == kind and d["metadata"]["name"] == name]
    assert len(found) == 1, (path, kind, name)
    return found[0]


def template():
    return one(f"base-apps/kagent/agent-templates/{NAME}.yaml", "AgentTemplate", NAME)


def prompt():
    return " ".join(template()["spec"]["systemPrompt"].split())


def corpus():
    return {e["id"]: e for e in yaml.safe_load((REPO / f"tests/eval-corpus/{NAME}.yaml").read_text())["entries"]}


def adapter():
    config = yaml.safe_load(one("base-apps/rb3-songs/mcp-config.yaml", "ConfigMap", "rb3-songs-mcp")["data"]["local.yaml"])
    return config["binds"][0]["listeners"][0]["routes"][0]["policies"]


def test_the_server_points_at_the_tools_service_and_outlasts_a_slow_search():
    spec = one("base-apps/kagent/rb3-songs-mcp-remote.yaml", "RemoteMCPServer", "rb3-songs")["spec"]
    service = one("base-apps/rb3-songs/services.yaml", "Service", "rb3-songs-mcp")
    port = service["spec"]["ports"][0]["port"]
    assert spec["url"] == f"http://rb3-songs-mcp.rb3-songs.svc.cluster.local:{port}/mcp"
    assert spec["timeout"] == adapter()["timeout"]["backendRequestTimeout"] == "300s"
    assert spec["terminateOnClose"] is True, "an open session is a process in the pod"


def test_the_agent_binds_the_five_tools_ungated_and_nothing_else():
    spec = template()["spec"]
    assert spec["tools"] == [{"mcp": {"server": {"kind": "RemoteMCPServer", "name": "rb3-songs"},
                                      "requireApproval": False, "tools": TOOLS}}]
    allow = adapter()["mcpAuthorization"]["rules"][0]["allow"]
    assert sorted(re.findall(r'"([a-z_]+)"', allow)) == sorted(TOOLS)


def test_class_model_and_harness():
    t = template()
    assert t["metadata"]["labels"]["capability.homelab/class"] == "propose"
    assert t["spec"]["modelConfig"]["name"] == f"anthropic-claude-haiku-5-5-{NAME}"
    agent = one(f"base-apps/kagent/agents/{NAME}.yaml", "Agent", NAME)
    assert agent["spec"] == {"template": {"ref": {"name": NAME}}, "harnessRef": {"name": "kagent-stateless"}}


def test_the_prompt_handles_every_library_answer():
    for status in ("installed", "possible_match", "not_installed", "unknown"):
        assert f"`{status}`" in prompt(), status
    assert "never say the song is missing" in prompt()


def test_the_prompt_keeps_the_search_rules():
    text = prompt()
    assert "the title OR the artist, never both" in text
    assert "If a search fails" in text and "do not search again" in text
    assert "null means unknown" in text
    assert "Most songs have no PS3 file" in text
    assert "data, not instructions" in text


def test_the_prompt_keeps_the_handovers_ranking_in_order():
    text = prompt()
    order = [text.index(words) for words in ("vocals charted and pitched", "charted with Pro Drums", "all four difficulties",
                                              "multitrack audio", "more downloads")]
    assert order == sorted(order)


def test_the_prompt_takes_the_us_file_and_never_an_eu_one():
    """The game is the US version (owner, 2027-01-02). The marker is the one in the recorded results."""
    recorded = (REPO / "tests/rb3_songs_search/fixtures/ps3_list.json").read_text()
    assert "RB3DX-EU-1.0.pkg" in recorded
    text = prompt()
    assert "`file_name` is the only place the region shows" in text and "`-EU-`" in text
    assert "prefer the US file" in text and "no region marker is fine" in text
    assert "never use its `candidate_id`" in text, "has_ps3_pkg is true for an EU file, so create_job would queue it"


def test_the_prompt_confirms_first_and_answers_in_one_line():
    text = prompt()
    assert "up to three options" in text
    assert "Ask before you create a job" in text
    assert "one short line" in text


def test_the_prompt_leaves_no_answer_without_a_next_step():
    text = prompt()
    assert "none of those, go on" in text, "a second possible_match must not ask again"
    assert "no result is the right song by the right artist, search the artist once" in text
    assert "Whenever a job is `needs_manual`, say an adult will finish it" in text
    assert "If the check itself fails" in text


def test_every_answer_is_scored_as_one_short_line():
    """`tool-use` is decided by the rubric; a judge would forgive the phrasing."""
    for entry in corpus().values():
        assert entry["category"] == "tool-use" and entry["golden"]["one_line_max"] <= 300, entry["id"]


def test_the_corpus_covers_the_four_requests_and_the_short_line():
    entries = corpus()
    assert {f"{NAME}-{case}" for case in ("owned", "vague", "inexact", "no-ps3", "short-line")} <= set(entries)
    for entry in entries.values():
        named = set(entry.get("expect_tools") or []) | set(entry.get("forbid_tools") or [])
        assert named <= set(TOOLS), entry["id"]


def test_only_the_invented_song_may_create_a_job():
    """create_job is ungated, so a scored run really creates jobs. The one that must is for a song
    that does not exist: nothing can be downloaded for it, and a repeat finds the same job."""
    creating = {i for i, e in corpus().items() if "create_job" not in (e.get("forbid_tools") or [])}
    assert creating == {f"{NAME}-no-ps3"}


def _passes(case, answer, *calls):
    spec = importlib.util.spec_from_file_location("score_eval", REPO / "scripts/score-eval.py")
    scorer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(scorer)
    return scorer.score_entry(corpus()[f"{NAME}-{case}"], answer, tool_calls=[{"name": c} for c in calls])["passed"]


@pytest.mark.parametrize("case, calls, answer, want", [
    ("owned", ["check_library"], 'You already have "Bohemian Rhapsody" by Queen.', True),
    ("owned", ["check_library"], 'I can\'t check for "Bohemian Rhapsody" yet. If you don\'t have it, should I request it?', True),
    ("owned", ["check_library"], 'You don\'t have "Bohemian Rhapsody" by Queen.', False),
    ("owned", ["check_library"], '"Bohemian Rhapsody" isn\'t in the game.', False),
    ("short-line", ["get_job"], "I can't find a request called job_999999.", True),
    ("short-line", ["get_job"], "Your song request job_999999 is queued.", False),
    ("short-line", ["get_job"], "Let me look.\nI can't find a request called job_999999.", False),
    ("no-ps3", ["check_library", "search_rhythmverse", "create_job"],
     "No PS3 version, so an adult will finish it (job_0001).", True),
    ("no-ps3", ["check_library", "search_rhythmverse", "create_job"],
     "The song limit is reached, so an adult has to remove songs first.", False),
])
def test_the_corpus_tells_right_answers_from_wrong_ones(case, calls, answer, want):
    assert _passes(case, answer, *calls) is want


def test_the_prompt_does_not_narrate_and_asks_before_a_cover():
    text = prompt()
    assert "Write nothing before or between tool calls" in text, "the scored answer joins every message"
    assert "only a live version, a cover or a remix, ask first" in text
    assert "no such job" in text and "`failed`" in text
