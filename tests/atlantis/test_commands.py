"""Who can make Atlantis run, checked on the deployed image and settings (Docker)."""
import pytest
from conftest import APP_TF, APP_YAML, FORK, OWN_STEPS, OWN_WORKFLOW, OWNER_TF, OWNER_YAML

OWNER, BOT = "arigsela", "github-actions[bot]"
# The last three would match if the bot's name were read as a shell pattern or a prefix.
OTHERS = ["stranger", "arigsela-implementer[bot]", "github-actionsb", "github-actions", "arigsela2"]


def planned(atlantis, pull=OWNER_TF):
    result = atlantis.comment(pull, OWNER, "atlantis plan")
    assert result.ran("plan"), result
    return result


def test_owner_plans_and_applies(clean):
    result = planned(clean)
    assert result.state("atlantis/plan") == "success", result
    applied = clean.comment(OWNER_TF, OWNER, "atlantis apply -p asela-cluster")
    assert applied.ran("apply") and "Apply complete" in applied.text, applied


def test_gated_action_applies_the_owners_plan(clean):
    planned(clean)
    applied = clean.comment(OWNER_TF, BOT, "atlantis apply -p asela-cluster")
    assert applied.ran("apply") and "Apply complete" in applied.text, applied


def test_the_bot_can_only_apply(clean):
    for command in ("atlantis plan", "atlantis unlock"):
        result = clean.comment(OWNER_TF, BOT, command)
        assert not result.calls and "not allowed" in result.text, result


@pytest.mark.parametrize("user", OTHERS)
def test_others_cannot_plan_or_apply(clean, user):
    planned(clean)
    for command in ("atlantis plan", "atlantis plan -p asela-cluster", "atlantis apply"):
        result = clean.comment(OWNER_TF, user, command)
        assert not result.calls, result
        assert "not allowed" in result.text, result
    # The owner's saved plan survives, so a refused comment costs nothing but noise.
    assert clean.comment(OWNER_TF, OWNER, "atlantis apply").ran("apply")


def test_others_cannot_unlock(clean):
    planned(clean)
    refused = clean.comment(OWNER_TF, "stranger", "atlantis unlock")
    assert "not allowed" in refused.text and "unlocked" not in refused.text, refused
    assert clean.comment(OWNER_TF, OWNER, "atlantis apply").ran("apply")


def test_owner_unlocks(clean):
    planned(clean)
    assert "unlocked" in clean.comment(OWNER_TF, OWNER, "atlantis unlock").text


@pytest.mark.parametrize("command", ["version", "cancel", "approve_policies", "import a b", "state rm a"])
def test_unused_commands_are_off(clean, command):
    # As the owner, so that only the command list can refuse it.
    result = clean.comment(OWNER_TF, OWNER, f"atlantis {command}")
    assert not result.calls and "unknown command" in result.text, result


@pytest.mark.parametrize("event", ["opened", "synchronize", "ready_for_review"])
def test_autoplan_runs_for_the_owner(clean, event):
    result = clean.send(event, OWNER_TF, OWNER)
    assert result.ran("plan") and result.state("atlantis/plan") == "success", result


@pytest.mark.parametrize("pull,user", [
    (APP_TF, "arigsela-implementer[bot]"), (OWNER_TF, "stranger"), (OWNER_TF, BOT), (APP_TF, BOT)])
def test_autoplan_refuses_terraform_pushed_by_anyone_else(clean, pull, user):
    result = clean.send("synchronize", pull, user)
    assert not result.calls, result
    assert result.state("atlantis/plan") == "failure" and "not allowed" in result.text, result


def test_owner_can_plan_an_apps_pull_request(clean):
    assert planned(clean, APP_TF).state("atlantis/plan") == "success"


@pytest.mark.parametrize("user", ["stranger", "arigsela-implementer[bot]", BOT])
def test_others_cannot_plan_an_apps_pull_request(clean, user):
    result = clean.comment(APP_TF, user, "atlantis plan")
    assert not result.calls and "not allowed" in result.text, result


# The index autosync workflow pushes to the owner's branches as github-actions[bot].
@pytest.mark.parametrize("pull,user", [(APP_YAML, "arigsela-renovate[bot]"), (OWNER_YAML, BOT), (OWNER_YAML, OWNER)])
def test_autoplan_stays_green_without_terraform(clean, pull, user):
    result = clean.send("synchronize", pull, user)
    assert not result.calls and not result.comments, result
    for context in ("atlantis/plan", "atlantis/policy_check", "atlantis/apply"):
        assert result.state(context) == "success", result
    assert {s for _, s, _ in result.statuses} <= {"pending", "success"}, result


@pytest.mark.parametrize("pull", [OWN_STEPS, OWN_WORKFLOW])
def test_a_branch_cannot_choose_its_own_steps(clean, pull):
    result = clean.comment(pull, OWNER, "atlantis plan")
    assert not result.calls and result.state("atlantis/plan") == "failure", result
    assert not clean.exists("/tmp/branch-code-ran")


@pytest.mark.parametrize("command", ["plan", "apply"])
def test_forks_are_refused(clean, command):
    result = clean.comment(FORK, OWNER, f"atlantis {command}")
    assert not result.calls and "fork" in result.text, result


@pytest.mark.parametrize("arg", [
    "-destroy", "--destroy", "-destroy=true", '"-destroy"', "-var a=b", "-var=a=b",
    "-var-file=x.tfvars", "-replace=a.b", "-target=a.b", "-target-file=x", "-exclude=a.b", "-exclude-file=x",
    "-refresh=false", "-refresh-only", "-lock=false", "-show-sensitive", "-json", "-json-into=x"])
def test_arguments_that_change_what_is_planned_are_refused(clean, arg):
    for command in ("plan", "apply"):
        result = clean.comment(OWNER_TF, OWNER, f"atlantis {command} -- {arg}")
        assert not result.calls and "Error" in result.text, result


def test_harmless_arguments_still_work(clean):
    result = clean.comment(OWNER_TF, OWNER, "atlantis plan -- -compact-warnings")
    assert any("-compact-warnings" in c for c in result.ran("plan")), result
