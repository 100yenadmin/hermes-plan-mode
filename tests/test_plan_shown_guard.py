"""The approval clarify is blocked once per plan revision until the plan appeared in a visible reply."""
import json
import re
import sys
from types import SimpleNamespace

import pytest

from plan_mode import plugin as pm
from test_levers import IDS, make_plugin, write_plan
from test_plan_mode import session_env  # noqa: F401

PLAN = ("# Parser plan\n\nChange parser.py and its caller cli.py. Add a behaviour test; "
        "run pytest tests/test_parser.py.\n")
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


def reask(plugin, blocked, call_id="ask"):
    """Follow the block message: ask again with exactly the args it names. Returns the card and the hook's verdict."""
    args = json.loads(blocked["message"].split("exactly these args: ")[1])
    card = {"clarify": {key: args["questions"][0][key] for key in ("question", "choices")}}
    return card, clarify(plugin, card, call_id)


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


@pytest.fixture
def non_tui_commentary_config(monkeypatch, session_env):
    pytest.importorskip("agent.history_commentary", reason="needs the host commentary helpers")
    host_config = pytest.importorskip("hermes_cli.config", reason="needs the host config helpers")
    config = {"display": {"show_commentary": True, "interim_assistant_messages": True}}
    monkeypatch.setattr(host_config, "load_config", lambda *_, **__: config)
    session_env["HERMES_UI_SESSION_ID"] = ""
    return config


def post_codex_commentary(plugin, text):
    items = [{"type": "message", "role": "assistant", "phase": phase,
              "content": [{"type": "output_text", "text": chunk}]}
             for phase, chunk in [("analysis", "PRIVATE REASONING"), ("commentary", text)]]
    plugin.post_api_request(
        assistant_message=SimpleNamespace(content="", codex_message_items=items, tool_calls=[]),
        platform="telegram", provider="openai-codex", session_id="s")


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


@pytest.mark.parametrize("change", ["edit", "delete"])
def test_unshown_changed_plan_is_blocked_once_then_stale(submitted, change):
    plugin, path, card = submitted
    if change == "edit":
        path.write_bytes(PLAN.replace("pytest", "pytest -x").encode("utf-8"))
    else:
        path.unlink()
    blocked = clarify(plugin, card)
    assert "not been shown" in blocked["message"]
    card, verdict = reask(plugin, blocked)
    assert verdict is None
    approve(plugin, card)
    assert submission_state(plugin).get("status") == "stale"


@pytest.mark.parametrize("change", ["edit", "delete"])
def test_restored_and_shown_plan_can_be_approved(submitted, change):
    plugin, path, card = submitted
    if change == "edit":
        path.write_bytes(PLAN.replace("pytest", "pytest -x").encode("utf-8"))
    else:
        path.unlink()
    assert clarify(plugin, card)["action"] == "block"
    path.write_bytes(PLAN.encode("utf-8"))
    visible(plugin, PLAN)
    assert clarify(plugin, card) is None
    approve(plugin, card)
    assert plugin._load_state("sk:unit-session").get("phase") == "executing"


def test_block_message_is_plain_and_does_not_offer_a_retry(submitted):
    plugin, _, card = submitted
    blocked = clarify(plugin, card)
    assert blocked["message"].startswith("The approval card")
    assert "plan_mode is blocked until you approve" not in blocked["message"]
    assert "next attempt" not in blocked["message"].lower()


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


