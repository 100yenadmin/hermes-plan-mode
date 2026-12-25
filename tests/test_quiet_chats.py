"""Text between tool calls counts as seen only where Hermes really sends it: the plugin must give Hermes' own answer."""
import json
from types import SimpleNamespace

import pytest

import plan_mode.plugin as pm
from test_approval_card import ask_args, submit
from test_levers import make_plugin, write_plan  # noqa: F401 - fixture
from test_plan_mode import session_env  # noqa: F401 - fixture

registry = pytest.importorskip("gateway.platform_registry", reason="needs the host's platform registry")
pytest.importorskip("hermes_cli.config_effective", reason="needs the host's config reader")

# display_tier as each bundled platform registers it
TIERS = {"telegram": "high", "discord": "high", "slack": "medium", "whatsapp": "medium", "matrix": "medium", "mattermost": "medium",
         "signal": "low", "whatsapp_cloud": "low", "bluebubbles": "low", "sms": "minimal", "email": "minimal", "irc": ""}
QUIET = ["mattermost", "signal", "whatsapp_cloud", "bluebubbles", "sms", "email"]
FLAG = "interim_assistant_messages"


@pytest.fixture
def host(monkeypatch, tmp_path):
    """A gateway with its platforms registered, and a config file of its own."""
    monkeypatch.setattr(registry, "platform_registry", SimpleNamespace(
        get=lambda name: SimpleNamespace(display_tier=TIERS[name], display_overrides=None) if name in TIERS else None))
    monkeypatch.setattr(pm, "_tui_ui_session_id", lambda: "")
    home = tmp_path / "hermes"
    home.mkdir()

    def write(display=None):
        monkeypatch.setenv("HERMES_HOME", str(home))
        (home / "config.yaml").write_text(json.dumps({} if display is None else {"display": display}), encoding="utf-8")
    return write


@pytest.mark.parametrize("display", [
    None, {"show_commentary": True}, {FLAG: True}, {FLAG: False}, {"platforms": {"signal": {FLAG: True}, "telegram": {FLAG: False}}},
    {"platforms": {"mattermost": {FLAG: True}}}, {FLAG: True, "platforms": {"mattermost": {FLAG: False}, "sms": {"streaming": True}}},
], ids=["nothing-set", "other-setting", "all-on", "all-off", "two-chats", "mattermost-on", "mixed"])
def test_the_answer_is_the_hosts_own(host, display):
    run = pytest.importorskip("gateway.run", reason="needs the gateway")
    host(display)
    config = {} if display is None else {"display": display}
    own = {name: run._resolve_gateway_display_bool(config, name, FLAG, default=True, platform=name,
                                                   require_platform_override_for={"mattermost"}) for name in TIERS}
    assert {name: pm._reply_displays_interim(name) for name in TIERS} == own


@pytest.mark.parametrize("platform", TIERS)
def test_a_plan_beside_the_submit_call(host, make_plugin, session_env, platform):
    host()
    session_env["HERMES_SESSION_PLATFORM"] = platform
    plugin = make_plugin("approval_card")
    host()  # make_plugin sets a home of its own
    path = write_plan(plugin)
    plugin.post_api_request(platform=platform, session_id="s", assistant_message={
        "content": path.read_text(encoding="utf-8"), "tool_calls": [{"function": {"name": "plan_mode", "arguments": "{}"}}]})
    verdict = plugin.pre_tool_call("clarify", ask_args(submit(plugin, path)), tool_call_id="ask")
    if platform in QUIET:
        assert verdict["action"] == "block" and "has not been shown" in verdict["message"]
    else:
        assert verdict is None
