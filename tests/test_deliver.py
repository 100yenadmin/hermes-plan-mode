"""The plugin sends the plan itself when the user has not seen it, then lets the approval card open."""

import json
import random
import threading
import time
from types import SimpleNamespace

import pytest

from plan_mode import deliver
from plan_mode import plugin as pm
from test_levers import make_plugin, write_plan  # noqa: F401 - fixture
from test_plan_mode import session_env  # noqa: F401 - fixture
from test_plan_shown_guard import (  # noqa: F401 - fixtures
    IDS, PLAN, approve, clarify, no_review_offer, reask, submission_state, submitted, visible,
)

KEY = "sk:unit-session"


class Chat:
    """The host's post_message: records what the chat got. ``fail_at`` refuses that part (0-based)."""

    def __init__(self, plugin, surface="telegram", fail_at=None):
        self.plugin, self.texts, self.fail_at, self.locked = plugin, [], fail_at, []
        plugin.ctx.post_message = self.post
        plugin.ctx.session_surface = lambda: surface

    def post(self, text):
        free = self.plugin._lock.acquire(blocking=False)
        self.locked.append(not free)
        if free:
            self.plugin._lock.release()
        if self.fail_at == len(self.texts):
            return SimpleNamespace(ok=False, error="send_failed")
        self.texts.append(text)
        return SimpleNamespace(ok=True, message_id=str(len(self.texts)))


def test_unseen_plan_is_sent_and_the_card_opens_at_once(submitted):
    plugin, path, card = submitted
    chat = Chat(plugin)
    assert clarify(plugin, card) is None
    assert chat.texts == [f"Plan rev 1: {path.name}\n\n{PLAN.strip()}"]
    assert chat.locked == [False]  # sent without the state lock
    approve(plugin, card)
    assert plugin._load_state(KEY).get("phase") == "executing"


def test_a_plan_the_user_saw_is_not_sent_again(submitted):
    plugin, _, card = submitted
    chat = Chat(plugin)
    visible(plugin, PLAN)
    assert clarify(plugin, card) is None
    assert chat.texts == []


def test_plan_is_sent_once_per_revision(submitted):
    plugin, path, card = submitted
    chat = Chat(plugin)
    assert clarify(plugin, card, call_id="a") is None
    plugin._open_asks.clear()  # a restart forgets open cards and shown replies
    plugin._visible_replies.clear()
    assert clarify(plugin, card, call_id="b") is None
    assert len(chat.texts) == 1
    plugin._open_asks.clear()
    path.write_text(PLAN.replace("pytest", "pytest -x"), encoding="utf-8")
    assert plugin.pre_tool_call("plan_mode", {"action": "submit", "path": str(path)}, **IDS) is None
    second = json.loads(plugin.tool({"action": "submit"}))
    assert clarify(plugin, second, call_id="c") is None
    assert len(chat.texts) == 2 and "pytest -x" in chat.texts[1]


@pytest.mark.parametrize("change", ["edit", "delete"])
def test_only_the_submitted_text_is_ever_sent(submitted, change):
    plugin, path, card = submitted
    chat = Chat(plugin)
    if change == "edit":
        path.write_text(PLAN + "\n- something nobody submitted\n", encoding="utf-8")
    else:
        path.unlink()
    card, verdict = reask(plugin, clarify(plugin, card))
    assert verdict is None and chat.texts == []
    approve(plugin, card)
    assert submission_state(plugin).get("status") == "stale"


@pytest.mark.parametrize("fail_at", [0, 1])
def test_a_missing_part_counts_as_not_shown(make_plugin, session_env, tmp_path, monkeypatch, fail_at):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    session_env["HERMES_SESSION_PLATFORM"] = "telegram"
    plugin = make_plugin("approval_card")
    path = write_plan(plugin, PLAN + "\n".join(f"- step {n}: change file_{n}.py and test it" for n in range(100)))
    assert plugin.pre_tool_call("plan_mode", {"action": "submit", "path": str(path)}, **IDS) is None
    card = json.loads(plugin.tool({"action": "submit"}))
    chat = Chat(plugin, fail_at=fail_at)
    blocked = clarify(plugin, card)
    assert blocked["action"] == "block" and len(chat.texts) == fail_at
    assert not submission_state(plugin).get("shown_in_reply")
    chat.fail_at = None
    card, verdict = reask(plugin, blocked)
    assert verdict is None and len(chat.texts) == fail_at  # never sent twice
    assert "Stop this turn (/stop in chats), then send /planmode show" in card["clarify"]["question"]


@pytest.mark.parametrize("surface", ["cli", "tui", "desktop", "sms", "api_server", "webhook", "cron", ""])
def test_other_surfaces_keep_the_single_block(submitted, surface):
    plugin, _, card = submitted
    chat = Chat(plugin, surface)
    assert reask(plugin, clarify(plugin, card))[1] is None
    assert chat.texts == []


