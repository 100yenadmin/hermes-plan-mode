"""A /planmode command that can't read or save says so in words; it never ends in an unhandled error."""

import os

import pytest

from test_plan_mode import plan_profile, plugin, session_env  # noqa: F401 - fixtures

KEY = "sk:unit-session"


def _full(*args, **kwargs):
    raise OSError(28, "No space left on device")


@pytest.fixture
def gone(session_env, tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("Windows does not delete the folder a process works in")
    session_env.pop("TERMINAL_CWD", None)
    folder = tmp_path / "gone"
    folder.mkdir()
    monkeypatch.chdir(folder)
    folder.rmdir()


def test_on_with_a_full_disk_says_not_on(plugin, session_env, tmp_path, monkeypatch):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    monkeypatch.setattr(plugin.ctx.state, "set", _full)
    reply = plugin.command("on")
    assert reply.startswith("Plan mode is NOT on, because ") and "No space left on device" in reply
    assert not plugin._load_state(KEY).get("active")


@pytest.mark.parametrize("saves", range(1, 6))
def test_on_that_fails_partway_tells_the_truth(plugin, session_env, tmp_path, monkeypatch, saves):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    real, count = plugin.ctx.state.set, [0]

    def some(*args, **kwargs):
        count[0] += 1
        if count[0] > saves:
            _full()
        return real(*args, **kwargs)
    monkeypatch.setattr(plugin.ctx.state, "set", some)
    reply = plugin.command("on")
    locked = (plugin.pre_tool_call("terminal", {"command": "ls"}) or {}).get("action") == "block"
    assert reply.startswith("Plan mode is NOT on") == (not locked), (reply, locked)


@pytest.mark.parametrize("action", ["off", "status", "list", "approve", "reject", "show", "edit", "done", "resume"])
def test_other_commands_answer_in_words(plugin, session_env, tmp_path, monkeypatch, action):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.command("on")
    monkeypatch.setattr(plugin.ctx.state, "set", _full)
    reply = plugin.command(action)
    assert isinstance(reply, str) and reply
    assert plugin._load_state(KEY)["active"]
    if action == "off":
        assert "No space left on device" in reply and "still on" in reply


def test_status_and_list_in_a_deleted_folder(plugin, gone):
    assert "Plan mode: off" in plugin.command("status")
    assert "no longer exists" in plugin.command("list")
    assert "no longer exists" in plugin.command("resume")
    assert plugin._run_command("list", "", entered_by="agent")["plans"] == []


def test_a_state_file_that_cannot_be_read_never_says_off(plugin, session_env, tmp_path, monkeypatch):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.command("on")

    def unreadable(*args, **kwargs):
        raise RuntimeError("Cannot parse plugin state /private/folder/state.json")
    monkeypatch.setattr(plugin.ctx.state, "get", unreadable)
    for action in ("on", "off", "status"):
        reply = plugin.command(action)
        assert "can't tell whether plan mode is on" in reply and "/private/folder" not in reply
    assert plugin.pre_tool_call("terminal", {"command": "ls"})["action"] == "block"


def test_status_still_says_on_after_the_folder_is_deleted(plugin, session_env, tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("Windows does not delete the folder a process works in")
    folder = tmp_path / "work"
    folder.mkdir()
    session_env.pop("TERMINAL_CWD", None)
    monkeypatch.chdir(folder)
    assert "Plan mode is on" in plugin.command("on")
    import shutil
    shutil.rmtree(folder)
    assert "Plan mode: on" in plugin.command("status")
    assert "folder" in plugin.command("list") or "No plans" in plugin.command("list")


@pytest.mark.parametrize("action", ["approve", "off", "reject"])
@pytest.mark.parametrize("saves", range(0, 6))
def test_a_disk_that_fills_up_midway_never_hides_the_lock(plugin, session_env, tmp_path, monkeypatch, action, saves):
    """Whatever was saved before the error, the reply says "on" exactly when the lock still blocks."""
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.command("on")
    plan = tmp_path / ".hermes" / "plans" / "2026-12-24_a.md"
    assert plugin.pre_tool_call("write_file", {"path": str(plan), "content": "# A"}) is None
    plan.write_text("# A", encoding="utf-8")
    real, count = plugin.ctx.state.set, [0]

    def some(*args, **kwargs):
        count[0] += 1
        if count[0] > saves:
            _full()
        return real(*args, **kwargs)
    monkeypatch.setattr(plugin.ctx.state, "set", some)
    reply = plugin.command(action)
    if "did not finish" not in reply:
        assert count[0] <= saves  # everything was saved: the usual reply
        return
    monkeypatch.setattr(plugin.ctx.state, "set", real)
    blocked = (plugin.pre_tool_call("terminal", {"command": "ls"}) or {}).get("action") == "block"
    assert ("Plan mode is on" in reply or "Plan mode is still on" in reply) == blocked, (reply, blocked)
    assert "Plan mode is off" in reply or blocked
