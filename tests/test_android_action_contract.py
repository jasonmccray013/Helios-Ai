import ast
import re
from pathlib import Path

from actions.helios_ai_connect import ANDROID_ACTION_PARAMETERS, _required_capabilities_for_action


ROOT = Path(__file__).resolve().parents[1]
ANDROID = ROOT / "helios-ai-connect-android/app/src/main/java/com/heliosai/connect"


def test_advertised_actions_match_android_handler():
    handler = (ANDROID / "commands/DeviceCommandHandler.kt").read_text()
    dispatch = handler.split("return when (action.lowercase()) {", 1)[1].split("else ->", 1)[0]
    actions = set(re.findall(r'"([^"]+)"\s*->', dispatch))

    state = (ANDROID / "core/AgentStateStore.kt").read_text()
    initial = state.split("val INITIAL = listOf(", 1)[1].split(")", 1)[0]
    capabilities = re.findall(r'"([^"]+)"', initial)

    tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))
    descriptions = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            try:
                values = {ast.literal_eval(k): ast.literal_eval(v) for k, v in zip(node.keys, node.values)}
            except (ValueError, TypeError):
                continue
            if values.get("name") == "connect_execute":
                descriptions.append(values["description"])
    assert len(descriptions) == 1
    advertised = descriptions[0].split("Supported actions: ", 1)[1].split(".", 1)[0].split(", ")
    assert len(actions) == len(capabilities) == len(advertised) == len(ANDROID_ACTION_PARAMETERS)
    assert actions == set(capabilities) == set(advertised) == set(ANDROID_ACTION_PARAMETERS)
    for action in actions:
        assert _required_capabilities_for_action(action) == [action]


def test_no_pc_pairing_button():
    source = (ROOT / "ui.py").read_text(encoding="utf-8")
    assert "_cs_pc_btn" not in source
    assert "_cs_android_btn.clicked.connect(self._cinema_select_android)" in source