@pytest.mark.parametrize("key, sent", [("agent:main:telegram:group:-100:77", 1), ("agent:main:slack:dm:D1", 0)])
def test_plan_goes_only_to_the_thread_of_the_card(submitted, session_env, monkeypatch, key, sent):
    plugin, _, card = submitted
    chat = Chat(plugin)
    reader = pm._session_reader()
    values = {"HERMES_SESSION_THREAD_ID": "77", "HERMES_SESSION_KEY": key}
    unseen = []
    real = plugin._send_unseen_plan

    def send(plan):
        unseen.append(plan)
        with monkeypatch.context() as patch:
            patch.setattr(pm, "_session_reader", lambda: lambda name, default="": values.get(name, reader(name, default)))
            return real(plan)
    plugin._send_unseen_plan = send
    verdict = clarify(plugin, card)
    assert len(unseen) == 1 and len(chat.texts) == sent
    assert (verdict is None) is bool(sent)


def test_hosts_without_plugin_messages_keep_the_single_block(submitted):
    plugin, _, card = submitted
    if hasattr(plugin.ctx, "post_message"):
        plugin.ctx.post_message = None
    assert reask(plugin, clarify(plugin, card))[1] is None


@pytest.mark.parametrize("act", ["off", "approve", "reject too long"])
def test_no_card_opens_when_the_user_acted_while_the_plan_was_sent(submitted, act):
    plugin, _, card = submitted
    chat = Chat(plugin)
    plugin.ctx.post_message = lambda text: (plugin.command(act), chat.post(text))[1]
    verdict = clarify(plugin, card)
    assert verdict["action"] == "block" and "Don't open this approval card" in verdict["message"]
    assert (plugin._load_state(KEY).get("phase") == "executing") is (act == "approve")


@pytest.mark.parametrize("arrives", [True, False])
def test_a_second_card_waits_while_the_plan_is_sent(submitted, arrives):
    plugin, _, card = submitted
    chat, second = Chat(plugin, fail_at=None if arrives else 0), []

    def post(text):
        second.append(clarify(plugin, card, call_id="second"))
        return chat.post(text)
    plugin.ctx.post_message = post
    verdict = clarify(plugin, card, call_id="first")
    assert len(second) == 1 and "is being sent" in second[0]["message"]
    if not arrives:
        card, verdict = reask(plugin, verdict, call_id="first")
    assert verdict is None
    approve(plugin, card, call_id="first")
    assert plugin._load_state(KEY).get("phase") == "executing"


def test_a_restart_while_the_plan_is_sent_keeps_the_notice(submitted):
    plugin, _, card = submitted
    chat = Chat(plugin)

    def post(text):
        raise SystemExit  # the process dies here; only what was saved before survives
    plugin.ctx.post_message = post
    saved = []
    real = plugin._save_state
    plugin._save_state = lambda key, state: (real(key, state), saved.append(json.dumps(plugin._load_state(key))))
    clarify(plugin, card)
    plugin._save_state = real
    plugin.ctx.state.set(pm._state_storage_key(KEY), json.loads(saved[0]))
    plugin._sending_plans.clear()
    plugin.ctx.post_message = chat.post
    blocked = clarify(plugin, card)
    assert blocked["action"] == "block" and "Stop this turn (/stop in chats), then send /planmode show" in blocked["message"]
    assert chat.texts == []  # not sent a second time


def test_a_plan_shown_after_a_failed_send_opens_with_either_question(submitted):
    plugin, _, plain = submitted
    Chat(plugin, fail_at=0)
    blocked = clarify(plugin, plain)
    visible(plugin, PLAN)
    noticed, verdict = reask(plugin, blocked, call_id="a")
    assert verdict is None
    plugin._open_asks.clear()
    assert clarify(plugin, plain, call_id="b") is None
    approve(plugin, plain, call_id="b")
    assert plugin._load_state(KEY).get("phase") == "executing"
    assert noticed["clarify"]["question"] != plain["clarify"]["question"]


def test_an_exception_while_deciding_blocks(submitted, monkeypatch):
    plugin, _, card = submitted
    Chat(plugin)
    monkeypatch.setattr(plugin, "_save_state", _raise_after(plugin._save_state, 1))
    assert clarify(plugin, card)["action"] == "block"


def _raise_after(real, count):
    calls = []

    def save(*args, **kwargs):
        calls.append(1)
        if len(calls) > count:
            raise OSError("disk full")
        return real(*args, **kwargs)
    return save


def test_a_slow_chat_is_given_up_on_and_nothing_more_is_sent():
    sent, release = [], threading.Event()

    def post(text):
        sent.append(text)
        release.wait(5)
        return SimpleNamespace(ok=True)

    started = time.monotonic()
    assert deliver.send_plan(post, "Plan", "word " * 2000, seconds=0.1) is False
    assert time.monotonic() - started < 2
    release.set()
    time.sleep(0.1)
    assert len(sent) == 1


