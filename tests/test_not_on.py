"""If /plan can't switch plan mode on, the user is told so and nothing runs (#122)."""

import os

import pytest

from plan_mode import plugin as pm
from test_plan_mode import _BUILTIN_PROMPT, plan_profile, plugin, session_env  # noqa: F401 - fixtures

KEY = "sk:unit-session"
TURN = {"turn_id": "t1", "session_id": "s1", "platform": "telegram"}


@pytest.fixture
def read_only(session_env, tmp_path, monkeypatch):
    if os.name == "nt" or os.geteuid() == 0:
        pytest.skip("needs a folder this user cannot write to")
    folder = tmp_path / "read-only"
    folder.mkdir()
    folder.chmod(0o555)
    session_env["TERMINAL_CWD"] = str(folder)
    monkeypatch.setenv("HERMES_HOME", str(folder / ".hermes"))
    yield folder
    folder.chmod(0o755)


def test_plan_in_a_read_only_folder_stops_and_says_why(plugin, read_only):
    result = plugin.pre_llm_call(user_message=_BUILTIN_PROMPT, **TURN)
    assert set(result) == {"action", "message"} and result["action"] == "block"
    message = result["message"]
    assert message.startswith("⚠️ Plan mode is NOT on, because it can't create its folder for plans, ")
    assert os.path.realpath(read_only) in message and "Permission denied" in message
    assert "nothing was planned or changed" in message and "Start Hermes in a folder it can write to" in message
    assert not plugin._load_state(KEY).get("active")
    # Hermes 0.23+ ends the turn with that message: it is not repeated under itself.
    assert plugin.transform_llm_output(message, **TURN) is None


def test_older_hermes_gets_the_notice_with_the_reply(plugin, read_only):
    plugin.pre_llm_call(user_message=_BUILTIN_PROMPT, **TURN)  # Hermes 0.21 ignores the block and runs the turn
    reply = plugin.transform_llm_output("Here is a plan.", **TURN)
    assert reply.startswith("Here is a plan.\n\n⚠️ Plan mode is NOT on, because ")
    assert "Nothing was locked while I wrote this reply." in reply and "I stopped here" not in reply
    assert "NOT on" not in (plugin.transform_llm_output("Next reply.", **{**TURN, "turn_id": "t2"}) or "")


@pytest.mark.parametrize("reply", ["", "NO_REPLY", "Done.\n[SILENT]"])
def test_older_hermes_keeps_a_silent_reply_silent(plugin, read_only, reply):
    plugin.pre_llm_call(user_message=_BUILTIN_PROMPT, **TURN)
    assert plugin.transform_llm_output(reply, **TURN) is None


def test_footer_off_leaves_the_reply_to_other_plugins(plugin, read_only):
    plugin.ctx.settings["footer"] = False
    plugin.pre_llm_call(user_message=_BUILTIN_PROMPT, **TURN)
    assert plugin.transform_llm_output("Here is a plan.", **TURN) is None
    assert plugin._not_on_notices == {}


@pytest.mark.skipif(os.name == "nt", reason="Windows does not delete the folder a process works in")
def test_a_deleted_working_folder_is_told_too(plugin, session_env, tmp_path, monkeypatch):
    session_env.pop("TERMINAL_CWD", None)
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    assert plugin.command("on").startswith("Plan mode is NOT on, because it can't create its folder for plans, .hermes/plans in")
    assert plugin.pre_llm_call(user_message=_BUILTIN_PROMPT, **TURN)["message"].startswith("⚠️ Plan mode is NOT on")


def test_planmode_on_says_the_same(plugin, read_only):
    assert plugin.command("on").startswith("Plan mode is NOT on, because it can't create its folder for plans, ")
    assert "Plan mode: off" in plugin.command("status")


def test_plan_works_again_once_the_folder_is_writable(plugin, read_only):
    assert plugin.pre_llm_call(user_message=_BUILTIN_PROMPT, **TURN)["action"] == "block"
    read_only.chmod(0o755)
    assert "Plan mode is ON" in plugin.pre_llm_call(user_message=_BUILTIN_PROMPT, **TURN)["context"]
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"


def test_plan_with_a_picture_locks_too(plugin, session_env, tmp_path):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    parts = [{"type": "text", "text": _BUILTIN_PROMPT}, {"type": "image_url", "image_url": {"url": "data:,"}}]
    assert "Plan mode is ON" in plugin.pre_llm_call(user_message=parts, **TURN)["context"]
    assert plugin._load_state(KEY)["task"] == "ship it"


