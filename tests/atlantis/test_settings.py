"""Checks on the settings themselves, where a slip would skip the hook without any error."""
import yaml
from conftest import ROOT, chart_values

VALUES = chart_values()
ENV = VALUES["environment"]
CONFIG = yaml.safe_load(VALUES["repoConfig"])
REPO = CONFIG["repos"][0]


def test_every_allowed_command_runs_the_hook():
    hook, = REPO["pre_workflow_hooks"]
    assert ENV["ATLANTIS_ALLOW_COMMANDS"] == "plan,apply,unlock"
    assert hook["commands"].split(",") == ENV["ATLANTIS_ALLOW_COMMANDS"].split(",")
    assert ENV["ATLANTIS_FAIL_ON_PRE_WORKFLOW_HOOK_ERROR"] == "true"


def test_only_this_repository_is_served_and_it_has_the_hook():
    assert len(CONFIG["repos"]) == 1
    assert VALUES["orgAllowlist"] == REPO["id"] == "github.com/arigsela/kubernetes"


def test_every_workflow_checks_the_user_before_anything_else():
    assert REPO["workflow"] in CONFIG["workflows"]
    for workflow in CONFIG["workflows"].values():
        for stage in ("plan", "apply"):
            assert "$USER_NAME" in workflow[stage]["steps"][0]["run"]


def test_a_branch_cannot_override_the_workflow():
    assert REPO["allow_custom_workflows"] is False
    assert REPO["allowed_overrides"] == ["apply_requirements"]
    branch = yaml.safe_load((ROOT / "atlantis.yaml").read_text())
    assert "workflows" not in branch
    assert all("workflow" not in project for project in branch["projects"])


def test_forks_stay_off():
    assert "ATLANTIS_ALLOW_FORK_PRS" not in ENV and "allowForkPRs" not in VALUES
