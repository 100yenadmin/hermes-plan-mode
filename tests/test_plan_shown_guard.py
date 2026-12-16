"""The approval clarify is blocked until the plan itself appeared in a visible reply."""
import json
from types import SimpleNamespace

import pytest

from plan_mode import plugin as pm
from test_levers import IDS, make_plugin, write_plan
from test_plan_mode import session_env  # noqa: F401

PLAN = ("# Parser plan\n\nChange parser.py and its caller cli.py. Add a behaviour test; "
        "run pytest tests/test_parser.py.\n")
KEEP = "Keep planning"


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


def ask_args(card):
    return {"questions": [{**card["clarify"], "multi_select": False}]}


def clarify(plugin, card, call_id="ask"):
    return plugin.pre_tool_call("clarify", ask_args(card), tool_call_id=call_id)


def test_blocked_without_any_visible_reply(submitted):
    plugin, _, card = submitted
    blocked = clarify(plugin, card)
    assert blocked and blocked["action"] == "block"
    assert "not been shown" in blocked["message"] and "verbatim" in blocked["message"]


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


def test_reply_from_another_activation_does_not_count(submitted):
    plugin, path, card = submitted
    visible(plugin, PLAN)
    assert clarify(plugin, card) is None
    key = "sk:unit-session"
    plugin._visible_replies[key] = [("old-activation", " ".join(PLAN.split()))]
    assert clarify(plugin, card, call_id="again")["action"] == "block"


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


def test_codex_commentary_reply_with_plan_allows_approval(submitted):
    pytest.importorskip("agent.history_commentary", reason="needs the host commentary helpers")
    plugin, _, card = submitted
    items = [{"type": "message", "role": "assistant", "phase": phase,
              "content": [{"type": "output_text", "text": text}]}
             for phase, text in [("analysis", "PRIVATE REASONING"), ("commentary", PLAN)]]
    plugin.post_api_request(
        assistant_message=SimpleNamespace(content="", codex_message_items=items, tool_calls=[]),
        platform="telegram", provider="openai-codex", session_id="s")
    assert clarify(plugin, card) is None
