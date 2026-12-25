"""LCM's four look-up tools run while planning; every other LCM tool stays blocked."""
import pytest

from test_levers import make_plugin
from test_plan_mode import session_env

LOOKUPS = ["lcm_recall", "lcm_grep", "lcm_describe", "lcm_expand"]
# Every other tool LCM-X 0.34.1 and hermes-lcm 1.0.0-rc.1 register, and near misses of the allowed names.
BLOCKED = [
    "lcm_query_state", "lcm_compute", "lcm_evidence_pack", "lcm_compile_evidence", "lcm_retrieve", "lcm_recent",
    "lcm_load_session", "lcm_status", "lcm_inspect", "lcm_doctor", "lcm_expand_query", "lcm_memory",
    "lcm_", "lcm_recall2", "LCM_RECALL", "lcm-recall", "lcm_recall ", "mcp_lcm_recall", "mcp__lcm__lcm_recall",
]


@pytest.mark.parametrize("profile", ["lean", "classic"])
def test_lookups_run_while_planning_and_the_rest_stays_blocked(make_plugin, profile):
    plugin = make_plugin(plan_profile=profile)
    plugin.command("on")
    for name in LOOKUPS:
        assert plugin.pre_tool_call(name, {"query": "the agreement"}) is None, name
    for name in BLOCKED:
        assert plugin.pre_tool_call(name, {"query": "the agreement"})["action"] == "block", name


def test_a_tool_action_entry_does_not_narrow_or_widen_a_lookup(make_plugin):
    plugin = make_plugin(extra_allowed_tools=["lcm_recall:read", "lcm_doctor:status"])
    plugin.command("on")
    assert plugin.pre_tool_call("lcm_recall", {"query": "x"}) is None
    assert plugin.pre_tool_call("lcm_doctor", {"action": "status"}) is None
    assert plugin.pre_tool_call("lcm_doctor", {"action": "repair"})["action"] == "block"


@pytest.mark.parametrize("value", [False, "off", "false", "no", "0", 0, "", "maybe", []])
@pytest.mark.parametrize("name", LOOKUPS)
def test_switched_off_the_lookups_are_blocked_and_the_reason_is_given(make_plugin, name, value):
    plugin = make_plugin(lcm_lookups=value)
    plugin.command("on")
    blocked = plugin.pre_tool_call(name, {"query": "x"})
    assert blocked["action"] == "block"
    assert "lcm_lookups" in blocked["message"]
    assert plugin.pre_tool_call("session_search", {"query": "x"}) is None
    plugin.command("off")
    assert plugin.pre_tool_call(name, {"query": "x"}) is None


@pytest.mark.parametrize("value", [True, "on", "true", "Yes", 1, None])
def test_switched_on_or_unset_nothing_changes(make_plugin, value):
    plugin = make_plugin(lcm_lookups=value)
    plugin.command("on")
    assert [plugin.pre_tool_call(name, {"query": "x"}) for name in LOOKUPS] == [None] * 4
    assert plugin.pre_tool_call("lcm_doctor", {})["action"] == "block"


def test_a_lookup_listed_by_the_user_stays_allowed(make_plugin):
    plugin = make_plugin(lcm_lookups=False, extra_allowed_tools=["lcm_grep", "lcm_recall:read"])
    plugin.command("on")
    assert plugin.pre_tool_call("lcm_grep", {"query": "x"}) is None
    assert plugin.pre_tool_call("lcm_recall", {"query": "x", "action": "read"})["action"] == "block"
