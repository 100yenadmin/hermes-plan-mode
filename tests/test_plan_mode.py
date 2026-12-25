from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from types import ModuleType

import pytest

from plan_mode import plugin as plugin_mod
from plan_mode.plugin import PlanModePlugin, _path_is_inside

pytestmark = pytest.mark.usefixtures("directive_lean")  # the directive path; see conftest.directive_lean


class MemoryState:
    def __init__(self):
        self.values = {}

    def get(self, key, default=None):
        return self.values.get(key, default)

    def set(self, key, value):
        self.values[key] = value


class FakeContext:
    def __init__(self):
        self.state = MemoryState()
        self.settings = {}
        self.commands = {}
        self.hooks = {}
        self.tools = {}
        self.sections = {}
        self.skills = {}
        self.command_hints = {}
        self.injected = []
        self.inject_result = True

    def register_command(self, name, handler, description="", args_hint=""):
        self.commands[name] = handler
        self.command_hints[name] = args_hint

    def register_tool(self, name, toolset, schema, handler, **kwargs):
        self.tools[name] = {"toolset": toolset, "schema": schema, "handler": handler, **kwargs}

    def register_hook(self, name, callback):
        self.hooks[name] = callback

    def register_system_prompt_section(self, id, content, **kwargs):
        self.sections[id] = {"content": content, **kwargs}

    def register_skill(self, name, path, description="", frontmatter=None):
        self.skills[name] = {"path": path, "description": description, "frontmatter": frontmatter}

    def inject_message(self, content, **kwargs):
        self.injected.append((content, kwargs))
        return self.inject_result

    def get_config(self, key, default=None):
        return self.settings.get(key, default)


@pytest.fixture
def session_env(monkeypatch):
    values = {"HERMES_SESSION_KEY": "unit-session"}
    monkeypatch.setattr(plugin_mod, "_session_reader", lambda: lambda key, default="": values.get(key, default))
    monkeypatch.setattr(plugin_mod, "_runtime_cwd_reader", lambda: None)
    return values


def show_plan(plugin, path, *, platform="cli"):
    """Simulate a visible assistant reply containing the plan file's own text (required before approval)."""
    plugin.post_api_request(
        assistant_message={"content": Path(path).read_text(encoding="utf-8"), "tool_calls": []},
        platform=platform, session_id="s")


@pytest.fixture(params=["classic", "lean"])
def plan_profile(request):
    return request.param


@pytest.fixture
def plugin(session_env, plan_profile):
    ctx = FakeContext()
    ctx.settings["plan_profile"] = plan_profile
    instance = PlanModePlugin(ctx)
    instance.register()
    return instance


def test_registers_exact_surface(plugin, plan_profile):
    assert set(plugin.ctx.commands) == {"planmode"}
    assert set(plugin.ctx.tools) == {"plan_mode"}
    assert plugin.ctx.tools["plan_mode"]["toolset"] == "plan-mode"
    expected_hooks = {
        "pre_tool_call",
        "post_tool_call",
        "pre_llm_call",
        "pre_api_request",
        "pre_verify",
        "transform_llm_output",
        "pre_approval_request",
        "post_approval_response",
        "on_session_finalize",
        "on_session_reset",
        "post_llm_call",
        "transform_tool_result",
        "post_api_request",
    }
    assert set(plugin.ctx.hooks) == expected_hooks
    assert set(plugin.ctx.skills) == {"plan-mode-report-problem"}


@pytest.mark.parametrize("plan_profile", ["classic"])
def test_command_state_machine_and_one_shot_notes(plugin, session_env, tmp_path, monkeypatch):
    plugin.ctx.settings.update(plan_style="core", allow_commits=True)  # pins the core-style text from 0.3.4
    session_env["TERMINAL_CWD"] = str(tmp_path)
    monkeypatch.chdir(tmp_path)

    response = plugin.command("on draft the feature")
    plans_dir = tmp_path / ".hermes" / "plans"
    assert "Plan mode is on" in response
    assert str(plans_dir) in response
    assert "Plan mode: on" in plugin.command("status")

    plan = plans_dir / "2026-09-23_feature.md"
    assert plugin.pre_tool_call(
        "write_file", {"path": str(plan), "content": "# Plan\n"}
    ) is None
    plan.write_text("# Plan\n", encoding="utf-8")
    assert str(plan) in plugin.command("status")

    assert "remains on" in plugin.command("reject make it smaller")
    first = plugin.pre_llm_call()
    assert "The user rejected the plan: make it smaller. Revise it." in first["context"]
    second = plugin.pre_llm_call()
    assert "The user rejected" not in second["context"]

    assert "Plan approved" in plugin.command("approve")
    approve_note = plugin.pre_llm_call()
    assert approve_note["context"].startswith(f"The user approved the plan at {plan}. Implement it now.\n\nExecuting the approved plan")
    assert plugin.pre_llm_call()["context"].startswith("Executing the approved plan")
    assert "not on" in plugin.command("approve")

    plugin.command("on again")
    assert "No approval note" in plugin.command("off")
    assert plugin.pre_llm_call() is None


def test_approve_uses_only_this_sessions_tracked_plan_files(
    plugin, session_env, tmp_path
):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plans = tmp_path / ".hermes" / "plans"

    session_env["HERMES_SESSION_KEY"] = "session-a"
    plugin.command("on")
    plan_a = plans / "2026-09-23_a.md"
    assert plugin.pre_tool_call("write_file", {"path": str(plan_a), "content": "A"}) is None
    plan_a.write_text("A", encoding="utf-8")

    session_env["HERMES_SESSION_KEY"] = "session-b"
    plugin.command("on")
    plan_b = plans / "2026-09-23_z.md"
    assert plugin.pre_tool_call("write_file", {"path": str(plan_b), "content": "B"}) is None
    plan_b.write_text("B", encoding="utf-8")

    session_env["HERMES_SESSION_KEY"] = "session-a"
    response = plugin.command("approve")
    assert str(plan_a) in response
    assert str(plan_b) not in response

    plugin.command("on")
    newer_a = plans / "2026-09-23_newer-a.md"
    assert plugin.pre_tool_call("write_file", {"path": str(newer_a), "content": "A2"}) is None
    newer_a.write_text("A2", encoding="utf-8")
    plugin.command(f"show {plan_a.name}")
    explicit = plugin.command(f"approve {plan_a.name}")
    assert str(plan_a) in explicit
    assert str(newer_a) not in explicit


@pytest.mark.parametrize("status", ["error", "blocked", "cancelled"])
def test_failed_plan_write_never_becomes_approvable(plugin, session_env, tmp_path, status):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.command("on")
    plans = tmp_path / ".hermes" / "plans"
    good, failed = plans / "2026-09-26_a-good.md", plans / "2026-09-26_b-failed.md"
    for path, call_id, outcome in ((good, "call-good", "ok"), (failed, "call-bad", status)):
        args = {"path": str(path), "content": "# Plan\n"}
        ids = {"session_id": "s1", "tool_call_id": call_id}
        assert plugin.pre_tool_call("write_file", args, **ids) is None
        path.write_text("# Plan\n", encoding="utf-8")  # the target exists either way
        plugin.post_tool_call("write_file", args, status=outcome, **ids)

    assert str(failed) not in plugin.command("status")
    assert "not written by this session" in plugin.command(f"approve {failed.name}")
    assert str(good) in plugin.command("approve")


def test_plan_write_needs_ok_post_for_the_same_call(plugin, session_env, tmp_path):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.command("on")
    plan = tmp_path / ".hermes" / "plans" / "2026-09-26_plan.md"
    args = {"path": str(plan), "content": "# Plan\n"}
    assert plugin.pre_tool_call("write_file", args, session_id="s1", tool_call_id="c1") is None
    plan.write_text("# Plan\n", encoding="utf-8")
    plugin.post_tool_call("write_file", args, session_id="s1", tool_call_id="c2", status="ok")
    plugin.post_tool_call("write_file", args, session_id="s2", tool_call_id="c1", status="ok")
    other = {"path": str(plan.with_name("other.md")), "content": "x"}
    plugin.post_tool_call("write_file", other, session_id="s1", tool_call_id="c1", status="ok")

    assert "no tracked plan file" in plugin.command("approve")
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"


@pytest.mark.parametrize("reactivate", [False, True])
def test_plan_write_is_tracked_only_by_the_activation_that_allowed_it(
    plugin, session_env, tmp_path, reactivate
):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.command("on first activation")
    plan = tmp_path / ".hermes" / "plans" / "2026-09-26_in-flight.md"
    args, ids = {"path": str(plan), "content": "# Plan\n"}, {"session_id": "s1", "tool_call_id": "c1"}
    assert plugin.pre_tool_call("write_file", args, **ids) is None
    plan.write_text("# Plan\n", encoding="utf-8")
    if reactivate:  # off -> on while the write is in flight
        plugin.command("off")
        plugin.command("on second activation")
    plugin.post_tool_call("write_file", args, status="ok", **ids)

    response = plugin.command("approve")
    if reactivate:
        assert "no tracked plan file" in response
    else:
        assert str(plan) in response


def test_approve_refuses_without_a_tracked_plan_file(plugin, session_env, tmp_path):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.command("on")
    response = plugin.command("approve")
    assert "Plan approval was refused: this session has no tracked plan file" in response
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"


def test_on_falls_back_to_process_cwd_for_invalid_terminal_cwd(plugin, session_env, tmp_path, monkeypatch):
    session_env["TERMINAL_CWD"] = "relative/missing"
    monkeypatch.chdir(tmp_path)
    response = plugin.command("on")
    assert str(tmp_path / ".hermes" / "plans") in response


def test_on_refuses_bound_profile_when_registration_profile_is_unknown(
    session_env, tmp_path
):
    session_env.update(
        {
            "HERMES_SESSION_PROFILE": "profile-a",
            "TERMINAL_CWD": str(tmp_path),
        }
    )
    ctx = FakeContext()
    plugin = PlanModePlugin(ctx)

    response = plugin.command("on")

    assert "Plan mode is NOT on, because " in response
    assert "registration profile" in response.lower()
    assert ctx.state.values == {}


@pytest.mark.parametrize("action", ["off", "approve", "reject revise it", "done", "show"])
def test_mutating_commands_refuse_cross_profile_session(
    plugin, session_env, tmp_path, action
):
    plugin._registration_profile = "profile-a"
    session_env.update(
        {"HERMES_SESSION_PROFILE": "profile-a", "TERMINAL_CWD": str(tmp_path)}
    )
    assert "Plan mode is on" in plugin.command("on")
    before = {key: dict(value) if isinstance(value, dict) else value
              for key, value in plugin.ctx.state.values.items()}

    session_env["HERMES_SESSION_PROFILE"] = "profile-b"
    response = plugin.command(action)

    assert "refused" in response.lower()
    assert "profile-b" in response
    assert plugin.ctx.state.values == before
    session_env["HERMES_SESSION_PROFILE"] = "profile-a"
    assert plugin.pre_tool_call("terminal", {"command": "pwd"})["action"] == "block"
    assert "Plan mode: on" in plugin.command("status")


@pytest.mark.parametrize("action", ["off", "approve", "reject revise it"])
def test_mutating_commands_refuse_when_registration_profile_is_unknown(
    plugin, session_env, tmp_path, action
):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    assert "Plan mode is on" in plugin.command("on")
    before = {key: dict(value) if isinstance(value, dict) else value
              for key, value in plugin.ctx.state.values.items()}

    plugin._registration_profile = None
    session_env["HERMES_SESSION_PROFILE"] = "profile-a"
    response = plugin.command(action)

    assert "refused" in response.lower()
    assert "registration profile" in response.lower()
    assert plugin.ctx.state.values == before


def test_read_allowlist_and_unknown_blocks(plugin, session_env, tmp_path):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.command("on")
    assert plugin.pre_tool_call("read_file", {"path": "/tmp/x"}) is None
    assert plugin.pre_tool_call("browser_snapshot", {}) is None
    assert plugin.pre_tool_call("terminal", {"command": "pwd"})["action"] == "block"
    assert plugin.pre_tool_call("mcp_linear_update_issue", {})["action"] == "block"
    assert plugin.pre_tool_call("totally_new_tool", {})["action"] == "block"


def _fake_skill_loader(monkeypatch, loader):
    module = ModuleType("agent.skill_preprocessing")
    if loader is not None:
        module.load_skills_config = loader
    monkeypatch.setitem(sys.modules, "agent.skill_preprocessing", module)


def test_skill_view_is_blocked_when_inline_shell_is_enabled(
    plugin, session_env, tmp_path, monkeypatch
):
    skills_cfg = {"inline_shell": True}
    _fake_skill_loader(monkeypatch, lambda: skills_cfg)
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.command("on")

    blocked = plugin.pre_tool_call("skill_view", {"name": "unsafe-skill"})
    assert blocked["action"] == "block"
    assert "skill_view is blocked" in blocked["message"]
    assert "inline_shell" in blocked["message"]

    skills_cfg["inline_shell"] = False
    assert plugin.pre_tool_call("skill_view", {"name": "safe-skill"}) is None


def test_skill_view_is_allowed_when_hermes_reports_inline_shell_off(
    plugin, session_env, tmp_path, monkeypatch
):
    _fake_skill_loader(monkeypatch, lambda: {})
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.command("on")

    assert plugin.pre_tool_call("skill_view", {"name": "any-skill"}) is None
    assert plugin.pre_tool_call("terminal", {"command": "pwd"})["action"] == "block"
    assert plugin.pre_tool_call(
        "write_file", {"path": str(tmp_path / "outside.md"), "content": "x"}
    )["action"] == "block"


def _raise_loader():
    raise RuntimeError("config unreadable")


@pytest.mark.parametrize(
    "loader",
    [None, _raise_loader, lambda: None, lambda: ["inline_shell", False]],
    ids=["loader-missing", "loader-raises", "returns-none", "returns-non-dict"],
)
def test_skill_view_fails_closed_when_hermes_skill_loader_is_unusable(
    plugin, session_env, tmp_path, monkeypatch, loader
):
    _fake_skill_loader(monkeypatch, loader)
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.command("on")

    blocked = plugin.pre_tool_call("skill_view", {"name": "any-skill"})

    assert blocked["action"] == "block"
    assert "skill_view is blocked" in blocked["message"]


def test_skill_view_fails_closed_when_skill_module_is_missing(
    plugin, session_env, tmp_path, monkeypatch
):
    monkeypatch.setitem(sys.modules, "agent.skill_preprocessing", None)
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.command("on")

    assert plugin.pre_tool_call("skill_view", {"name": "any-skill"})["action"] == "block"


def test_extra_allowed_tools_extend_allowlist(plugin, session_env, tmp_path):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.ctx.settings["plan_mode.extra_allowed_tools"] = ["custom_read"]
    plugin.command("on")
    assert plugin.pre_tool_call("custom_read", {}) is None


def test_write_file_requires_absolute_contained_path(plugin, session_env, tmp_path):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.command("on")
    plans = tmp_path / ".hermes" / "plans"
    inside = plans / "plan.md"
    outside = tmp_path / "implementation.py"

    assert plugin.pre_tool_call("write_file", {"path": str(inside), "content": "x"}) is None
    assert plugin.pre_tool_call("write_file", {"path": "plan.md", "content": "x"})["action"] == "block"
    assert plugin.pre_tool_call("write_file", {"path": str(outside), "content": "x"})["action"] == "block"
    traversal = plans / ".." / ".." / "escape.md"
    assert plugin.pre_tool_call("write_file", {"path": str(traversal), "content": "x"})["action"] == "block"
    inside_traversal = plans / "drafts" / ".." / "plan.md"
    assert plugin.pre_tool_call("write_file", {"path": str(inside_traversal), "content": "x"})["action"] == "block"


def test_symlink_escape_is_blocked(plugin, session_env, tmp_path, symlink_or_skip):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.command("on")
    plans = tmp_path / ".hermes" / "plans"
    outside = tmp_path / "outside"
    outside.mkdir()
    link = plans / "link"
    symlink_or_skip(link, outside, target_is_directory=True)
    escaped = link / "plan.md"
    assert not _path_is_inside(str(escaped), str(plans))
    assert plugin.pre_tool_call("write_file", {"path": str(escaped), "content": "x"})["action"] == "block"


def test_plan_root_symlink_swap_after_activation_is_blocked(
    plugin, session_env, tmp_path, symlink_or_skip
):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.command("on")
    plans = tmp_path / ".hermes" / "plans"
    original = tmp_path / ".hermes" / "plans-original"
    outside = tmp_path / "outside-after-activation"
    outside.mkdir()
    plans.rename(original)
    symlink_or_skip(plans, outside, target_is_directory=True)

    escaped = plans / "plan.md"
    blocked = plugin.pre_tool_call(
        "write_file", {"path": str(escaped), "content": "x"}
    )

    assert blocked["action"] == "block"
    assert "plans directory" in blocked["message"]


@pytest.mark.parametrize("symlink_component", [".hermes", ".hermes/plans"])
def test_activation_refuses_symlinked_plan_root_component(
    plugin, session_env, tmp_path, symlink_or_skip, symlink_component
):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    outside = tmp_path / "outside-root"
    outside.mkdir()
    link = tmp_path / symlink_component
    link.parent.mkdir(parents=True, exist_ok=True)
    symlink_or_skip(link, outside, target_is_directory=True)

    response = plugin.command("on")

    assert "Plan mode is NOT on, because " in response
    assert "symlink" in response.lower()
    assert "Plan mode: off" in plugin.command("status")


def _expected_fallback_dir(hermes_home, cwd):
    import hashlib
    import re

    resolved_cwd = os.path.realpath(str(cwd))
    base_name = os.path.basename(resolved_cwd.rstrip(os.sep)) or "root"
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", base_name).strip(".-") or "project"
    digest = hashlib.sha256(resolved_cwd.encode("utf-8")).hexdigest()[:12]
    return os.path.join(os.path.realpath(str(hermes_home)), "plans", f"{safe[:40]}-{digest}")


def test_activation_falls_back_to_hermes_home_when_cwd_is_read_only(
    plugin, session_env, tmp_path, monkeypatch, caplog
):
    ro_cwd = tmp_path / "ro-cwd"
    ro_cwd.mkdir()
    hermes_home = tmp_path / "hermes-home"
    hermes_home.mkdir()
    session_env["TERMINAL_CWD"] = str(ro_cwd)
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))

    real_makedirs = os.makedirs
    ro_prefix = os.path.realpath(str(ro_cwd))

    def fail_ro_cwd(path, exist_ok=False):
        if str(path).startswith(ro_prefix):
            raise OSError(30, "Read-only file system", str(path))
        return real_makedirs(path, exist_ok=exist_ok)

    monkeypatch.setattr(os, "makedirs", fail_ro_cwd)

    with caplog.at_level("WARNING"):
        response = plugin.command("on")

    expected_plans = _expected_fallback_dir(hermes_home, ro_cwd)
    assert "Plan mode is on" in response
    assert expected_plans in response
    assert os.path.isdir(expected_plans)
    assert plugin.pre_tool_call("write_file", {"path": os.path.join(expected_plans, "plan.md")}) is None
    assert "falling back to" in caplog.text


def test_builtin_plan_auto_activates_with_fallback_on_read_only_cwd(
    plugin, session_env, tmp_path, monkeypatch
):
    ro_cwd = tmp_path / "ro-cwd"
    ro_cwd.mkdir()
    hermes_home = tmp_path / "hermes-home"
    hermes_home.mkdir()
    session_env["TERMINAL_CWD"] = str(ro_cwd)
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))

    real_makedirs = os.makedirs
    ro_prefix = os.path.realpath(str(ro_cwd))

    def fail_ro_cwd(path, exist_ok=False):
        if str(path).startswith(ro_prefix):
            raise OSError(30, "Read-only file system", str(path))
        return real_makedirs(path, exist_ok=exist_ok)

    monkeypatch.setattr(os, "makedirs", fail_ro_cwd)

    result = plugin.pre_llm_call(user_message=_BUILTIN_PROMPT)
    expected_plans = _expected_fallback_dir(hermes_home, ro_cwd)
    assert result is not None
    assert expected_plans in result["context"]
    assert plugin._load_state("sk:unit-session")["active"] is True
    assert plugin._load_state("sk:unit-session")["plans_dir"] == expected_plans


def test_activation_refuses_symlinked_fallback_plans_dir(
    plugin, session_env, tmp_path, monkeypatch, symlink_or_skip
):
    ro_cwd = tmp_path / "ro-cwd"
    ro_cwd.mkdir()
    hermes_home = tmp_path / "hermes-home"
    hermes_home.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    symlink_or_skip(hermes_home / "plans", outside, target_is_directory=True)
    session_env["TERMINAL_CWD"] = str(ro_cwd)
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))

    real_makedirs = os.makedirs
    ro_prefix = os.path.realpath(str(ro_cwd))

    def fail_ro_cwd(path, exist_ok=False):
        if str(path).startswith(ro_prefix):
            raise OSError(30, "Read-only file system", str(path))
        return real_makedirs(path, exist_ok=exist_ok)

    monkeypatch.setattr(os, "makedirs", fail_ro_cwd)

    response = plugin.command("on")
    assert "not on" in response.lower()
    assert "symlink" in response.lower()
    assert "Plan mode: off" in plugin.command("status")


def test_activation_refuses_symlinked_hermes_home_with_both_reasons(
    plugin, session_env, tmp_path, monkeypatch, symlink_or_skip
):
    ro_cwd = tmp_path / "ro-cwd"
    ro_cwd.mkdir()
    real_home = tmp_path / "real-home"
    real_home.mkdir()
    linked_home = tmp_path / "linked-home"
    symlink_or_skip(linked_home, real_home, target_is_directory=True)
    session_env["TERMINAL_CWD"] = str(ro_cwd)
    monkeypatch.setenv("HERMES_HOME", str(linked_home))

    real_makedirs = os.makedirs
    ro_prefix = os.path.realpath(str(ro_cwd))

    def fail_ro_cwd(path, exist_ok=False):
        if str(path).startswith(ro_prefix):
            raise OSError(30, "Read-only file system", str(path))
        return real_makedirs(path, exist_ok=exist_ok)

    monkeypatch.setattr(os, "makedirs", fail_ro_cwd)

    response = plugin.command("on")
    assert "Plan mode is NOT on" in response
    assert "Read-only file system" in response
    assert str(linked_home) in response
    assert "symlink" in response.lower()
    assert "Plan mode: off" in plugin.command("status")