def test_a_plan_with_too_many_parts_is_not_sent():
    sent = []
    assert deliver.send_plan(lambda text: sent.append(text), "Plan", "x" * 1800 * 20) is False
    assert sent == []


def code(line, count):
    return "Intro\n\n```python\n" + "\n".join(f"{line} {n}" for n in range(count)) + "\n```\n\nEnd"


TEXTS = {
    "short": "# Plan\n\nOne line.",
    "steps": "\n".join(f"- step {n}: do the thing" for n in range(400)),
    "blank lines": "\n\n\n".join(f"Paragraph {n}." for n in range(500)),
    "japanese": "\n".join(f"- 手順{n}: 設定ファイルを変更してテストする" for n in range(200)),
    "emoji": "\n".join("🌱" * 40 for _ in range(60)),
    "code": code("value =", 500),
    "wide code": code("x" * 1700, 6),
    "tildes": "~~~~\n" + "\n".join(f"``` {n}" for n in range(600)) + "\n~~~~",
}


@pytest.mark.parametrize("name", TEXTS)
def test_parts_fit_and_keep_every_line(name):
    text = TEXTS[name]
    parts = deliver.split_plan(text)
    assert parts and all(len(part.encode()) <= deliver.PART_BYTES for part in parts)
    marks = ("```", "~~~~") if name != "tildes" else ("~~~~",)
    kept = lambda value: [line for line in value.splitlines() if line.strip() and not line.startswith(marks)]
    assert [line for part in parts for line in kept(part)] == kept(text)
    assert all(sum(line.startswith(marks) for line in part.splitlines()) % 2 == 0 for part in parts)


@pytest.mark.parametrize("line", ["word " * 1500, "x" * 5000, "計画" * 1500, "🌱" * 1500])
def test_an_overlong_line_goes_on_in_the_next_message_without_a_line_break(line):
    parts = deliver.split_plan(f"# Plan\n\n{line}\n\nEnd")
    assert all(len(part.encode()) <= deliver.PART_BYTES for part in parts)
    assert parts[0] == "# Plan\n" and "".join(parts[1:]).replace("\n", "") == f"{line}End"
    assert not any("\n" in part for part in parts[1:-1])


def test_plans_with_many_code_blocks_are_never_given_up():
    dice = random.Random(125)
    for _ in range(400):
        text = "\n".join(f"{n}. {'change ' * dice.randint(1, 12)}\n\n```sh\nrun {'x' * dice.randint(1, 60)}\n```\n" for n in range(30))
        parts = deliver.split_plan(text)
        assert parts and all(len(part.encode()) <= deliver.PART_BYTES for part in parts)
        kept = [line for part in parts for line in part.splitlines() if line.strip() and not line.startswith("```")]
        assert kept == [line for line in text.splitlines() if line.strip() and not line.startswith("```")]


def test_code_in_one_line_at_the_end_is_kept():
    line = "```--dry-run``` is mandatory."
    parts = deliver.split_plan("word " * 359 + line)
    assert "".join(parts).endswith(line)


def test_plan_mode_switched_off_right_after_sending_opens_no_card(submitted):
    plugin, _, card = submitted
    Chat(plugin)
    real, calls = plugin._pre_tool_call, []

    def decide(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            plugin.command("off")
        return real(*args, **kwargs)
    plugin._pre_tool_call = decide
    assert "Don't open this approval card" in clarify(plugin, card)["message"] and len(calls) == 2


def test_an_overlong_command_is_never_cut():
    for indent in ("    ", "\t", " \t", "   \t"):
        assert deliver.split_plan(f"Run:\n\n{indent}curl " + "x" * 2100 + "\n\nEnd") == []
    assert deliver.split_plan("Run:\n\n```sh\ncurl " + "x" * 2000 + "\n```") == []


def test_only_chats_that_deliver_a_part_whole_are_used():
    left_out = {"sms", "irc", "matrix", "google_chat", "cli", "tui", "desktop", "local", "api_server", "webhook", "cron"}
    assert not deliver.SURFACES & left_out and "telegram" in deliver.SURFACES


def test_real_adapters_take_a_part_whole():
    """Hermes cuts a longer plugin message and still reports success, so check its own limits."""
    host = pytest.importorskip("gateway.plugin_messages", reason="needs a host with plugin messages")
    from importlib import import_module
    checked = []
    for name in sorted(deliver.SURFACES):
        try:
            module = import_module(f"plugins.platforms.{name}.adapter")
        except ImportError:
            continue
        for value in vars(module).values():
            if (isinstance(value, type) and value.__module__ == module.__name__
                    and callable(getattr(value, "max_message_length_for_chat", None))):
                adapter = value.__new__(value)
                for text in ("x" * deliver.PART_BYTES, "計" * (deliver.PART_BYTES // 3), "🌱" * (deliver.PART_BYTES // 4)):
                    assert host._fit(adapter, "1", text) == text, name
                checked.append(name)
    assert {"telegram", "discord"} <= set(checked)