def test_reply_from_another_activation_does_not_count(make_plugin, session_env, tmp_path,
                                                      monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    session_env["HERMES_SESSION_PLATFORM"] = "telegram"
    plugin = make_plugin("approval_card")
    key = "sk:unit-session"
    plugin._visible_replies[key] = [("old-activation", " ".join(PLAN.split()))]
    path = write_plan(plugin, PLAN)
    assert plugin.pre_tool_call("plan_mode", {"action": "submit", "path": str(path)}, **IDS) is None
    card = json.loads(plugin.tool({"action": "submit"}))
    assert not submission_state(plugin).get("shown_in_reply")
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
    path.write_bytes(PLAN.replace("pytest", "pytest -x").encode("utf-8"))
    assert clarify(plugin, card) is None  # the reply guard defers to the stale-digest check
    approve(plugin, card)
    assert submission_state(plugin).get("status") == "stale"


def test_shown_in_full_skips_the_reply_check(make_plugin, session_env, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    session_env["HERMES_SESSION_PLATFORM"] = "cli"
    plugin = make_plugin("approval_card")
    monkeypatch.setattr(plugin, "_shown_in_full", lambda *_, **__: True)
    path = write_plan(plugin, PLAN)
    assert plugin.pre_tool_call("plan_mode", {"action": "submit", "path": str(path)}, **IDS) is None
    card = json.loads(plugin.tool({"action": "submit"}))
    assert submission_state(plugin).get("shown_in_full") is True
    assert clarify(plugin, card) is None


def test_second_clarify_after_block_passes(submitted):
    plugin, _, card = submitted
    blocked = clarify(plugin, card, call_id="ask-1")
    assert blocked
    assert blocked["action"] == "block"
    assert submission_state(plugin).get("shown_guard_blocked") == submission_state(plugin).get("revision")
    card, verdict = reask(plugin, blocked, call_id="ask-2")
    assert verdict is None
    assert "Not seen this plan yet? Stop this turn" in card["clarify"]["question"]
    approve(plugin, card, call_id="ask-2")
    assert plugin._load_state("sk:unit-session").get("phase") == "executing"


def test_card_without_the_notice_opens_only_after_the_plan_was_shown(submitted):
    plugin, _, card = submitted
    assert clarify(plugin, card)["action"] == "block"
    assert "Use exactly these clarify args" in clarify(plugin, card)["message"]
    visible(plugin, PLAN)
    assert clarify(plugin, card) is None
    approve(plugin, card)
    assert plugin._load_state("sk:unit-session").get("phase") == "executing"


def test_new_revision_is_checked_again(submitted):
    plugin, path, card = submitted
    assert clarify(plugin, card, call_id="ask-1")["action"] == "block"
    path.write_bytes(PLAN.replace("pytest", "pytest -x").encode("utf-8"))
    assert plugin.pre_tool_call("plan_mode", {"action": "submit", "path": str(path)}, **IDS) is None
    second = json.loads(plugin.tool({"action": "submit"}))
    assert plugin._load_state("sk:unit-session")["revision"] == 2
    assert not submission_state(plugin).get("shown_guard_blocked")
    blocked = clarify(plugin, second, call_id="ask-2")
    assert blocked
    assert blocked["action"] == "block"
    assert reask(plugin, blocked, call_id="ask-3")[1] is None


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


def test_split_commentary_messages_do_not_count(submitted, commentary_config):
    plugin, _, card = submitted
    assert commentary_config["display"]["show_commentary"] is True
    half = len(PLAN) // 2
    items = [{"type": "message", "role": "assistant", "phase": "commentary",
              "content": [{"type": "output_text", "text": part}]}
             for part in (PLAN[:half], PLAN[half:])]
    plugin.post_api_request(
        assistant_message=SimpleNamespace(content="", codex_message_items=items, tool_calls=[]),
        platform="telegram", provider="openai-codex", session_id="s")
    blocked = clarify(plugin, card)
    assert blocked
    assert blocked["action"] == "block"
    assert "not been shown" in blocked["message"]


def test_a_hidden_think_block_after_commentary_does_not_count(submitted, commentary_config):
    pytest.importorskip("agent.agent_runtime_helpers", reason="needs the host's think-block stripper")
    plugin, _, card = submitted
    items = [{"type": "message", "role": "assistant", "phase": "commentary",
              "content": [{"type": "output_text", "text": "Here it comes."}]}]
    plugin.post_api_request(
        assistant_message=SimpleNamespace(content="<think>\n" + PLAN, codex_message_items=items, tool_calls=[]),
        platform="telegram", provider="openai-codex", session_id="s")
    assert clarify(plugin, card)["action"] == "block"


def test_commentary_enabled_mid_session_stays_hidden(submitted, commentary_config):
    plugin, _, card = submitted
    commentary_config["display"]["show_commentary"] = False
    post_codex_commentary(plugin, PLAN)
    blocked = clarify(plugin, card)
    assert blocked["action"] == "block"  # the session snapshot records the flag off
    commentary_config["display"]["show_commentary"] = True
    post_codex_commentary(plugin, PLAN)
    assert submission_state(plugin).get("shown_in_reply") is None
    assert not any(" ".join(PLAN.split()) in text
                   for _, text in plugin._visible_replies.get("sk:unit-session", []))
    assert reask(plugin, blocked)[1] is None  # the second attempt is allowed, but the commentary still does not count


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


def test_streamed_but_hidden_tool_call_prose_does_not_count(submitted, monkeypatch):
    plugin, _, card = submitted
    monkeypatch.setattr(pm, "_reply_displays_interim", lambda *_, **__: False)
    tool_message(plugin, PLAN, READ_CALL, first_chunk_at=1.0)
    assert clarify(plugin, card)["action"] == "block"


def test_tool_call_prose_counts_with_interim_messages(submitted, monkeypatch):
    plugin, _, card = submitted
    monkeypatch.setattr(pm, "_reply_displays_interim", lambda *_, **__: True)
    tool_message(plugin, PLAN, READ_CALL)
    assert clarify(plugin, card) is None


@pytest.mark.parametrize("host_shows_it", [True, False])
def test_clarify_call_prose_counts_without_interim_where_the_host_shows_it(submitted, monkeypatch, host_shows_it):
    plugin, _, card = submitted
    monkeypatch.setattr(pm, "_reply_displays_interim", lambda *_, **__: False)
    monkeypatch.setattr(pm, "_chat_shows_question_text", lambda: host_shows_it)  # Hermes 0.23.2 and later
    tool_message(plugin, PLAN, CLARIFY_CALL)
    assert (clarify(plugin, card) is None) == host_shows_it


def test_non_tui_commentary_reply_with_plan_allows_approval(submitted, non_tui_commentary_config):
    plugin, _, card = submitted
    assert non_tui_commentary_config["display"]["show_commentary"] is True
    post_codex_commentary(plugin, PLAN)
    assert clarify(plugin, card) is None


def test_non_tui_hidden_commentary_does_not_count(submitted, non_tui_commentary_config):
    plugin, _, card = submitted
    non_tui_commentary_config["display"]["show_commentary"] = False
    post_codex_commentary(plugin, PLAN)
    blocked = clarify(plugin, card)
    assert blocked
    assert blocked["action"] == "block"
    assert "not been shown" in blocked["message"]
