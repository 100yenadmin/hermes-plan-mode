"""extra_allowed_tools entries of the form ``tool:action`` allow only calls whose ``action`` is exactly that string."""
import json

import pytest

from plan_mode import plugin as pm
from test_levers import IDS, make_plugin
from test_plan_mode import _submit_result, plan_profile, plugin, session_env, submitted_plan

ONLY = ["wakes:respond", "wakes:list"]


@pytest.fixture
def planning(plugin, session_env, tmp_path):
    """Turn planning on with these extra_allowed_tools and return the check Hermes runs before a tool call."""
    session_env["TERMINAL_CWD"] = str(tmp_path)

    def start(entries):
        plugin.ctx.settings["extra_allowed_tools"] = entries
        assert "Plan mode is on" in plugin.command("on")
        return plugin.pre_tool_call

    return start


def blocked(result):
    return isinstance(result, dict) and result["action"] == "block" and result["message"].startswith("Plan mode is on: ")


def test_only_the_listed_actions_run(planning):
    check = planning(ONLY)
    assert check("wakes", {"action": "respond", "outcome": "done", "notify": True}) is None
    assert check("wakes", {"action": "list"}) is None
    for action in ("create", "update", "cancel", "off"):
        assert blocked(check("wakes", {"action": action}))
    assert blocked(check("terminal", {"command": "ls", "action": "list"}))
    assert blocked(check("write_file", {"path": "/etc/x", "content": "", "action": "list"}))


@pytest.mark.parametrize("action", ["List", "LIST", " list", "list ", "list\n", "\u200blist", "lis", "list,create", ""])
def test_the_action_must_match_exactly(planning, action):
    assert blocked(planning(ONLY)("wakes", {"action": action}))


@pytest.mark.parametrize("action", [["list"], {"list": True}, {"action": "list"}, 1, 0, 1.0, None, True, False, b"list"],
                         ids=repr)
def test_an_action_of_another_type_is_refused(planning, action):
    # The entry also lists what the value looks like as text, so turning it into a string would let it through.
    check = planning([*ONLY, "wakes:" + str(action).replace(" ", "").replace(":", "")])
    assert blocked(check("wakes", {"action": action}))


@pytest.mark.parametrize("args", [None, {}, "list", '{"action": "list"}', ["action", "list"], [{"action": "list"}],
                                  {"Action": "list"}, {" action": "list"}, {"arguments": {"action": "list"}},
                                  {"arguments": '{"action": "list"}'}, {"op": "list"}], ids=repr)
def test_a_missing_action_or_arguments_that_are_no_dict_are_refused(planning, args):
    assert blocked(planning(ONLY)("wakes", args))


@pytest.mark.parametrize("entry", ["wakes:", ":list", "wakes:list:x", "wakes::list", ":wakes:list", "wakes:list:", ":", "::", "   ",
                                   "", "wakes :list", "wakes: list", "wakes:list create", {"wakes": "list"}, ["wakes:list"],
                                   ["wakes"], None, 7, True], ids=repr)
def test_a_malformed_entry_allows_nothing(planning, plugin, entry):
    check = planning([entry])
    for tool in ("wakes", "wakes:list", ":wakes", "wakes:", "", "list", str(entry).strip()):
        for args in ({"action": "list"}, {"action": "x"}, {"action": "list:x"}, {"action": ""}, {"action": " list"}, {}):
            assert blocked(check(tool, args)), (tool, args)
    assert "Exception:" not in plugin.command("on")


@pytest.mark.parametrize("entries", ["wakes:list", {"wakes": ["list"]}, ("wakes:list",), None])
def test_a_setting_that_is_no_list_allows_nothing(planning, entries):
    assert blocked(planning(entries)("wakes", {"action": "list"}))


def test_a_tool_name_with_a_colon_is_never_allowed(planning):
    check = planning(["wakes:list", "mcp:wakes:list"])
    for tool in ("wakes:list", "mcp:wakes", "mcp:wakes:list", "mcp"):
        assert blocked(check(tool, {"action": "list"})), tool


@pytest.mark.parametrize("tool", ["Wakes", " wakes", "wakes ", "mcp_wakes", "mcp__x__wakes", "wake", "tool_call"])
def test_another_tool_name_is_refused(planning, tool):
    assert blocked(planning(ONLY)(tool, {"action": "list"}))


def test_each_tool_keeps_its_own_actions(planning):
    check = planning(["wakes:respond", "notes:list"])
    assert check("wakes", {"action": "respond"}) is None and check("notes", {"action": "list"}) is None
    assert blocked(check("wakes", {"action": "list"})) and blocked(check("notes", {"action": "respond"}))


