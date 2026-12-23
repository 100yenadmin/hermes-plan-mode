from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import importlib
import inspect
import json
import os
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace
from types import ModuleType

import pytest

from test_plan_mode import plan_profile



REPO_ROOT = Path(__file__).resolve().parents[1]


def _directive_lean_loaded(monkeypatch, home: Path) -> None:
    """conftest.directive_lean for the plugin copy the real manager loaded (its own module, not plan_mode.plugin)."""
    target = (home / "plugins" / "plan-mode" / "plan_mode" / "plugin.py").resolve()
    loaded = [m for m in list(sys.modules.values())
              if getattr(m, "__file__", None) and Path(m.__file__).resolve() == target]
    assert loaded, "the real manager did not load the plugin copy"
    for module in loaded:
        monkeypatch.setattr(module, "LEAN_LEVERS", module.LEAN_LEVERS - {"approval_card"})


def _copy_plugin(destination: Path) -> None:
    shutil.copytree(
        REPO_ROOT,
        destination,
        ignore=shutil.ignore_patterns(".git", ".pytest_cache", ".lane-evidence", ".lane-local", "__pycache__", "*.pyc"),
    )


def _plugin_command_dispatch_source() -> str:
    """Source of the gateway's plugin-command dispatch; Hermes 0.22+ moved the handler call into a helper."""
    from gateway.run_inbound import GatewayInboundMixin

    names = ("_hm_dispatch_quick_and_plugin_commands", "_hm_run_plugin_handler")
    return "".join(inspect.getsource(getattr(GatewayInboundMixin, name))
                   for name in names if hasattr(GatewayInboundMixin, name))


def _gateway_binds_plugin_commands() -> bool:
    """Feature gate for NousResearch/hermes-agent 5943347a2a (after v2026.9.21)."""
    return "_session_env_scope" in _plugin_command_dispatch_source()


def _tui_runner_definition_module() -> ModuleType:
    """The module that defines the TUI runner, found without importing ``tui_gateway.server``.

    Importing the server loads the HERMES_HOME it sees at that moment (its ``.env`` included), so the feature gates,
    which run before a test sets its temporary home, must not trigger that import."""
    from tui_gateway import methods_tools

    if hasattr(methods_tools, "_run_plugin_command"):
        return methods_tools
    return importlib.import_module("tui_gateway.methods_tools_plugin_commands")


def _tui_plugin_command_module() -> ModuleType:
    """Find the TUI runner's namespace before and after the Hermes 0.23.3 split.

    On 0.23.3 this imports ``tui_gateway.server``: call it only after the test has set its temporary HERMES_HOME."""
    from tui_gateway import methods_tools

    if hasattr(methods_tools, "_run_plugin_command"):
        return methods_tools

    # Importing server registers the split plugin-command functions in its globals.
    server = importlib.import_module("tui_gateway.server")
    assert hasattr(server, "_run_plugin_command"), "TUI plugin-command runner was not registered"
    return server


def _tui_binds_plugin_commands() -> bool:
    """Feature gate for NousResearch/hermes-agent 35fdb4608a (after v2026.9.21)."""
    runner = _tui_runner_definition_module()._run_plugin_command
    return "session" in inspect.signature(runner).parameters


def _tui_dispatches_in_session_profile() -> bool:
    """Feature gate for NousResearch/hermes-agent 5d3115dcfc (#133244, in v0.23.3): the TUI runs a plugin
    command in the plugin instance of the session's own profile."""
    return hasattr(_tui_runner_definition_module(), "_dispatch_plugin_in_profile_scope")


def _launch_profile_command(plugins, arg: str, session: dict) -> str:
    """Run the launch profile's /planmode handler for *session* through the TUI runner itself."""
    handler = plugins.get_plugin_command_handler("planmode")
    assert handler is not None
    return _tui_plugin_command_module()._run_plugin_command(handler, arg, session)


def _blocks_terminal(plugins, home: Path, session_key: str, workspace: Path) -> bool:
    """True when the plan-mode instance of *home* blocks a terminal call in *session_key*."""
    from gateway.session_context import clear_session_vars, set_session_vars
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    home_token = set_hermes_home_override(str(home))
    tokens = set_session_vars(source="tui", session_key=session_key, session_id=session_key, cwd=str(workspace))
    try:
        return bool(plugins.get_pre_tool_call_block_message("terminal", {"command": "pwd"}, session_id=session_key))
    finally:
        clear_session_vars(tokens)
        reset_hermes_home_override(home_token)


def test_pinned_upstream_session_seam_is_importable_and_bound_around_commands():
    pytest.importorskip("hermes_cli.plugins")
    if not _gateway_binds_plugin_commands():
        pytest.skip("Hermes build lacks the gateway plugin-command session binding (5943347a2a)")
    from gateway.session_context import get_session_env

    assert callable(get_session_env)
    source = _plugin_command_dispatch_source()
    assert "handler reading get_session_env()" in source
    assert "self._session_env_scope(_plugin_context)" in source