def test_state_that_cannot_be_saved_counts_as_not_on(plugin, session_env, tmp_path, monkeypatch):
    session_env["TERMINAL_CWD"] = str(tmp_path)

    def full(*args, **kwargs):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(plugin.ctx.state, "set", full)
    result = plugin.pre_llm_call(user_message=_BUILTIN_PROMPT, **TURN)
    assert result["action"] == "block" and "its state could not be read or saved" in result["message"]


def test_one_failed_read_is_told_too(plugin, session_env, tmp_path, monkeypatch):
    session_env["TERMINAL_CWD"] = str(tmp_path)

    def fail():
        raise OSError(5, "Input/output error")
    monkeypatch.setattr(plugin, "_prune_dead_cli_states", fail)
    assert plugin.pre_llm_call(user_message=_BUILTIN_PROMPT, **TURN)["action"] == "block"


def test_one_failed_read_never_says_off_while_plan_mode_is_on(plugin, session_env, tmp_path, monkeypatch):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.command("on")

    def fail():
        raise OSError(5, "Input/output error")
    monkeypatch.setattr(plugin, "_prune_dead_cli_states", fail)
    assert "action" not in plugin.pre_llm_call(user_message=_BUILTIN_PROMPT, **TURN)
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"


def test_one_failed_read_does_not_stop_a_kanban_worker(plugin, session_env, tmp_path, monkeypatch):
    session_env["TERMINAL_CWD"] = str(tmp_path)

    def fail():
        raise OSError(5, "Input/output error")
    monkeypatch.setattr(plugin, "_prune_dead_cli_states", fail)
    monkeypatch.setattr(pm, "_kanban_worker", lambda identity: True)
    assert "action" not in (plugin.pre_llm_call(user_message=_BUILTIN_PROMPT, **TURN) or {})


def test_only_switching_on_says_not_on(plugin, session_env, monkeypatch):
    session_env.clear()
    monkeypatch.setattr(pm, "_session_context_is_engaged", lambda: True)
    assert plugin.command("on").startswith("Plan mode is NOT on, because this server surface lacks")
    for action in ("off", "approve", "show"):
        assert plugin.command(action).startswith("Plan mode is unavailable: this server surface lacks")


def test_a_turn_that_locks_drops_an_older_notice(plugin, read_only):
    plugin.pre_llm_call(user_message=_BUILTIN_PROMPT, **TURN)
    read_only.chmod(0o755)
    plugin.pre_llm_call(user_message=_BUILTIN_PROMPT, **TURN)
    assert "NOT on" not in (plugin.transform_llm_output("Here is a plan.", **TURN) or "")


def test_another_sessions_lock_is_not_taken_for_this_one(plugin, session_env, tmp_path, monkeypatch):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.command("on")
    session_env.clear()
    monkeypatch.setattr(pm, "_session_context_is_engaged", lambda: True)
    assert plugin.pre_llm_call(user_message=_BUILTIN_PROMPT, **TURN)["message"].startswith("⚠️ Plan mode is NOT on")


def test_a_second_on_in_a_read_only_folder_says_the_first_plan_stays(plugin, session_env, tmp_path, read_only):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.command("on")
    session_env["TERMINAL_CWD"] = str(read_only)
    reply = plugin.command("on")
    assert reply.startswith("Plan mode stays on for the plan you already started.") and "NOT on" not in reply
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"


def test_a_turn_without_ids_leaves_no_notice_behind(plugin, read_only):
    plugin.pre_llm_call(user_message=_BUILTIN_PROMPT)
    assert plugin._not_on_notices == {}


def test_no_session_to_lock_is_told_too(plugin, session_env, monkeypatch):
    session_env.clear()
    monkeypatch.setattr(pm, "_session_context_is_engaged", lambda: True)
    assert plugin.pre_llm_call(user_message=_BUILTIN_PROMPT, **TURN)["message"].startswith("⚠️ Plan mode is NOT on")


@pytest.mark.parametrize("who", ["subagent", "cron", "opted out", "ordinary message"])
def test_only_the_users_own_plan_turn_is_stopped(plugin, session_env, read_only, who):
    message, turn = _BUILTIN_PROMPT, dict(TURN)
    if who == "subagent":
        turn["platform"] = "subagent"
    elif who == "cron":
        session_env["HERMES_CRON_SESSION"] = "1"
    elif who == "opted out":
        plugin.ctx.settings["enforce_builtin_plan"] = False
    else:
        message = "Please write a plan."
    assert (plugin.pre_llm_call(user_message=message, **turn) or {}).get("action") != "block"


def test_a_running_plan_is_never_reported_as_off(plugin, session_env, tmp_path):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.command("on")
    os.chmod(tmp_path, 0o555)
    try:
        assert "context" in plugin.pre_llm_call(user_message=_BUILTIN_PROMPT, **TURN)
    finally:
        os.chmod(tmp_path, 0o755)
