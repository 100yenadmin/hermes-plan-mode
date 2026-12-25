"""In a chat the card doesn't name /planmode show: Hermes doesn't run it while the card is open (#139)."""
import pytest

from test_approval_card import APPROVE, answer_card, ask_args, no_review_offer, state, submit  # noqa: F401 - fixture
from test_levers import make_plugin, write_plan  # noqa: F401 - fixture
from test_plan_mode import session_env, show_plan  # noqa: F401 - fixture

HINT = "Full plan: /planmode show"
CHATS = ["telegram", "discord", "slack", "matrix", "sms", " Telegram "]


@pytest.mark.parametrize("platform", CHATS)
def test_a_chat_card_has_no_hint_and_still_approves(make_plugin, session_env, platform):
    session_env["HERMES_SESSION_PLATFORM"] = platform
    plugin = make_plugin("approval_card")
    path = write_plan(plugin)
    show_plan(plugin, path, platform=platform)
    card = submit(plugin, path)
    submission = state(plugin)["submission"]
    assert card["clarify"]["question"] == f"Approve plan rev 1 (parser.md)? [plan-mode {submission['clarify']['nonce']}]"
    assert "approved plan rev 1" in answer_card(plugin, card, APPROVE)
    assert not state(plugin).get("active")


def test_a_revised_chat_card_still_says_what_changed(make_plugin, session_env):
    session_env["HERMES_SESSION_PLATFORM"] = "telegram"
    plugin = make_plugin("approval_card")
    path = write_plan(plugin)
    submit(plugin, path)
    path.write_bytes(b"# Parser plan\n\n## Steps\n1. Change parser.py\n")
    question = submit(plugin, path)["clarify"]["question"]
    assert "? Changed since rev 1: +" in question and ". [plan-mode " in question
    assert HINT not in question


def test_a_chat_card_for_an_unseen_plan_names_the_way_that_works(make_plugin, session_env):
    session_env["HERMES_SESSION_PLATFORM"] = "telegram"
    plugin = make_plugin("approval_card")
    card = submit(plugin, write_plan(plugin))
    blocked = plugin.pre_tool_call("clarify", ask_args(card), tool_call_id="ask")
    assert blocked["action"] == "block"
    question = state(plugin)["submission"]["clarify"]["question"]
    assert HINT not in question
    assert question.count("/planmode show") == 1
    assert "Stop this turn (/stop in chats), then send /planmode show." in question


@pytest.mark.parametrize("platform", ["", "cli", "terminal", "tui", "desktop"])
def test_other_cards_keep_the_hint(make_plugin, session_env, platform):
    session_env["HERMES_SESSION_PLATFORM"] = platform
    plugin = make_plugin("approval_card")
    assert HINT in submit(plugin, write_plan(plugin))["clarify"]["question"]