def test_activation_refusal_surfaces_remedy_and_logs_on_hook_when_both_unwritable(
    plugin, session_env, tmp_path, monkeypatch
):
    ro_cwd = tmp_path / "ro-cwd"
    ro_cwd.mkdir()
    ro_home = tmp_path / "ro-home"
    ro_home.mkdir()
    session_env["TERMINAL_CWD"] = str(ro_cwd)
    monkeypatch.setenv("HERMES_HOME", str(ro_home))

    def fail_all(path, exist_ok=False):
        raise OSError(30, "Read-only file system", str(path))

    monkeypatch.setattr(os, "makedirs", fail_all)

    response = plugin.command("on")
    assert "Plan mode is NOT on" in response
    assert str(ro_cwd / ".hermes" / "plans") in response
    assert str(ro_home / "plans") in response
    assert "Read-only file system" in response
    assert "for a background service, set its working directory" in response
    assert "HERMES_HOME" in response
    assert "Plan mode: off" in plugin.command("status")

    hook_result = plugin.pre_llm_call(user_message=_BUILTIN_PROMPT)
    assert hook_result is None or "Plan mode is NOT on" in str(hook_result)
    assert "Plan mode: off" in plugin.command("status")


def test_activation_refusal_on_deleted_cwd_omits_hermes_home_hint(
    plugin, session_env, tmp_path, monkeypatch
):
    session_env["TERMINAL_CWD"] = ""

    def fail_getcwd():
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(os, "getcwd", fail_getcwd)
    response = plugin.command("on")
    assert "Plan mode is NOT on" in response
    assert "for a background service, set its working directory" in response
    assert "HERMES_HOME" not in response


def test_existing_unwritable_primary_plans_dir_triggers_fallback_and_unwritable_fallback_refuses(
    plugin, session_env, tmp_path, monkeypatch
):
    ro_cwd = tmp_path / "ro-cwd"
    primary_plans = ro_cwd / ".hermes" / "plans"
    primary_plans.mkdir(parents=True)
    hermes_home = tmp_path / "hermes-home"
    hermes_home.mkdir()
    session_env["TERMINAL_CWD"] = str(ro_cwd)
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))

    real_open = os.open
    primary_prefix = os.path.realpath(str(primary_plans))
    fallback_prefix = os.path.realpath(str(hermes_home))

    def fail_primary_probe(path, flags, mode=0o777, **kwargs):
        if str(path).startswith(primary_prefix):
            raise PermissionError(13, "Permission denied", str(path))
        return real_open(path, flags, mode, **kwargs)

    monkeypatch.setattr(os, "open", fail_primary_probe)
    response = plugin.command("on")
    expected_plans = _expected_fallback_dir(hermes_home, ro_cwd)
    assert "Plan mode is on" in response
    assert expected_plans in response

    # If the existing fallback directory is also unwritable, activation must refuse.
    plugin.command("off")

    def fail_both_probes(path, flags, mode=0o777, **kwargs):
        if str(path).startswith(primary_prefix) or str(path).startswith(fallback_prefix):
            raise PermissionError(13, "Permission denied", str(path))
        return real_open(path, flags, mode, **kwargs)

    monkeypatch.setattr(os, "open", fail_both_probes)
    refused = plugin.command("on")
    assert "Plan mode is NOT on" in refused
    assert "HERMES_HOME" in refused


def test_state_free_list_and_resume_discover_fallback_plans_dir(
    plugin, session_env, tmp_path, monkeypatch
):
    ro_cwd = tmp_path / "ro-cwd"
    ro_cwd.mkdir()
    hermes_home = tmp_path / "hermes-home"
    hermes_home.mkdir()
    session_env["TERMINAL_CWD"] = str(ro_cwd)
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))

    real_makedirs = os.makedirs
    real_access = os.access
    ro_prefix = os.path.realpath(str(ro_cwd))

    def fail_ro_cwd(path, exist_ok=False):
        if str(path).startswith(ro_prefix):
            raise OSError(30, "Read-only file system", str(path))
        return real_makedirs(path, exist_ok=exist_ok)

    def ro_access(path, mode, *args, **kwargs):
        if os.path.realpath(str(path)).startswith(ro_prefix) and (mode & os.W_OK):
            return False
        return real_access(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "makedirs", fail_ro_cwd)
    monkeypatch.setattr(os, "access", ro_access)

    plugin.command("on")
    expected_plans = _expected_fallback_dir(hermes_home, ro_cwd)
    plan_file = os.path.join(expected_plans, "2026-10-11_120000-fallback-plan.md")
    with open(plan_file, "w", encoding="utf-8") as fh:
        fh.write("# Fallback Plan\n\n1. Verify fallback resume.\n")
    assert plugin.pre_tool_call("write_file", {"path": plan_file}) is None
    plugin.post_tool_call("write_file", {"path": plan_file})
    plugin.command(f"show {plan_file}")
    approved = plugin.command(f"approve {plan_file}")
    assert "approved" in approved.lower()

    # Simulate /new or CLI restart clearing per-session state while keeping durable history.
    plugin.on_session_reset(session_id="unit-session")

    listed = plugin.command("list")
    assert "2026-10-11_120000-fallback-plan.md" in listed
    resumed = plugin.command("resume")
    assert "Fallback Plan" in resumed or "2026-10-11_120000-fallback-plan.md" in resumed
    assert plugin._load_state("sk:unit-session")["plans_dir"] == expected_plans


def test_fallback_plans_are_isolated_across_writable_and_locked_projects(
    plugin, session_env, tmp_path, monkeypatch
):
    proj_a = tmp_path / "locked-a"
    proj_b = tmp_path / "locked-b"
    writable = tmp_path / "writable-c"
    for p in (proj_a, proj_b, writable):
        p.mkdir()
    hermes_home = tmp_path / "hermes-home"
    hermes_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))

    real_makedirs = os.makedirs
    real_access = os.access
    locked_prefixes = (os.path.realpath(str(proj_a)), os.path.realpath(str(proj_b)))

    def fail_locked(path, exist_ok=False):
        if any(str(path).startswith(pref) for pref in locked_prefixes):
            raise OSError(30, "Read-only file system", str(path))
        return real_makedirs(path, exist_ok=exist_ok)

    def locked_access(path, mode, *args, **kwargs):
        if any(os.path.realpath(str(path)).startswith(pref) for pref in locked_prefixes) and (mode & os.W_OK):
            return False
        return real_access(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "makedirs", fail_locked)
    monkeypatch.setattr(os, "access", locked_access)

    # Create a fallback plan in locked project A.
    session_env["TERMINAL_CWD"] = str(proj_a)
    plugin.command("on")
    plans_a = _expected_fallback_dir(hermes_home, proj_a)
    plan_a = os.path.join(plans_a, "2026-10-11_120000-project-a.md")
    with open(plan_a, "w", encoding="utf-8") as fh:
        fh.write("# Project A Plan\n\n1. Step A.\n")
    plugin.on_session_reset(session_id="unit-session")

    # A new writable project must not see locked project A's fallback plan.
    session_env["TERMINAL_CWD"] = str(writable)
    assert "2026-10-11_120000-project-a.md" not in plugin.command("list")

    # A second locked project must not see locked project A's fallback plan either.
    session_env["TERMINAL_CWD"] = str(proj_b)
    assert "2026-10-11_120000-project-a.md" not in plugin.command("list")

    # Locked project B gets its own isolated fallback folder.
    plugin.command("on")
    plans_b = _expected_fallback_dir(hermes_home, proj_b)
    assert plans_b != plans_a
    plan_b = os.path.join(plans_b, "2026-10-11_120500-project-b.md")
    with open(plan_b, "w", encoding="utf-8") as fh:
        fh.write("# Project B Plan\n\n1. Step B.\n")
    plugin.on_session_reset(session_id="unit-session")

    assert "2026-10-11_120500-project-b.md" in plugin.command("list")
    assert "2026-10-11_120000-project-a.md" not in plugin.command("list")
    session_env["TERMINAL_CWD"] = str(proj_a)
    assert "2026-10-11_120000-project-a.md" in plugin.command("list")
    assert "2026-10-11_120500-project-b.md" not in plugin.command("list")


def test_existing_locked_primary_plans_dir_finds_its_own_fallback_after_reset(
    plugin, session_env, tmp_path, monkeypatch
):
    ro_cwd = tmp_path / "locked-existing"
    primary_plans = ro_cwd / ".hermes" / "plans"
    primary_plans.mkdir(parents=True)
    hermes_home = tmp_path / "hermes-home"
    hermes_home.mkdir()
    session_env["TERMINAL_CWD"] = str(ro_cwd)
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))

    real_open = os.open
    real_access = os.access
    primary_prefix = os.path.realpath(str(primary_plans))

    def fail_primary_probe(path, flags, mode=0o777, **kwargs):
        if str(path).startswith(primary_prefix):
            raise PermissionError(13, "Permission denied", str(path))
        return real_open(path, flags, mode, **kwargs)

    def locked_primary_access(path, mode, *args, **kwargs):
        if os.path.realpath(str(path)).startswith(primary_prefix) and (mode & os.W_OK):
            return False
        return real_access(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "open", fail_primary_probe)
    monkeypatch.setattr(os, "access", locked_primary_access)

    plugin.command("on")
    expected_plans = _expected_fallback_dir(hermes_home, ro_cwd)
    plan_file = os.path.join(expected_plans, "2026-10-11_130000-locked-existing.md")
    with open(plan_file, "w", encoding="utf-8") as fh:
        fh.write("# Locked Existing Plan\n\n1. Still found after reset.\n")
    assert plugin.pre_tool_call("write_file", {"path": plan_file}) is None
    plugin.post_tool_call("write_file", {"path": plan_file})
    plugin.command(f"show {plan_file}")
    assert "approved" in plugin.command(f"approve {plan_file}").lower()

    plugin.on_session_reset(session_id="unit-session")
    assert "2026-10-11_130000-locked-existing.md" in plugin.command("list")
    assert "2026-10-11_130000-locked-existing.md" in plugin.command("resume")


def test_patch_checks_every_target(plugin, session_env, tmp_path):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.command("on")
    plans = tmp_path / ".hermes" / "plans"
    safe_a = plans / "a.md"
    safe_b = plans / "b.md"
    unsafe = tmp_path / "outside.md"

    safe_patch = (
        f"*** Begin Patch\n*** Add File: {safe_a}\n+x\n"
        f"*** Add File: {safe_b}\n+y\n*** End Patch"
    )
    mixed_patch = (
        f"*** Begin Patch\n*** Add File: {safe_a}\n+x\n"
        f"*** Add File: {unsafe}\n+y\n*** End Patch"
    )
    assert plugin.pre_tool_call("patch", {"mode": "patch", "patch": safe_patch}) is None
    assert plugin.pre_tool_call("patch", {"mode": "patch", "patch": mixed_patch})["action"] == "block"
    assert plugin.pre_tool_call("patch", {"mode": "replace", "path": str(safe_a)}) is None
    assert plugin.pre_tool_call("patch", {"mode": "patch", "patch": "no headers"})["action"] == "block"


def test_pre_tool_callback_fails_closed_on_internal_exception(plugin, session_env, tmp_path, monkeypatch):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.command("on")
    monkeypatch.setattr(plugin, "_load_state", lambda key: (_ for _ in ()).throw(RuntimeError("boom")))
    result = plugin.pre_tool_call("read_file", {"path": "/tmp/x"})
    assert result["action"] == "block"
    assert "failed closed" in result["message"]


def test_pre_llm_callback_fails_closed_when_active_index_read_raises(
    plugin, monkeypatch
):
    monkeypatch.setattr(
        plugin,
        "_active_storage_keys",
        lambda: (_ for _ in ()).throw(RuntimeError("state unavailable")),
    )

    result = plugin.pre_llm_call()

    assert "could not be read safely" in result["context"]


def test_missing_non_cli_key_overblocks_when_any_session_active(plugin, session_env, tmp_path):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.command("on")
    session_env["HERMES_SESSION_KEY"] = ""
    session_env["HERMES_SESSION_PLATFORM"] = "telegram"
    result = plugin.pre_tool_call("read_file", {"path": "/tmp/x"})
    assert result["action"] == "block"
    assert "could not be derived" in result["message"]


def test_unbound_request_uses_durable_active_index_after_plugin_reload(
    plugin, session_env, tmp_path
):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    assert "Plan mode is on" in plugin.command("on durable index")
    reloaded = PlanModePlugin(plugin.ctx)
    session_env["HERMES_SESSION_KEY"] = ""
    session_env["HERMES_SESSION_PLATFORM"] = "telegram"

    blocked = reloaded.pre_tool_call("terminal", {"command": "pwd"})
    context = reloaded.pre_llm_call()

    assert blocked["action"] == "block"
    assert "could not be derived" in blocked["message"]
    assert "session key could not be derived" in context["context"]


def test_unbound_cron_request_ignores_active_state_owned_by_another_process(
    plugin, session_env, monkeypatch
):
    plugin._save_state(
        "sk:other-process-session",
        {
            "active": True,
            "owner_pid": os.getpid() + 10_000,
            "plans_dir": "/other-process/.hermes/plans",
        },
    )
    session_env.clear()
    monkeypatch.setattr(plugin_mod, "_session_context_is_engaged", lambda: True)

    assert plugin.pre_tool_call("terminal", {"command": "pwd"}) is None
    assert plugin.pre_llm_call() is None


def test_cron_marked_unbound_request_ignores_same_process_plan_mode(
    plugin, session_env, tmp_path, monkeypatch
):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    assert "Plan mode is on" in plugin.command("on")
    session_env.clear()
    session_env["HERMES_CRON_SESSION"] = "1"
    monkeypatch.setattr(plugin_mod, "_session_context_is_engaged", lambda: True)

    assert plugin.pre_tool_call("terminal", {"command": "pwd"}) is None
    assert plugin.pre_llm_call() is None

    session_env.pop("HERMES_CRON_SESSION")
    assert plugin.pre_tool_call("terminal", {"command": "pwd"})["action"] == "block"

    session_env.update(
        {"HERMES_SESSION_KEY": "unit-session", "HERMES_CRON_SESSION": "1"}
    )
    assert plugin.pre_tool_call("terminal", {"command": "pwd"})["action"] == "block"


def test_missing_internal_import_refuses_on_and_hooks_do_not_block(monkeypatch):
    ctx = FakeContext()
    plugin = PlanModePlugin(ctx)
    monkeypatch.setattr(plugin_mod, "_session_reader", lambda: None)
    assert "NOT on, because this Hermes version" in plugin.command("on")
    assert plugin.pre_tool_call("terminal", {}) is None


def test_cli_process_key_survives_session_id_rotation(monkeypatch):
    values = {"HERMES_SESSION_ID": "before"}
    monkeypatch.setattr(plugin_mod, "_session_reader", lambda: lambda key, default="": values.get(key, default))
    before = plugin_mod.derive_session_identity().key
    values["HERMES_SESSION_ID"] = "after"
    after = plugin_mod.derive_session_identity().key
    assert before == after == f"cli:{os.getpid()}"


@pytest.mark.parametrize("surface", ["", "cli"])
def test_nested_cli_ignores_inherited_parent_session_key(monkeypatch, surface):
    values = {
        "HERMES_SESSION_KEY": "parent-session-key",
        "HERMES_SESSION_SOURCE": surface,
    }
    monkeypatch.setenv("HERMES_SESSION_KEY", "parent-session-key")
    monkeypatch.setattr(
        plugin_mod,
        "_session_reader",
        lambda: lambda key, default="": values.get(key, default),
    )

    identity = plugin_mod.derive_session_identity()

    assert identity.key == f"cli:{os.getpid()}"