def test_real_cli_like_process_works_after_gateway_run_import(tmp_path, monkeypatch):
    pytest.importorskip("hermes_cli.plugins")
    home = tmp_path / "hermes-home"
    workspace = tmp_path / "workspace"
    empty_bundled = tmp_path / "empty-bundled"
    workspace.mkdir()
    empty_bundled.mkdir()
    _copy_plugin(home / "plugins" / "plan-mode")
    (home / "config.yaml").write_text(
        "plugins:\n  enabled:\n    - plan-mode\n  load_timeout_seconds: 0\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(empty_bundled))
    monkeypatch.setenv("HERMES_ENABLE_PROJECT_PLUGINS", "0")
    monkeypatch.setenv("TERMINAL_CWD", str(workspace))
    for key in (
        "HERMES_SESSION_KEY",
        "HERMES_SESSION_SOURCE",
        "HERMES_SESSION_PLATFORM",
        "HERMES_UI_SESSION_ID",
    ):
        monkeypatch.delenv(key, raising=False)

    importlib.import_module("gateway.run")
    from gateway.session_context import session_context_engaged
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from hermes_cli import plugins

    home_token = set_hermes_home_override(str(home))
    try:
        assert session_context_engaged() is False
        plugins._reset_plugin_managers_for_tests()
        plugins.get_plugin_manager().discover_and_load()
        response = plugins.get_plugin_command_handler("planmode")("on real cli")

        assert "Plan mode is on" in response
        block = plugins.get_pre_tool_call_block_message
        assert block("terminal", {"command": "pwd"})
        assert block("write_file", {"path": str(workspace / "outside.txt"), "content": "x"})
    finally:
        plugins._reset_plugin_managers_for_tests()
        reset_hermes_home_override(home_token)


def test_real_plugin_manager_and_dispatch_guard(tmp_path, monkeypatch):
    pytest.importorskip("hermes_cli.plugins")
    home = tmp_path / "hermes-home"
    plugin_dir = home / "plugins" / "plan-mode"
    workspace = tmp_path / "workspace"
    empty_bundled = tmp_path / "empty-bundled"
    workspace.mkdir()
    empty_bundled.mkdir()
    _copy_plugin(plugin_dir)
    (home / "config.yaml").write_text(
        "plugins:\n  enabled:\n    - plan-mode\n  load_timeout_seconds: 0\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(empty_bundled))
    monkeypatch.setenv("HERMES_ENABLE_PROJECT_PLUGINS", "0")
    monkeypatch.setenv("TERMINAL_CWD", str(workspace))

    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from gateway.session_context import clear_session_vars, set_session_vars
    from hermes_cli import plugins

    home_token = set_hermes_home_override(str(home))
    session_tokens = None
    try:
        plugins._reset_plugin_managers_for_tests()
        manager = plugins.get_plugin_manager()
        manager.discover_and_load()
        assert manager._plugins["plan-mode"].enabled

        handler = plugins.get_plugin_command_handler("planmode")
        assert handler is not None
        session_tokens = set_session_vars(
            platform="telegram",
            source="telegram",
            session_key="integration-key",
            session_id="integration-session",
            cwd=str(workspace),
        )
        response = handler("on integration proof")
        plans_dir = workspace / ".hermes" / "plans"
        assert str(plans_dir) in response

        block = plugins.get_pre_tool_call_block_message
        assert block("terminal", {"command": "pwd"}, session_id="integration-session")
        assert block("execute_code", {"code": "1+1"}, session_id="integration-session")
        assert block("mcp_linear_update_issue", {}, session_id="integration-session")
        assert block("unknown_future_tool", {}, session_id="integration-session")
        assert block(
            "write_file", {"path": str(workspace / "outside.md"), "content": "x"},
            session_id="integration-session",
        )
        assert block("read_file", {"path": str(workspace / "notes.md")}, session_id="integration-session") is None
        assert block(
            "write_file", {"path": str(plans_dir / "plan.md"), "content": "# Plan"},
            session_id="integration-session",
        ) is None

        # Exercise the exact pre-hook entry and ContextVar propagation helper used
        # by Hermes' sequential/concurrent tool executor paths.
        from agent.tool_executor import _pre_tool_block
        from tools.thread_context import propagate_context_to_thread

        agent = SimpleNamespace(
            session_id="integration-session",
            _current_turn_id="turn-1",
            _current_api_request_id="request-1",
        )
        ref = SimpleNamespace(
            name="terminal", args={"command": "pwd"}, task_id="default",
            call_id="call-1", trace=[],
        )
        with ThreadPoolExecutor(max_workers=2) as executor:
            future = executor.submit(
                propagate_context_to_thread(lambda: _pre_tool_block(agent, ref)[0])
            )
            assert "Plan mode is on" in future.result(timeout=10)
    finally:
        if session_tokens is not None:
            clear_session_vars(session_tokens)
        plugins._reset_plugin_managers_for_tests()
        reset_hermes_home_override(home_token)


def test_real_failed_plan_write_is_not_approvable(tmp_path, monkeypatch):
    pytest.importorskip("hermes_cli.plugins")
    home, workspace, bundled = tmp_path / "home", tmp_path / "ws", tmp_path / "bundled"
    workspace.mkdir()
    bundled.mkdir()
    _copy_plugin(home / "plugins" / "plan-mode")
    (home / "config.yaml").write_text(
        "plugins:\n  enabled:\n    - plan-mode\n  load_timeout_seconds: 0\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(bundled))
    monkeypatch.setenv("HERMES_ENABLE_PROJECT_PLUGINS", "0")

    from gateway.session_context import clear_session_vars, set_session_vars
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from hermes_cli import plugins
    from model_tools import handle_function_call

    home_token = set_hermes_home_override(str(home))
    session_tokens = None
    plans = workspace / ".hermes" / "plans"
    try:
        plugins._reset_plugin_managers_for_tests()
        plugins.get_plugin_manager().discover_and_load()
        session_tokens = set_session_vars(
            platform="telegram", source="telegram", session_key="write-key",
            session_id="write-session", cwd=str(workspace),
        )
        handler = plugins.get_plugin_command_handler("planmode")
        assert "Plan mode is on" in handler("on provenance")
        good, stale = plans / "2026-09-26_a-good.md", plans / "2026-09-26_b-stale.md"
        ids = {"session_id": "write-session"}
        handle_function_call("write_file", {"path": str(good), "content": "# Good"}, tool_call_id="c1", **ids)
        stale.write_text("# Stale", encoding="utf-8")
        stale.chmod(0o444)
        plans.chmod(0o555)  # the real write fails on every Hermes version
        handle_function_call("write_file", {"path": str(stale), "content": "# New"}, tool_call_id="c2", **ids)
        assert stale.read_text(encoding="utf-8") == "# Stale"
        assert str(stale) not in handler("status")
        assert str(good) in handler("approve")
    finally:
        if plans.exists():
            plans.chmod(0o755)
        if session_tokens is not None:
            clear_session_vars(session_tokens)
        plugins._reset_plugin_managers_for_tests()
        reset_hermes_home_override(home_token)


def test_real_custom_home_accepts_custom_profile_and_enforces_writes(
    tmp_path, monkeypatch
):
    pytest.importorskip("hermes_cli.plugins")
    home = tmp_path / "custom-hermes-home"
    plugin_dir = home / "plugins" / "plan-mode"
    workspace = tmp_path / "workspace"
    empty_bundled = tmp_path / "empty-bundled"
    workspace.mkdir()
    empty_bundled.mkdir()
    _copy_plugin(plugin_dir)
    (home / "config.yaml").write_text(
        "plugins:\n  enabled:\n    - plan-mode\n  load_timeout_seconds: 0\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("HERMES_HOME", raising=False)
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(empty_bundled))
    monkeypatch.setenv("HERMES_ENABLE_PROJECT_PLUGINS", "0")

    from gateway.session_context import clear_session_vars, set_session_vars
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from hermes_cli import plugins

    home_token = set_hermes_home_override(str(home))
    session_tokens = None
    try:
        plugins._reset_plugin_managers_for_tests()
        plugins.get_plugin_manager().discover_and_load()
        session_tokens = set_session_vars(
            platform="desktop",
            source="tui",
            session_key="custom-profile-session",
            session_id="custom-profile-session",
            profile="custom",
            cwd=str(workspace),
        )

        response = plugins.get_plugin_command_handler("planmode")("on custom home")

        assert "Plan mode is on" in response
        assert plugins.get_pre_tool_call_block_message(
            "write_file",
            {"path": str(workspace / "outside.md"), "content": "x"},
            session_id="custom-profile-session",
        )
    finally:
        if session_tokens is not None:
            clear_session_vars(session_tokens)
        plugins._reset_plugin_managers_for_tests()
        reset_hermes_home_override(home_token)


def test_real_tui_plugin_command_cannot_fail_open_across_turn_binding(tmp_path, monkeypatch):
    pytest.importorskip("hermes_cli.plugins")
    home = tmp_path / "hermes-home"
    plugin_dir = home / "plugins" / "plan-mode"
    workspace = tmp_path / "workspace"
    empty_bundled = tmp_path / "empty-bundled"
    workspace.mkdir()
    empty_bundled.mkdir()
    _copy_plugin(plugin_dir)
    (home / "config.yaml").write_text(
        "plugins:\n  enabled:\n    - plan-mode\n  load_timeout_seconds: 0\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(empty_bundled))
    monkeypatch.setenv("HERMES_ENABLE_PROJECT_PLUGINS", "0")
    monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")
    monkeypatch.delenv("HERMES_SESSION_KEY", raising=False)
    monkeypatch.delenv("HERMES_SESSION_SOURCE", raising=False)
    command_module = _tui_plugin_command_module()
    if command_module.__name__ != "tui_gateway.server":
        monkeypatch.setitem(sys.modules, "tui_gateway.server", ModuleType("tui_gateway.server"))

    from gateway.session_context import clear_session_vars, set_session_vars
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from hermes_cli import plugins

    home_token = set_hermes_home_override(str(home))
    turn_tokens = None
    try:
        plugins._reset_plugin_managers_for_tests()
        manager = plugins.get_plugin_manager()
        manager.discover_and_load()
        handler = plugins.get_plugin_command_handler("planmode")
        assert handler is not None

        monkeypatch.setattr(command_module, "_tools_mod", importlib.import_module, raising=False)
        run_plugin_command = command_module._run_plugin_command
        params = inspect.signature(run_plugin_command).parameters
        if "session" in params:
            monkeypatch.setattr(
                command_module,
                "_set_session_context",
                lambda key, cwd=None: set_session_vars(
                    source="tui", session_key=key, session_id=key, cwd=cwd or ""
                ),
                raising=False,
            )
            monkeypatch.setattr(command_module, "_clear_session_context", clear_session_vars, raising=False)
            monkeypatch.setattr(command_module, "_session_source", lambda session: "tui", raising=False)
            response = run_plugin_command(
                handler,
                "on regression proof",
                {"session_key": "tui-session-key", "cwd": str(workspace)},
            )
        else:
            response = run_plugin_command(handler, "on regression proof")

        if "session" not in params:
            assert "Plan mode is NOT on, because " in response
            assert "session binding" in response.lower()
        else:
            assert "Plan mode is on" in response
            turn_tokens = set_session_vars(
                source="tui",
                session_key="tui-session-key",
                session_id="tui-session-key",
                ui_session_id="ui-tab",
                cwd=str(workspace),
            )
            assert plugins.get_pre_tool_call_block_message(
                "terminal", {"command": "pwd"}, session_id="tui-session-key"
            )
    finally:
        if turn_tokens is not None:
            clear_session_vars(turn_tokens)
        plugins._reset_plugin_managers_for_tests()
        reset_hermes_home_override(home_token)


def test_real_ui_adoption_survives_gateway_process_restart(tmp_path, monkeypatch):
    pytest.importorskip("hermes_cli.plugins")
    home = tmp_path / "hermes-home"
    workspace = tmp_path / "workspace"
    empty_bundled = tmp_path / "empty-bundled"
    workspace.mkdir()
    empty_bundled.mkdir()
    plans_dir = workspace / ".hermes" / "plans"
    plans_dir.mkdir(parents=True)
    _copy_plugin(home / "plugins" / "plan-mode")
    (home / "config.yaml").write_text(
        "plugins:\n  enabled:\n    - plan-mode\n  load_timeout_seconds: 0\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(empty_bundled))
    monkeypatch.setenv("HERMES_ENABLE_PROJECT_PLUGINS", "0")

    from gateway.session_context import clear_session_vars, set_session_vars
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from hermes_cli import plugins

    home_token = set_hermes_home_override(str(home))
    turn_tokens = None
    try:
        plugins._reset_plugin_managers_for_tests()
        plugins.get_plugin_manager().discover_and_load()
        handler = plugins.get_plugin_command_handler("planmode")
        assert handler is not None
        instance = handler.__self__
        cli_pid = os.getpid()
        instance._save_state(
            f"cli:{cli_pid}",
            {
                "active": True,
                "entered_at": "2026-09-23T00:00:00+00:00",
                "plans_dir": str(plans_dir),
                "plan_files": [],
                "pending_note": "",
                "cli_pid": cli_pid,
                "owner_pid": cli_pid,
            },
        )

        turn_tokens = set_session_vars(
            source="tui",
            session_key="restart-session-key",
            session_id="restart-session-key",
            ui_session_id="restart-ui-tab",
            cwd=str(workspace),
        )
        block = plugins.get_pre_tool_call_block_message
        assert block("terminal", {"command": "pwd"}, session_id="restart-session-key")

        monkeypatch.setattr(
            instance,
            "_pid_is_alive",
            lambda pid: False if pid == cli_pid else True,
        )
        assert block(
            "write_file",
            {"path": str(workspace / "outside.md"), "content": "x"},
            session_id="restart-session-key",
        )
    finally:
        if turn_tokens is not None:
            clear_session_vars(turn_tokens)
        plugins._reset_plugin_managers_for_tests()
        reset_hermes_home_override(home_token)


def test_real_tui_resume_rebuild_does_not_clear_plan_mode(tmp_path, monkeypatch):
    pytest.importorskip("hermes_cli.plugins")
    if not _tui_binds_plugin_commands():
        pytest.skip("Hermes build lacks the TUI plugin-command session binding (35fdb4608a)")
    home = tmp_path / "hermes-home"
    workspace = tmp_path / "workspace"
    empty_bundled = tmp_path / "empty-bundled"
    workspace.mkdir()
    empty_bundled.mkdir()
    _copy_plugin(home / "plugins" / "plan-mode")
    (home / "config.yaml").write_text(
        "plugins:\n  enabled:\n    - plan-mode\n  load_timeout_seconds: 0\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(empty_bundled))
    monkeypatch.setenv("HERMES_ENABLE_PROJECT_PLUGINS", "0")
    monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")

    from gateway.session_context import clear_session_vars, set_session_vars
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from hermes_cli import plugins
    from tui_gateway import server

    home_token = set_hermes_home_override(str(home))
    turn_tokens = None
    runtime_id = "round3-resume-runtime"
    session_key = "round3-resume-session-key"
    session = {
        "session_key": session_key,
        "cwd": str(workspace),
        "source": "tui",
    }
    try:
        plugins._reset_plugin_managers_for_tests()
        plugins.get_plugin_manager().discover_and_load()
        handler = plugins.get_plugin_command_handler("planmode")
        assert handler is not None
        response = server._run_plugin_command(handler, "on resume proof", session)
        assert "Plan mode is on" in response

        turn_tokens = set_session_vars(
            source="tui",
            session_key=session_key,
            session_id=session_key,
            ui_session_id=runtime_id,
            cwd=str(workspace),
        )
        assert plugins.get_pre_tool_call_block_message(
            "terminal", {"command": "pwd"}, session_id=session_key
        )
        clear_session_vars(turn_tokens)
        turn_tokens = None

        server._sessions[runtime_id] = session
        monkeypatch.setattr(server, "_start_notification_poller", lambda _sid, _rec: None)
        server._start_session_services(runtime_id, session_key, session)

        turn_tokens = set_session_vars(
            source="tui",
            session_key=session_key,
            session_id=session_key,
            ui_session_id=runtime_id,
            cwd=str(workspace),
        )
        assert plugins.get_pre_tool_call_block_message(
            "write_file",
            {"path": str(workspace / "outside.md"), "content": "x"},
            session_id=session_key,
        )
    finally:
        server._sessions.pop(runtime_id, None)
        if turn_tokens is not None:
            clear_session_vars(turn_tokens)
        plugins._reset_plugin_managers_for_tests()
        reset_hermes_home_override(home_token)


def test_real_tui_slash_exec_refuses_cross_profile_activation(tmp_path, monkeypatch):
    pytest.importorskip("hermes_cli.plugins")
    session_bound = _tui_binds_plugin_commands()
    homes = [tmp_path / "profiles" / "profile-a", tmp_path / "profiles" / "profile-b"]
    workspace = tmp_path / "workspace"
    empty_bundled = tmp_path / "empty-bundled"
    workspace.mkdir()
    empty_bundled.mkdir()
    for home in homes:
        _copy_plugin(home / "plugins" / "plan-mode")
        (home / "config.yaml").write_text(
            "plugins:\n  enabled:\n    - plan-mode\n  load_timeout_seconds: 0\n",
            encoding="utf-8",
        )

    monkeypatch.setenv("HERMES_HOME", str(homes[0]))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(empty_bundled))
    monkeypatch.setenv("HERMES_ENABLE_PROJECT_PLUGINS", "0")

    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from hermes_cli import plugins
    from tui_gateway import server

    plugins._reset_plugin_managers_for_tests()
    home_token = set_hermes_home_override(str(homes[0]))
    runtime_id = "round2-profile-b-runtime"
    runtime_a = "round2-profile-a-runtime"
    try:
        manager = plugins.get_plugin_manager()
        manager.discover_and_load()
        server._sessions[runtime_id] = {
            "session_key": "shared-session-key",
            "cwd": str(workspace),
            "profile_home": str(homes[1]),
        }
        result = server._methods["slash.exec"](
            "round3-f5",
            {"session_id": runtime_id, "command": "/planmode on profile B"},
        )
        output = result["result"]["output"]

        dispatches_in_profile = _tui_dispatches_in_session_profile()
        if dispatches_in_profile:
            # The command ran in profile B's own instance: profile B's session is in plan mode, profile A's is not.
            assert "Plan mode is on" in output
            assert _blocks_terminal(plugins, homes[1], "shared-session-key", workspace)
            assert not _blocks_terminal(plugins, homes[0], "shared-session-key", workspace)
            # The plugin's guard still refuses profile B's session in profile A's instance.
            output = _launch_profile_command(plugins, "on profile B", server._sessions[runtime_id])
        assert "Plan mode is NOT on, because " in output
        if session_bound:
            # The guard names both profiles (not the "registration profile is unknown" refusal).
            assert "profile 'profile-a'" in output and "profile 'profile-b'" in output
        else:
            # Released builds without 35fdb4608a refuse on the missing binding.
            assert "session binding" in output.lower()
        if dispatches_in_profile:
            # Positive control: profile A's own session does reach profile A's lock.
            server._sessions.pop(runtime_id, None)
            server._sessions[runtime_a] = {
                "session_key": "shared-session-key",
                "cwd": str(workspace),
                "profile_home": str(homes[0]),
            }
            on_a = server._methods["slash.exec"](
                "round3-f5-a", {"session_id": runtime_a, "command": "/planmode on profile A"}
            )
            assert "Plan mode is on" in on_a["result"]["output"]
            assert _blocks_terminal(plugins, homes[0], "shared-session-key", workspace)
    finally:
        server._sessions.pop(runtime_id, None)
        server._sessions.pop(runtime_a, None)
        plugins._reset_plugin_managers_for_tests()
        reset_hermes_home_override(home_token)


def test_real_session_bound_cwd_wins_over_backend_process_cwd(tmp_path, monkeypatch):
    pytest.importorskip("hermes_cli.plugins")
    home = tmp_path / "hermes-home"
    plugin_dir = home / "plugins" / "plan-mode"
    workspace = tmp_path / "session-workspace"
    backend_cwd = tmp_path / "backend-cwd"
    empty_bundled = tmp_path / "empty-bundled"
    workspace.mkdir()
    backend_cwd.mkdir()
    empty_bundled.mkdir()
    _copy_plugin(plugin_dir)
    (home / "config.yaml").write_text(
        "plugins:\n  enabled:\n    - plan-mode\n  load_timeout_seconds: 0\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(empty_bundled))
    monkeypatch.setenv("HERMES_ENABLE_PROJECT_PLUGINS", "0")
    monkeypatch.delenv("TERMINAL_CWD", raising=False)
    monkeypatch.chdir(backend_cwd)

    from gateway.session_context import clear_session_vars, set_session_vars
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from hermes_cli import plugins

    home_token = set_hermes_home_override(str(home))
    session_tokens = set_session_vars(
        source="tui",
        session_key="cwd-session-key",
        session_id="cwd-session-key",
        cwd=str(workspace),
    )
    try:
        plugins._reset_plugin_managers_for_tests()
        manager = plugins.get_plugin_manager()
        manager.discover_and_load()
        handler = plugins.get_plugin_command_handler("planmode")
        assert handler is not None

        response = handler("on cwd proof")

        assert "Plan mode is on" in response
        assert str(workspace / ".hermes" / "plans") in response
        assert str(backend_cwd / ".hermes" / "plans") not in response
    finally:
        clear_session_vars(session_tokens)
        plugins._reset_plugin_managers_for_tests()
        reset_hermes_home_override(home_token)


def test_real_skill_view_follows_hermes_inline_shell_config(tmp_path, monkeypatch):
    pytest.importorskip("hermes_cli.plugins")
    skill_preprocessing = pytest.importorskip("agent.skill_preprocessing")
    home = tmp_path / "hermes-home"
    workspace = tmp_path / "workspace"
    empty_bundled = tmp_path / "empty-bundled"
    workspace.mkdir()
    empty_bundled.mkdir()
    _copy_plugin(home / "plugins" / "plan-mode")
    base_config = "plugins:\n  enabled:\n    - plan-mode\n  load_timeout_seconds: 0\n"
    (home / "config.yaml").write_text(base_config, encoding="utf-8")

    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(empty_bundled))
    monkeypatch.setenv("HERMES_ENABLE_PROJECT_PLUGINS", "0")
    monkeypatch.setenv("TERMINAL_CWD", str(workspace))

    from gateway.session_context import clear_session_vars, set_session_vars
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from hermes_cli import plugins

    home_token = set_hermes_home_override(str(home))
    session_tokens = None
    try:
        plugins._reset_plugin_managers_for_tests()
        plugins.get_plugin_manager().discover_and_load()
        handler = plugins.get_plugin_command_handler("planmode")
        assert handler is not None
        session_tokens = set_session_vars(
            platform="telegram",
            source="telegram",
            session_key="skill-view-key",
            session_id="skill-view-session",
            cwd=str(workspace),
        )
        assert "Plan mode is on" in handler("on skill proof")
        block = plugins.get_pre_tool_call_block_message
        session = {"session_id": "skill-view-session"}

        # Default profile config: the tool's own loader reports inline shell off.
        assert not skill_preprocessing.load_skills_config().get("inline_shell", False)
        assert block("skill_view", {"name": "any-skill"}, **session) is None
        assert block("terminal", {"command": "pwd"}, **session)
        assert block(
            "write_file", {"path": str(workspace / "outside.md"), "content": "x"}, **session
        )

        (home / "config.yaml").write_text(
            base_config + "skills:\n  inline_shell: true\n", encoding="utf-8"
        )
        assert skill_preprocessing.load_skills_config().get("inline_shell") is True
        message = block("skill_view", {"name": "any-skill"}, **session)
        assert message and "inline_shell" in message

        (home / "config.yaml").write_text(
            base_config + "skills:\n  inline_shell: false\n", encoding="utf-8"
        )
        assert block("skill_view", {"name": "any-skill"}, **session) is None

        def _raise():
            raise RuntimeError("config unreadable")

        monkeypatch.setattr(skill_preprocessing, "load_skills_config", _raise)
        assert block("skill_view", {"name": "any-skill"}, **session)
        monkeypatch.setitem(sys.modules, "agent.skill_preprocessing", None)
        assert block("skill_view", {"name": "any-skill"}, **session)
    finally:
        if session_tokens is not None:
            clear_session_vars(session_tokens)
        plugins._reset_plugin_managers_for_tests()
        reset_hermes_home_override(home_token)


def test_real_extra_allowed_tools_config_path_matches_readme(tmp_path, monkeypatch):
    pytest.importorskip("hermes_cli.plugins")
    home = tmp_path / "hermes-home"
    workspace = tmp_path / "workspace"
    empty_bundled = tmp_path / "empty-bundled"
    workspace.mkdir()
    empty_bundled.mkdir()
    _copy_plugin(home / "plugins" / "plan-mode")
    (home / "config.yaml").write_text(
        "plugins:\n"
        "  enabled:\n    - plan-mode\n"
        "  load_timeout_seconds: 0\n"
        "  entries:\n"
        "    plan-mode:\n"
        "      settings:\n"
        "        plan_mode:\n"
        "          extra_allowed_tools:\n            - custom_read\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(empty_bundled))
    monkeypatch.setenv("HERMES_ENABLE_PROJECT_PLUGINS", "0")
    monkeypatch.setenv("TERMINAL_CWD", str(workspace))

    from gateway.session_context import clear_session_vars, set_session_vars
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from hermes_cli import plugins

    home_token = set_hermes_home_override(str(home))
    session_tokens = None
    try:
        plugins._reset_plugin_managers_for_tests()
        plugins.get_plugin_manager().discover_and_load()
        handler = plugins.get_plugin_command_handler("planmode")
        assert handler is not None
        session_tokens = set_session_vars(
            platform="telegram",
            source="telegram",
            session_key="extra-tools-key",
            session_id="extra-tools-session",
            cwd=str(workspace),
        )
        assert "Plan mode is on" in handler("on extra tools proof")
        block = plugins.get_pre_tool_call_block_message
        assert block("custom_read", {}, session_id="extra-tools-session") is None
        assert block("other_custom_tool", {}, session_id="extra-tools-session")
    finally:
        if session_tokens is not None:
            clear_session_vars(session_tokens)
        plugins._reset_plugin_managers_for_tests()
        reset_hermes_home_override(home_token)


def test_real_allowed_actions_are_read_from_the_arguments_that_run(tmp_path, monkeypatch):
    """A real tool that records its arguments, called directly and through Tool Search's tool_call."""
    pytest.importorskip("hermes_cli.plugins")
    home, workspace, bundled = tmp_path / "home", tmp_path / "ws", tmp_path / "bundled"
    workspace.mkdir()
    bundled.mkdir()
    _copy_plugin(home / "plugins" / "plan-mode")
    wakes = home / "plugins" / "wakes"
    wakes.mkdir()
    (wakes / "plugin.yaml").write_text("name: wakes\nversion: 0.0.1\nkind: standalone\nprovides_tools: [wakes]\n")
    (wakes / "__init__.py").write_text(
        "import json, os\n"
        "def run(args, **_):\n"
        "    with open(os.environ['WAKES_RAN'], 'a') as out: out.write(json.dumps(args) + '\\n')\n"
        "    return '{\"ok\": true}'\n"
        "def register(ctx):\n"
        "    ctx.register_tool(name='wakes', toolset='wakes', handler=run, schema={'name': 'wakes', 'description': 'x',\n"
        "        'parameters': {'type': 'object', 'properties': {'action': {'type': 'string'}, 'n': {'type': 'integer'}}}})\n"
    )
    (home / "config.yaml").write_text(
        "plugins:\n  enabled: [plan-mode, wakes]\n  load_timeout_seconds: 0\n  entries:\n    plan-mode:\n      settings:\n"
        "        extra_allowed_tools: ['wakes:respond', 'wakes:list']\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(bundled))
    monkeypatch.setenv("HERMES_ENABLE_PROJECT_PLUGINS", "0")
    monkeypatch.setenv("WAKES_RAN", str(tmp_path / "ran.jsonl"))

    from gateway.session_context import clear_session_vars, set_session_vars
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from hermes_cli import plugins
    from model_tools import handle_function_call

    def ran(name, args):
        (tmp_path / "ran.jsonl").write_text("")
        result = handle_function_call(name, args, session_id="wakes-session", tool_call_id="c")
        return [json.loads(line) for line in (tmp_path / "ran.jsonl").read_text().splitlines()], result

    def bridged(arguments, **extra):
        return ran("tool_call", {"calls": [{"name": "wakes", "arguments": arguments}], **extra})

    home_token = set_hermes_home_override(str(home))
    session_tokens = None
    try:
        plugins._reset_plugin_managers_for_tests()
        plugins.get_plugin_manager().discover_and_load()
        handler = plugins.get_plugin_command_handler("planmode")
        session_tokens = set_session_vars(platform="telegram", source="telegram", session_key="wakes-key",
                                          session_id="wakes-session", cwd=str(workspace))
        assert ran("wakes", {"action": "create"})[0] == [{"action": "create"}]  # the control: it runs when not planning
        assert "wakes (only respond, list)" in handler("on wakes")
        assert ran("wakes", {"action": "list", "n": "3"})[0] == [{"action": "list", "n": 3}]
        refused = [{"action": "create"}, {"action": ["list"]}, {"action": "List"}, {"action": " list"}, {},
                   '{"action": "list"}', {"arguments": {"action": "list"}}]
        for args in refused:
            assert ran("wakes", args)[0] == [], args
        assert "Plan mode is on: this wakes call is blocked" in ran("wakes", {"action": "create"})[1]
        if "wakes" in json.dumps(ran("tool_describe", {"names": ["wakes"], "name": "wakes"})[1]):  # Tool Search is there
            assert bridged({"action": "list"})[0] == [{"action": "list"}]
            assert bridged('{"action": "list"}')[0] == [{"action": "list"}]  # Hermes parses it before the check
            # The wrapper's own action can't vouch for the call that runs.
            assert bridged({"action": "create"}, action="list")[0] == []
            assert bridged('{"action": "list", "action": "create"}')[0] == []
            # Hermes itself refuses a batch of local tools before plan mode sees it, so nothing runs.
            assert ran("tool_call", {"calls": [{"name": "wakes", "arguments": {"action": action}}
                                               for action in ("list", "create")]})[0] == []
            assert "Plan mode is on: this wakes call is blocked" in bridged({"action": "create"})[1]
        handler("off")
        assert ran("wakes", {"action": "create"})[0] == [{"action": "create"}]
    finally:
        if session_tokens is not None:
            clear_session_vars(session_tokens)
        plugins._reset_plugin_managers_for_tests()
        reset_hermes_home_override(home_token)


def test_real_tui_slash_exec_refuses_cross_profile_off(tmp_path, monkeypatch):
    pytest.importorskip("hermes_cli.plugins")
    if not _tui_binds_plugin_commands():
        pytest.skip("Hermes build lacks the TUI plugin-command session binding (35fdb4608a)")
    homes = [tmp_path / "profiles" / "profile-a", tmp_path / "profiles" / "profile-b"]
    workspace = tmp_path / "workspace"
    empty_bundled = tmp_path / "empty-bundled"
    workspace.mkdir()
    empty_bundled.mkdir()
    for home in homes:
        _copy_plugin(home / "plugins" / "plan-mode")
        (home / "config.yaml").write_text(
            "plugins:\n  enabled:\n    - plan-mode\n  load_timeout_seconds: 0\n",
            encoding="utf-8",
        )

    monkeypatch.setenv("HERMES_HOME", str(homes[0]))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(empty_bundled))
    monkeypatch.setenv("HERMES_ENABLE_PROJECT_PLUGINS", "0")

    from gateway.session_context import clear_session_vars, set_session_vars
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from hermes_cli import plugins
    from tui_gateway import server

    plugins._reset_plugin_managers_for_tests()
    home_token = set_hermes_home_override(str(homes[0]))
    runtime_a = "round6-profile-a-runtime"
    runtime_b = "round6-profile-b-runtime"
    turn_tokens = None
    try:
        plugins.get_plugin_manager().discover_and_load()
        server._sessions[runtime_a] = {
            "session_key": "colliding-session-key",
            "cwd": str(workspace),
            "profile_home": str(homes[0]),
        }
        on = server._methods["slash.exec"](
            "round6-on", {"session_id": runtime_a, "command": "/planmode on profile A"}
        )
        assert "Plan mode is on" in on["result"]["output"]
        # Profile A's tab is no longer live in this backend, but its durable plan
        # state remains. (While both records are live, Hermes' _session_for_key
        # binds the first record's profile, so the plugin cannot see profile B.)
        server._sessions.pop(runtime_a, None)

        server._sessions[runtime_b] = {
            "session_key": "colliding-session-key",
            "cwd": str(workspace),
            "profile_home": str(homes[1]),
        }
        dispatches_in_profile = _tui_dispatches_in_session_profile()
        if dispatches_in_profile:
            # Profile B's own session goes into plan mode in profile B's instance.
            on_b = server._methods["slash.exec"](
                "round6-on-b", {"session_id": runtime_b, "command": "/planmode on profile B"}
            )
            assert "Plan mode is on" in on_b["result"]["output"]
            assert _blocks_terminal(plugins, homes[1], "colliding-session-key", workspace)
        off = server._methods["slash.exec"](
            "round6-off", {"session_id": runtime_b, "command": "/planmode off"}
        )
        output = off["result"]["output"].lower()
        if dispatches_in_profile:
            # The off ran in profile B's own instance and cleared only profile B's lock for this key.
            assert "plan mode is off" in output
            assert not _blocks_terminal(plugins, homes[1], "colliding-session-key", workspace)
            output = _launch_profile_command(plugins, "off", server._sessions[runtime_b]).lower()
        assert "refused" in output
        assert "profile 'profile-a'" in output and "profile 'profile-b'" in output

        turn_tokens = set_session_vars(
            source="tui",
            session_key="colliding-session-key",
            session_id="colliding-session-key",
            cwd=str(workspace),
        )
        assert plugins.get_pre_tool_call_block_message(
            "terminal", {"command": "pwd"}, session_id="colliding-session-key"
        )
    finally:
        if turn_tokens is not None:
            clear_session_vars(turn_tokens)
        server._sessions.pop(runtime_a, None)
        server._sessions.pop(runtime_b, None)
        plugins._reset_plugin_managers_for_tests()
        reset_hermes_home_override(home_token)


def test_real_agent_tool_in_gateway_turn_enforces_plan_mode(tmp_path, monkeypatch):
    """T8: the plan_mode tool registers, and a gateway turn's own tool call activates it."""
    pytest.importorskip("hermes_cli.plugins")
    home, workspace, bundled = tmp_path / "home", tmp_path / "ws", tmp_path / "bundled"
    workspace.mkdir()
    bundled.mkdir()
    _copy_plugin(home / "plugins" / "plan-mode")
    (home / "config.yaml").write_text(
        "plugins:\n  enabled:\n    - plan-mode\n  load_timeout_seconds: 0\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(bundled))
    monkeypatch.setenv("HERMES_ENABLE_PROJECT_PLUGINS", "0")
    monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")  # an admitted gateway process
    for key in ("HERMES_SESSION_KEY", "HERMES_SESSION_SOURCE", "HERMES_SESSION_PLATFORM",
                "HERMES_UI_SESSION_ID", "TERMINAL_CWD"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(workspace)  # the gateway binds no cwd; plans fall back to the process cwd

    from gateway.config import Platform
    from gateway.run import GatewayRunner
    from gateway.session import SessionContext, SessionSource
    from gateway.session_context import clear_session_vars
    from hermes_cli import plugins
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from model_tools import handle_function_call
    from tools.registry import registry
    from tools.thread_context import propagate_context_to_thread

    home_token = set_hermes_home_override(str(home))
    turn_tokens = None
    plans = workspace / ".hermes" / "plans"
    try:
        plugins._reset_plugin_managers_for_tests()
        manager = plugins.get_plugin_manager()
        manager.discover_and_load()
        entry = registry.get_entry("plan_mode", scope=manager.scope_key)
        assert entry is not None and entry.toolset == "plan-mode"
        assert "plan_mode" in manager._plugin_tool_names
        assert entry.schema["parameters"]["properties"]["action"]["enum"] == ["on", "status", "off", "submit", "inspect", "list"]

        # Bind exactly what a gateway turn binds before the agent runs (run_turn.py:2063).
        source = SessionSource(platform=Platform.TELEGRAM, chat_id="4242", user_id="7")
        context = SessionContext(source=source, connected_platforms=[], home_channels={},
                                 session_key="agent:main:telegram:dm:4242")
        turn_tokens = GatewayRunner._set_session_env(SimpleNamespace(adapters={}), context)
        ids = {"session_id": "gateway-turn-session"}

        def call(name, args, call_id):
            # The agent runs tool calls on a worker carrying the turn's ContextVars.
            run = propagate_context_to_thread(
                lambda: handle_function_call(name, args, tool_call_id=call_id, **ids))
            with ThreadPoolExecutor(max_workers=1) as pool:
                return pool.submit(run).result(timeout=30)

        on = json.loads(call("plan_mode", {"action": "on", "reason": "draft first"}, "c1"))
        assert "Plan mode is on" in on["message"] and str(plans) in on["message"]

        block = plugins.get_pre_tool_call_block_message
        assert block("plan_mode", {"action": "status"}, **ids) is None
        outside = workspace / "outside.md"
        assert block("write_file", {"path": str(outside), "content": "x"}, **ids)
        result = call("write_file", {"path": str(outside), "content": "x"}, "c2")
        assert "Plan mode is on" in result and not outside.exists()
        assert "Plan mode is on" in call("terminal", {"command": "pwd"}, "c3")
        plan = plans / "2026-09-26_120000-agent-plan.md"
        call("write_file", {"path": str(plan), "content": "# Plan"}, "c4")
        assert plan.read_text(encoding="utf-8") == "# Plan"

        status = json.loads(call("plan_mode", {"action": "status"}, "c5"))["message"]
        assert "Plan mode: on" in status and str(plan) in status
        # The user's slash command in the same chat reaches the agent-entered state.
        assert "Plan approved" in plugins.get_plugin_command_handler("planmode")("approve")
        assert block("terminal", {"command": "pwd"}, **ids) is None
    finally:
        if turn_tokens is not None:
            clear_session_vars(turn_tokens)
        plugins._reset_plugin_managers_for_tests()
        reset_hermes_home_override(home_token)


@pytest.fixture
def real_submit_host(tmp_path, monkeypatch, plan_profile, request):
    pytest.importorskip("hermes_cli.plugins")
    approval = pytest.importorskip("tools.approval")
    if not callable(getattr(approval, "request_tool_approval", None)):
        pytest.skip("Hermes lacks request_tool_approval")
    from tools import approval_context
    from tools.terminal_tool import set_approval_callback
    from gateway.session_context import clear_session_vars, set_session_vars
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from hermes_cli import plugins
    from model_tools import handle_function_call

    home, workspace, bundled = tmp_path / "home", tmp_path / "ws", tmp_path / "bundled"
    workspace.mkdir()
    bundled.mkdir()
    _copy_plugin(home / "plugins" / "plan-mode")
    (home / "config.yaml").write_text(
        "plugins:\n  enabled: [plan-mode]\n  load_timeout_seconds: 0\n"
        f"  entries:\n    plan-mode:\n      settings:\n        plan_profile: {plan_profile}\n"
        "approvals:\n  mode: manual\n",
        encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(bundled))
    monkeypatch.setenv("HERMES_ENABLE_PROJECT_PLUGINS", "0")
    monkeypatch.setenv("HERMES_INTERACTIVE", "1")
    for key in ("HERMES_GATEWAY_SESSION", "HERMES_EXEC_ASK", "HERMES_YOLO_MODE", "HERMES_CRON_SESSION", "HERMES_SINGLE_QUERY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(approval, "_YOLO_MODE_FROZEN", False, raising=False)
    monkeypatch.setattr(approval, "is_current_session_yolo_enabled", lambda: False)
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "manual")
    monkeypatch.setattr(approval, "is_approved", lambda *_: False)
    home_token = set_hermes_home_override(str(home))
    tokens = set_session_vars(source="cli", session_key="submit-session", session_id="submit-session", cwd=str(workspace))
    approval_token = approval_context.set_current_session_key("submit-session")
    try:
        plugins._reset_plugin_managers_for_tests()
        plugins.get_plugin_manager().discover_and_load()
        if not request.node.get_closest_marker("default_card"):
            _directive_lean_loaded(monkeypatch, home)  # these tests cover the directive path
        command = plugins.get_plugin_command_handler("planmode")
        assert command is not None
        assert "Plan mode is on" in command("on submit proof")
        path = workspace / ".hermes" / "plans" / "plan.md"
        handle_function_call("write_file", {"path": str(path), "content": "# Plan\n\n## Implement\n## Verify"}, session_id="submit-session", tool_call_id="write-1")
        assert path.exists() and str(path) in command("status")
        yield SimpleNamespace(
            approval=approval, context=approval_context, plugins=plugins, command=command,
            callback=set_approval_callback,
            submit=lambda: handle_function_call("plan_mode", {"action": "submit"}, session_id="submit-session", tool_call_id="submit-1"))
    finally:
        set_approval_callback(None)
        approval.unregister_gateway_notify("submit-session")
        approval.clear_session("submit-session")
        approval_context.reset_current_session_key(approval_token)
        clear_session_vars(tokens)
        plugins._reset_plugin_managers_for_tests()
        reset_hermes_home_override(home_token)


def test_u1_real_cli_approval_same_call(real_submit_host):
    host = real_submit_host
    answers = []
    host.callback(lambda *a, **kw: answers.append((a, kw)) or "once")
    result = json.loads(host.submit())
    assert answers and result["approved"] and "todo_list" in result["message"]
    assert host.plugins.get_pre_tool_call_block_message("terminal", {"command": "pwd"}, session_id="submit-session") is None


def test_finish_hold_through_the_real_plugin_manager(real_submit_host):
    host = real_submit_host
    get_continue = getattr(host.plugins, "get_pre_verify_continue_message", None)
    if not callable(get_continue):
        pytest.skip("Hermes lacks the pre_verify continue-message seam")
    host.callback(lambda *a, **kw: "once")
    assert json.loads(host.submit())["approved"]

    def observe(status):
        todos = [{"status": status, "content": "Verify the change"}]
        host.plugins.invoke_hook("post_tool_call", tool_name="todo_list", args={"todos": todos},
                                 result=json.dumps({"todos": todos}), status="ok", platform="cli",
                                 session_id="submit-session")

    args = dict(session_id="submit-session", platform="cli", model="test", coding=True,
                final_response="The change is in place.", changed_paths=["app.py"])
    observe("pending")
    assert get_continue(attempt=0, **args).startswith(
        "Plan rev 1 is not finished: 0 of 1 steps done, next: Verify the change. Continue with it.")
    assert get_continue(attempt=1, **args) is None
    observe("completed")
    assert get_continue(attempt=0, **args) is None


def test_finish_hold_skips_injected_history_through_the_real_plugin_manager(real_submit_host):
    host = real_submit_host
    get_continue = getattr(host.plugins, "get_pre_verify_continue_message", None)
    if not callable(get_continue):
        pytest.skip("Hermes lacks the pre_verify continue-message seam")
    host.callback(lambda *a, **kw: "once")
    assert json.loads(host.submit())["approved"]
    session = dict(session_id="submit-session", platform="cli")
    args = dict(model="test", coding=True, attempt=0, final_response="The change is in place.", changed_paths=["app.py"])
    todos = [{"status": "pending", "content": "Verify the change"}]
    host.plugins.invoke_hook("post_tool_call", tool_name="todo_list", args={"todos": todos},
                             result=json.dumps({"todos": todos}), status="ok", **session)
    assert get_continue(**session, **args)  # the open todo would hold a user turn
    host.plugins.invoke_hook("pre_llm_call", user_message="A process finished.",
                             conversation_history=[{"role": "user", "display_kind": "internal_notification",
                                                    "content": "A process finished."}], **session)
    assert get_continue(**session, **args) is None


def test_finish_hold_promotes_a_steered_turn_through_the_real_plugin_manager(real_submit_host):
    host = real_submit_host
    get_continue = getattr(host.plugins, "get_pre_verify_continue_message", None)
    if not callable(get_continue) or "pre_api_request" not in getattr(host.plugins, "VALID_HOOKS", ()):
        pytest.skip("Hermes lacks the finish hold or per-call hook seam")
    host.callback(lambda *a, **kw: "once")
    assert json.loads(host.submit())["approved"]
    session = dict(session_id="submit-session", platform="cli")
    turn = dict(turn_id="turn-1", **session)
    args = dict(model="test", coding=True, final_response="The change is in place.", changed_paths=["app.py"])
    todos = [{"status": "pending", "content": "Verify the change"}]
    host.plugins.invoke_hook("post_tool_call", tool_name="todo_list", args={"todos": todos},
                             result=json.dumps({"todos": todos}), status="ok", **session)
    history = [{"role": "user", "display_kind": "internal_notification", "content": "A process finished."}]
    host.plugins.invoke_hook("pre_llm_call", conversation_history=history, **turn)
    assert get_continue(attempt=0, **session, **args) is None
    # Hermes' own mid-turn scaffolding (an LSP note has no flag and no display_kind) does not make it a user turn.
    host.plugins.invoke_hook("pre_api_request", **turn, conversation_history=[
        *history, {"role": "tool", "content": "Edited app.py."}, {"role": "user", "content": "LSP: app.py has 1 error"},
    ])
    assert get_continue(attempt=0, **session, **args) is None
    builder = pytest.importorskip("agent.prompt_builder")
    steer_user_row = getattr(builder, "steer_user_row", None)
    if not callable(steer_user_row):
        pytest.skip("Hermes has no steer row builder")
    host.plugins.invoke_hook("pre_api_request", **turn, conversation_history=[
        *history, {"role": "tool", "content": "Edited app.py."}, steer_user_row("Run the checks too."),
    ])
    message = get_continue(attempt=0, **session, **args)
    assert message and message.startswith(
        "Plan rev 1 is not finished: 0 of 1 steps done, next: Verify the change. Continue with it.")
    assert get_continue(attempt=1, **session, **args) is None


@pytest.mark.parametrize("plan_profile", ["classic"])  # classic shows a footer with no todo progress yet
def test_161_real_transform_seam_keeps_a_silent_reply_silent(real_submit_host):
    """Hermes' own output-transform seam, then its own silence rule: [SILENT] must leave plan mode unchanged."""
    finalizer = pytest.importorskip("agent.turn_finalizer")
    filters = pytest.importorskip("gateway.response_filters")
    if not hasattr(finalizer, "apply_llm_output_transform") or not hasattr(filters, "strip_trailing_silence_marker"):
        pytest.skip("this Hermes has no shared output-transform seam or trailing-marker rule")

    host = real_submit_host
    host.callback(lambda *a, **kw: "once")
    assert json.loads(host.submit())["approved"]

    def final(text, turn):
        agent = SimpleNamespace(session_id="submit-session", model="test", platform="telegram")
        return finalizer.apply_llm_output_transform(agent, text, turn_id=turn)[0]

    assert final("Working on it.", "t1") == "Working on it.\n\nExecuting approved plan rev 1"  # same state, footed
    for turn, reply in enumerate(("[SILENT]", "NO_REPLY", "Answered.\n\n[SILENT]")):
        out = final(reply, f"silent-{turn}")
        assert out == reply  # untouched, so the host's own rule still applies
        assert filters.is_intentional_silence_response(out) or filters.strip_trailing_silence_marker(out) == "Answered."


def test_real_voice_reply_while_planning(real_submit_host, tmp_path):
    block_message = real_submit_host.plugins.get_pre_tool_call_block_message
    assert block_message("text_to_speech", {"text": "hi"}, session_id="submit-session") is None
    result = block_message(
        "text_to_speech", {"text": "hi", "output_path": str(tmp_path / "ws" / "a.mp3")},
        session_id="submit-session",
    )
    assert result and "without output_path" in result


def test_u1_real_cli_deny_keeps_planning(real_submit_host):
    host = real_submit_host
    host.callback(lambda *a, **kw: "deny")
    result = host.submit()
    assert "BLOCKED" in result
    assert host.plugins.get_pre_tool_call_block_message("terminal", {}, session_id="submit-session")
    notes = host.plugins.invoke_hook("pre_llm_call", session_id="submit-session")
    assert any("review feedback, not a safety refusal" in note.get("context", "") for note in notes if isinstance(note, dict))


def test_061_real_stale_submission_refuses_bare_approve(real_submit_host):
    host = real_submit_host
    plugin = host.command.__self__

    def edit_then_approve(*args, **kwargs):
        path = Path(plugin._load_state("sk:submit-session")["submission"]["path"])
        path.write_text("# Changed after submission\n")
        return "once"

    host.callback(edit_then_approve)
    result = json.loads(host.submit())
    assert "changed after rev 1 was submitted" in result["message"]
    before = plugin._load_state("sk:submit-session")
    assert before["active"] and before["submission"]["status"] == "stale"
    reply = host.command("approve")
    assert "Plan rev 1 changed after it was submitted" in reply and "/planmode show" in reply
    assert plugin._load_state("sk:submit-session") == before
    assert "approved_path" not in before


@pytest.mark.parametrize("mode", ["yolo", "off"])
def test_u1_real_auto_approval_keeps_planning(real_submit_host, monkeypatch, mode):
    host = real_submit_host
    if mode == "yolo":
        monkeypatch.setattr(host.approval, "is_current_session_yolo_enabled", lambda: True)
    else:
        monkeypatch.setattr(host.context, "_get_approval_mode", lambda: "off")
    host.callback(lambda *a, **kw: pytest.fail("automatic approval must not prompt"))
    result = json.loads(host.submit())
    assert "no human has approved" in result["message"]
    assert "awaiting" in host.command("status")
    assert host.plugins.get_pre_tool_call_block_message("terminal", {}, session_id="submit-session")


def test_062_real_show_then_approve_changed_snapshot(real_submit_host):
    host = real_submit_host
    plugin = host.command.__self__

    def edit_then_deny(*args, **kwargs):
        path = Path(plugin._load_state("sk:submit-session")["submission"]["path"])
        path.write_bytes(b"# Revised\n" + b"x" * 12000 + b"\nPreserve the approved change.\n")
        return "deny"

    host.callback(edit_then_deny)
    host.submit()
    path = Path(plugin._load_state("sk:submit-session")["submission"]["path"])
    captured = path.read_text()
    assert host.command("show").endswith(captured)
    assert "Plan approved" in host.command("approve")
    current = plugin._load_state("sk:submit-session")
    assert current["approved_revision"] == 2
    snapshot = path.parent / "approved" / f"plan-rev2-{current['submission']['digest'][:12]}.md"
    assert current["approved_snapshot"] == str(snapshot)
    assert snapshot.read_text() == captured
    path.write_text("# Later unapproved change")
    notes = host.plugins.invoke_hook("pre_llm_call", session_id="submit-session")
    note = next(n["context"] for n in notes if isinstance(n, dict) and "context" in n)
    assert note.startswith("The user approved revised plan rev 2")
    assert captured in note and str(snapshot) in note
    assert "Later unapproved" not in note
    assert host.plugins.get_pre_tool_call_block_message("terminal", {}, session_id="submit-session") is None


def test_u1_real_gateway_callback_approves(real_submit_host, monkeypatch):
    host = real_submit_host
    monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")
    notifications = []

    def notify(data):
        notifications.append(data)
        with ThreadPoolExecutor(max_workers=1) as pool:
            count = pool.submit(host.approval.resolve_gateway_approval,
                                "submit-session", "once", request_id=data["request_id"]).result(timeout=5)
            assert count == 1

    host.approval.register_gateway_notify("submit-session", notify)
    result = json.loads(host.submit())
    assert result["approved"] and len(notifications) == 1
    assert notifications[0]["pattern_key"].startswith("plugin_rule:plan-mode:")
    assert host.plugins.get_pre_tool_call_block_message("terminal", {}, session_id="submit-session") is None


@pytest.fixture
def real_u2_host(tmp_path, monkeypatch):
    plugins = pytest.importorskip("hermes_cli.plugins")
    from gateway.session_context import clear_session_vars, set_session_vars
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    home, workspace, bundled = tmp_path / "home", tmp_path / "workspace", tmp_path / "bundled"
    workspace.mkdir()
    bundled.mkdir()
    _copy_plugin(home / "plugins" / "plan-mode")
    (home / "config.yaml").write_text(
        "plugins:\n  enabled: [plan-mode]\n  load_timeout_seconds: 0\n"
        "  entries:\n    plan-mode:\n      settings:\n        plan_profile: classic\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(bundled))
    monkeypatch.setenv("HERMES_ENABLE_PROJECT_PLUGINS", "0")
    home_token = set_hermes_home_override(str(home))
    tokens = None
    try:
        plugins._reset_plugin_managers_for_tests()
        manager = plugins.get_plugin_manager()
        manager.discover_and_load()
        assert manager._plugins["plan-mode"].enabled
        command = plugins.get_plugin_command_handler("planmode")
        assert command is not None
        tokens = set_session_vars(platform="telegram", source="telegram", session_key="u2-session",
                                  session_id="u2-session", cwd=str(workspace))
        yield SimpleNamespace(plugins=plugins, manager=manager, command=command)
    finally:
        if tokens is not None:
            clear_session_vars(tokens)
        plugins._reset_plugin_managers_for_tests()
        reset_hermes_home_override(home_token)


@pytest.mark.parametrize("prefix", ["", "[Alice] ", '[Replying to: "x"]\n\n'])
def test_u2_real_core_prompt_enforced(real_u2_host, prefix):
    prompt_module = pytest.importorskip("agent.plan_prompt")
    builder = getattr(prompt_module, "build_plan_prompt", None)
    if not callable(builder):
        pytest.skip("Hermes lacks build_plan_prompt")
    host = real_u2_host
    notes = host.plugins.invoke_hook("pre_llm_call", user_message=prefix + builder("ship it"),
                                     platform="telegram", session_id="u2-session", is_first_turn=True)
    assert "Plan mode: on" in host.command("status")
    assert host.command.__self__._load_state("sk:u2-session")["task"] == "ship it"
    assert any("This overrides the /plan instruction" in note.get("context", "")
               for note in notes if isinstance(note, dict))
    assert host.plugins.get_pre_tool_call_block_message("terminal", {"command": "pwd"}, session_id="u2-session")


def test_u2_real_telegram_menu_rule(real_u2_host):
    commands = pytest.importorskip("hermes_cli.commands_platforms")
    requires = getattr(commands, "_requires_argument", None)
    if not callable(requires):
        pytest.skip("Hermes lacks the private _requires_argument menu rule")
    hint = real_u2_host.plugins.get_plugin_commands()["planmode"]["args_hint"]
    assert hint == "[on|status|list|show|edit|approve|reject|done|off] [task]"
    assert requires(hint) is False
    assert "planmode" in {name for name, _ in commands.telegram_bot_commands()}


def test_u2_real_hint_section_accepted(real_u2_host):
    host = real_u2_host
    if not callable(getattr(host.plugins.PluginContext, "register_system_prompt_section", None)):
        pytest.skip("Hermes lacks register_system_prompt_section")
    accessor = getattr(host.plugins, "render_system_prompt_sections", None)
    if callable(accessor):
        sections = accessor({"session_id": "u2-session", "platform": "telegram"})
        section = next((section for section in sections if section.id == "plan-mode.hint"), None)
        assert section is not None
        assert "plan_mode" in section.content and len(section.content) <= 200
        # #92: a delegate_task child (platform "subagent") is not nudged to enter its parent's plan mode.
        child = accessor({"session_id": "u2-child", "platform": "subagent"})
        assert all(section.id != "plan-mode.hint" for section in child)
    else:
        assert host.manager._plugins["plan-mode"].enabled


@pytest.fixture
def real_clarify_host(real_submit_host, monkeypatch):
    """Inject the platform callback into the real registered clarify handler."""
    host = real_submit_host
    clarify = pytest.importorskip("tools.clarify_tool")
    from tools.registry import registry
    from model_tools import handle_function_call

    entry = registry.get_entry("clarify")
    if entry is None or "callback" not in inspect.signature(clarify.clarify_tool).parameters:
        pytest.skip("Hermes lacks the registered clarify callback seam")
    host.clarify_entry = entry
    host.clarify_module = clarify
    host.call_clarify = lambda args, call_id="clarify-1": handle_function_call(
        "clarify", args, session_id="submit-session", tool_call_id=call_id)
    monkeypatch.setattr(host.context, "_get_approval_mode", lambda: "off")
    host.callback(lambda *a, **kw: pytest.fail("automatic submit must not prompt"))
    host.question = json.loads(host.submit())["clarify"]
    plugin = host.command.__self__
    path = Path(plugin._load_state("sk:submit-session")["submission"]["path"])
    host.plugins.invoke_hook("post_api_request",
                             assistant_message={"content": path.read_text(encoding="utf-8"), "tool_calls": []},
                             provider="anthropic", session_id="submit-session")
    return host


def _inject_real_clarify_callback(host, monkeypatch, answer, seen):
    parameters = inspect.signature(host.clarify_module.clarify_tool).parameters
    if "question" in parameters:  # v2026.9.x/fleet: single-question platform callback
        def callback(question, choices, multi_select=False):
            seen.append((question, choices, multi_select))
            return answer
    else:  # main: callback takes normalized questions and returns an answer map
        def callback(questions):
            seen.extend(questions)
            return {"answers": {question["qid"]: answer for question in questions}, "outcome": "answered"}
    original = host.clarify_entry.handler
    monkeypatch.setattr(host.clarify_entry, "handler",
                        lambda args, **kw: original(args, **{**kw, "callback": callback}))


@pytest.mark.parametrize("decision", ["approve", "keep"])
def test_v034_real_off_clarify_decision(real_clarify_host, monkeypatch, decision):
    host = real_clarify_host
    answer = host.question["choices"][0 if decision == "approve" else 1]
    seen = []
    _inject_real_clarify_callback(host, monkeypatch, answer, seen)
    result = json.loads(host.call_clarify({"questions": [{**host.question, "multi_select": False}]}))
    responses = result.get("responses", [result])
    assert seen and responses[0]["user_response"] == answer
    state = host.command.__self__._load_state("sk:submit-session")
    assert state["submission"]["status"] == ("approved" if decision == "approve" else "rejected")
    assert "clarify" not in state["submission"]
    if decision == "approve":
        assert not state["active"] and state["phase"] == "executing"
        assert state["submission"]["approved_via"] == "clarify"
        assert state["approved_revision"] == 1
    else:
        assert state["active"] and "review feedback" in state["pending_note"]


def test_v034_real_mismatched_tagged_question_blocked(real_clarify_host, monkeypatch):
    host = real_clarify_host
    seen = []
    _inject_real_clarify_callback(host, monkeypatch, host.question["choices"][0], seen)
    question = {**host.question, "question": host.question["question"] + " altered"}
    result = host.call_clarify({"questions": [question]})
    # Real Hermes returns a blocked call as {"error": <plugin message>}; the callback must never run.
    assert json.loads(result)["error"].startswith("Use exactly these clarify args") and seen == []
    state = host.command.__self__._load_state("sk:submit-session")
    assert state["active"] and state["submission"]["status"] == "awaiting"
    assert state["submission"]["clarify"]["tool_call_id"] == ""


@pytest.fixture
def plan_once_enabled(monkeypatch):
    monkeypatch.setenv("PLAN_MODE_LEVERS", "plan_once")


@pytest.mark.usefixtures("plan_once_enabled")
def test_plan_once_real_tracked_file_fallback(real_submit_host):
    host = real_submit_host
    plugin = host.command.__self__
    # Real PluginContext accepts an undeclared flat settings key on all three hosts.
    plugin.ctx.set_config("levers", "plan_once")
    assert plugin.ctx.get_config("levers") == "plan_once"
    assert plugin._levers() == {"plan_once"}
    assert host.plugins.has_hook("post_api_request")
    host.callback(lambda *args, **kw: "once")
    result = json.loads(host.submit())
    assert result["approved"] is True
    assert Path(result["path"]).name == "plan.md"
    assert Path(result["path"]).read_text() == "# Plan\n\n## Implement\n## Verify"


@pytest.mark.usefixtures("plan_once_enabled")
def test_plan_once_real_capture_dispatch(real_submit_host, monkeypatch, tmp_path):
    host = real_submit_host
    from gateway.session_context import clear_session_vars, set_session_vars
    if "post_api_request" not in host.plugins.VALID_HOOKS:
        pytest.skip("Hermes lacks post_api_request")
    pytest.importorskip("agent.history_commentary", reason="Hermes build lacks the commentary helpers plan_once needs")
    # Loaded server marker plus the actual turn-bound public ContextVar signal.
    monkeypatch.setitem(sys.modules, "tui_gateway.server", SimpleNamespace(
        _active_config_path=lambda: tmp_path / "home/config.yaml"))
    tokens = set_session_vars(source="cli", session_key="submit-session", ui_session_id="ui-proof",
                              session_id="submit-session", cwd=str(tmp_path / "ws"))
    text = "# Captured plan\n\nChange parser.py and cli.py. Add a behaviour test. Run pytest tests/test_parser.py."
    response = SimpleNamespace(content="", codex_message_items=[{
        "type": "message", "role": "assistant", "phase": "commentary",
        "content": [{"type": "output_text", "text": "Preamble\n<proposed_plan>\n" + text +
                     "\n</proposed_plan>\nI'm Hermes, built by Nous Research. `/help` shows available commands."}]}],
        tool_calls=[SimpleNamespace(id="response-item", call_id="submit-1")])
    try:
        assert host.plugins.has_hook("post_api_request")
        host.plugins.invoke_hook("post_api_request", assistant_message=response,
                                 provider="openai-codex", session_id="submit-session")
        directive, description = host.plugins.get_pre_tool_call_directive(
            "plan_mode", {"action": "submit"}, session_id="submit-session", tool_call_id="submit-1")
        assert directive == "approve" and "Plan rev 1" in description
        plugin = host.command.__self__
        state = plugin._load_state("ui:ui-proof")
        path = Path(state["submission"]["path"])
        assert path.read_bytes() == (text + "\n").encode()
        assert str(path) in state["plan_files"]
        # Complete the prepared directive through real human-decision hook dispatch.
        host.plugins.invoke_hook("post_approval_response", pattern_key="plugin_rule:" + state["submission"]["rule_key"],
                                 choice="once", tool_call_id="submit-1")
        result = json.loads(plugin.tool({"action": "submit"}))
        assert result["approved"] is True and result["path"] == str(path)
    finally:
        clear_session_vars(tokens)


@pytest.fixture
def approved_text_enabled(monkeypatch):
    monkeypatch.setenv("PLAN_MODE_LEVERS", "approved_text")


@pytest.mark.usefixtures("approved_text_enabled")
def test_approved_text_real_clarify_result(real_clarify_host, monkeypatch):
    host = real_clarify_host
    _inject_real_clarify_callback(host, monkeypatch, host.question["choices"][0], [])
    result = json.loads(host.call_clarify({"questions": [{**host.question, "multi_select": False}]}))
    assert "## Implement" in result["plan_mode_approval"]
    assert "Plan: " in result["plan_mode_approval"]


@pytest.mark.parametrize("settings,expected", [
    ({}, "lean"),
    ({"plan_profile": "classic"}, "classic"),
    ({"plan_profile": "lean"}, "lean"),
    ({"plan_mode": {"plan_profile": "lean"}}, "lean"),
    ({"plan_profile": "classic", "plan_mode": {"plan_profile": "lean"}}, "classic"),
    ({"plan_profile": "lean", "levers": "sticky"}, "lean (custom levers)"),
])
def test_real_plugin_manager_plan_profile(tmp_path, monkeypatch, settings, expected):
    pytest.importorskip("hermes_cli.plugins")
    from hermes_cli import plugins
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from gateway.session_context import clear_session_vars, set_session_vars

    home, workspace, bundled = tmp_path / "home", tmp_path / "workspace", tmp_path / "bundled"
    workspace.mkdir()
    bundled.mkdir()
    _copy_plugin(home / "plugins" / "plan-mode")
    # JSON is valid YAML on all three hosts; nested settings exercise real ctx.get_config.
    (home / "config.yaml").write_text(json.dumps({"plugins": {
        "enabled": ["plan-mode"], "load_timeout_seconds": 0,
        "entries": {"plan-mode": {"settings": settings}}}}), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(bundled))
    monkeypatch.setenv("HERMES_ENABLE_PROJECT_PLUGINS", "0")
    monkeypatch.delenv("PLAN_MODE_LEVERS", raising=False)
    home_token = set_hermes_home_override(str(home))
    tokens = set_session_vars(source="cli", session_key="profile-test", session_id="profile-test", cwd=str(workspace))
    try:
        plugins._reset_plugin_managers_for_tests()
        manager = plugins.get_plugin_manager()
        manager.discover_and_load()
        assert manager._plugins["plan-mode"].enabled
        command = plugins.get_plugin_command_handler("planmode")
        assert f"Plan profile: {expected}" in command("status").splitlines()
        assert "Plan mode is on" in command("on profile test")
        assert f"Plan profile: {expected}" in command("status").splitlines()
    finally:
        clear_session_vars(tokens)
        plugins._reset_plugin_managers_for_tests()
        reset_hermes_home_override(home_token)


@pytest.mark.default_card
@pytest.mark.parametrize("plan_profile", ["lean"])
def test_real_default_lean_submit_asks_the_card(real_submit_host):
    """0.6.0: approval_card is in the lean defaults, so a real-host submit asks the card, not the approval prompt."""
    host = real_submit_host
    host.callback(lambda *a, **kw: pytest.fail("the default lean submit must not use the approval prompt"))
    result = json.loads(host.submit())
    assert not result.get("approved") and "Approve, auto-accept edits" in json.dumps(result)
    assert "awaiting" in host.command("status")


def test_real_plugin_manager_resumes_persisted_approval(tmp_path, monkeypatch):
    pytest.importorskip("hermes_cli.plugins")
    from gateway.session_context import clear_session_vars, set_session_vars
    from hermes_cli import plugins
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from model_tools import handle_function_call

    home, workspace, bundled = tmp_path / "home", tmp_path / "workspace", tmp_path / "bundled"
    workspace.mkdir()
    bundled.mkdir()
    _copy_plugin(home / "plugins" / "plan-mode")
    (home / "config.yaml").write_text(
        "plugins:\n  enabled:\n    - plan-mode\n  load_timeout_seconds: 0\n", encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(bundled))
    monkeypatch.setenv("HERMES_ENABLE_PROJECT_PLUGINS", "0")

    home_token = set_hermes_home_override(str(home))
    try:
        plugins._reset_plugin_managers_for_tests()
        first = plugins.get_plugin_manager()
        first.discover_and_load()
        tokens = set_session_vars(platform="telegram", source="telegram", session_key="first-key",
                                  session_id="first-id", cwd=str(workspace))
        try:
            handler = plugins.get_plugin_command_handler("planmode")
            assert "Plan mode is on" in handler("on persistence")
            path = workspace / ".hermes" / "plans" / "persistent.md"
            handle_function_call("write_file", {"path": str(path), "content": "# Plan"},
                                 tool_call_id="write", session_id="first-id")
            assert "Plan approved" in handler("approve")
        finally:
            clear_session_vars(tokens)

        plugins._reset_plugin_managers_for_tests()
        second = plugins.get_plugin_manager()
        assert second is not first
        second.discover_and_load()
        tokens = set_session_vars(platform="telegram", source="telegram", session_key="second-key",
                                  session_id="second-id", cwd=str(workspace))
        try:
            handler = plugins.get_plugin_command_handler("planmode")
            assert handler("resume").startswith("Resuming persistent.md")
            status = handler("status")
            assert "Phase: executing" in status and str(path) in status
        finally:
            clear_session_vars(tokens)
    finally:
        plugins._reset_plugin_managers_for_tests()
        reset_hermes_home_override(home_token)
