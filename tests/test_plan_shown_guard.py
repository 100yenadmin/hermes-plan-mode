"""The approval clarify is blocked until the plan itself appeared in a visible reply."""
import json
import re
import sys
import types
from types import SimpleNamespace

import pytest

from plan_mode import plugin as pm
from test_levers import IDS, make_plugin, write_plan
from test_plan_mode import session_env  # noqa: F401

PLAN = ("# Parser plan\n\nChange parser.py and its caller cli.py. Add a behaviour test; "
        "run pytest tests/test_parser.py.\n")
KEEP = "Keep planning"
APPROVE = "Approve, auto-accept edits"


@pytest.fixture(autouse=True)
def no_review_offer(monkeypatch):
    monkeypatch.setattr(pm, "_edit_review_available", lambda: False)


@pytest.fixture
def submitted(make_plugin, session_env, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    session_env["HERMES_SESSION_PLATFORM"] = "telegram"
    plugin = make_plugin("approval_card")
    path = write_plan(plugin, PLAN)
    assert plugin.pre_tool_call("plan_mode", {"action": "submit", "path": str(path)}, **IDS) is None
    card = json.loads(plugin.tool({"action": "submit"}))
    return plugin, path, card


def visible(plugin, content, *, platform="telegram", provider="anthropic"):
    plugin.post_api_request(
        assistant_message={"content": content, "tool_calls": []},
        platform=platform, provider=provider, session_id="s")


def tool_message(plugin, content, tool_calls, **kwargs: object):
    plugin.post_api_request(
        assistant_message={"content": content, "tool_calls": tool_calls},
        platform="telegram", provider="anthropic", session_id="s", **kwargs)


def ask_args(card):
    return {"questions": [{**card["clarify"], "multi_select": False}]}


def clarify(plugin, card, call_id="ask"):
    return plugin.pre_tool_call("clarify", ask_args(card), tool_call_id=call_id)


def approve(plugin, card, call_id="ask"):
    args = ask_args(card)
    result = json.dumps({"responses": [{"question": card["clarify"]["question"],
                                        "choices_offered": card["clarify"]["choices"],
                                        "status": "answered", "user_response": APPROVE}],
                         "outcome": "submitted"})
    plugin.post_tool_call("clarify", args, tool_call_id=call_id, status="ok", result=result)
    return result


def submission_state(plugin):
    return plugin._load_state("sk:unit-session").get("submission") or {}


def shown_before_submit(make_plugin, session_env, tmp_path, monkeypatch):
    """A visible reply carries the plan before plan_mode(action="submit") is called."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    session_env["HERMES_SESSION_PLATFORM"] = "telegram"
    plugin = make_plugin("approval_card")
    path = write_plan(plugin, PLAN)
    visible(plugin, f"Aquí va el plan:\n```\n{PLAN}\n```")
    assert plugin.pre_tool_call("plan_mode", {"action": "submit", "path": str(path)}, **IDS) is None
    card = json.loads(plugin.tool({"action": "submit"}))
    return plugin, path, card


@pytest.fixture
def commentary_config(monkeypatch, tmp_path, session_env):
    pytest.importorskip("agent.history_commentary", reason="needs the host commentary helpers")
    pytest.importorskip("hermes_cli.config_effective", reason="needs the host config helpers")
    from hermes_cli import config_effective

    config = {"display": {"show_commentary": True, "interim_assistant_messages": True}}
    path = tmp_path / "home" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(config_effective, "load_user_config_effective", lambda *_, **__: config)
    monkeypatch.setitem(sys.modules, "tui_gateway.server", SimpleNamespace(_active_config_path=lambda: path))
    session_env["HERMES_UI_SESSION_ID"] = "ui-1"
    monkeypatch.setattr(pm, "_session_context_is_engaged", lambda: True)
    return config


def install_gateway_agent(monkeypatch, *, show_commentary: bool, interim: bool = True):
    """Stub gateway.run with a cached live agent for the test session key ('unit-session')."""
    agent = SimpleNamespace(show_commentary=show_commentary,
                            interim_assistant_callback=(lambda *_, **__: None) if interim else None)
    runner = object()
    module = types.ModuleType("gateway.run")
    module._gateway_runner_ref = lambda: runner
    module._cached_agent_for_hygiene = lambda gw, key: agent if gw is runner and key == "unit-session" else None
    monkeypatch.setitem(sys.modules, "gateway.run", module)
    return agent


def write_host_config(tmp_path, **display):
    """Host config file with the given display flags (for the config-vs-agent regression)."""
    path = tmp_path / "home" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"display": display}), encoding="utf-8")
    return path


def post_codex_commentary(plugin, text):
    items = [{"type": "message", "role": "assistant", "phase": phase,
              "content": [{"type": "output_text", "text": chunk}]}
             for phase, chunk in [("analysis", "PRIVATE REASONING"), ("commentary", text)]]
    plugin.post_api_request(
        assistant_message=SimpleNamespace(content="", codex_message_items=items, tool_calls=[]),
        platform="telegram", provider="openai-codex", session_id="s")


def post_codex_commentary_call(plugin, text, tool_calls, **kwargs: object):
    items = [{"type": "message", "role": "assistant", "phase": "commentary",
              "content": [{"type": "output_text", "text": text}]}]
    plugin.post_api_request(
        assistant_message=SimpleNamespace(content="", codex_message_items=items, tool_calls=tool_calls),
        platform="telegram", provider="openai-codex", session_id="s", **kwargs)


def test_blocked_without_any_visible_reply(submitted):
    plugin, _, card = submitted
    blocked = clarify(plugin, card)
    assert blocked
    assert blocked["action"] == "block"
    assert "not been shown" in blocked["message"]
    assert "verbatim" in blocked["message"]


def test_tool_call_only_turn_does_not_count(submitted):
    plugin, _, card = submitted
    plugin.post_api_request(
        assistant_message={"content": "", "tool_calls": [{"id": "call-1"}]},
        platform="telegram", session_id="s")
    assert clarify(plugin, card)["action"] == "block"


def test_truncated_plan_does_not_count(submitted):
    plugin, _, card = submitted
    visible(plugin, PLAN[: len(PLAN) // 2])
    assert clarify(plugin, card)["action"] == "block"


def test_full_plan_in_visible_reply_allows_approval(submitted):
    plugin, _, card = submitted
    visible(plugin, f"Aquí va el plan:\n```\n{PLAN}\n```")
    assert clarify(plugin, card) is None


def test_whitespace_differences_still_count_as_shown(submitted):
    plugin, _, card = submitted
    visible(plugin, "Plan:\n" + "\n\n".join(PLAN.splitlines()) + "\n")
    assert clarify(plugin, card) is None


def test_plain_clarify_without_plan_tag_is_untouched(submitted):
    plugin, _, _ = submitted
    args = {"questions": [{"question": "¿Qué color quieres?", "choices": ["azul", "rojo"],
                           "multi_select": False}]}
    assert plugin.pre_tool_call("clarify", args, tool_call_id="plain") is None


def test_missing_plan_file_is_left_to_the_stale_check(submitted):
    plugin, path, card = submitted
    visible(plugin, PLAN)
    path.unlink()
    assert clarify(plugin, card) is None  # the stale-digest check refuses the approval on answer
    approve(plugin, card)
    assert submission_state(plugin).get("status") == "stale"


def test_clarify_with_another_nonce_is_blocked(submitted):
    plugin, _, card = submitted
    visible(plugin, PLAN)
    args = ask_args(card)
    question = args["questions"][0]["question"]
    tag = re.search(r"\[plan-mode [0-9a-f]+\]", question)
    assert tag
    args["questions"][0]["question"] = question.replace(tag.group(0), "[plan-mode 00000000]")
    blocked = plugin.pre_tool_call("clarify", args, tool_call_id="ask")
    assert blocked
    assert blocked["action"] == "block"
    assert "Use exactly these clarify args" in blocked["message"]


def test_reply_from_another_activation_does_not_count(submitted):
    plugin, _, card = submitted
    key = "sk:unit-session"
    plugin._visible_replies[key] = [("old-activation", " ".join(PLAN.split()))]
    blocked = clarify(plugin, card)
    assert blocked
    assert blocked["action"] == "block"
    assert "not been shown" in blocked["message"]


def test_reply_from_another_session_does_not_count(make_plugin, session_env, tmp_path,
                                                   monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    session_env["HERMES_SESSION_PLATFORM"] = "telegram"
    plugin = make_plugin("approval_card")
    path = write_plan(plugin, PLAN)
    assert plugin.pre_tool_call("plan_mode", {"action": "submit", "path": str(path)}, **IDS) is None
    card = json.loads(plugin.tool({"action": "submit"}))
    session_env["HERMES_SESSION_KEY"] = "another-session"
    plugin.post_api_request(assistant_message={"content": PLAN, "tool_calls": []},
                            platform="telegram", session_id="s")
    session_env["HERMES_SESSION_KEY"] = "unit-session"
    assert clarify(plugin, card)["action"] == "block"


def test_plan_above_the_reply_retention_limit_can_be_shown(make_plugin, session_env, tmp_path,
                                                           monkeypatch):
    big = "# Big plan\n\n" + "x" * 400_001 + "\n"
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    session_env["HERMES_SESSION_PLATFORM"] = "telegram"
    plugin = make_plugin("approval_card")
    path = write_plan(plugin, big)
    assert plugin.pre_tool_call("plan_mode", {"action": "submit", "path": str(path)}, **IDS) is None
    card = json.loads(plugin.tool({"action": "submit"}))
    visible(plugin, "Aquí va el plan:\n" + big)
    assert clarify(plugin, card) is None


def test_delegated_child_reply_does_not_count(submitted, monkeypatch):
    plugin, _, card = submitted
    monkeypatch.setattr(pm, "_delegated_child", lambda: True)
    visible(plugin, f"Aquí va el plan:\n```\n{PLAN}\n```")
    blocked = clarify(plugin, card)
    assert blocked
    assert blocked["action"] == "block"
    assert "not been shown" in blocked["message"]


def test_plan_shown_before_submit_survives_later_replies(make_plugin, session_env, tmp_path,
                                                         monkeypatch):
    plugin, _, card = shown_before_submit(make_plugin, session_env, tmp_path, monkeypatch)
    for _ in range(5):
        visible(plugin, "sigo aquí")
    assert clarify(plugin, card) is None


def test_plan_shown_before_submit_survives_restart(make_plugin, session_env, tmp_path, monkeypatch):
    plugin, _, card = shown_before_submit(make_plugin, session_env, tmp_path, monkeypatch)
    restarted = pm.PlanModePlugin(plugin.ctx)
    assert clarify(restarted, card) is None


def test_plan_changed_after_submit_is_refused_on_answer(make_plugin, session_env, tmp_path,
                                                        monkeypatch):
    plugin, path, card = shown_before_submit(make_plugin, session_env, tmp_path, monkeypatch)
    path.write_text(PLAN.replace("pytest", "pytest -x"), encoding="utf-8")
    assert clarify(plugin, card) is None  # the reply guard defers to the stale-digest check
    approve(plugin, card)
    assert submission_state(plugin).get("status") == "stale"


def test_codex_commentary_reply_with_plan_allows_approval(submitted, commentary_config):
    plugin, _, card = submitted
    assert commentary_config["display"]["show_commentary"] is True
    post_codex_commentary(plugin, PLAN)
    assert clarify(plugin, card) is None


def test_hidden_codex_commentary_does_not_count(submitted, commentary_config):
    plugin, _, card = submitted
    commentary_config["display"]["show_commentary"] = False
    post_codex_commentary(plugin, PLAN)
    blocked = clarify(plugin, card)
    assert blocked
    assert blocked["action"] == "block"
    assert "not been shown" in blocked["message"]


def test_commentary_enabled_mid_session_stays_hidden(submitted, commentary_config):
    plugin, _, card = submitted
    commentary_config["display"]["show_commentary"] = False
    post_codex_commentary(plugin, PLAN)
    assert clarify(plugin, card)["action"] == "block"  # the session snapshot records the flag off
    commentary_config["display"]["show_commentary"] = True
    post_codex_commentary(plugin, PLAN)
    blocked = clarify(plugin, card)
    assert blocked
    assert blocked["action"] == "block"
    assert "not been shown" in blocked["message"]


READ_CALL = [{"id": "call-1", "function": {"name": "read_file"}}]
CLARIFY_CALL = [{"id": "call-2", "function": {"name": "clarify"}}]


def test_tool_call_prose_dropped_without_interim_or_streaming(submitted, monkeypatch):
    plugin, _, card = submitted
    monkeypatch.setattr(pm, "_reply_displays_interim", lambda *_, **__: False)
    tool_message(plugin, PLAN, READ_CALL)
    blocked = clarify(plugin, card)
    assert blocked
    assert blocked["action"] == "block"
    assert "not been shown" in blocked["message"]


def test_streamed_tool_call_prose_counts(submitted, monkeypatch):
    plugin, _, card = submitted
    monkeypatch.setattr(pm, "_reply_displays_interim", lambda *_, **__: False)
    tool_message(plugin, PLAN, READ_CALL, first_chunk_at=1.0)
    assert clarify(plugin, card) is None


def test_tool_call_prose_counts_with_interim_messages(submitted, monkeypatch):
    plugin, _, card = submitted
    monkeypatch.setattr(pm, "_reply_displays_interim", lambda *_, **__: True)
    tool_message(plugin, PLAN, READ_CALL)
    assert clarify(plugin, card) is None


def test_clarify_call_prose_counts_without_interim(submitted, monkeypatch):
    plugin, _, card = submitted
    monkeypatch.setattr(pm, "_reply_displays_interim", lambda *_, **__: False)
    tool_message(plugin, PLAN, CLARIFY_CALL)
    assert clarify(plugin, card) is None


def test_plan_shown_before_submit_survives_cache_eviction(make_plugin, session_env, tmp_path,
                                                           monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    session_env["HERMES_SESSION_PLATFORM"] = "telegram"
    plugin = make_plugin("approval_card")
    path = write_plan(plugin, PLAN)
    visible(plugin, f"Aquí va el plan:\n```\n{PLAN}\n```")
    for _ in range(5):
        visible(plugin, "sigo aquí")
    # The four-entry reply cache no longer holds the plan; only the persisted shown_plans entry does.
    assert all(" ".join(PLAN.split()) not in text
               for _, text in plugin._visible_replies.get("sk:unit-session", []))
    assert plugin.pre_tool_call("plan_mode", {"action": "submit", "path": str(path)}, **IDS) is None
    card = json.loads(plugin.tool({"action": "submit"}))
    assert submission_state(plugin).get("shown_in_reply")
    assert clarify(plugin, card) is None


SHORT_PLAN = "# Plan\nDo X."


def test_short_plan_shown_before_submit_survives_eviction(make_plugin, session_env, tmp_path,
                                                          monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    session_env["HERMES_SESSION_PLATFORM"] = "telegram"
    plugin = make_plugin("approval_card")
    path = write_plan(plugin, SHORT_PLAN)
    visible(plugin, SHORT_PLAN)
    for _ in range(5):
        visible(plugin, "sigo aquí")
    assert plugin.pre_tool_call("plan_mode", {"action": "submit", "path": str(path)}, **IDS) is None
    card = json.loads(plugin.tool({"action": "submit"}))
    assert submission_state(plugin).get("shown_in_reply")
    assert clarify(plugin, card) is None


@pytest.fixture
def host_commentary():
    pytest.importorskip("agent.history_commentary", reason="needs the host commentary helpers")


def _assert_blocked_not_shown(plugin, card):
    blocked = clarify(plugin, card)
    assert blocked
    assert blocked["action"] == "block"
    assert "not been shown" in blocked["message"]


def test_non_tui_commentary_reply_with_plan_allows_approval(submitted, monkeypatch, host_commentary):
    plugin, _, card = submitted
    install_gateway_agent(monkeypatch, show_commentary=True)
    post_codex_commentary(plugin, PLAN)
    assert clarify(plugin, card) is None


def test_non_tui_hidden_commentary_does_not_count(submitted, monkeypatch, host_commentary):
    plugin, _, card = submitted
    install_gateway_agent(monkeypatch, show_commentary=False)
    post_codex_commentary(plugin, PLAN)
    _assert_blocked_not_shown(plugin, card)


def test_non_tui_commentary_enabled_before_first_lookup_stays_hidden(submitted, monkeypatch, tmp_path,
                                                                    host_commentary):
    plugin, _, card = submitted
    write_host_config(tmp_path, show_commentary=True, interim_assistant_messages=True)
    install_gateway_agent(monkeypatch, show_commentary=False)  # the cached agent keeps its creation value
    post_codex_commentary(plugin, PLAN)
    _assert_blocked_not_shown(plugin, card)


def test_non_tui_unknown_agent_policy_fails_closed(submitted, monkeypatch, tmp_path, host_commentary):
    plugin, _, card = submitted
    write_host_config(tmp_path, show_commentary=True, interim_assistant_messages=True)
    monkeypatch.setitem(sys.modules, "gateway.run", None)  # no live gateway module to consult
    post_codex_commentary(plugin, PLAN)
    _assert_blocked_not_shown(plugin, card)


def test_streamed_codex_commentary_without_interim_does_not_count(submitted, monkeypatch, tmp_path,
                                                                   host_commentary):
    plugin, _, card = submitted
    write_host_config(tmp_path, show_commentary=True, interim_assistant_messages=True)
    install_gateway_agent(monkeypatch, show_commentary=True, interim=False)
    post_codex_commentary_call(plugin, PLAN, READ_CALL, first_chunk_at=1.0)
    _assert_blocked_not_shown(plugin, card)


def _undisplayed_submission(make_plugin, session_env, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    session_env["HERMES_SESSION_PLATFORM"] = "telegram"
    plugin = make_plugin("approval_card")
    path = write_plan(plugin, PLAN)
    assert plugin.pre_tool_call("plan_mode", {"action": "submit", "path": str(path)}, **IDS) is None
    card = json.loads(plugin.tool({"action": "submit"}))
    return plugin, path, card


def _state_after_answer(plugin):
    st = plugin._load_state("sk:unit-session")
    assert st.get("phase") != "executing"
    assert "approved_path" not in st
    assert (st.get("submission") or {}).get("status") == "stale"
    return st


def test_restored_changed_plan_without_display_is_not_approved(make_plugin, session_env, tmp_path, monkeypatch):
    plugin, path, card = _undisplayed_submission(make_plugin, session_env, tmp_path, monkeypatch)
    path.write_text(PLAN + "\nchanged\n", encoding="utf-8")
    assert clarify(plugin, card) is None  # the stale digest defers to the answer-time refusal
    path.write_text(PLAN, encoding="utf-8")
    approve(plugin, card)
    _state_after_answer(plugin)


def test_restored_missing_plan_without_display_is_not_approved(make_plugin, session_env, tmp_path, monkeypatch):
    plugin, path, card = _undisplayed_submission(make_plugin, session_env, tmp_path, monkeypatch)
    path.unlink()
    assert clarify(plugin, card) is None
    path.write_text(PLAN, encoding="utf-8")
    approve(plugin, card)
    _state_after_answer(plugin)


def test_displayed_plan_changed_and_restored_stays_approvable(make_plugin, session_env, tmp_path, monkeypatch):
    plugin, path, card = shown_before_submit(make_plugin, session_env, tmp_path, monkeypatch)
    path.write_text(PLAN + "\nchanged\n", encoding="utf-8")
    assert clarify(plugin, card) is None
    path.write_text(PLAN, encoding="utf-8")
    approve(plugin, card)
    assert plugin._load_state("sk:unit-session").get("phase") == "executing"