def test_nested_cli_ignores_all_inherited_parent_session_identity(monkeypatch):
    values = {
        "HERMES_SESSION_KEY": "parent-session-key",
        "HERMES_SESSION_SOURCE": "tui",
        "HERMES_SESSION_PLATFORM": "desktop",
        "HERMES_UI_SESSION_ID": "parent-ui-tab",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(
        plugin_mod,
        "_session_reader",
        lambda: lambda key, default="": values.get(key, default),
    )
    monkeypatch.setattr(plugin_mod, "_session_context_is_engaged", lambda: False)
    monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")

    identity = plugin_mod.derive_session_identity()

    assert identity.key == f"cli:{os.getpid()}"


def test_inherited_slash_worker_identity_refuses_activation(
    monkeypatch, tmp_path
):
    values = {
        "HERMES_SESSION_KEY": "parent-session-key",
        "HERMES_SESSION_SOURCE": "tui",
        "HERMES_SESSION_PLATFORM": "desktop",
        "HERMES_UI_SESSION_ID": "parent-ui-tab",
        "TERMINAL_CWD": str(tmp_path),
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")
    monkeypatch.setattr(
        plugin_mod,
        "_session_reader",
        lambda: lambda key, default="": values.get(key, default),
    )
    monkeypatch.setattr(plugin_mod, "_session_context_is_engaged", lambda: False)
    plugin = PlanModePlugin(FakeContext())

    response = plugin.command("on slash worker")

    assert "Plan mode is NOT on, because " in response
    assert "gateway" in response.lower()


def test_unbound_server_surface_refuses_activation(session_env, plugin, monkeypatch):
    session_env.clear()
    monkeypatch.setattr(plugin_mod, "_session_context_is_engaged", lambda: True)

    response = plugin.command("on")

    assert "Plan mode is NOT on, because " in response
    assert "session binding" in response.lower()

    status = plugin.command("status")
    assert "Plan mode is unavailable on this surface:" in status
    assert "NOT on, because" not in status


def test_legacy_messaging_gateway_first_command_refuses_cli_fallback(
    session_env, plugin, monkeypatch, tmp_path
):
    session_env.clear()
    session_env["TERMINAL_CWD"] = str(tmp_path)
    monkeypatch.setattr(plugin_mod, "_session_context_is_engaged", lambda: False)
    monkeypatch.delenv("HERMES_GATEWAY_SESSION", raising=False)
    monkeypatch.setenv("HERMES_EXEC_ASK", "1")
    gateway_run = ModuleType("gateway.run")
    gateway_run._gateway_runner_ref = lambda: object()
    monkeypatch.setitem(sys.modules, "gateway.run", gateway_run)

    response = plugin.command("on legacy gateway")

    assert "Plan mode is NOT on, because " in response
    assert "gateway" in response.lower()


def test_nested_cli_ignores_inherited_exec_ask_without_live_gateway(
    session_env, plugin, monkeypatch, tmp_path
):
    session_env.clear()
    session_env.update(
        {"HERMES_SESSION_SOURCE": "cli", "TERMINAL_CWD": str(tmp_path)}
    )
    monkeypatch.setattr(plugin_mod, "_session_context_is_engaged", lambda: False)
    monkeypatch.delenv("HERMES_GATEWAY_SESSION", raising=False)
    monkeypatch.setenv("HERMES_EXEC_ASK", "1")
    gateway_run = ModuleType("gateway.run")
    gateway_run._gateway_runner_ref = lambda: None
    monkeypatch.setitem(sys.modules, "gateway.run", gateway_run)

    response = plugin.command("on nested cli")

    assert "Plan mode is on" in response


def test_cli_still_works_after_gateway_run_is_imported(
    session_env, plugin, monkeypatch, tmp_path
):
    session_env.clear()
    session_env["TERMINAL_CWD"] = str(tmp_path)
    monkeypatch.setattr(plugin_mod, "_session_context_is_engaged", lambda: False)
    monkeypatch.setitem(sys.modules, "gateway.run", ModuleType("gateway.run"))

    response = plugin.command("on imported gateway module")

    assert "Plan mode is on" in response
    assert plugin.pre_tool_call("terminal", {"command": "pwd"})["action"] == "block"


def test_legacy_cli_state_blocks_when_turn_derives_session_key(
    session_env, plugin, tmp_path
):
    session_env.clear()
    session_env.update(
        {
            "HERMES_SESSION_SOURCE": "cli",
            "TERMINAL_CWD": str(tmp_path),
        }
    )
    assert "Plan mode is on" in plugin.command("on")

    session_env.update(
        {
            "HERMES_SESSION_KEY": "tui-turn-key",
            "HERMES_SESSION_SOURCE": "tui",
        }
    )

    assert plugin.pre_tool_call("terminal", {"command": "pwd"})["action"] == "block"
    assert "Plan mode is ON" in plugin.pre_llm_call()["context"]


def test_ui_adoption_never_deletes_active_current_process_cli_state(
    session_env, plugin, tmp_path
):
    session_env.clear()
    session_env.update(
        {"HERMES_SESSION_SOURCE": "cli", "TERMINAL_CWD": str(tmp_path)}
    )
    assert "Plan mode is on" in plugin.command("on legacy cli")
    cli_key = f"cli:{os.getpid()}"

    session_env.update(
        {
            "HERMES_SESSION_KEY": "bound-turn-key",
            "HERMES_SESSION_SOURCE": "tui",
            "HERMES_UI_SESSION_ID": "desktop-tab-9",
        }
    )
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"

    assert plugin._load_state(cli_key).get("active") is True
    plan = tmp_path / ".hermes" / "plans" / "2026-09-26_adopted.md"
    assert plugin.pre_tool_call("write_file", {"path": str(plan), "content": "x"}) is None
    plan.write_text("x", encoding="utf-8")

    session_env["HERMES_UI_SESSION_ID"] = ""
    assert "Plan approved" in plugin.command("approve")
    session_env["HERMES_UI_SESSION_ID"] = "desktop-tab-9"
    assert "The user approved the plan" in plugin.pre_llm_call()["context"]
    assert plugin.pre_tool_call("terminal", {}) is None
    assert plugin._load_state(cli_key).get("active") is False

    session_env["HERMES_UI_SESSION_ID"] = ""
    assert "Plan mode is on" in plugin.command("on legacy cli again")
    session_env["HERMES_UI_SESSION_ID"] = "desktop-tab-9"
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"
    session_env["HERMES_UI_SESSION_ID"] = ""
    assert "No approval note" in plugin.command("off")
    session_env["HERMES_UI_SESSION_ID"] = "desktop-tab-9"
    assert plugin.pre_tool_call("terminal", {}) is None


def test_second_tab_off_clears_a_legacy_cli_plan_the_first_tab_touched(session_env, plugin, tmp_path):
    """#6 review r2: a tab that adopts a legacy CLI plan owns its CLI copy, even after another tab wrote to it."""
    session_env.clear()
    session_env.update({"HERMES_SESSION_SOURCE": "cli", "TERMINAL_CWD": str(tmp_path)})
    assert "Plan mode is on" in plugin.command("on legacy cli")
    cli_key = f"cli:{os.getpid()}"
    session_env.update({"HERMES_SESSION_KEY": "cli-tab-a", "HERMES_SESSION_SOURCE": "tui",
                        "HERMES_UI_SESSION_ID": "cli-tab-a"})
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"
    session_env["HERMES_UI_SESSION_ID"] = ""
    plugin.command("reject try again")
    assert plugin._load_state(cli_key).get("active") is True

    session_env.update({"HERMES_SESSION_KEY": "cli-tab-b", "HERMES_UI_SESSION_ID": "cli-tab-b"})
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"
    session_env["HERMES_UI_SESSION_ID"] = ""
    assert "Plan mode is off" in plugin.command("off")
    session_env["HERMES_UI_SESSION_ID"] = "cli-tab-b"
    assert plugin.pre_tool_call("terminal", {}) is None
    assert not plugin._load_state(cli_key).get("active")


def test_durable_legacy_cli_state_blocks_after_plugin_reload(
    session_env, plugin, tmp_path
):
    session_env.clear()
    session_env.update(
        {"HERMES_SESSION_SOURCE": "cli", "TERMINAL_CWD": str(tmp_path)}
    )
    plugin.command("on")

    reloaded = PlanModePlugin(plugin.ctx)
    session_env.clear()
    session_env["HERMES_SESSION_PLATFORM"] = "telegram"

    assert reloaded.pre_tool_call("terminal", {"command": "pwd"})["action"] == "block"
    assert "Plan mode is active" in reloaded.pre_llm_call()["context"]


def test_tui_state_survives_session_key_rotation_via_stable_ui_id(
    session_env, plugin, tmp_path
):
    session_env.update(
        {
            "HERMES_SESSION_KEY": "before-compression",
            "HERMES_SESSION_SOURCE": "tui",
            "HERMES_UI_SESSION_ID": "desktop-tab-7",
            "TERMINAL_CWD": str(tmp_path),
        }
    )
    # Plugin command paths on both target versions omit HERMES_UI_SESSION_ID.
    session_env["HERMES_UI_SESSION_ID"] = ""
    assert "Plan mode is on" in plugin.command("on")

    session_env["HERMES_UI_SESSION_ID"] = "desktop-tab-7"
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"

    session_env["HERMES_SESSION_KEY"] = "after-compression"
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"
    assert "Plan mode is ON" in plugin.pre_llm_call()["context"]


def test_tui_commands_reach_ui_state_after_adoption_and_key_rotation(
    session_env, plugin, tmp_path
):
    session_env.update(
        {
            "HERMES_SESSION_KEY": "command-key-before",
            "HERMES_SESSION_SOURCE": "tui",
            "HERMES_UI_SESSION_ID": "",
            "TERMINAL_CWD": str(tmp_path),
        }
    )
    assert "Plan mode is on" in plugin.command("on command continuity")

    session_env["HERMES_UI_SESSION_ID"] = "desktop-tab-8"
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"

    session_env["HERMES_UI_SESSION_ID"] = ""
    assert "Plan mode: on" in plugin.command("status")
    assert "remains on" in plugin.command("reject revise the plan")
    session_env["HERMES_UI_SESSION_ID"] = "desktop-tab-8"
    assert "The user rejected the plan: revise the plan. Revise it." in plugin.pre_llm_call()["context"]

    plan = tmp_path / ".hermes" / "plans" / "2026-09-26_tab-8.md"
    assert plugin.pre_tool_call("write_file", {"path": str(plan), "content": "x"}) is None
    plan.write_text("x", encoding="utf-8")
    session_env["HERMES_UI_SESSION_ID"] = ""
    assert "Plan approved" in plugin.command("approve")
    session_env["HERMES_UI_SESSION_ID"] = "desktop-tab-8"
    assert "The user approved the plan" in plugin.pre_llm_call()["context"]
    assert plugin.pre_tool_call("terminal", {}) is None

    session_env["HERMES_UI_SESSION_ID"] = ""
    assert "Plan mode is on" in plugin.command("on after approval")
    session_env["HERMES_UI_SESSION_ID"] = "desktop-tab-8"
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"
    session_env.update(
        {
            "HERMES_SESSION_KEY": "command-key-after",
            "HERMES_UI_SESSION_ID": "desktop-tab-8",
        }
    )
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"
    session_env["HERMES_UI_SESSION_ID"] = ""
    assert "No approval note" in plugin.command("off")
    session_env["HERMES_UI_SESSION_ID"] = "desktop-tab-8"
    assert plugin.pre_tool_call("terminal", {}) is None


def test_tui_done_finishes_executing_plan_after_session_key_rotation(
    session_env, plugin, tmp_path
):
    """#6: an approved (inactive) plan keeps its rotated sk: command key linked, so done still finds it."""
    session_env.update(
        {
            "HERMES_SESSION_KEY": "exec-before",
            "HERMES_SESSION_SOURCE": "tui",
            "HERMES_UI_SESSION_ID": "",
            "TERMINAL_CWD": str(tmp_path),
        }
    )
    assert "Plan mode is on" in plugin.command("on rotate while executing")
    session_env["HERMES_UI_SESSION_ID"] = "exec-tab"
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"

    plan = tmp_path / ".hermes" / "plans" / "2026-11-08_exec.md"
    assert plugin.pre_tool_call("write_file", {"path": str(plan), "content": "x"}) is None
    plan.write_text("x", encoding="utf-8")
    session_env["HERMES_UI_SESSION_ID"] = ""
    assert "Plan approved" in plugin.command("approve")
    session_env["HERMES_UI_SESSION_ID"] = "exec-tab"
    plugin.pre_llm_call()

    # Rotating compression gives the tab a new session key while the plan executes.
    session_env.update({"HERMES_SESSION_KEY": "exec-after", "HERMES_UI_SESSION_ID": "exec-tab"})
    assert "Executing the approved plan" in plugin.pre_llm_call()["context"]

    session_env["HERMES_UI_SESSION_ID"] = ""
    assert "executing" in plugin.command("status").lower()
    assert plugin.command("done") == "The executing plan is done."

    session_env["HERMES_UI_SESSION_ID"] = "exec-tab"
    ctx = plugin.pre_llm_call()
    assert ctx is None or "Executing the approved plan" not in ctx["context"]
    assert plugin.pre_tool_call("terminal", {}) is None


def _approve_in_tab(session_env, plugin, tmp_path, key, tab, name):
    """Approve a plan for TUI tab `tab` on session key `key`; leaves the tab executing after one turn."""
    session_env.update({"HERMES_SESSION_KEY": key, "HERMES_SESSION_SOURCE": "tui", "HERMES_UI_SESSION_ID": "",
                        "TERMINAL_CWD": str(tmp_path)})
    assert "Plan mode is on" in plugin.command(f"on {name}")
    session_env["HERMES_UI_SESSION_ID"] = tab
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"
    plan = tmp_path / ".hermes" / "plans" / f"2026-11-08_{name}.md"
    assert plugin.pre_tool_call("write_file", {"path": str(plan), "content": "x"}) is None
    plan.write_text(name, encoding="utf-8")
    session_env["HERMES_UI_SESSION_ID"] = ""
    assert "Plan approved" in plugin.command("approve")
    session_env["HERMES_UI_SESSION_ID"] = tab
    plugin.pre_llm_call()
    return plan


def _executing(plugin, key):
    return plugin._load_state(key).get("phase") == "executing"


def test_done_through_an_older_key_also_clears_the_rotated_copy(session_env, plugin, tmp_path):
    """#6 review: `done` through the pre-rotation key must clear the copy linked after the rotation too."""
    _approve_in_tab(session_env, plugin, tmp_path, "older-a", "tab-older", "older")
    session_env.update({"HERMES_SESSION_KEY": "older-b", "HERMES_UI_SESSION_ID": "tab-older"})
    plugin.pre_llm_call()
    assert _executing(plugin, "sk:older-b")

    session_env.update({"HERMES_SESSION_KEY": "older-a", "HERMES_UI_SESSION_ID": ""})
    assert plugin.command("done") == "The executing plan is done."
    assert not _executing(plugin, "sk:older-b")
    assert not _executing(plugin, "ui:tab-older")
    session_env["HERMES_SESSION_KEY"] = "older-b"
    assert plugin.command("done") == "There is no executing plan to finish."
    session_env["HERMES_UI_SESSION_ID"] = "tab-older"
    ctx = plugin.pre_llm_call()
    assert ctx is None or "Executing the approved plan" not in ctx["context"]


def test_done_in_a_rotated_tab_never_overwrites_another_tab_that_reclaimed_the_old_key(
    session_env, plugin, tmp_path
):
    """#6 review: after tab A rotates away from a key and tab B approves its own plan there, A's done leaves B alone."""
    _approve_in_tab(session_env, plugin, tmp_path, "shared-old", "tab-a", "plan-a")
    session_env.update({"HERMES_SESSION_KEY": "a-new", "HERMES_UI_SESSION_ID": "tab-a"})
    plugin.pre_llm_call()
    assert _executing(plugin, "sk:a-new")

    plan_b = _approve_in_tab(session_env, plugin, tmp_path, "shared-old", "tab-b", "plan-b")
    assert plugin._load_state("ui:tab-b").get("approved_path") == str(plan_b.resolve())
    before = dict(plugin._load_state("sk:shared-old"))
    assert before.get("approved_path") == str(plan_b.resolve())

    session_env.update({"HERMES_SESSION_KEY": "a-new", "HERMES_UI_SESSION_ID": ""})
    assert plugin.command("done") == "The executing plan is done."
    assert plugin._load_state("sk:shared-old") == before
    assert _executing(plugin, "ui:tab-b")
    session_env["HERMES_SESSION_KEY"] = "shared-old"
    assert "plan-b" in plugin.command("status")


def test_rotated_key_with_an_empty_leftover_copy_is_taken_over(session_env, plugin, tmp_path):
    """#6 review: `/planmode off` from the command side before the tab's next turn leaves an empty, unmarked copy.
    The tab takes it over, so `done` really ends the tab's execution instead of reporting a false success."""
    _approve_in_tab(session_env, plugin, tmp_path, "leftover-a", "tab-leftover", "leftover")
    session_env.update({"HERMES_SESSION_KEY": "leftover-b", "HERMES_UI_SESSION_ID": ""})
    plugin.command("off")
    leftover = plugin._load_state("sk:leftover-b")
    assert leftover and not any(leftover.values())

    session_env["HERMES_UI_SESSION_ID"] = "tab-leftover"
    plugin.pre_llm_call()
    session_env["HERMES_UI_SESSION_ID"] = ""
    assert "executing" in plugin.command("status").lower()
    assert plugin.command("done") == "The executing plan is done."
    assert not _executing(plugin, "ui:tab-leftover")
    session_env["HERMES_UI_SESSION_ID"] = "tab-leftover"
    ctx = plugin.pre_llm_call()
    assert ctx is None or "Executing the approved plan" not in ctx["context"]
    assert plugin.pre_tool_call("terminal", {}) is None


def test_rotated_key_never_takes_over_an_unmarked_copy_with_its_own_state(session_env, plugin, tmp_path):
    """#6 review: an unmarked copy holding its own state cannot be attributed to a tab, so it is not linked or changed."""
    _approve_in_tab(session_env, plugin, tmp_path, "unmarked-a", "tab-unmarked", "unmarked")
    foreign = {"active": False, "phase": "executing", "approved_path": "/elsewhere/plan.md", "pending_note": ""}
    plugin._save_state("sk:unmarked-b", foreign)
    session_env.update({"HERMES_SESSION_KEY": "unmarked-b", "HERMES_UI_SESSION_ID": "tab-unmarked"})
    plugin.pre_llm_call()
    assert plugin._load_state("sk:unmarked-b") == foreign
    linked = plugin._linked_command_storage_keys(plugin._load_state("ui:tab-unmarked"))
    assert plugin_mod._state_storage_key("sk:unmarked-b") not in linked


@pytest.mark.parametrize("owner", ["active", "other-family"])
def test_rotated_key_owned_by_another_tab_is_not_linked(session_env, plugin, tmp_path, owner):
    _approve_in_tab(session_env, plugin, tmp_path, "owned-a", "tab-owner-a", "owned")
    session_env.update({"HERMES_SESSION_KEY": "owned-b", "HERMES_UI_SESSION_ID": ""})
    if owner == "active":
        assert "Plan mode is on" in plugin.command("on another tab plans here")
        session_env["HERMES_UI_SESSION_ID"] = "tab-owner-b"
        assert plugin.pre_tool_call("terminal", {})["action"] == "block"
    else:
        plugin._save_state("sk:owned-b", {"active": False, "phase": "executing", "approved_path": "/b/plan.md",
                                          "canonical_ui_storage_key": plugin_mod._state_storage_key("ui:tab-owner-b")})
    before = dict(plugin._load_state("sk:owned-b"))
    tab_a = plugin._load_state("ui:tab-owner-a")
    # Called directly: with an active plan on the shared key, the hook then adopts it by the older fallback path.
    plugin._link_executing_alias("ui:tab-owner-a", tab_a, "sk:owned-b")
    assert plugin._load_state("sk:owned-b") == before
    linked = plugin._linked_command_storage_keys(plugin._load_state("ui:tab-owner-a"))
    assert plugin_mod._state_storage_key("sk:owned-b") not in linked


def test_rotated_key_is_not_linked_or_seeded_once_the_plan_is_done(session_env, plugin, tmp_path):
    _approve_in_tab(session_env, plugin, tmp_path, "finished-a", "tab-finished", "finished")
    session_env["HERMES_UI_SESSION_ID"] = ""
    assert plugin.command("done") == "The executing plan is done."
    session_env.update({"HERMES_SESSION_KEY": "finished-b", "HERMES_UI_SESSION_ID": "tab-finished"})
    plugin.pre_llm_call()
    assert plugin._load_state("sk:finished-b") == {}
    linked = plugin._linked_command_storage_keys(plugin._load_state("ui:tab-finished"))
    assert plugin_mod._state_storage_key("sk:finished-b") not in linked


def test_failed_alias_link_fails_open_while_executing(session_env, plugin, tmp_path):
    """#6 review: linking is a convenience; a storage error must not block tools of an approved plan."""
    _approve_in_tab(session_env, plugin, tmp_path, "fail-a", "tab-fail", "fail")
    session_env.update({"HERMES_SESSION_KEY": "fail-b", "HERMES_UI_SESSION_ID": "tab-fail"})
    original = plugin.ctx.state.set

    def failing_set(key, value):
        raise OSError("disk full")

    plugin.ctx.state.set = failing_set
    try:
        assert plugin.pre_tool_call("terminal", {"command": "pytest -q"}) is None
    finally:
        plugin.ctx.state.set = original


def test_alias_eviction_never_clears_another_tabs_copy(plugin):
    """#6 review r2 (pre-existing): dropping a tab's oldest alias leaves a copy another tab reclaimed alone."""
    keys = [plugin_mod._state_storage_key(f"sk:evict-{i}") for i in range(256)]
    tab_a = {"active": False, "phase": "executing", "command_session_storage_keys": list(keys),
             "canonical_ui_storage_key": plugin_mod._state_storage_key("ui:evict-a")}
    plugin._save_state("ui:evict-a", tab_a)
    theirs = {"active": False, "phase": "executing", "approved_path": "/b/plan.md",
              "canonical_ui_storage_key": plugin_mod._state_storage_key("ui:evict-b")}
    plugin._save_storage_state(keys[0], theirs)
    ours = dict(tab_a)
    plugin._save_storage_state(keys[1], ours)
    plugin._link_command_key("ui:evict-a", tab_a, "sk:evict-new")
    plugin._link_command_key("ui:evict-a", tab_a, "sk:evict-newer")
    assert plugin._load_storage_state(keys[0]) == theirs
    assert plugin._load_storage_state(keys[1]) == {}


def test_done_from_a_rotated_tab_never_turns_off_a_plan_started_on_its_old_key(session_env, plugin, tmp_path):
    """#6 review r2: a command-side `on` on tab A's old key keeps A's marker until B's first turn; A's done must
    still leave B's new plan on."""
    _approve_in_tab(session_env, plugin, tmp_path, "started-old", "tab-started-a", "started-a")
    session_env.update({"HERMES_SESSION_KEY": "started-a-new", "HERMES_UI_SESSION_ID": "tab-started-a"})
    plugin.pre_llm_call()
    session_env.update({"HERMES_SESSION_KEY": "started-old", "HERMES_UI_SESSION_ID": ""})
    assert "Plan mode is on" in plugin.command("on plan b")
    session_env["HERMES_SESSION_KEY"] = "started-a-new"
    assert plugin.command("done") == "The executing plan is done."
    session_env.update({"HERMES_SESSION_KEY": "started-old", "HERMES_UI_SESSION_ID": "tab-started-b"})
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"


@pytest.mark.parametrize("action", ["done", "off"])
def test_done_or_off_before_the_tabs_turn_drops_the_approval_note(session_env, plugin, tmp_path, action):
    """#6 review r2 (pre-existing): the approval note must not reach the tab after done/off from the command side."""
    session_env.update({"HERMES_SESSION_KEY": "note-key", "HERMES_SESSION_SOURCE": "tui", "HERMES_UI_SESSION_ID": "",
                        "TERMINAL_CWD": str(tmp_path)})
    assert "Plan mode is on" in plugin.command("on note task")
    session_env["HERMES_UI_SESSION_ID"] = "note-tab"
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"
    plan = tmp_path / ".hermes" / "plans" / "2026-11-08_note.md"
    assert plugin.pre_tool_call("write_file", {"path": str(plan), "content": "x"}) is None
    plan.write_text("x", encoding="utf-8")
    session_env["HERMES_UI_SESSION_ID"] = ""
    assert "Plan approved" in plugin.command("approve")
    plugin.command(action)
    session_env["HERMES_UI_SESSION_ID"] = "note-tab"
    ctx = plugin.pre_llm_call()
    assert ctx is None or "The user approved the plan" not in ctx["context"]


def test_reset_after_a_command_side_on_clears_the_tabs_new_plan(session_env, plugin, tmp_path):
    """#6 review r3: `/planmode on` from the command side, then a session reset before the tab's turn, leaves plan
    mode off, as on main."""
    _approve_in_tab(session_env, plugin, tmp_path, "reset-key", "tab-reset", "reset")
    session_env["HERMES_UI_SESSION_ID"] = ""
    assert "Plan mode is on" in plugin.command("on next task")
    session_env["HERMES_UI_SESSION_ID"] = "tab-reset"
    plugin.on_session_reset(platform="tui")
    assert plugin.pre_tool_call("terminal", {}) is None
    session_env["HERMES_UI_SESSION_ID"] = ""
    assert "Phase: off" in plugin.command("status") or "off" in plugin.command("status").lower()


def test_alias_eviction_never_clears_a_plan_turned_on_since(plugin):
    """#6 review r3: an evicted alias holding a different plan that is on keeps it."""
    keys = [plugin_mod._state_storage_key(f"sk:evict2-{i}") for i in range(256)]
    tab_a = {"active": False, "phase": "executing", "command_session_storage_keys": list(keys),
             "canonical_ui_storage_key": plugin_mod._state_storage_key("ui:evict2-a")}
    plugin._save_state("ui:evict2-a", tab_a)
    started = dict(tab_a, active=True, activation_id="other-plan", phase=None)
    plugin._save_storage_state(keys[0], started)
    plugin._link_command_key("ui:evict2-a", tab_a, "sk:evict2-new")
    assert plugin._load_storage_state(keys[0]).get("activation_id") == "other-plan"


def test_rotated_tui_command_refuses_before_the_next_hook_without_guessing(
    session_env, plugin, tmp_path
):
    session_env.update(
        {
            "HERMES_SESSION_KEY": "rotation-command-before",
            "HERMES_SESSION_SOURCE": "tui",
            "HERMES_UI_SESSION_ID": "",
            "TERMINAL_CWD": str(tmp_path),
        }
    )
    assert "Plan mode is on" in plugin.command("on immediate rotation")
    session_env["HERMES_UI_SESSION_ID"] = "rotation-ui-tab"
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"

    session_env.update(
        {
            "HERMES_SESSION_KEY": "rotation-command-after",
            "HERMES_UI_SESSION_ID": "",
        }
    )
    status = plugin.command("status")
    assert "Plan mode: unresolved" in status and "is active" in status
    assert "will not guess across tabs" in plugin.command("on second state")
    assert plugin._load_state("sk:rotation-command-after") == {}
    response = plugin.command("off")
    assert "refused" in response.lower()
    assert "will not guess across tabs" in response
    assert "ordinary turn" not in response.lower()

    session_env["HERMES_UI_SESSION_ID"] = "rotation-ui-tab"
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"

    session_env["HERMES_SESSION_KEY"] = "rotation-command-after"
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"
    session_env["HERMES_UI_SESSION_ID"] = ""
    assert "No approval note" in plugin.command("off")
    session_env["HERMES_UI_SESSION_ID"] = "rotation-ui-tab"
    assert plugin.pre_tool_call("terminal", {}) is None


def test_unrelated_gateway_command_is_not_treated_as_rotated_ui_key(
    session_env, plugin, tmp_path
):
    session_env.update(
        {
            "HERMES_SESSION_KEY": "ui-command-key",
            "HERMES_SESSION_SOURCE": "tui",
            "HERMES_UI_SESSION_ID": "",
            "TERMINAL_CWD": str(tmp_path),
        }
    )
    assert "Plan mode is on" in plugin.command("on ui session")
    session_env["HERMES_UI_SESSION_ID"] = "ui-tab"
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"

    session_env.update(
        {
            "HERMES_SESSION_KEY": "telegram-session-key",
            "HERMES_SESSION_SOURCE": "telegram",
            "HERMES_UI_SESSION_ID": "",
        }
    )

    assert "Plan mode: off" in plugin.command("status")


def test_reenabling_linked_tui_state_preserves_command_links(
    session_env, plugin, tmp_path
):
    session_env.update(
        {
            "HERMES_SESSION_KEY": "reenable-command-key",
            "HERMES_SESSION_SOURCE": "tui",
            "HERMES_UI_SESSION_ID": "",
            "TERMINAL_CWD": str(tmp_path),
        }
    )
    assert "Plan mode is on" in plugin.command("on first")
    session_env["HERMES_UI_SESSION_ID"] = "reenable-ui-tab"
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"

    session_env["HERMES_UI_SESSION_ID"] = ""
    assert "Plan mode is on" in plugin.command("on second")
    assert "No approval note" in plugin.command("off")

    session_env["HERMES_UI_SESSION_ID"] = "reenable-ui-tab"
    assert plugin.pre_tool_call("terminal", {}) is None


def test_evicted_rotation_alias_storage_is_cleared(session_env, plugin, tmp_path):
    session_env.update({"HERMES_SESSION_KEY": "rot-0", "HERMES_SESSION_SOURCE": "tui"})
    session_env.update({"HERMES_UI_SESSION_ID": "", "TERMINAL_CWD": str(tmp_path)})
    assert "Plan mode is on" in plugin.command("on many rotations")
    session_env["HERMES_UI_SESSION_ID"] = "rot-tab"
    for index in range(257):  # 257 linked aliases evict rot-0 from the 256 cap
        session_env["HERMES_SESSION_KEY"] = f"rot-{index}"
        assert plugin.pre_tool_call("terminal", {})["action"] == "block"
    assert plugin._load_state("sk:rot-0") == {}

    plugin.on_session_reset(platform="tui")
    session_env.update(
        {"HERMES_SESSION_KEY": "", "HERMES_UI_SESSION_ID": "", "HERMES_SESSION_PLATFORM": "telegram"}
    )
    assert plugin.pre_tool_call("terminal", {}) is None


@pytest.mark.xfail(
    strict=True,
    reason=(
        "compression.in_place=false can rotate the key before Hermes exposes a "
        "stable UI id or public old-to-new mapping"
    ),
)
def test_nondefault_rotating_compression_before_first_turn_loses_plan_state(
    session_env, plugin, tmp_path
):
    session_env.update(
        {
            "HERMES_SESSION_KEY": "pre-compression-key",
            "HERMES_SESSION_SOURCE": "tui",
            "HERMES_UI_SESSION_ID": "",
            "TERMINAL_CWD": str(tmp_path),
        }
    )
    assert "Plan mode is on" in plugin.command("on before compression")

    # compression.in_place=false rotates the runtime session key before any
    # bound hook has had a chance to link the stable UI id to the command key.
    session_env.update(
        {
            "HERMES_SESSION_KEY": "post-compression-key",
            "HERMES_UI_SESSION_ID": "compression-ui-tab",
        }
    )

    assert plugin.pre_tool_call("terminal", {"command": "pwd"})["action"] == "block"


def test_session_reset_clears_cli_state(plugin, session_env, tmp_path):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.command("on")
    plugin.on_session_reset(platform="cli")
    assert plugin.pre_tool_call("terminal", {}) is None


def test_cli_reset_clears_fallback_after_a_later_turn_derives_session_key(
    plugin, session_env, tmp_path
):
    session_env.clear()
    session_env.update(
        {
            "HERMES_SESSION_SOURCE": "cli",
            "TERMINAL_CWD": str(tmp_path),
        }
    )
    assert "Plan mode is on" in plugin.command("on cli fallback reset")
    session_env["HERMES_SESSION_KEY"] = "later-cli-turn-key"
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"

    plugin.on_session_reset(platform="cli")

    assert plugin.pre_tool_call("terminal", {}) is None


def test_tui_reset_clears_adopted_ui_and_linked_command_states(
    plugin, session_env, tmp_path
):
    session_env.update(
        {
            "HERMES_SESSION_KEY": "reset-command-key",
            "HERMES_SESSION_SOURCE": "tui",
            "HERMES_UI_SESSION_ID": "",
            "TERMINAL_CWD": str(tmp_path),
        }
    )
    plugin.command("on")
    session_env["HERMES_UI_SESSION_ID"] = "reset-ui-tab"
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"

    plugin.on_session_reset(platform="tui")

    assert plugin.pre_tool_call("terminal", {}) is None


def test_session_finalize_clears_cli_state(plugin, session_env, tmp_path):
    session_env.clear()
    session_env.update(
        {
            "HERMES_SESSION_SOURCE": "cli",
            "TERMINAL_CWD": str(tmp_path),
        }
    )
    plugin.command("on")
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"

    plugin.on_session_finalize(platform="cli")

    assert plugin.pre_tool_call("terminal", {}) is None


def test_session_finalize_never_clears_matching_gateway_session(
    plugin, session_env, tmp_path
):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.command("on")
    plugin.pre_tool_call("read_file", {}, session_id="gateway-session-id")
    session_env["HERMES_SESSION_KEY"] = ""
    session_env["HERMES_SESSION_PLATFORM"] = "telegram"

    plugin.on_session_finalize(
        platform="telegram", session_id="gateway-session-id"
    )

    session_env["HERMES_SESSION_KEY"] = "unit-session"
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"


@pytest.mark.skipif(os.name == "nt", reason="dead CLI PID pruning uses POSIX process probes")
def test_dead_cli_pid_state_is_pruned(plugin, session_env):
    dead_pid = 99_999_999
    dead_key = f"cli:{dead_pid}"
    plugin._save_state(
        dead_key,
        {"active": True, "plans_dir": "/tmp/unused", "cli_pid": dead_pid},
    )
    session_env.clear()
    session_env["HERMES_SESSION_PLATFORM"] = "telegram"

    assert plugin.pre_tool_call("read_file", {"path": "/tmp/x"}) is None
    assert plugin._load_state(dead_key) == {}


def test_pid_liveness_never_signals_current_or_windows_processes(
    plugin, monkeypatch
):
    calls = []
    monkeypatch.setattr(plugin_mod.os, "kill", lambda pid, sig: calls.append((pid, sig)))

    assert plugin._pid_is_alive(os.getpid()) is True
    assert calls == []

    monkeypatch.setattr(plugin_mod.os, "name", "nt")
    assert plugin._pid_is_alive(12345) is True
    assert calls == []


def test_unbound_gateway_reset_clears_unique_active_session(plugin, session_env, tmp_path):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.command("on")
    plugin.pre_tool_call("read_file", {}, session_id="old-session-id")
    session_env["HERMES_SESSION_KEY"] = ""
    session_env["HERMES_SESSION_PLATFORM"] = "telegram"
    plugin.on_session_reset(platform="telegram", old_session_id="old-session-id")
    session_env["HERMES_SESSION_KEY"] = "unit-session"
    assert plugin.pre_tool_call("terminal", {}) is None


def test_unbound_reset_without_match_preserves_only_active_session(
    plugin, session_env, tmp_path
):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.command("on")
    session_env["HERMES_SESSION_KEY"] = ""
    session_env["HERMES_SESSION_PLATFORM"] = "telegram"

    plugin.on_session_reset(platform="telegram", old_session_id="another-session")

    session_env["HERMES_SESSION_KEY"] = "unit-session"
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"


def test_unbound_gateway_reset_never_guesses_among_active_sessions(plugin, session_env, tmp_path):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.command("on")
    session_env["HERMES_SESSION_KEY"] = "second-session"
    plugin.command("on")
    session_env["HERMES_SESSION_KEY"] = ""
    session_env["HERMES_SESSION_PLATFORM"] = "telegram"
    plugin.on_session_reset(platform="telegram", old_session_id="unknown")
    session_env["HERMES_SESSION_KEY"] = "unit-session"
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"
    session_env["HERMES_SESSION_KEY"] = "second-session"
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"


def test_custom_home_profile_helper_failure_is_unknown_not_default(monkeypatch, tmp_path):
    """A raising get_active_profile_name must not fall back to "default" (review N3)."""
    fake_profiles = ModuleType("hermes_cli.profiles")

    def _boom():
        raise RuntimeError("helper unavailable")

    fake_profiles.get_active_profile_name = _boom
    fake_cli = sys.modules.get("hermes_cli") or ModuleType("hermes_cli")
    monkeypatch.setitem(sys.modules, "hermes_cli", fake_cli)
    monkeypatch.setitem(sys.modules, "hermes_cli.profiles", fake_profiles)

    assert PlanModePlugin._profile_name_for_home(tmp_path / "custom-home") is None
    assert PlanModePlugin._profile_name_for_home(tmp_path / "profiles" / "eva") == "eva"


# --- 0.2.0: agent-callable plan_mode tool -----------------------------------


def _tool(plugin, **args):
    return json.loads(plugin.ctx.tools["plan_mode"]["handler"](args, session_id="s1"))["message"]


def _snapshot(plugin):
    return {key: dict(value) if isinstance(value, dict) else value
            for key, value in plugin.ctx.state.values.items()}


def test_t1_agent_tool_on_enforces_plan_only_writes(plugin, session_env, tmp_path):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plans = tmp_path / ".hermes" / "plans"

    reply = _tool(plugin, action="on", reason="draft the rollout")

    assert "Plan mode is on" in reply and str(plans) in reply
    assert plugin._load_state("sk:unit-session")["entered_by"] == "agent"
    outside = {"path": str(tmp_path / "outside.md"), "content": "x"}
    assert plugin.pre_tool_call("write_file", outside)["action"] == "block"
    plan = {"path": str(plans / "2026-09-26_120000-rollout.md"), "content": "# Plan"}
    assert plugin.pre_tool_call("write_file", plan) is None
    assert plugin.pre_tool_call("terminal", {"command": "pwd"})["action"] == "block"
    assert plugin.pre_tool_call("plan_mode", {"action": "status"}) is None


def test_t2_agent_tool_off_ends_its_own_plan_mode_and_keeps_files(
    plugin, session_env, tmp_path
):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    _tool(plugin, action="on")
    plan = tmp_path / ".hermes" / "plans" / "2026-09-26_120000-keep.md"
    assert plugin.pre_tool_call("write_file", {"path": str(plan), "content": "#"}) is None
    plan.write_text("# Plan\n", encoding="utf-8")

    reply = _tool(plugin, action="off")

    assert "Plan mode is off" in reply
    state = plugin._load_state("sk:unit-session")
    assert not state.get("active") and "activation_id" not in state
    assert "entered_by" not in state
    assert plan.read_text(encoding="utf-8") == "# Plan\n"
    assert plugin.pre_tool_call("terminal", {"command": "pwd"}) is None
    assert plugin.pre_llm_call() is None


@pytest.mark.parametrize("provenance", ["user", "legacy", "stale-agent"])
def test_t3_agent_tool_off_cannot_end_user_plan_mode(
    plugin, session_env, tmp_path, provenance
):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    assert "Plan mode is on" in plugin.command("on")
    state = plugin._load_state("sk:unit-session")
    if provenance == "legacy":  # a 0.1.x state carries no provenance
        state.pop("entered_by", None)
    elif provenance == "stale-agent":  # agent marker from an earlier activation
        state.update(entered_by="agent", agent_activation_id="earlier-activation")
    plugin._save_state("sk:unit-session", state)
    before = _snapshot(plugin)

    reply = _tool(plugin, action="off")

    assert reply == (
        "Plan mode was entered by the user; only /planmode approve, reject or off can end it."
    )
    assert _snapshot(plugin) == before
    assert plugin.pre_tool_call("terminal", {"command": "pwd"})["action"] == "block"


@pytest.mark.parametrize("action", ["approve", "reject", "APPROVE", "", "bogus"])
def test_t4_agent_tool_cannot_approve_or_reject(plugin, session_env, tmp_path, action):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    schema = plugin.ctx.tools["plan_mode"]["schema"]
    assert schema["parameters"]["properties"]["action"]["enum"] == ["on", "status", "off", "submit", "inspect", "list"]
    _tool(plugin, action="on")
    plan = tmp_path / ".hermes" / "plans" / "2026-09-26_120000-plan.md"
    assert plugin.pre_tool_call("write_file", {"path": str(plan), "content": "#"}) is None
    plan.write_text("#", encoding="utf-8")
    before = _snapshot(plugin)

    reply = _tool(plugin, action=action)

    assert "unsupported" in reply.lower() and "/planmode approve" in reply
    assert _snapshot(plugin) == before
    assert plugin.pre_tool_call("terminal", {"command": "pwd"})["action"] == "block"


def test_t5_agent_tool_on_while_user_plan_mode_is_active_reports_status(
    plugin, session_env, tmp_path
):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.command("on user task")
    before = _snapshot(plugin)

    reply = _tool(plugin, action="on", reason="agent task")

    assert reply.startswith("Plan mode: on")
    assert _snapshot(plugin) == before
    assert plugin._load_state("sk:unit-session")["entered_by"] == "user"
    assert _tool(plugin, action="status") == plugin.command("status")


def test_t6_agent_tool_refuses_without_session_identity(
    session_env, plugin, monkeypatch, tmp_path
):
    session_env.clear()
    session_env.update({"HERMES_SESSION_PLATFORM": "telegram", "TERMINAL_CWD": str(tmp_path)})
    monkeypatch.setattr(plugin_mod, "_session_context_is_engaged", lambda: True)

    reply = _tool(plugin, action="on")

    assert reply.startswith("Plan mode is NOT on, because ")
    assert "session binding" in reply
    assert plugin.ctx.state.values == {}
    assert not (tmp_path / ".hermes").exists()

    monkeypatch.setattr(plugin_mod, "_session_reader", lambda: None)
    assert "NOT on, because" in _tool(plugin, action="on")
    assert plugin.ctx.state.values == {}


@pytest.mark.parametrize("plan_profile", ["classic"])
def test_t7_turn_note_differs_by_provenance(plugin, session_env, tmp_path):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    agent_note = (
        "You entered plan mode yourself: if the task turns out not to need a plan, you may call "
        "plan_mode(action='off') before submitting. Once you submit a plan, only the user can end plan mode."
    )
    _tool(plugin, action="on")
    note = plugin.pre_llm_call()["context"]
    assert "Plan mode is ON:" in note and note.endswith(agent_note)

    _tool(plugin, action="off")
    plugin.command("on")
    note = plugin.pre_llm_call()["context"]
    assert "Plan mode is ON:" in note and agent_note not in note


def test_agent_tool_in_ui_turn_is_reachable_by_the_tabs_slash_commands(
    plugin, session_env, tmp_path
):
    session_env.clear()
    session_env.update({
        "HERMES_SESSION_SOURCE": "tui", "HERMES_SESSION_KEY": "tab-sk",
        "HERMES_UI_SESSION_ID": "tab-1", "TERMINAL_CWD": str(tmp_path),
    })
    assert "Plan mode is on" in _tool(plugin, action="on")

    del session_env["HERMES_UI_SESSION_ID"]  # TUI slash commands bind only the sk key
    assert plugin.command("status").startswith("Plan mode: on")
    assert "Plan mode is off" in plugin.command("off")
    session_env["HERMES_UI_SESSION_ID"] = "tab-1"
    assert plugin.pre_tool_call("terminal", {"command": "pwd"}) is None


def test_t9_user_reject_hands_agent_plan_mode_to_the_user(plugin, session_env, tmp_path):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    _tool(plugin, action="on")
    activation = plugin._load_state("sk:unit-session")["activation_id"]

    reply = plugin.command("reject add rollback steps")

    assert reply.endswith(
        "Plan mode is now user-owned; only /planmode approve, reject or off can end it."
    )
    state = plugin._load_state("sk:unit-session")
    assert state["entered_by"] == "user" and "agent_activation_id" not in state
    assert state["activation_id"] == activation
    assert _tool(plugin, action="off") == (
        "Plan mode was entered by the user; only /planmode approve, reject or off can end it."
    )
    assert plugin._load_state("sk:unit-session")["active"] is True
    assert plugin.pre_tool_call("terminal", {"command": "pwd"})["action"] == "block"


def test_user_approve_clears_agent_provenance(plugin, session_env, tmp_path):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    _tool(plugin, action="on")
    plan = tmp_path / ".hermes" / "plans" / "2026-09-26_120000-plan.md"
    assert plugin.pre_tool_call("write_file", {"path": str(plan), "content": "#"}) is None
    plan.write_text("#", encoding="utf-8")

    assert "Plan approved" in plugin.command("approve")

    state = plugin._load_state("sk:unit-session")
    assert not {"activation_id", "entered_by", "agent_activation_id"} & set(state)
    plugin.command("on")
    assert _tool(plugin, action="off") == (
        "Plan mode was entered by the user; only /planmode approve, reject or off can end it."
    )
    assert plugin._load_state("sk:unit-session")["active"] is True


# U1: submit uses a recorded human decision, never an automatic tool allowance.
@pytest.fixture
def submitted_plan(plugin, session_env, tmp_path):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    assert "Plan mode is on" in plugin.command("on approval proof")
    path = tmp_path / ".hermes" / "plans" / "plan.md"
    args = {"path": str(path), "content": "# Approval plan\n\n## Inspect\n## Implement\n## Verify\n"}
    ids = {"session_id": "s1", "tool_call_id": "write-plan"}
    assert plugin.pre_tool_call("write_file", args, **ids) is None
    path.write_bytes(args["content"].encode("utf-8"))
    plugin.post_tool_call("write_file", args, status="ok", **ids)
    return path


def _submit(plugin, call_id="submit-1", **args):
    directive = plugin.pre_tool_call(
        "plan_mode", {"action": "submit", **args}, session_id="s1", tool_call_id=call_id)
    assert directive and directive["action"] == "approve"
    return directive


def _decision(plugin, directive, choice="once", **kwargs):
    plugin.ctx.hooks["post_approval_response"](
        pattern_key="plugin_rule:" + directive["rule_key"], choice=choice,
        tool_call_id=kwargs.pop("tool_call_id", "submit-1"), **kwargs)


def _submit_result(plugin):
    return json.loads(plugin.tool({"action": "submit"}, tool_call_id="submit-1", session_id="s1"))


def test_u1_schema_and_search_description(plugin):
    tool = plugin.ctx.tools["plan_mode"]
    props = tool["schema"]["parameters"]["properties"]
    assert props["action"]["enum"] == ["on", "status", "off", "submit", "inspect", "list"]
    assert {"path", "summary"} <= props.keys()
    description = tool["description"]
    assert len(description) < 900
    assert "submit" in description[:500] and "ALONE" in description[:500]
    assert "user" in description[:500] and "off" in description[:500]


def test_u1_submit_rule_key_unique_and_revision_monotonic(plugin, submitted_plan):
    first = _submit(plugin, path=submitted_plan.name, summary="Approval proof")
    assert re.fullmatch(r"plan-mode:[a-z0-9]{8}:1:[a-f0-9]{8}:[a-f0-9]{8}", first["rule_key"])
    assert plugin._load_state("sk:unit-session")["submission"]["path"] == str(submitted_plan)
    assert "awaiting approval (rev 1)" in plugin.command("status")
    _submit_result(plugin)  # no human: consume and permit resubmission
    second = _submit(plugin, call_id="submit-2")
    assert second["rule_key"] != first["rule_key"]
    assert plugin._load_state("sk:unit-session")["revision"] == 2


@pytest.mark.parametrize("platform", ["telegram", "SLACK", "discord"])
def test_u1_compact_approval_text(platform, tmp_path):
    from plan_mode.approval import approval_text
    text = "# **Ship it**\n\n1. **Inspect**\n   - nested detail\n2. `Implement`\n## Verify\n" + "## Long step " + "x" * 400
    result = approval_text(text, tmp_path / "plan.md", 3, platform)
    assert len(result) <= 250
    assert result.startswith("Plan rev 3: Ship it")
    assert "1. Inspect\n2. Implement\n3. Verify" in result
    assert "nested detail" not in result
    assert result.endswith("…")
    assert not any(marker in result for marker in "#*`")
    titled = approval_text(text, tmp_path / "plan.md", 3, platform, "  My\n title  ")
    assert titled.startswith("Plan rev 3: My title")
    fallback = approval_text("first line\nsecond line", tmp_path / "plan.md", 1, platform)
    assert "Plan rev 1: plan.md\n1. first line\n2. second line" == fallback


def test_u1_full_approval_text_and_truncation(tmp_path):
    from plan_mode.approval import approval_text
    path = tmp_path / "plan.md"
    text = "# Plan\n\nWhole detailed plan"
    for platform in ("", "tui", "desktop", "mattermost"):
        assert approval_text(text, path, 4, platform).endswith("\n\n" + text)
    result = approval_text("x" * 4000, path, 4, "mattermost")
    assert len(result) <= 3500
    assert result.endswith(f"\n… (truncated; full plan: {path})")


def test_u1_digest_cap_decode_and_rule_sanitization(tmp_path):
    from plan_mode.approval import make_rule_key, plan_digest
    path = tmp_path / "plan.md"
    path.write_bytes(b"a\xff")
    digest, text = plan_digest(path)
    assert len(digest) == 64 and text == "a\ufffd"
    assert re.fullmatch(r"[a-z0-9:-]+", make_rule_key("A-*?[", 1, digest))
    path.write_bytes(b"x" * (1024 * 1024))
    assert len(plan_digest(path)[1]) == 1024 * 1024
    path.write_bytes(b"x" * (1024 * 1024 + 1))
    with pytest.raises(ValueError):
        plan_digest(path)


@pytest.mark.parametrize("choice", ["once", "session", "always"])
def test_u1_human_approval_turns_off_in_same_call(plugin, submitted_plan, choice, plan_profile):
    from plan_mode.render import LEAN_EXECUTION, NO_COMMITS
    directive = _submit(plugin)
    plugin.ctx.hooks["pre_approval_request"](pattern_key="plugin_rule:" + directive["rule_key"])
    _decision(plugin, directive, choice)
    result = _submit_result(plugin)
    assert result["approved"] is True and result["revision"] == 1
    assert result["path"] == str(submitted_plan) and "todo_list" in result["message"]
    assert NO_COMMITS in result["message"]
    if plan_profile == "lean":
        assert LEAN_EXECUTION in result["message"]
        assert f"Plan: {submitted_plan} (rev 1, approved)\n\n" + submitted_plan.read_text() in result["message"]
    else:
        assert LEAN_EXECUTION not in result["message"] and "Plan: " not in result["message"]
    state = plugin._load_state("sk:unit-session")
    assert state["active"] is False and state["phase"] == "executing"
    assert state["approved_revision"] == 1 and state["approved_at"]
    assert state["pending_note"] == "" and state["submission"]["status"] == "approved"
    assert "clarify" not in state["submission"]
    assert not {"activation_id", "entered_by", "agent_activation_id"} & state.keys()
    assert plugin.pre_tool_call("terminal", {}) is None
    assert "executing (rev 1:" in plugin.command("status")
    assert "nothing awaiting approval" in _submit_result(plugin)["message"].lower()
    assert plugin._ledger.take(directive["rule_key"]) is None


@pytest.mark.parametrize("decision", ["cancelled", "mismatch", "unrelated", "none"])
def test_u1_only_correlated_human_decision_approves(plugin, submitted_plan, decision):
    directive = _submit(plugin)
    if decision == "cancelled":
        _decision(plugin, directive, cancelled="turn ended")
    elif decision == "mismatch":
        _decision(plugin, directive, tool_call_id="another-call")
    elif decision == "unrelated":
        plugin.ctx.hooks["post_approval_response"](pattern_key="plugin_rule:other", choice="once")
    result = _submit_result(plugin)
    assert ("no human has approved" if decision in {"none", "unrelated"} else "No human approval was recorded") in result["message"]
    assert "approvals.mode: off" in result["message"]
    assert plugin._load_state("sk:unit-session")["submission"]["status"] == "awaiting"
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"
    assert plugin._ledger.take(directive["rule_key"]) is None


def test_u1_yolo_fallback_typed_approval_pins_revision_and_injects(plugin, submitted_plan):
    plugin.ctx.settings.update(allow_commits=True)
    _submit(plugin)
    assert "no human has approved" in _submit_result(plugin)["message"]
    newer = submitted_plan.with_name("newer.md")
    plugin.pre_tool_call("write_file", {"path": str(newer)})
    newer.write_text("# Newer", encoding="utf-8")
    reply = plugin.command("approve")
    assert str(newer) in reply and "never submitted" in reply
    assert plugin._load_state("sk:unit-session")["active"]
    # The user can still approve the reviewed submission explicitly.
    reply = plugin.command(f"approve {submitted_plan.name}")
    assert reply.endswith("Starting implementation now.")
    assert plugin.ctx.injected == [(f"Implement the approved plan at {submitted_plan}.", {"session_key": "unit-session"})]
    assert plugin._load_state("sk:unit-session")["approved_revision"] == 1


@pytest.mark.parametrize("inject_kind", ["false", "missing", "raises", "cli"])
def test_u1_typed_approval_injection_fallback(plugin, session_env, submitted_plan, inject_kind):
    plugin.ctx.settings.update(allow_commits=True)
    if inject_kind == "false":
        plugin.ctx.inject_result = False
    elif inject_kind == "missing":
        plugin.ctx.inject_message = None
    elif inject_kind == "raises":
        plugin.ctx.inject_message = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("unavailable"))
    else:
        session_env["HERMES_SESSION_KEY"] = ""
        state = plugin._load_state("sk:unit-session")
        plugin._save_state(f"cli:{os.getpid()}", state)
    reply = plugin.command("approve")
    assert reply.endswith("Starting implementation now." if inject_kind == "cli" else "Send any message to start.")
    if inject_kind == "cli":
        assert plugin.ctx.injected == [(f"Implement the approved plan at {submitted_plan}.", {})]


def test_u1_edited_plan_is_stale_even_after_human_approval(plugin, submitted_plan):
    directive = _submit(plugin)
    _decision(plugin, directive)
    submitted_plan.write_text("# Edited plan", encoding="utf-8")
    assert "changed after rev 1 was submitted" in _submit_result(plugin)["message"]
    state = plugin._load_state("sk:unit-session")
    assert state["active"] and state["submission"]["status"] == "stale"


@pytest.mark.parametrize("choice", ["deny", "timeout", "cancelled", "notify_failed", None])
def test_u1_blocked_submit_note_once_and_typed_fallback(plugin, submitted_plan, choice):
    directive = _submit(plugin)
    if choice is not None:
        _decision(plugin, directive, choice)
    plugin.post_tool_call("plan_mode", {"action": "submit"}, tool_call_id="submit-1", session_id="s1", status="blocked")
    state = plugin._load_state("sk:unit-session")
    assert state["active"]
    assert "clarify" not in state["submission"]
    expected_status = "rejected" if choice == "deny" else "awaiting"
    assert state["submission"]["status"] == expected_status
    assert f"Last submission: rev 1 {expected_status}" in plugin.command("status")
    expected = (
        "The user did not approve plan rev 1. A plan denial is review feedback, not a safety refusal: "
        "if no reason was given, ask what to change; then revise the plan file and submit a complete new revision."
        if choice == "deny" else
        "Plan rev 1 was not answered (the approval prompt timed out or was withdrawn). "
        "Tell the user they can run /planmode approve to approve rev 1, or reply with changes."
    )
    assert expected in plugin.pre_llm_call()["context"]
    assert expected not in plugin.pre_llm_call()["context"]
    assert plugin._ledger.take(directive["rule_key"]) is None
    if choice != "deny":
        assert "Plan approved" in plugin.command("approve")


def test_u1_typed_approval_of_changed_submission_requires_show(plugin, submitted_plan):
    _submit(plugin)
    plugin.post_tool_call("plan_mode", {"action": "submit"}, tool_call_id="submit-1", status="blocked")
    submitted_plan.write_text("# Changed", encoding="utf-8")
    reply = plugin.command("approve")
    assert "Plan rev 1 changed after it was submitted" in reply
    assert plugin._load_state("sk:unit-session")["active"]
    assert "Plan approved" not in plugin.command(f"approve {submitted_plan.name}")
    plugin.command(f"show {submitted_plan.name}")
    assert "Plan approved" in plugin.command(f"approve {submitted_plan.name}")


def test_u1_second_inflight_submit_blocks_but_restart_allows(plugin, submitted_plan):
    from plan_mode.approval import DecisionLedger
    first = _submit(plugin)
    block = plugin.pre_tool_call("plan_mode", {"action": "submit"}, tool_call_id="submit-2")
    assert block["action"] == "block" and "already open" in block["message"]
    # A blocked duplicate must not consume the original prompt's decision.
    plugin.post_tool_call("plan_mode", {"action": "submit"}, tool_call_id="submit-2", status="blocked")
    assert plugin._ledger.is_inflight(first["rule_key"])
    plugin._ledger = DecisionLedger()
    second = _submit(plugin, call_id="submit-2")
    assert first["rule_key"] != second["rule_key"]
    assert plugin._load_state("sk:unit-session")["revision"] == 2


@pytest.mark.parametrize("scenario", ["off", "missing-key", "unsupported", "untracked", "oversized"])
def test_u1_submit_fail_closed_with_reason(plugin, session_env, submitted_plan, tmp_path, monkeypatch, scenario):
    args = {"action": "submit"}
    if scenario == "off":
        plugin.command("off")
    elif scenario == "missing-key":
        session_env.update(HERMES_SESSION_KEY="", HERMES_SESSION_PLATFORM="telegram")
    elif scenario == "unsupported":
        monkeypatch.setattr(plugin_mod, "_session_reader", lambda: None)
    elif scenario == "untracked":
        other = tmp_path / "untracked.md"
        other.write_text("# Plan", encoding="utf-8")
        args["path"] = str(other)
    else:
        submitted_plan.write_bytes(b"x" * (1024 * 1024 + 1))
    block = plugin.pre_tool_call("plan_mode", args, tool_call_id="submit-1")
    assert block and block["action"] == "block" and block["message"]


def test_u1_on_off_clear_submission_keep_revision_and_reject_marks(plugin, submitted_plan):
    _submit(plugin)
    plugin.command("reject smaller")
    assert plugin._load_state("sk:unit-session")["submission"]["status"] == "rejected"
    plugin.command("off")
    state = plugin._load_state("sk:unit-session")
    assert "submission" not in state and "phase" not in state
    plugin.command("on")
    assert "submission" not in plugin._load_state("sk:unit-session")
    _submit(plugin)
    assert plugin._load_state("sk:unit-session")["revision"] == 2
    plugin._ledger.take(plugin._load_state("sk:unit-session")["submission"]["rule_key"])
    assert "Plan approved" in plugin.command("approve")  # restart-style pending without inflight
    plugin.command("on")
    state = plugin._load_state("sk:unit-session")
    assert not {"submission", "phase", "approved_path", "approved_revision", "approved_at"} & state.keys()
    _submit(plugin)
    assert plugin._load_state("sk:unit-session")["revision"] == 3


@pytest.mark.parametrize("event", ["reset", "finalize"])
def test_u1_session_cleanup_discards_submission_and_ledger(plugin, session_env, submitted_plan, event):
    state = plugin._load_state("sk:unit-session")
    session_env["HERMES_SESSION_KEY"] = ""
    plugin._save_state(f"cli:{os.getpid()}", state)
    directive = _submit(plugin)
    if event == "reset":
        plugin.on_session_reset(platform="cli")
    else:
        plugin.on_session_finalize(platform="cli")
    assert plugin._load_state(f"cli:{os.getpid()}") == {}
    assert plugin._ledger.take(directive["rule_key"]) is None


def test_u1_ledger_bounded_observer_safe_and_single_use():
    from plan_mode.approval import DecisionLedger, is_human_approval
    ledger = DecisionLedger()
    for index in range(257):
        ledger.mark_inflight(f"plan-mode:{index}", "call")
    assert ledger.take("plan-mode:0") is None
    key = "plan-mode:256"
    ledger.record_presented(pattern_key="plugin_rule:" + key)
    ledger.record_response(pattern_key="unrelated", choice="once")
    assert ledger.is_inflight(key)
    for bad in (None, [], 42):
        ledger.record_response(pattern_key=bad, choice="once")
        ledger.record_presented(pattern_key=bad)
    ledger.record_response(pattern_key="plugin_rule:" + key, choice="once", tool_call_id="call")
    entry = ledger.take(key)
    assert entry["presented"] and is_human_approval(entry, "call")
    assert not is_human_approval(entry, "other")
    assert is_human_approval(entry, None)
    assert ledger.take(key) is None
    ledger.record_response(pattern_key="plugin_rule:" + key, choice="once")
    assert ledger.take(key) is None  # late responses cannot recreate consumed entries


# U2: core entry, turn notes and text-first rendering.
_BUILTIN_PROMPT = (
    "[/plan — plan mode]\n\nFor this turn, you are in PLAN MODE — planning only."
    "\n\nTask to plan:\nship it\n\nOffer execution later."
)
_OVERRIDE = "This overrides the /plan instruction to offer execution: submit the plan with plan_mode instead."
_EXECUTION_FIELDS = {"phase", "approved_path", "approved_revision", "approved_at", "executing_turns", "progress"}


@pytest.mark.parametrize("prefix", ["", "[Alice] ", '[Replying to: "x"]\n\n'])
def test_u2_builtin_plan_enforced_before_first_tool(plugin, session_env, tmp_path, prefix):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    note = plugin.pre_llm_call(user_message=prefix + _BUILTIN_PROMPT)["context"]
    state = plugin._load_state("sk:unit-session")
    assert state["active"] and state["entered_by"] == "user"
    assert state["task"] == "ship it"
    assert "Plan mode is ON:" in note and note.endswith(_OVERRIDE)
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"
    assert _OVERRIDE not in plugin.pre_llm_call()["context"]


@pytest.mark.parametrize("message", ["[/plan — plan mode]", "For this turn, you are in PLAN MODE — planning only."])
def test_u2_builtin_needs_both_markers(plugin, message):
    assert plugin.pre_llm_call(user_message=message) is None
    assert not plugin._load_state("sk:unit-session").get("active")


@pytest.mark.parametrize("key", ["plan_mode.enforce_builtin_plan", "enforce_builtin_plan"])
def test_u2_builtin_can_be_disabled(plugin, key):
    plugin.ctx.settings[key] = False
    assert plugin.pre_llm_call(user_message=_BUILTIN_PROMPT) is None
    assert not plugin._load_state("sk:unit-session").get("active")


def test_u2_builtin_keeps_existing_activation_and_submission(plugin, submitted_plan, plan_profile):
    _submit(plugin)
    before = plugin._load_state("sk:unit-session")
    note = plugin.pre_llm_call(user_message=_BUILTIN_PROMPT)["context"]
    before["pending_note"] = ""  # this first turn delivers the queued /planmode on task
    if plan_profile == "lean":
        before["light_note_seen"] = True  # the first planning note records only its display bookkeeping
    assert plugin._load_state("sk:unit-session") == before
    assert note.endswith(_OVERRIDE)


@pytest.mark.parametrize("task, expected", [("", ""), ("  first\nsecond\n\nignored", "first\nsecond"), ("x" * 600, "x" * 500)])
def test_u2_builtin_task_extraction(plugin, session_env, tmp_path, task, expected):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    prompt = _BUILTIN_PROMPT.split("Task to plan:")[0]
    if task:
        prompt += "Task to plan:\n" + task
    plugin.pre_llm_call(user_message=prompt)
    assert plugin._load_state("sk:unit-session")["task"] == expected


@pytest.mark.parametrize("refusal", ["profile", "identity"])
def test_u2_builtin_refusal_tells_the_user_and_injects_nothing(plugin, session_env, tmp_path, monkeypatch, refusal):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    if refusal == "profile":
        plugin._registration_profile = "profile-a"
        session_env["HERMES_SESSION_PROFILE"] = "profile-b"
    else:
        session_env.clear()
        monkeypatch.setattr(plugin_mod, "_session_context_is_engaged", lambda: True)
    result = plugin.pre_llm_call(user_message=_BUILTIN_PROMPT)
    assert set(result) == {"action", "message"} and result["action"] == "block"  # for the user; the model gets nothing
    assert result["message"].startswith("⚠️ Plan mode is NOT on, because ")
    assert plugin.ctx.state.values == {}


@pytest.mark.parametrize("plan_profile", ["classic"])
def test_u2_exact_planning_note_and_pending_first(plugin, session_env, tmp_path, monkeypatch):
    plugin.ctx.settings.update(plan_style="core", allow_commits=True)  # pins the core-style text from 0.3.4
    from plan_mode import render as render_mod
    monkeypatch.setattr(render_mod, "plan_file_stamp", lambda now=None: "2026-10-05_120000")
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.command("on")
    plans = tmp_path / ".hermes" / "plans"
    expected = (
        f"Plan mode is ON: only read-only tools work, and files may be written only under {plans}.\n"
        "1. Explore with read-only tools first and settle every fact the files can answer yourself. Then, before writing the plan, "
        "ask with the clarify tool about each open choice only the user can make (a preference or tradeoff that changes what "
        "gets built, such as behaviour, policy, format or scope): up to 4 short choices, recommended first. Do not guess these; "
        "if one goes unanswered, take the recommended choice and record it in the plan as an assumption.\n"
        f"2. Write the plan as Markdown to {plans}/2026-10-05_120000-<slug>.md (that timestamp is current; do not look up the time), with numbered steps.\n"
        '3. Show the complete plan in your reply, then call plan_mode(action="submit") on its own to ask the user to approve it (if plan_mode is not loaded, find it with tool_search "plan_mode"). Approval starts implementation in this same turn.\n'
        '4. Do not implement before approval and do not ask "should I proceed?" in prose. A denial is review feedback, not a refusal: revise the plan and submit a complete new revision.\n'
        "In group chats, keep secrets and private details out of the plan."
    )
    assert plugin.pre_llm_call() == {"context": expected}
    plugin.command("reject smaller")
    assert plugin.pre_llm_call() == {"context": "The user rejected the plan: smaller. Revise it.\n\n" + expected}
    assert plugin.pre_llm_call() == {"context": expected}


@pytest.fixture
def executing_plan(plugin, submitted_plan):
    directive = _submit(plugin)
    _decision(plugin, directive)
    assert _submit_result(plugin)["approved"]
    return submitted_plan


@pytest.mark.parametrize("plan_profile", ["classic"])
def test_u2_executing_pointer_and_turn_expiry(plugin, executing_plan):
    plugin.ctx.settings.update(plan_style="core", allow_commits=True)  # pins the core-style text from 0.3.4
    expected = f"Executing the approved plan {executing_plan} (rev 1). Keep todo_list statuses current; re-read the plan if your context was compacted."
    assert plugin.pre_llm_call() == {"context": expected}
    state = plugin._load_state("sk:unit-session")
    assert state["executing_turns"] == 1
    state["executing_turns"] = 99
    plugin._save_state("sk:unit-session", state)
    assert plugin.pre_llm_call() == {"context": expected}
    assert plugin._load_state("sk:unit-session")["executing_turns"] == 100
    assert plugin.pre_llm_call() is None
    assert not _EXECUTION_FIELDS & plugin._load_state("sk:unit-session").keys()


def test_u2_executing_pointer_without_revision(plugin, submitted_plan, plan_profile):
    plugin.command("approve")
    note = plugin.pre_llm_call()["context"]
    pointer = note.split("\n\nExecuting the approved plan ")[-1]
    assert f"Executing the approved plan {submitted_plan}." in note and "(rev" not in pointer
    if plan_profile == "lean":
        from plan_mode.render import LEAN_EXECUTION
        assert LEAN_EXECUTION in pointer
        assert f"Plan: {submitted_plan} (rev 0, approved)\n\n" + submitted_plan.read_text() in note
    else:
        assert "(rev" not in note


@pytest.mark.parametrize("tool", ["todo_list", "todo"])
def test_u2_todo_progress_and_completion(plugin, executing_plan, tool):
    todos = [{"content": "x" * 70, "status": "in_progress"}, {"status": "completed"}, {"status": "cancelled"}]
    result = {"todos": todos, "revision": 2, "summary": {"total": 3, "completed": 1, "cancelled": 1}}
    plugin.post_tool_call(tool, {"todos": []}, status="ok", result=json.dumps(result))
    assert plugin._load_state("sk:unit-session")["progress"] == {"total": 3, "completed": 1, "cancelled": 1, "current": "x" * 59 + "…"}
    todos[0]["status"] = "completed"
    result["summary"]["completed"] = 2
    plugin.post_tool_call(tool, {"todos": []}, status="ok", result=json.dumps(result))
    if {"todo_batch", "todo_inline"} & plugin._levers():
        assert plugin._load_state("sk:unit-session")["finish_pending"] is True  # the plan ends at turn end
        plugin.post_llm_call()
    state = plugin._load_state("sk:unit-session")
    assert not _EXECUTION_FIELDS & state.keys()
    assert state["submission"]["status"] == "approved"
    assert plugin.pre_llm_call() is None


@pytest.mark.parametrize("result", ["bad json", "[]", "null", '{"todos": 42}', '{"summary": {"total": "bad"}}'])
def test_u2_malformed_todo_ignored(plugin, executing_plan, result):
    before = _snapshot(plugin)
    plugin.post_tool_call("todo_list", status="ok", result=result)
    assert _snapshot(plugin) == before


def test_u2_todo_empty_failed_and_planning_do_not_end_execution(plugin, executing_plan):
    plugin.post_tool_call("todo_list", status="ok", result=json.dumps({"todos": [], "summary": {"total": 0}}))
    assert plugin._load_state("sk:unit-session")["phase"] == "executing"
    before = _snapshot(plugin)
    plugin.post_tool_call("todo_list", status="error", result='{"todos": [{"status": "completed"}]}')
    assert _snapshot(plugin) == before
    plugin.command("on")
    before = _snapshot(plugin)
    plugin.post_tool_call("todo_list", status="ok", result='{"todos": [{"status": "completed"}]}')
    assert _snapshot(plugin) == before


@pytest.mark.parametrize("action", ["done", "off", "on", "reset"])
def test_u2_execution_cleanup(plugin, executing_plan, action):
    state = plugin._load_state("sk:unit-session")
    state.update(executing_turns=7, progress={"total": 2})
    plugin._save_state("sk:unit-session", state)
    if action == "reset":
        plugin.on_session_reset()
    else:
        plugin.command(action)
    assert not _EXECUTION_FIELDS & plugin._load_state("sk:unit-session").keys()


def test_u2_done_has_no_approval_effect(plugin, submitted_plan):
    _submit(plugin)
    before = _snapshot(plugin)
    assert "executing" in plugin.command("done").lower()
    assert _snapshot(plugin) == before
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"


def test_u2_hint_and_command_hint_registered(plugin, plan_profile):
    section = plugin.ctx.sections["plan-mode.hint"]
    assert section["position"] == "after_memory"
    text = section["content"]({"platform": "telegram"})
    if plan_profile == "lean":
        assert text == plugin_mod.AGENT_HINT_BRIDGE
    else:
        assert text == 'For multi-step or risky changes you can enter enforced plan mode with the plan_mode tool (action "on"; find it with tool_search) and submit a plan for the user\'s approval before building.'
    assert len(text) <= 200
    assert plugin.ctx.command_hints["planmode"] == "[on|status|list|show|edit|approve|reject|done|off] [task]"


@pytest.mark.parametrize("key", ["agent_hint", "plan_mode.agent_hint"])
def test_u2_hint_opt_out(session_env, key):
    ctx = FakeContext()
    ctx.settings[key] = False
    PlanModePlugin(ctx).register()
    assert ctx.sections == {} and "plan_mode" in ctx.tools


@pytest.mark.parametrize("capability", ["missing", "raises"])
def test_u2_hint_registration_fail_open(session_env, capability):
    ctx = FakeContext()
    ctx.register_system_prompt_section = None if capability == "missing" else _raise_loader
    PlanModePlugin(ctx).register()
    assert "plan_mode" in ctx.tools and "transform_llm_output" in ctx.hooks


def test_u2_show_default_explicit_and_profile_gated(plugin, submitted_plan, session_env):
    assert plugin.command("show").endswith(submitted_plan.read_text())
    _submit(plugin)
    newer = submitted_plan.with_name("newer.md")
    plugin.pre_tool_call("write_file", {"path": str(newer)})
    newer.write_text("# Newer")
    assert plugin.command("show").startswith(f"Plan: {submitted_plan} (rev 1, pending)\n\n")
    for argument in (submitted_plan.name, str(submitted_plan)):
        assert plugin.command("show " + argument).endswith(submitted_plan.read_text())
    assert plugin.command("show newer.md").endswith("# Newer")
    before = _snapshot(plugin)
    session_env["HERMES_SESSION_PROFILE"] = "different-profile"
    assert "refused" in plugin.command("show")  # show prints plan contents, so it is profile-gated
    assert _snapshot(plugin) == before


def test_u2_show_no_plan_foreign_and_truncation(plugin, session_env, tmp_path):
    assert "no" in plugin.command("show").lower() and "plan" in plugin.command("show").lower()
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.command("on")
    path = tmp_path / ".hermes" / "plans" / "large.md"
    plugin.pre_tool_call("write_file", {"path": str(path)})
    path.write_text("# Plan\n" + "x" * 4000)
    reply = plugin.command("show")
    assert reply.startswith(f"Plan: {path}") and "x" * 4000 in reply and "truncated" not in reply
    session_env["HERMES_SESSION_KEY"] = "other-session"
    plugin.command("on")
    assert "not written by this session" in plugin.command("show " + str(path))


@pytest.mark.parametrize("platform", ["telegram", "TELEGRAM", "slack", "discord", "mattermost"])
def test_u2_planning_footer(plugin, submitted_plan, platform):
    assert plugin.transform_llm_output(response_text="Plan draft  ", platform=platform) == "Plan draft\n\n⏸ Plan mode: nothing changes until you approve the plan."


@pytest.mark.parametrize("platform", ["", "cli", "terminal", "tui", "desktop", "dashboard", "api_server", "webhook", "acp", "local", "batch", "cron"])
def test_u2_local_surfaces_no_footer(plugin, submitted_plan, platform):
    assert plugin.transform_llm_output(response_text="Draft", platform=platform) is None


def test_u2_footer_limits_opt_out_and_unresolved(plugin, submitted_plan, session_env, monkeypatch):
    assert plugin.transform_llm_output(response_text="x" * 1801, platform="telegram") is None
    assert plugin.transform_llm_output(response_text="x" * 1800, platform="telegram") is not None
    # A bare `footer: off` in config.yaml loads as False under YAML 1.1.
    for key in ("footer", "plan_mode.footer"):
        for value in ("off", "OFF", False):
            plugin.ctx.settings[key] = value
            assert plugin.transform_llm_output(response_text="Draft", platform="telegram") is None
            plugin.ctx.settings.clear()
    # The flat key (written by Settings ▸ Plugins) beats the legacy nested one.
    plugin.ctx.settings.update({"footer": "auto", "plan_mode.footer": "off"})
    assert plugin.transform_llm_output(response_text="Draft", platform="telegram") is not None
    plugin.ctx.settings.update({"footer": "off", "plan_mode.footer": "auto"})
    assert plugin.transform_llm_output(response_text="Draft", platform="telegram") is None
    plugin.ctx.settings.clear()
    session_env["HERMES_SESSION_KEY"] = "other-session"
    assert plugin.transform_llm_output(response_text="Draft", platform="telegram") is None
    monkeypatch.setattr(plugin, "_load_state", _raise_loader)
    assert plugin.transform_llm_output(response_text="Draft", platform="telegram") is None


def test_v033_config_schema_declares_the_flat_settings():
    from pathlib import Path

    yaml = pytest.importorskip("yaml")  # PyYAML: a YAML 1.1 loader, like Hermes' manifest reader (not on Hermes main)
    manifest = yaml.safe_load((Path(__file__).resolve().parents[1] / "plugin.yaml").read_text())
    schema = manifest["config_schema"]
    assert set(schema) == {"enforce_builtin_plan", "agent_hint", "footer", "extra_allowed_tools",
                           "plan_style", "allow_commits", "plan_skill", "plan_profile", "approval_card", "questions",
                           "progress_card", "finish_hold", "lcm_lookups"}
    assert schema["questions"]["choices"] == list(plugin_mod._QUESTIONS)
    assert schema["questions"]["default"] == plugin_mod._DEFAULT_QUESTIONS == "normal"
    assert schema["questions"]["label"] == "Questions"
    assert schema["approval_card"] == {**schema["approval_card"], "type": "bool", "default": True, "label": "Approval card"}
    assert schema["plan_profile"]["type"] == schema["plan_style"]["type"] == "str"
    assert schema["plan_profile"]["choices"] == ["lean", "classic"]
    assert schema["plan_profile"]["default"] == plugin_mod.PROFILE_DEFAULT == "lean"
    assert schema["plan_profile"]["label"] == "Plan profile"
    # The form's defaults and the code's defaults must agree, or an untouched setting behaves differently.
    assert schema["plan_style"]["default"] == plugin_mod._DEFAULT_PLAN_STYLE
    assert sorted(schema["plan_style"]["choices"]) == sorted(plugin_mod._PLAN_STYLES)
    assert schema["allow_commits"]["default"] is plugin_mod._DEFAULT_ALLOW_COMMITS
    assert schema["plan_skill"]["default"] == ""
    assert all("." not in key for key in schema)  # the form saves dotted keys nested but reads them back flat
    # Quoted in the manifest: a bare off would load as False under YAML 1.1 and break the dropdown.
    assert schema["footer"]["choices"] == ["auto", "off"] and schema["footer"]["default"] == "auto"
    assert schema["finish_hold"]["type"] == "str"
    assert schema["finish_hold"]["choices"] == ["on", "off"] and schema["finish_hold"]["default"] == "on"
    assert schema["enforce_builtin_plan"]["default"] is True and schema["agent_hint"]["default"] is True
    assert schema["lcm_lookups"] == {**schema["lcm_lookups"], "type": "bool", "default": True}
    assert schema["extra_allowed_tools"] == {**schema["extra_allowed_tools"], "type": "list", "default": []}
    assert all(spec.get("label") and spec.get("description") for spec in schema.values())


def test_v033_extra_allowed_tools_flat_beats_nested(plugin):
    plugin.ctx.settings.update({"extra_allowed_tools": ["flat_read"], "plan_mode.extra_allowed_tools": ["nested_read"]})
    assert plugin._extra_allowed_tools() == {"flat_read"}
    plugin.ctx.settings.pop("extra_allowed_tools")
    assert plugin._extra_allowed_tools() == {"nested_read"}


def test_u2_executing_footer_progress(plugin, executing_plan):
    # With the todo levers (lean), an execution without todo progress ends with its turn, so no "Executing" footer (#71).
    lean = bool({"todo_batch", "todo_inline"} & plugin._levers())
    footer = plugin.transform_llm_output(response_text="Working", platform="telegram")
    assert footer == (None if lean else "Working\n\nExecuting approved plan rev 1")
    state = plugin._load_state("sk:unit-session")
    state.pop("approved_revision")
    plugin._save_state("sk:unit-session", state)
    footer = plugin.transform_llm_output(response_text="Working", platform="telegram")
    assert footer is None if lean else footer.endswith("Executing approved plan")
    plugin.post_tool_call("todo_list", {"todos": []}, status="ok", result=json.dumps({"todos": [
        {"status": "completed"}, {"status": "cancelled"}, {"status": "in_progress", "content": "Build"}]}))
    assert plugin.transform_llm_output(response_text="Working", platform="telegram").endswith("Plan progress 2/3 · now: Build")
    plugin.post_tool_call("todo", {"todos": []}, status="ok", result=json.dumps({"todos": [{"status": "pending"}]}))
    assert plugin.transform_llm_output(response_text="Working", platform="telegram").endswith("Plan progress 0/1")


@pytest.mark.parametrize("plan_profile", ["lean"])
def test_71_final_reply_of_an_execution_has_no_executing_footer(plugin, executing_plan):
    # The reply that ends the execution turn must not claim the plan is still executing.
    assert plugin.transform_llm_output(response_text="Done: added the script and its test.", platform="telegram") is None
    plugin.post_llm_call(platform="telegram")
    assert plugin._load_state("sk:unit-session").get("phase") != "executing"
    assert "Phase: off" in plugin.command("status")


def test_71_status_lists_plan_files_as_inline_code(plugin, executing_plan):
    # Chat gateways turn bare local .md paths into attachments; inline code keeps them as text.
    status = plugin.command("status")
    assert f"- `{executing_plan}`" in status and f"`{executing_plan}`)" in status
    assert f"- {executing_plan}" not in status


@pytest.mark.parametrize("ending", ["⏸ Plan mode: already shown", "Plan progress 1/2", "Executing approved plan rev 1"])
def test_u2_footer_never_double_appends(plugin, submitted_plan, ending):
    assert plugin.transform_llm_output(response_text="Draft\n\n" + ending + "  \n", platform="telegram") is None


def test_tool_search_meta_tools_are_allowed_but_tool_call_is_not_listed(plugin, session_env, tmp_path):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.command("on")
    assert plugin.pre_tool_call("tool_search", {"query": "plan_mode"}) is None
    assert plugin.pre_tool_call("tool_describe", {"name": "plan_mode"}) is None
    assert "tool_call" not in plugin_mod.READ_ONLY_TOOLS
    assert plugin.pre_tool_call("tool_call", {"name": "terminal", "arguments": {}})["action"] == "block"


def test_plan_file_stamp_format():
    from datetime import datetime
    from plan_mode.render import plan_file_stamp
    assert plan_file_stamp(datetime(2026, 1, 2, 3, 4, 5)) == "2026-01-02_030405"


# U1 review fixes: submission ownership, legacy state, typed approval while the card is open.
def _agent_plan(plugin, session_env, tmp_path, name="plan.md"):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    assert "plan_mode(action='off')" in _tool(plugin, action="on")
    path = tmp_path / ".hermes" / "plans" / name
    args = {"path": str(path), "content": "# Plan\n\n1. Do it\n"}
    ids = {"session_id": "s1", "tool_call_id": "write-" + name}
    assert plugin.pre_tool_call("write_file", args, **ids) is None
    path.write_text(args["content"], encoding="utf-8")
    plugin.post_tool_call("write_file", args, status="ok", **ids)
    return path


@pytest.mark.parametrize("outcome", ["deny", "timeout", "yolo"])
def test_u1_submit_hands_agent_entered_plan_mode_to_the_user(plugin, session_env, tmp_path, outcome, plan_profile):
    _agent_plan(plugin, session_env, tmp_path)
    note = plugin.pre_llm_call()["context"]
    if plan_profile == "lean":
        # 0.4.2 lean levers append whole sentences while they fit in 400 chars (test_042_light_sentence_budget).
        base = (f"Plan mode is ON. Plans directory: {tmp_path / '.hermes' / 'plans'}. Submit with plan_mode; "
                'do not ask "should I proceed?" in prose.')
        assert note.startswith(base[:400]) and len(note) <= 400
        from plan_mode.render import LIGHT_BRIDGE
        assert len(base) + len(LIGHT_BRIDGE) > 400 or LIGHT_BRIDGE in note
    else:
        assert "plan_mode(action='off')" in note
    directive = _submit(plugin)
    if outcome == "yolo":
        assert "no human has approved" in _submit_result(plugin)["message"]
    else:
        if outcome == "deny":
            _decision(plugin, directive, "deny")
        plugin.post_tool_call("plan_mode", {"action": "submit"}, tool_call_id="submit-1", session_id="s1", status="blocked")
    state = plugin._load_state("sk:unit-session")
    assert state["active"] and state["entered_by"] == "user" and "agent_activation_id" not in state
    assert _tool(plugin, action="off") == (
        "Plan mode was entered by the user; only /planmode approve, reject or off can end it."
    )
    assert plugin._load_state("sk:unit-session")["active"] is True
    assert "plan_mode(action='off')" not in plugin.pre_llm_call()["context"]
    assert plugin.pre_tool_call("terminal", {"command": "pwd"})["action"] == "block"


def test_u1_legacy_state_without_activation_id_can_submit(plugin, submitted_plan):
    state = plugin._load_state("sk:unit-session")
    state.pop("activation_id")
    plugin._save_state("sk:unit-session", state)
    directive = _submit(plugin)
    assert re.fullmatch(r"plan-mode:00000000:1:[0-9a-f]{8}:[0-9a-f]{8}", directive["rule_key"])
    _decision(plugin, directive)
    assert _submit_result(plugin)["approved"] is True


def _second_plan(plugin, tmp_path):
    other = tmp_path / ".hermes" / "plans" / "zz-newer.md"
    args = {"path": str(other), "content": "# Other"}
    ids = {"session_id": "s1", "tool_call_id": "write-other"}
    assert plugin.pre_tool_call("write_file", args, **ids) is None
    other.write_text(args["content"], encoding="utf-8")
    plugin.post_tool_call("write_file", args, status="ok", **ids)
    return other


@pytest.mark.parametrize("card", ["approve", "deny", "timeout"])
def test_u1_typed_approve_while_card_open_targets_the_submission(plugin, submitted_plan, tmp_path, card):
    directive = _submit(plugin, path=str(submitted_plan))
    assert plugin._ledger.is_inflight(directive["rule_key"])
    assert "Plan approved" in plugin.command("approve")
    state = plugin._load_state("sk:unit-session")
    assert state["approved_path"] == str(submitted_plan) and state["approved_revision"] == 1
    if card == "approve":
        _decision(plugin, directive)
        result = _submit_result(plugin)
        assert result["approved"] is True and result["path"] == str(submitted_plan)
        assert "nothing awaiting approval" in _submit_result(plugin)["message"].lower()
    else:
        if card == "deny":
            _decision(plugin, directive, "deny")
        plugin.post_tool_call("plan_mode", {"action": "submit"}, tool_call_id="submit-1", session_id="s1", status="blocked")
    state = plugin._load_state("sk:unit-session")
    assert state["active"] is False and state["phase"] == "executing"
    assert state["submission"]["status"] == "approved" and "approved_while_open" not in state
    note = state.get("pending_note") or ""
    assert "did not approve" not in note and "was not answered" not in note


def test_u1_card_answer_after_typed_off_writes_nothing(plugin, submitted_plan):
    directive = _submit(plugin)
    plugin.command("off")
    _decision(plugin, directive, "deny")
    plugin.post_tool_call("plan_mode", {"action": "submit"}, tool_call_id="submit-1", session_id="s1", status="blocked")
    state = plugin._load_state("sk:unit-session")
    assert state["active"] is False and not state.get("pending_note")
    assert plugin.pre_llm_call() is None



# Codex bot review on PR #7: a typed approve while the card is open resumes the suspended call; it never injects.
def test_pr7_typed_approve_while_card_open_does_not_inject(plugin, submitted_plan):
    directive = _submit(plugin)
    reply = plugin.command("approve")
    assert "Plan approved" in reply and "open prompt" in reply and "does not cancel" in reply
    assert plugin.ctx.injected == []
    _decision(plugin, directive)
    assert _submit_result(plugin)["approved"] is True
    plugin.post_tool_call("plan_mode", {"action": "submit"}, tool_call_id="submit-1", session_id="s1", status="ok")
    assert plugin.ctx.injected == []


# CodeRabbit on PR #7: a deny or timeout blocks the submit call, so the typed approval starts the work from there.
@pytest.mark.parametrize("card", ["deny", "timeout"])
def test_pr7_typed_approve_then_card_blocked_starts_the_work_once(plugin, submitted_plan, card):
    plugin.ctx.settings.update(allow_commits=True)
    directive = _submit(plugin)
    plugin.command("approve")
    if card == "deny":
        _decision(plugin, directive, "deny")
    plugin.post_tool_call("plan_mode", {"action": "submit"}, tool_call_id="submit-1", session_id="s1", status="blocked")
    assert plugin.ctx.injected == [(f"Implement the approved plan at {submitted_plan}.", {"session_key": "unit-session"})]
    plugin.post_tool_call("plan_mode", {"action": "submit"}, tool_call_id="submit-1", session_id="s1", status="blocked")
    assert len(plugin.ctx.injected) == 1
    state = plugin._load_state("sk:unit-session")
    assert state["phase"] == "executing" and "Implement it now" in state["pending_note"]


@pytest.mark.parametrize("card", ["approve", "deny"])
def test_pr7_done_while_card_open_cancels_the_resume(plugin, submitted_plan, card):
    directive = _submit(plugin)
    plugin.command("approve")
    assert plugin.command("done") == "The executing plan is done."
    if card == "approve":
        _decision(plugin, directive)
        result = _submit_result(plugin)
        assert "approved" not in result and "nothing awaiting approval" in result["message"].lower()
    else:
        _decision(plugin, directive, "deny")
        plugin.post_tool_call("plan_mode", {"action": "submit"}, tool_call_id="submit-1", session_id="s1", status="blocked")
    assert plugin.ctx.injected == []
    state = plugin._load_state("sk:unit-session")
    assert "approved_while_open" not in state and state.get("phase") != "executing"
    assert "Implement" not in (state.get("pending_note") or "")

def test_u1_cli_approval_text_is_one_line(tmp_path):
    from plan_mode.approval import approval_text
    text = "# Add divide\n\n## Goal\nDo it.\n\n1. Tests\n2. Code\n"
    result = approval_text(text, str(tmp_path / "p.md"), 2, "cli")
    assert "\n" not in result and len(result) < 300
    assert result.startswith("Plan rev 2 (p.md): Add divide.") and "deny and run /planmode show" in result


def test_u1_classic_cli_submit_uses_one_line_prompt(plugin, session_env, tmp_path):
    session_env.clear()
    session_env.update({"HERMES_SESSION_SOURCE": "cli", "TERMINAL_CWD": str(tmp_path)})
    assert "Plan mode is on" in plugin.command("on cli")
    path = tmp_path / ".hermes" / "plans" / "plan.md"
    assert plugin.pre_tool_call("write_file", {"path": str(path), "content": "#"}) is None
    path.write_text("# CLI plan\n\n1. One\n2. Two\n", encoding="utf-8")
    directive = plugin.pre_tool_call("plan_mode", {"action": "submit"}, tool_call_id="c1")
    assert directive["action"] == "approve" and "\n" not in directive["message"]
    assert "CLI plan" in directive["message"]


def test_u1_title_drops_a_leading_plan_label(tmp_path):
    from plan_mode.approval import approval_text
    result = approval_text("# Plan: Add power\n\n1. Do it\n", str(tmp_path / "p.md"), 1, "cli")
    assert result.startswith("Plan rev 1 (p.md): Add power.")
    assert approval_text("# Plan: Add power\n", str(tmp_path / "p.md"), 1, "telegram").startswith("Plan rev 1: Add power")


# U2 review fixes: the executing phase ends on every path and reaches only the chat it belongs to.
def test_u2r_gateway_unbound_reset_ends_execution(plugin, session_env, executing_plan):
    plugin.pre_llm_call(session_id="s1", platform="telegram")  # records the session id while executing
    session_env["HERMES_SESSION_KEY"] = ""
    session_env["HERMES_SESSION_PLATFORM"] = "telegram"
    plugin.on_session_reset(platform="telegram", old_session_id="s1", new_session_id="s2")
    session_env["HERMES_SESSION_KEY"] = "unit-session"
    session_env.pop("HERMES_SESSION_PLATFORM")
    assert plugin.pre_llm_call(session_id="s2", platform="telegram") is None
    assert plugin.transform_llm_output("hello in the new chat", platform="telegram") is None
    assert plugin.ctx.state.get("executing-index", []) == []


def _tui_env(session_env, bound):
    session_env.update({"HERMES_SESSION_KEY": "tui-key", "HERMES_SESSION_SOURCE": "tui",
                        "HERMES_UI_SESSION_ID": "tab-1" if bound else ""})


def _tui_approved(plugin, session_env, tmp_path):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    _tui_env(session_env, True)
    assert "Plan mode is ON" in plugin.pre_llm_call(user_message=_BUILTIN_PROMPT)["context"]
    path = tmp_path / ".hermes" / "plans" / "p.md"
    args = {"path": str(path), "content": "# P\n1. a\n"}
    ids = {"session_id": "s1", "tool_call_id": "w1"}
    assert plugin.pre_tool_call("write_file", args, **ids) is None
    path.write_text(args["content"], encoding="utf-8")
    plugin.post_tool_call("write_file", args, status="ok", **ids)
    directive = _submit(plugin)
    _decision(plugin, directive)
    assert _submit_result(plugin)["approved"]


@pytest.mark.parametrize("command", ["done", "off"])
def test_u2r_tui_done_and_off_reach_the_hook_copy(plugin, session_env, tmp_path, command):
    _tui_approved(plugin, session_env, tmp_path)
    _tui_env(session_env, False)  # TUI plugin commands bind only the session key
    plugin.command(command)
    _tui_env(session_env, True)
    assert plugin.pre_llm_call() is None


def test_u2r_tui_status_follows_todo_completion(plugin, session_env, tmp_path):
    _tui_approved(plugin, session_env, tmp_path)
    plugin.post_tool_call("todo_list", {"todos": []}, status="ok",
                          result=json.dumps({"todos": [{"status": "completed"}]}))
    assert plugin.pre_llm_call() is None
    _tui_env(session_env, False)
    assert "Phase: off" in plugin.command("status")


def test_u2r_subagent_turns_get_no_footer_note_or_activation(plugin, session_env, executing_plan):
    assert plugin.transform_llm_output("child summary", platform="subagent") is None
    assert plugin.pre_llm_call(platform="subagent", user_message="do step 2") is None
    plugin.command("done")
    assert plugin.pre_llm_call(platform="subagent", user_message="Goal:\n" + _BUILTIN_PROMPT) is None
    assert not plugin._load_state("sk:unit-session").get("active")


def test_u2r_desktop_tab_resumed_from_chat_gets_no_footer(plugin, session_env, submitted_plan):
    _tui_env(session_env, True)
    plugin.pre_llm_call(user_message=_BUILTIN_PROMPT)
    assert plugin.transform_llm_output("desktop reply", platform="telegram") is None


def test_u2r_todo_read_does_not_end_execution(plugin, session_env, executing_plan):
    old = {"todos": [{"id": "1", "content": "old", "status": "completed"}]}
    plugin.post_tool_call("todo_list", {}, status="ok", result=json.dumps(old))
    assert plugin._load_state("sk:unit-session")["phase"] == "executing"


# Codex review R2 fixes.
@pytest.mark.parametrize("heading, title", [
    ("Plan: Add power", "Add power"), ("Plan — Add power", "Add power"), ("Plan-mode docs", "Plan-mode docs"),
    ("Planner fixes", "Planner fixes"), ("Plan: Fix checkout ###", "Fix checkout"), ("Update C#", "Update C#"),
])
def test_r2_title_keeps_compound_words(tmp_path, heading, title):
    from plan_mode.approval import approval_text
    assert approval_text(f"# {heading}\n", str(tmp_path / "p.md"), 1, "cli").startswith(f"Plan rev 1 (p.md): {title}.")


def test_r2_whatsapp_cloud_card_fits_its_body_limit(tmp_path):
    from plan_mode.approval import approval_text
    path = tmp_path / "p.md"
    result = approval_text("# Plan\n\n" + "step\n" * 600, path, 1, "whatsapp_cloud")
    assert len(result) <= 1000 and result.endswith(f"(truncated; full plan: {path})")
    assert len(approval_text("x" * 2000, path, 1, "matrix")) == 2000 + len("Plan rev 1 (p.md) — approve to start implementing, deny to keep planning.\n\n")


@pytest.mark.parametrize("platform", ["msgraph_webhook", "kanban", "tool", "codex", "gateway"])
def test_r2_non_messaging_surfaces_get_no_footer(plugin, submitted_plan, platform):
    assert plugin.transform_llm_output("reply", platform=platform) is None


def test_r2_tui_typed_approve_while_open_clears_flag_on_every_copy(plugin, session_env, tmp_path):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    _tui_env(session_env, True)
    plugin.pre_llm_call(user_message=_BUILTIN_PROMPT)
    path = tmp_path / ".hermes" / "plans" / "p.md"
    args = {"path": str(path), "content": "# P\n1. a\n"}
    ids = {"session_id": "s1", "tool_call_id": "w1"}
    assert plugin.pre_tool_call("write_file", args, **ids) is None
    path.write_text(args["content"], encoding="utf-8")
    plugin.post_tool_call("write_file", args, status="ok", **ids)
    directive = _submit(plugin)
    _tui_env(session_env, False)
    assert "Plan approved" in plugin.command("approve")
    _tui_env(session_env, True)
    _decision(plugin, directive, "deny")
    plugin.post_tool_call("plan_mode", {"action": "submit"}, tool_call_id="submit-1", session_id="s1", status="blocked")
    for key in ("ui:tab-1", "sk:tui-key"):
        state = plugin._load_state(key)
        assert "approved_while_open" not in state and state.get("phase") == "executing", key


# Codex review R3 #1: a reused session-key alias belongs to the tab that claimed it last.
def _r3_start(plugin, env, tmp, tab, key, sid, name):
    env.update(HERMES_SESSION_KEY=key, HERMES_SESSION_SOURCE="tui", HERMES_UI_SESSION_ID="", TERMINAL_CWD=str(tmp))
    assert "Plan mode is on" in plugin.command("on " + name)
    env["HERMES_UI_SESSION_ID"] = tab
    assert "Plan mode is ON" in plugin.pre_llm_call(session_id=sid)["context"]
    path = tmp / ".hermes/plans" / (name + ".md")
    args = {"path": str(path), "content": "# " + name + "\n1. implement\n"}
    ids = {"session_id": sid, "tool_call_id": name}
    assert plugin.pre_tool_call("write_file", args, **ids) is None
    path.write_text(args["content"])
    plugin.post_tool_call("write_file", args, status="ok", **ids)
    env["HERMES_UI_SESSION_ID"] = ""
    assert "Plan approved" in plugin.command("approve")
    env["HERMES_UI_SESSION_ID"] = tab
    assert str(path) in plugin.pre_llm_call(session_id=sid)["context"]
    return str(path)




def test_r3_reused_alias_overwrites_other_execution(plugin, session_env, tmp_path):
    a = _r3_start(plugin, session_env, tmp_path, "tab-a", "old-a", "sid-a", "A")
    session_env["HERMES_SESSION_KEY"] = "new-a"
    plugin.pre_llm_call(session_id="new-sid-a")
    bb = _r3_start(plugin, session_env, tmp_path, "tab-b", "old-a", "sid-b", "B")
    assert plugin._load_state("sk:old-a")["approved_path"] == bb
    session_env.update(HERMES_SESSION_KEY="new-a", HERMES_UI_SESSION_ID="tab-a")
    plugin.pre_llm_call(session_id="new-sid-a")
    assert plugin._load_state("sk:old-a")["approved_path"] == bb, plugin._load_state("sk:old-a")


def test_r3_finished_nonempty_alias_not_resurrected(plugin, session_env, tmp_path):
    _r3_start(plugin, session_env, tmp_path, "tab-a", "old-a", "sid-a", "A")
    session_env["HERMES_SESSION_KEY"] = "new-a"
    plugin.pre_llm_call(session_id="new-sid-a")
    _r3_start(plugin, session_env, tmp_path, "tab-b", "old-a", "sid-b", "B")
    session_env["HERMES_UI_SESSION_ID"] = ""
    assert "executing plan is done" in plugin.command("done")
    assert plugin._load_state("sk:old-a").get("phase") is None
    session_env.update(HERMES_SESSION_KEY="new-a", HERMES_UI_SESSION_ID="tab-a")
    plugin.pre_llm_call(session_id="new-sid-a")
    assert plugin._load_state("sk:old-a").get("phase") is None



def test_r3_reset_old_family_does_not_clear_reassigned_alias(plugin, session_env, tmp_path):
    _r3_start(plugin, session_env, tmp_path, "tab-a", "old-a", "sid-a", "A")
    session_env["HERMES_SESSION_KEY"] = "new-a"
    plugin.pre_llm_call(session_id="new-sid-a")
    bb = _r3_start(plugin, session_env, tmp_path, "tab-b", "old-a", "sid-b", "B")
    session_env.update(HERMES_SESSION_KEY="", HERMES_UI_SESSION_ID="", HERMES_SESSION_SOURCE="telegram")
    plugin.on_session_reset(platform="telegram", old_session_id="new-sid-a")
    assert plugin._load_state("sk:old-a").get("approved_path") == bb


def test_r3_nonempty_off_copy_is_not_resurrected_with_new_pending_note(plugin, session_env, tmp_path):
    _r3_start(plugin, session_env, tmp_path, "tab-a", "old-a", "sid-a", "A")
    session_env["HERMES_SESSION_KEY"] = "new-a"
    plugin.pre_llm_call(session_id="new-sid-a")
    _r3_start(plugin, session_env, tmp_path, "tab-b", "old-a", "sid-b", "B")
    session_env["HERMES_UI_SESSION_ID"] = ""
    assert "Plan mode is off" in plugin.command("off")
    session_env.update(HERMES_SESSION_KEY="new-a", HERMES_UI_SESSION_ID="tab-a")
    plugin.pre_llm_call(session_id="new-sid-a")
    assert plugin._load_state("sk:old-a").get("phase") is None


# Live TUI check (0.3.2): the Ink card prints the approval text as its title with no line cap, so a full plan pushed
# the choices off-screen. Surfaces without a gateway platform (CLI, TUI, Desktop) get the one-line prompt.
@pytest.mark.parametrize("bound_platform", ["", "desktop", "tui"])
def test_v032_tui_submission_uses_one_line_card_text(plugin, session_env, tmp_path, bound_platform):
    session_env["TERMINAL_CWD"] = str(tmp_path)
    _tui_env(session_env, True)
    if bound_platform:
        session_env["HERMES_SESSION_PLATFORM"] = bound_platform
    plugin.pre_llm_call(user_message=_BUILTIN_PROMPT)
    path = tmp_path / ".hermes" / "plans" / "p.md"
    args = {"path": str(path), "content": "# Big plan\n" + "\n".join(f"{i}. step {i}" for i in range(1, 80))}
    ids = {"session_id": "s1", "tool_call_id": "w1"}
    assert plugin.pre_tool_call("write_file", args, **ids) is None
    path.write_text(args["content"], encoding="utf-8")
    plugin.post_tool_call("write_file", args, status="ok", **ids)
    message = _submit(plugin)["message"]
    assert "\n" not in message and len(message) < 400 and "Plan rev 1" in message


# v0.3.3: the short chat summary lists the plan's steps, not its section headings.
_CORE_TEMPLATE_PLAN = """# Plan: Add greet()

## Goal

Add a greet() helper.

## Current context / assumptions

- Workspace root: /srv/project
- Nothing exists yet.

## Architecture / proposed approach

One function, one test file.

## Step-by-step tasks

### Step 1 — Write the failing test (2 min)

Details.

### Step 2 — Implement greet() (2 min)

Details.

### Step 3: Run the tests

Details.

## Tests / validation

- pytest -q

## Risks, tradeoffs, and open questions

- None.
"""


@pytest.mark.parametrize("platform", ["telegram", "slack", "discord"])
def test_v033_chat_summary_lists_steps_from_the_core_template(tmp_path, platform):
    from plan_mode.approval import approval_text
    result = approval_text(_CORE_TEMPLATE_PLAN, str(tmp_path / "p.md"), 1, platform)
    assert result.splitlines() == [
        "Plan rev 1: Add greet()", "1. Write the failing test (2 min)", "2. Implement greet() (2 min)",
        "3. Run the tests"]
    assert "Goal" not in result and "/srv/project" not in result


def test_v033_chat_summary_uses_the_step_section_list_items(tmp_path):
    from plan_mode.approval import approval_text
    text = "# Plan (v2): Ship it\n\n## Goal\n\n- Ship.\n\n## Steps\n\n1. Build\n2. Test\n\n## Risks\n\n- Late.\n"
    assert approval_text(text, str(tmp_path / "p.md"), 2, "telegram").splitlines() == [
        "Plan rev 2: Ship it", "1. Build", "2. Test"]


def test_v033_chat_summary_falls_back_to_step_headings_then_numbered_items(tmp_path):
    from plan_mode.approval import approval_text
    headings = "# Fix\n\n## Context\n\n- x\n\n## Step 1: Patch\n\n## Step 2: Verify\n"
    assert approval_text(headings, str(tmp_path / "p.md"), 1, "slack").splitlines()[1:] == ["1. Patch", "2. Verify"]
    numbered = "Fix the bug.\n\n- background note\n1. Reproduce\n2. Patch\n"
    assert approval_text(numbered, str(tmp_path / "p.md"), 1, "discord").splitlines()[1:] == [
        "1. Reproduce", "2. Patch"]


def test_v033_chat_summary_skips_meta_headings_without_a_step_section(tmp_path):
    from plan_mode.approval import approval_text
    text = "# Tidy\n\n## Goal\n\n## Rename module\n\n## Update imports\n\n## Risks\n"
    assert approval_text(text, str(tmp_path / "p.md"), 1, "telegram").splitlines()[1:] == [
        "1. Rename module", "2. Update imports"]


def test_v033_chat_summary_is_linear_in_headings():
    import time
    from plan_mode.approval import _steps
    started = time.monotonic()
    assert _steps("# X\n" + "## Steps\n" * 30000 + "## Steps\n1. ship\n") == ["ship"]
    assert time.monotonic() - started < 3


@pytest.mark.parametrize("text,expected", [
    # A "Step N" heading with detail bullets is a step, not a section of steps.
    ("# X\n\n## Step 1: Add API\n\n- route\n- handler\n\n## Step 2: Add tests\n\n- unit\n", ["Add API", "Add tests"]),
    # Only the step section's direct child headings are steps; deeper headings are details.
    ("# X\n\n## Steps\n\n### Add API\n\n#### Files\n\n#### Notes\n\n### Add tests\n", ["Add API", "Add tests"]),
    # A generic heading that holds a numbered list is a container, not a step.
    ("# X\n\n## Proposed changes\n\n1. Patch the parser\n2. Ship it\n", ["Patch the parser", "Ship it"]),
    # A marker with trailing text does not close a fence, so a "## comment" inside stays code.
    ("# X\n\n## Steps\n\n1. Patch\n\n```\n```not-close\n## Comment\n```\n\n2. Ship\n", ["Patch", "Ship"]),
    # A label sub-heading inside the step section is not a step, and its bullets are not steps either.
    ("# X\n\n## Steps\n\n1. Build\n2. Ship\n\n### Tests\n\n- run pytest\n", ["Build", "Ship"]),
    # A "changes" section is a work section, so its bullets are the steps.
    ("# X\n\n## Context\n\n- legacy\n\n## Proposed changes\n\n- Build the API\n- Add tests\n",
     ["Build the API", "Add tests"]),
    # Numbered steps win over another section's bullets; that section shows as its heading.
    ("# X\n\n## Design\n\n- reuse the cache\n\n## Checklist\n\n1. Add the flag\n2. Ship\n",
     ["Design", "Add the flag", "Ship"]),
    # The last-resort bullet list skips label sections too.
    ("# Plan\n- Build\n## Context\n- legacy\n", ["Build"]),
    # Task headings keep their place; the bullets under them are details.
    ("# X\n\n## Add API endpoint\n\n- api/routes.py\n- api/schema.py\n\n## Add tests\n\n- tests/test_api.py\n",
     ["Add API endpoint", "Add tests"]),
    # "Implementation notes" is a label section; the steps come from the real one.
    ("# X\n\n## Implementation notes\n\n- needs the v2 client\n\n## Steps\n\n1. Build\n2. Ship\n", ["Build", "Ship"]),
    # A hash line in indented code is not a heading, so it does not end the section.
    ("# X\n\n## Steps\n\n1. Write config\n\n        ## generated configuration\n\n2. Deploy\n", ["Write config", "Deploy"]),
    # A task heading that merely contains a work word is a task, not a work section.
    ("# X\n\n## Apply changes to parser\n\n- parser.py\n\n## Run tests\n\n- tests/test_parser.py\n",
     ["Apply changes to parser", "Run tests"]),
    # "Test plan" is a label section, not the approach.
    ("# X\n\n## Add API\n\n## Deploy API\n\n## Test plan\n\n- Run pytest\n", ["Add API", "Deploy API"]),
    # A label-suffixed section and its numbered notes stay out of the fallback.
    ("# X\n\n## Implementation notes\n\n1. needs the v2 client\n\n## Add API\n\n## Deploy API\n",
     ["Add API", "Deploy API"]),
    # A task heading that ends in a label word is still a task.
    ("# X\n\n## Add API\n\n## Write release notes\n\n## Deploy\n", ["Add API", "Write release notes", "Deploy"]),
    # A "Step N" prefix needs a boundary after the number, so "Phase 2FA rollout" is not cut.
    ("# X\n\n## Phase 2FA rollout\n\n## Step 1Password integration\n",
     ["Phase 2FA rollout", "Step 1Password integration"]),
    # A literal fence marker in indented code does not open a fence.
    ("# X\n\n## Steps\n\n1. Build\n\n        ```\n\n2. Ship\n", ["Build", "Ship"]),
    # A document title that reads like a label does not hide the sections under it.
    ("# Context\n\n## Steps\n\n1. Build\n2. Ship\n", ["Build", "Ship"]),
    # A label suffix counts only from the start of the heading.
    ("# X\n\n## Add API\n\n## Write implementation notes\n", ["Add API", "Write implementation notes"]),
    # Validation/rollback steps are labels; the implementation steps are the work.
    ("# X\n\n## Validation steps\n\n- run pytest\n\n## Implementation steps\n\n1. Build\n2. Ship\n", ["Build", "Ship"]),
    # A detail section under a "Step N" heading does not replace the step headings.
    ("# X\n\n## Step 1: Add API\n\n### Changes\n\n- api.py\n\n## Step 2: Add tests\n", ["Add API", "Add tests"]),
    # A dotted step number is removed whole.
    ("# X\n\n## Step 1.1: Build API\n\n## Step 1.2: Add tests\n", ["Build API", "Add tests"]),
    # Numbered items under a label heading are not steps.
    ("# X\n\n## Deploy production\n\n## Risks\n\n1. Downtime\n2. Data loss\n", ["Deploy production"]),
    # A lone "Proposed Approach" section supplies the steps; earlier context bullets do not.
    ("# X\n\n## Context\n\n- legacy parser\n\n## Proposed Approach\n\n- Patch it\n- Ship it\n", ["Patch it", "Ship it"]),
    # A leading issue reference keeps its hash.
    ("# X\n\n## Steps\n\n1. #123 Fix the parser\n2. Ship\n", ["#123 Fix the parser", "Ship"]),
    # A literal trailing hash is part of the title.
    ("# X\n\n## Tasks\n\n### Update C#\n\n### Update F#\n", ["Update C#", "Update F#"]),
    # Only label headings are meta; a task that starts with "Test" is kept.
    ("# X\n\n## Implement endpoint\n\n## Test endpoint\n\n## Deploy endpoint\n",
     ["Implement endpoint", "Test endpoint", "Deploy endpoint"]),
    # A heading-like line inside fenced code does not end the section.
    ("# X\n\n## Steps\n\n1. Write config\n\n```sh\n## generated configuration\n```\n\n2. Deploy\n",
     ["Write config", "Deploy"]),
])
def test_v033_chat_summary_edge_cases(tmp_path, text, expected):
    from plan_mode.approval import approval_text
    lines = approval_text(text, str(tmp_path / "p.md"), 1, "telegram").splitlines()[1:]
    assert lines == [f"{index}. {step}" for index, step in enumerate(expected, 1)]


# 0.3.4: only the plugin-issued clarify question's tool result can approve.
@pytest.mark.parametrize("entry, expected", [
    (None, True),
    ({"choice": None, "cancelled": False, "presented": False}, True),
    ({"choice": "deny", "cancelled": False, "presented": False}, False),
    ({"choice": "once", "cancelled": False, "presented": False}, False),
    ({"choice": None, "cancelled": True, "presented": False}, False),
    ({"choice": None, "cancelled": False, "presented": True}, False),
    ([], False),
])
def test_v034_gate_bypassed(entry, expected):
    from plan_mode.approval import gate_bypassed
    assert gate_bypassed(entry) is expected


@pytest.fixture
def clarify_plan(plugin, submitted_plan):
    _submit(plugin)
    result = _submit_result(plugin)
    block = plugin._load_state("sk:unit-session")["submission"]["clarify"]
    assert result["clarify"] == {"question": block["question"], "choices": block["choices"]}
    show_plan(plugin, plugin._load_state("sk:unit-session")["submission"]["path"])
    return block


def _clarify_args(block, older=False):
    question = {"question": block["question"], "choices": block["choices"], "multi_select": False}
    return question if older else {"questions": [question]}


def _clarify_result(block, answer, **extra):
    return json.dumps({"responses": [{"question": block["question"],
                       "choices_offered": block["choices"], "user_response": answer, **extra}]})


def _ask_clarify(plugin, block, call_id="clarify-1", **kwargs):
    return plugin.pre_tool_call("clarify", _clarify_args(block, **kwargs), tool_call_id=call_id)


def _answer_clarify(plugin, block, answer, call_id="clarify-1", **kwargs):
    plugin.post_tool_call("clarify", tool_call_id=call_id, status="ok",
                          result=_clarify_result(block, answer, **kwargs))


def test_v034_issued_question_status_and_turn_note(plugin, clarify_plan):
    block = clarify_plan
    assert re.fullmatch(r"[a-f0-9]{8}", block["nonce"])
    assert block["question"] == f"Approve plan rev 1 (plan.md) and start implementing it? [plan-mode {block['nonce']}]"
    assert block["choices"] == ["Approve plan rev 1", "Keep planning"]
    assert block["tool_call_id"] == ""
    assert block["activation_id"] == plugin._load_state("sk:unit-session")["activation_id"]
    assert "awaiting approval (rev 1, asked in chat)" in plugin.command("status")
    note = plugin.pre_llm_call()["context"].splitlines()[-1]
    assert note == (f"Plan rev 1 awaits approval: ask with clarify using exactly question={block['question']}, "
                    f"choices={block['choices']}, or the user can run /planmode approve. On a turn the user did not "
                    "write (a notice, a wake or another agent's message), do not ask again: wait for the user.")
    assert len(note) < 400



def test_v034_issued_instruction_carries_the_todo_hint(plugin, submitted_plan):
    # The gate path tells the model to mirror the plan into todo_list on approval; the clarify path must too, or the
    # executing phase never sees a finished checklist (found live in the E2E campaign, H-off T1).
    _submit(plugin)
    message = _submit_result(plugin)["message"]
    assert "todo_list" in message and "implement the plan in this turn" in message

@pytest.mark.parametrize("older", [False, True])
@pytest.mark.parametrize("suffix", ["", " (Recommended)"])
def test_v034_clarify_approves_same_turn(plugin, clarify_plan, older, suffix):
    block = clarify_plan
    args = _clarify_args(block, older)
    item = args if older else args["questions"][0]
    item["choices"] = [" " + choice + " " for choice in block["choices"]]
    assert plugin.pre_tool_call("clarify", args, tool_call_id="clarify-1") is None
    _answer_clarify(plugin, block, "  " + block["choices"][0] + suffix + "  ", status="answered")
    state = plugin._load_state("sk:unit-session")
    assert not state["active"] and state["phase"] == "executing"
    assert state["approved_revision"] == 1 and state["approved_at"]
    assert state["approved_path"] == state["submission"]["path"]
    assert state["submission"]["status"] == "approved"
    assert state["submission"]["approved_via"] == "clarify"
    assert "clarify" not in state["submission"] and state["pending_note"] == ""
    assert not {"activation_id", "entered_by", "agent_activation_id"} & state.keys()
    assert plugin.pre_tool_call("terminal", {}) is None
    assert plugin.ctx.injected == []  # the current tool turn continues


def test_v034_args_forgery_does_not_approve(plugin, clarify_plan):
    block = clarify_plan
    args = _clarify_args(block)
    args["user_response"] = block["choices"][0]
    assert plugin.pre_tool_call("clarify", args, tool_call_id="clarify-1") is None
    plugin.post_tool_call("clarify", args, tool_call_id="clarify-1", status="ok",
                         result=_clarify_result(block, "Keep planning"))
    state = plugin._load_state("sk:unit-session")
    assert state["active"] and state["submission"]["status"] == "rejected"
    assert "clarify" not in state["submission"]
    assert state["pending_note"] == plugin._rejection_note(1)


def test_v034_stale_nonce_cannot_approve_new_revision(plugin, clarify_plan):
    old = dict(clarify_plan)
    assert _ask_clarify(plugin, old) is None
    _submit(plugin, call_id="submit-2")
    _submit_result(plugin)
    current = plugin._load_state("sk:unit-session")["submission"]["clarify"]
    assert current["nonce"] != old["nonce"] and current["question"] != old["question"]
    _answer_clarify(plugin, old, old["choices"][0])
    assert plugin._load_state("sk:unit-session")["submission"]["status"] == "awaiting"
    assert _ask_clarify(plugin, current, call_id="clarify-2") is None
    _answer_clarify(plugin, old, old["choices"][0], call_id="clarify-2")
    state = plugin._load_state("sk:unit-session")
    assert state["active"] and state["submission"]["status"] == "awaiting"
    assert state["submission"]["clarify"]["tool_call_id"] == ""


def test_v034_edited_plan_is_stale(plugin, clarify_plan, submitted_plan):
    assert _ask_clarify(plugin, clarify_plan) is None
    submitted_plan.write_text("# Edited")
    _answer_clarify(plugin, clarify_plan, clarify_plan["choices"][0])
    state = plugin._load_state("sk:unit-session")
    assert state["active"] and state["submission"]["status"] == "stale"
    assert state["pending_note"] == plugin._stale_note(1)
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"


@pytest.mark.parametrize("bad", ["two", "extra", "multi", "reordered", "text", "bare", "nonstring", "missing-id"])
def test_v034_wrong_tagged_shape_blocked_and_untracked(plugin, clarify_plan, bad):
    block = clarify_plan
    args = _clarify_args(block)
    question = args["questions"][0]
    if bad == "two":
        args["questions"].append({"question": "Other?"})
    elif bad == "extra":
        question["choices"] = block["choices"] + ["Other"]
    elif bad == "multi":
        question["multi_select"] = True
    elif bad == "reordered":
        question["choices"] = block["choices"][::-1]
    elif bad == "text":
        question["question"] += " Changed"
    elif bad == "bare":
        args["questions"] = [block["question"]]
    elif bad == "nonstring":
        question["choices"] = [42, "Keep planning"]
    call_id = "" if bad == "missing-id" else "bad-call"
    response = plugin.pre_tool_call("clarify", args, tool_call_id=call_id)
    assert response["action"] == "block" and block["question"] in response["message"]
    _answer_clarify(plugin, block, block["choices"][0], call_id=call_id)
    state = plugin._load_state("sk:unit-session")
    assert state["active"] and state["submission"]["status"] == "awaiting"
    assert state["submission"]["clarify"]["tool_call_id"] == ""


@pytest.mark.parametrize("args", [{"questions": ["Ordinary question?"]}, {"question": "Ordinary question?"}])
def test_v034_untracked_clarify_does_not_change_state(plugin, clarify_plan, args):
    assert plugin.pre_tool_call("clarify", args, tool_call_id="untracked") is None
    _answer_clarify(plugin, clarify_plan, clarify_plan["choices"][0], call_id="untracked")
    state = plugin._load_state("sk:unit-session")
    assert state["active"] and state["submission"]["status"] == "awaiting"
    assert state["submission"]["clarify"]["tool_call_id"] == ""


def test_v034_parallel_clarify_blocked(plugin, clarify_plan):
    assert _ask_clarify(plugin, clarify_plan) is None
    assert _ask_clarify(plugin, clarify_plan, call_id="clarify-2")["action"] == "block"
    _answer_clarify(plugin, clarify_plan, clarify_plan["choices"][0], call_id="clarify-2")
    assert plugin._load_state("sk:unit-session")["submission"]["status"] == "awaiting"
    assert clarify_plan["tool_call_id"] == "clarify-1"


@pytest.mark.parametrize("kind", ["unanswered", "skipped", "timeout", "error", "malformed", "empty", "list", "choices", "question"])
def test_v034_non_answer_allows_reask(plugin, clarify_plan, kind):
    block = clarify_plan
    assert _ask_clarify(plugin, block) is None
    result = _clarify_result(block, block["choices"][0], status=kind if kind in {"unanswered", "skipped", "timeout"} else "answered")
    if kind == "malformed":
        result = "not json"
    elif kind in {"empty", "list"}:
        result = _clarify_result(block, "" if kind == "empty" else [block["choices"][0]])
    elif kind in {"choices", "question"}:
        value = json.loads(result)
        value["responses"][0]["choices_offered" if kind == "choices" else "question"] = [] if kind == "choices" else "Wrong question"
        result = json.dumps(value)
    plugin.post_tool_call("clarify", tool_call_id="clarify-1", status="error" if kind == "error" else "ok", result=result)
    state = plugin._load_state("sk:unit-session")
    assert state["active"] and state["submission"]["status"] == "awaiting"
    assert block["tool_call_id"] == ""
    assert _ask_clarify(plugin, block, call_id="clarify-2") is None
    _answer_clarify(plugin, block, block["choices"][0], call_id="clarify-2")
    assert not plugin._load_state("sk:unit-session")["active"]


@pytest.mark.parametrize("shape", ["single", "list", "responses"])
def test_v034_older_result_without_status(plugin, clarify_plan, shape):
    block = clarify_plan
    assert _ask_clarify(plugin, block, older=True) is None
    response = {"question": block["question"], "user_response": block["choices"][0]}
    value = response if shape == "single" else [response] if shape == "list" else {"responses": [response]}
    plugin.post_tool_call("clarify", tool_call_id="clarify-1", status="ok", result=json.dumps(value))
    assert plugin._load_state("sk:unit-session")["submission"]["status"] == "approved"


@pytest.mark.parametrize("answer", ["approve plan rev 1", "Make it smaller", "x" * 300])
def test_v034_free_text_is_bounded_feedback(plugin, clarify_plan, answer):
    assert _ask_clarify(plugin, clarify_plan) is None
    _answer_clarify(plugin, clarify_plan, "  " + answer + "  ")
    state = plugin._load_state("sk:unit-session")
    assert state["active"] and state["submission"]["status"] == "rejected"
    assert state["pending_note"] == plugin._rejection_note(1) + f' Feedback: "{answer[:280]}"'
    assert "clarify" not in state["submission"]


@pytest.mark.parametrize("decision", ["deny", "cancel", "presented"])
def test_v034_non_bypassed_gate_never_issues_clarify(plugin, submitted_plan, decision):
    directive = _submit(plugin)
    if decision == "deny":
        _decision(plugin, directive, "deny")
    elif decision == "cancel":
        _decision(plugin, directive, cancelled=True)
    else:
        plugin._ledger.record_presented(pattern_key="plugin_rule:" + directive["rule_key"])
    result = _submit_result(plugin)
    assert "clarify" not in result
    assert "clarify" not in plugin._load_state("sk:unit-session")["submission"]
    assert plugin.pre_tool_call("terminal", {})["action"] == "block"


@pytest.mark.parametrize("changed", ["inactive", "activation", "status", "missing-file"])
def test_v034_approval_rechecks_state_and_fails_closed(plugin, clarify_plan, submitted_plan, changed):
    assert _ask_clarify(plugin, clarify_plan) is None
    state = plugin._load_state("sk:unit-session")
    if changed == "inactive":
        state["active"] = False
    elif changed == "activation":
        state["activation_id"] = "different"
    elif changed == "status":
        state["submission"]["status"] = "rejected"
    else:
        submitted_plan.unlink()
    plugin._save_state("sk:unit-session", state)
    _answer_clarify(plugin, clarify_plan, clarify_plan["choices"][0])
    state = plugin._load_state("sk:unit-session")
    assert state["submission"]["status"] != "approved" and state.get("phase") != "executing"
    assert state["submission"]["clarify"]["tool_call_id"] == ""


@pytest.mark.parametrize("action", ["approve", "reject", "off", "on", "reset", "finalize"])
def test_v034_commands_and_lifecycle_clear_clarify(plugin, clarify_plan, session_env, action):
    if action == "reset":
        plugin.on_session_reset()
    elif action == "finalize":
        session_env["HERMES_SESSION_KEY"] = ""
        state = plugin._load_state("sk:unit-session")
        plugin._save_state(f"cli:{os.getpid()}", state)
        plugin.on_session_finalize(platform="cli")
        assert plugin._load_state(f"cli:{os.getpid()}") == {}
        return
    else:
        plugin.command(action)
    assert "clarify" not in plugin._load_state("sk:unit-session").get("submission", {})


@pytest.mark.parametrize("value", ["bad", "null", "[]", '{"responses": 42}', '{"question": "Q", "user_response": 1}'])
def test_v034_clarify_answer_malformed(value):
    from plan_mode.approval import clarify_answer
    assert clarify_answer(value, "Q", ["A", "K"]) is None


def test_v034_clarify_answer_selects_matching_response():
    from plan_mode.approval import clarify_answer
    value = {"responses": [{"question": "Other", "user_response": "A"},
                           {"question": "Q", "choices_offered": ["K", "A"], "user_response": "A"},
                           {"question": "Q", "choices_offered": ["A", "K"], "status": "answered", "user_response": " A "}]}
    assert clarify_answer(json.dumps(value), "Q", ["A", "K"]) == "A"


def test_v034_clarify_transition_updates_linked_ui_command_state(plugin, session_env, tmp_path):
    session_env["HERMES_UI_SESSION_ID"] = "clarify-tab"
    _agent_plan(plugin, session_env, tmp_path)
    _submit(plugin)
    result = _submit_result(plugin)
    block = plugin._load_state("ui:clarify-tab")["submission"]["clarify"]
    assert result["clarify"]["question"] == block["question"]
    show_plan(plugin, plugin._load_state("ui:clarify-tab")["submission"]["path"])
    assert _ask_clarify(plugin, block) is None
    _answer_clarify(plugin, block, block["choices"][0])
    for key in ("ui:clarify-tab", "sk:unit-session"):
        state = plugin._load_state(key)
        assert not state["active"] and state["phase"] == "executing"
        assert state["submission"]["status"] == "approved"
        assert "clarify" not in state["submission"]
    session_env.pop("HERMES_UI_SESSION_ID")
    assert "executing (rev 1:" in plugin.command("status")


# --- 0.3.5: plan style, plan skill and commit policy -------------------------------------------------------------

def _note(plugin, tmp_path, monkeypatch, session_env, **settings):
    from plan_mode import render as render_mod
    monkeypatch.setattr(render_mod, "plan_file_stamp", lambda now=None: "2026-10-05_120000")
    plugin.ctx.settings.update(settings)
    session_env["TERMINAL_CWD"] = str(tmp_path)
    plugin.command("on")
    return plugin.pre_llm_call()["context"]


@pytest.mark.parametrize("plan_profile", ["classic"])
def test_035_compact_style_replaces_the_plan_craft(plugin, session_env, tmp_path, monkeypatch):
    from plan_mode.render import COMPACT_PLAN, NO_COMMITS
    note = _note(plugin, tmp_path, monkeypatch, session_env, plan_style="compact", allow_commits=True)
    plans = tmp_path / ".hermes" / "plans"
    assert (f"2. Write the plan as Markdown to {plans}/2026-10-05_120000-<slug>.md (that timestamp is current; "
            f"do not look up the time). {COMPACT_PLAN}\n") in note
    assert "with numbered steps" not in note and NO_COMMITS not in note


@pytest.mark.parametrize("plan_profile", ["classic"])
def test_035_plan_skill_wins_over_style(plugin, session_env, tmp_path, monkeypatch):
    _fake_skill_loader(monkeypatch, lambda: {})
    note = _note(plugin, tmp_path, monkeypatch, session_env, plan_style="compact", plan_skill="durable-plan-contract")
    assert "2. Load the durable-plan-contract skill with skill_view and write the plan in its format" in note
    assert note.count("Make it compact") == 1 and "If the skill cannot be loaded, use this format instead: Make it compact" in note


@pytest.mark.parametrize("plan_profile", ["classic"])
def test_035_plan_skill_names_the_core_fallback(plugin, session_env, tmp_path, monkeypatch):
    _fake_skill_loader(monkeypatch, lambda: {})
    note = _note(plugin, tmp_path, monkeypatch, session_env, plan_style="core", plan_skill="durable-plan-contract")
    assert "If the skill cannot be loaded, use this format instead: Write it with numbered steps." in note
    assert "Make it compact" not in note


@pytest.mark.parametrize("loader", [lambda: {"inline_shell": True}, None, lambda: 1 / 0])
@pytest.mark.parametrize("plan_profile", ["classic"])
def test_035_plan_skill_falls_back_to_style_when_skill_view_is_blocked(plugin, session_env, tmp_path, monkeypatch, loader):
    from plan_mode.render import COMPACT_PLAN
    _fake_skill_loader(monkeypatch, loader)
    note = _note(plugin, tmp_path, monkeypatch, session_env, plan_skill="durable-plan-contract")
    assert "skill_view" not in note and COMPACT_PLAN in note
    assert plugin.pre_tool_call("skill_view", {"name": "durable-plan-contract"})["action"] == "block"


@pytest.mark.parametrize("bad", ["", "  ", "two words", "x" * 101, "../etc/passwd;rm", 42])
@pytest.mark.parametrize("plan_profile", ["classic"])
def test_035_invalid_plan_skill_is_ignored(plugin, session_env, tmp_path, monkeypatch, bad):
    from plan_mode.render import COMPACT_PLAN
    note = _note(plugin, tmp_path, monkeypatch, session_env, plan_skill=bad)
    assert "skill_view" not in note and COMPACT_PLAN in note


@pytest.mark.parametrize("value", ["fancy", None, 3])
@pytest.mark.parametrize("plan_profile", ["classic"])
def test_035_unknown_style_falls_back_to_the_default(plugin, session_env, tmp_path, monkeypatch, value):
    from plan_mode.render import COMPACT_PLAN
    note = _note(plugin, tmp_path, monkeypatch, session_env, plan_style=value)
    assert COMPACT_PLAN in note and "with numbered steps" not in note


@pytest.mark.parametrize("plan_profile", ["classic"])
def test_035_core_style_keeps_the_numbered_steps_note(plugin, session_env, tmp_path, monkeypatch):
    from plan_mode.render import COMPACT_PLAN
    note = _note(plugin, tmp_path, monkeypatch, session_env, plan_style=" Core ")
    assert "with numbered steps" in note and COMPACT_PLAN not in note


# Round-2 campaign (TEST-PLAN-2): compact plans without commits met every pre-declared bar, so they are the default.
@pytest.mark.parametrize("plan_profile", ["classic"])
def test_035_defaults_are_compact_plans_without_commits(plugin, session_env, tmp_path, monkeypatch):
    from plan_mode.render import COMPACT_PLAN, NO_COMMITS
    note = _note(plugin, tmp_path, monkeypatch, session_env)
    assert f"{COMPACT_PLAN} {NO_COMMITS}\n" in note
    assert plugin_mod._DEFAULT_PLAN_STYLE == "compact" and plugin_mod._DEFAULT_ALLOW_COMMITS is False


@pytest.mark.parametrize("value", ["maybe", 3, 0, [], {"x": 1}])
@pytest.mark.parametrize("plan_profile", ["classic"])
def test_035_unrecognised_allow_commits_keeps_commits_off(plugin, session_env, tmp_path, monkeypatch, value):
    from plan_mode.render import NO_COMMITS
    note = _note(plugin, tmp_path, monkeypatch, session_env, allow_commits=value)
    assert NO_COMMITS in note


@pytest.mark.parametrize("value", [False, "false", "off", "no", "0", " Off "])
@pytest.mark.parametrize("plan_profile", ["classic"])
def test_035_commits_off_reaches_every_execution_message(plugin, session_env, tmp_path, monkeypatch, submitted_plan, value):
    from plan_mode.render import NO_COMMITS
    plugin.ctx.settings["allow_commits"] = value
    assert NO_COMMITS in plugin.pre_llm_call()["context"]
    directive = _submit(plugin)
    _decision(plugin, directive)
    result = _submit_result(plugin)
    assert result["approved"] and result["message"].endswith(NO_COMMITS)
    assert plugin.pre_llm_call()["context"].endswith(NO_COMMITS)


@pytest.mark.parametrize("value", [True, "true", "yes", "on", "1", " True "])
@pytest.mark.parametrize("plan_profile", ["classic"])
def test_035_commits_allowed_keeps_the_043_text(plugin, session_env, submitted_plan, value):
    from plan_mode.render import NO_COMMITS
    plugin.ctx.settings["allow_commits"] = value
    assert NO_COMMITS not in plugin.pre_llm_call()["context"]
    directive = _submit(plugin)
    _decision(plugin, directive)
    assert NO_COMMITS not in _submit_result(plugin)["message"]


@pytest.mark.parametrize("plan_profile", ["classic"])
def test_035_commits_off_on_typed_approve_and_inject(plugin, submitted_plan):
    from plan_mode.render import NO_COMMITS
    plugin.ctx.settings["allow_commits"] = False
    plugin.command("approve")
    assert plugin._load_state("sk:unit-session")["pending_note"].endswith(NO_COMMITS)
    assert plugin._start_implementation(str(submitted_plan))
    assert plugin.ctx.injected and all(content.endswith(NO_COMMITS) for content, _ in plugin.ctx.injected)


@pytest.mark.parametrize("plan_profile", ["classic"])
def test_035_commits_off_on_the_clarify_fallback(plugin, submitted_plan):
    from plan_mode.render import NO_COMMITS
    plugin.ctx.settings["allow_commits"] = False
    _submit(plugin)
    result = _submit_result(plugin)
    assert "clarify" in result and NO_COMMITS in result["message"]


# Codex review of 0.3.5 (probe 6): every approval-to-implementation path carries NO_COMMITS when commits are off.
@pytest.mark.parametrize("plan_profile", ["classic"])
def test_035_commits_off_open_card_typed_approve_result(plugin, submitted_plan):
    from plan_mode.render import NO_COMMITS
    plugin.ctx.settings["allow_commits"] = False
    directive = _submit(plugin)
    assert "Plan approved" in plugin.command("approve")
    _decision(plugin, directive)
    result = _submit_result(plugin)
    assert result["approved"] is True and result["message"].endswith(NO_COMMITS)


@pytest.mark.parametrize("card", ["deny", "timeout"])
@pytest.mark.parametrize("plan_profile", ["classic"])
def test_035_commits_off_open_card_blocked_continuation(plugin, submitted_plan, card):
    from plan_mode.render import NO_COMMITS
    plugin.ctx.settings["allow_commits"] = False
    directive = _submit(plugin)
    plugin.command("approve")
    if card == "deny":
        _decision(plugin, directive, "deny")
    plugin.post_tool_call("plan_mode", {"action": "submit"}, tool_call_id="submit-1", session_id="s1", status="blocked")
    assert plugin.ctx.injected and all(content.endswith(NO_COMMITS) for content, _ in plugin.ctx.injected)
    assert plugin._load_state("sk:unit-session")["pending_note"].endswith(NO_COMMITS)


@pytest.mark.parametrize("plan_profile", ["classic"])
def test_035_commits_off_clarify_approval_then_pointer(plugin, submitted_plan):
    from plan_mode.render import NO_COMMITS
    plugin.ctx.settings["allow_commits"] = False
    _submit(plugin)
    result = _submit_result(plugin)
    assert NO_COMMITS in result["message"]
    block = plugin._load_state("sk:unit-session")["submission"]["clarify"]
    show_plan(plugin, plugin._load_state("sk:unit-session")["submission"]["path"])
    assert plugin.pre_tool_call("clarify", _clarify_args(block), tool_call_id="clarify-1") is None
    _answer_clarify(plugin, block, block["choices"][0], status="answered")
    assert plugin._load_state("sk:unit-session")["phase"] == "executing"
    assert plugin.pre_llm_call()["context"].endswith(NO_COMMITS)


# 0.3.5: compact plans name exact files and functions, so the chat summary must keep identifiers intact.
@pytest.mark.parametrize("text, expected", [
    ("Add `register_channel` and test_import_rows", "Add register_channel and test_import_rows"),
    ("Edit __init__.py and `__init__.py` and _tests_", "Edit __init__.py and __init__.py and _tests_"),
    ("## Step 1: **Create** `ledger/csvio.py`", "Step 1: Create ledger/csvio.py"),
    ("**bold** *it* ~~gone~~ ***both***", "bold it gone both"),
    ("[docs](https://example.invalid) and ![img](x.png)", "docs and img"),
    ('Read [API docs](https://example.invalid/api "API reference")', "Read API docs"),
    ("See [setup](https://example.invalid/setup(v2)) first", "See setup first"),
    ("[![status](badge.svg)](https://example.invalid) ok", "status ok"),
])
def test_035_summary_keeps_identifier_underscores(text, expected):
    from plan_mode.approval import _plain
    assert _plain(text) == expected
    assert _plain(_plain(text)) == expected  # summaries clean step text twice


def test_035_summary_cleaning_is_linear_on_malformed_markdown():
    import time
    from plan_mode.approval import _plain
    for line in (("*a " * 33334)[:100000], ("_a " * 33334)[:100000], "`" * 100000, "~" * 100000, "[" * 100000,
                 "[a](" * 25000, "[a](x" * 20000, "[a](" + "(x)" * 33000, "[a](" + "(" * 99996, "[a](" + "x " * 49998):
        start = time.perf_counter()
        _plain(line)
        assert time.perf_counter() - start < 0.5


def test_035_telegram_summary_lists_snake_case_steps():
    from plan_mode.approval import approval_text
    plan = ("# Notify channel registry\n\n## Steps\n1. Add `notify/channels.py` with `register_channel`.\n"
            "2. Export it from `notify/__init__.py`.\n3. Export `__all__` and `snake_case`.\n")
    text = approval_text(plan, "/p/plan.md", 1, "telegram")
    assert "1. Add notify/channels.py with register_channel." in text
    assert "2. Export it from notify/__init__.py." in text
    assert "3. Export __all__ and snake_case." in text


def test_035_compact_plan_summary_lists_steps_not_changes():
    from plan_mode.approval import approval_text
    plan = ("# Notify registry\n\n## Goal\nRegistry.\n\n## Changes\n- `notify/channels.py`: new channel classes.\n"
            "- `notify/core.py`: dispatch through the registry.\n\n## Steps\n1. Add channel classes. Check: tests.\n"
            "2. Route send through the registry. Check: tests.\n\n## Validation\n- `pytest -q`\n")
    text = approval_text(plan, "/p/plan.md", 1, "telegram")
    assert "1. Add channel classes. Check: tests." in text and "notify/channels.py" not in text
    only_changes = plan.split("## Steps")[0]
    assert "1. notify/channels.py: new channel classes." in approval_text(only_changes, "/p/plan.md", 1, "telegram")


@pytest.mark.parametrize("plan_profile", ["classic"])
def test_035_agent_activation_result_carries_the_planning_note(plugin, session_env, tmp_path):
    from plan_mode.render import COMPACT_PLAN, NO_COMMITS
    session_env["TERMINAL_CWD"] = str(tmp_path)
    result = json.loads(plugin.tool({"action": "on", "reason": "refactor"}))["message"]
    assert COMPACT_PLAN in result and NO_COMMITS in result and "You entered plan mode yourself" in result
    plugin.command("off")
    assert COMPACT_PLAN not in plugin.command("on refactor")  # the user's command reply stays short


def test_035_nested_changes_groups_do_not_outrank_steps():
    from plan_mode.approval import _steps
    changes = ("## Changes\n### Parser implementation\n- src/parser.py: include the token position.\n"
               "### CLI implementation\n- src/cli.py: print the error and exit 2.\n")
    steps = "## Steps\n1. Add token positions. Check: parser tests.\n2. Handle errors in the CLI. Check: CLI tests.\n"
    plan = "# Parser errors\n## Goal\nReport errors.\n" + changes + steps + "## Validation\n- pytest -q\n"
    assert _steps(plan) == ["Add token positions. Check: parser tests.", "Handle errors in the CLI. Check: CLI tests."]
    assert _steps("# Parser errors\n" + changes) == ["Parser implementation", "CLI implementation"]



@pytest.mark.parametrize("title, changes_heading", [
    ("# Parser changes", "## Changes"), ("# Changes", "## Changes"), ("# Parser errors", "## Changes per file"),
    ("# Parser errors", "## File changes"),
])
def test_035_changes_titles_and_decorated_headings_keep_the_steps(title, changes_heading):
    from plan_mode.approval import _steps
    changes = (f"{changes_heading}\n### Parser implementation\n- src/parser.py: include token position.\n"
               "### CLI implementation\n- src/cli.py: exit 2.\n")
    for steps in ("## Steps\n1. Add token positions.\n2. Handle CLI errors.\n",
                  "## Steps\n- Add token positions.\n- Handle CLI errors.\n",
                  "## Step-by-step tasks\n- Add token positions.\n- Handle CLI errors.\n"):
        plan = f"{title}\n## Goal\nBetter errors.\n" + changes + steps + "## Validation\n- pytest\n"
        assert _steps(plan) == ["Add token positions.", "Handle CLI errors."], (title, changes_heading, steps)
    assert _steps(f"{title}\n## Goal\nBetter errors.\n## Steps\n- Add token positions.\n- Handle CLI errors.\n") == [
        "Add token positions.", "Handle CLI errors."]



@pytest.mark.parametrize("outer", ["## Apply changes to parser", "## API changes and rollout", "## Changes per file"])
@pytest.mark.parametrize("inner", ["### Implementation steps\n- Add token positions.\n- Handle CLI errors.\n",
                                   "### Implementation steps\n#### Add token positions.\n#### Handle CLI errors.\n"])
def test_035_work_nested_under_a_changes_heading_still_counts_without_steps(outer, inner):
    from plan_mode.approval import _steps
    plan = f"# Parser error handling\n## Goal\nBetter errors.\n{outer}\n{inner}## Validation\n- pytest\n"
    assert _steps(plan) == ["Add token positions.", "Handle CLI errors."]