def test_a_star_is_no_wildcard(planning):
    assert blocked(planning(["wakes:*"])("wakes", {"action": "create"}))


def test_a_plain_entry_still_allows_the_whole_tool(planning, plugin):
    check = planning([" wakes ", "wakes:list", "other"])
    for args in ({"action": "create"}, {"action": "list"}, {}, None):
        assert check("wakes", args) is None and check("other", args) is None
    assert "Exception: this configuration allows other, wakes." in plugin.command("on")


@pytest.mark.parametrize("tool,args", [
    ("write_file", {"path": "/etc/x", "content": ""}), ("patch", {"path": "/etc/x", "old_string": "a", "new_string": "b"}),
    ("text_to_speech", {"text": "hi", "output_path": "/etc/x"}), ("terminal", {"command": "rm x"}),
    ("execute_code", {"code": "1"}), ("delegate_task", {"goal": "x"})])
def test_a_made_up_action_does_not_open_a_tool_without_actions(planning, plugin, tool, args):
    check = planning([f"{tool}:go"])
    assert blocked(check(tool, {**args, "action": "go"}))
    assert "Exception:" not in plugin.command("on")


def test_an_entry_for_a_tool_that_is_always_allowed_takes_nothing_away(planning, plugin):
    check = planning(["todo_list:x", "plan_mode:status"])
    assert check("todo_list", {"todos": []}) is None and check("plan_mode", {"action": "inspect"}) is None
    assert "Exception:" not in plugin.command("on")


def test_the_refusal_names_what_is_allowed(planning):
    check = planning(ONLY)
    message = check("wakes", {"action": "create"})["message"]
    assert "wakes works only with action respond, list." in message
    assert "do not retry" not in message
    assert "respond" not in check("other", {"action": "create"})["message"]


def test_a_helper_is_held_to_the_same_actions(planning, monkeypatch):
    check = planning(ONLY)
    monkeypatch.setattr(pm, "_delegated_child", lambda: True)
    assert check("wakes", {"action": "list"}) is None
    assert blocked(check("wakes", {"action": "create"}))


def test_a_waiting_and_a_rejected_plan_keep_the_limit(plugin, submitted_plan):
    plugin.ctx.settings["extra_allowed_tools"] = ONLY
    told = "Exception: this configuration allows wakes (only respond, list)."
    assert told in plugin.pre_llm_call(session_id="s1")["context"]
    plugin.pre_tool_call("plan_mode", {"action": "submit"}, session_id="s1", tool_call_id="submit-1")
    _submit_result(plugin)
    assert plugin._load_state("sk:unit-session")["submission"]["status"] == "awaiting"
    assert plugin.pre_tool_call("wakes", {"action": "respond"}) is None
    assert blocked(plugin.pre_tool_call("wakes", {"action": "create"}))
    plugin.command("reject add a rollback")
    assert plugin._load_state("sk:unit-session")["submission"]["status"] == "rejected"
    assert told in plugin.pre_llm_call(session_id="s1")["context"]
    assert plugin.pre_tool_call("wakes", {"action": "respond"}) is None
    assert blocked(plugin.pre_tool_call("wakes", {"action": "create"}))


def test_leaving_plan_mode_ends_the_limit(planning, plugin):
    check = planning(ONLY)
    assert blocked(check("wakes", {"action": "create"}))
    plugin.command("off")
    assert check("wakes", {"action": "create"}) is None


@pytest.mark.parametrize("profile", ["classic", "lean"])
def test_the_user_and_the_agent_are_told_what_is_allowed(make_plugin, profile):
    told = "Exception: this configuration allows other, wakes (only respond, list)."
    entries = ["wakes:respond", "other", "wakes:list", "wakes:list", "bad:"]
    plugin = make_plugin(plan_profile=profile, extra_allowed_tools=entries)
    assert told in plugin.command("on")
    assert plugin.pre_llm_call(**IDS)["context"].count(told) == 1  # /planmode on answers the user only
    plugin = make_plugin(plan_profile=profile, extra_allowed_tools=entries)
    assert json.loads(plugin.tool({"action": "on"}))["message"].count(told) == 1


def test_the_note_is_unchanged_without_an_action_entry(make_plugin):
    plugin = make_plugin(extra_allowed_tools=["wakes"])
    plugin.command("on")
    assert "Exception:" not in plugin.pre_llm_call(**IDS)["context"]


@pytest.mark.parametrize("entry,dropped", [("mcp_github:read", True), ("wakes:list", False), ("mcp_github:", False),
                                           ("terminal:ls", False)])
def test_the_blocked_tools_sentence_stays_true(make_plugin, entry, dropped):
    plugin = make_plugin(extra_allowed_tools=[entry])
    assert ("blocked_tools" not in plugin._note_levers()) is dropped
