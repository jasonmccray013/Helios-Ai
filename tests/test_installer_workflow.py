import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_installer_workflow_references_existing_specs():
    workflow = (ROOT / ".github/workflows/build-all-platforms.yml").read_text()
    assert "Evo" not in workflow
    specs = re.findall(r"installer/[\w-]+(?:_[\w-]+)?\.spec", workflow)
    assert {"installer/Helios-Ai.spec", "installer/Helios-Ai_Setup.spec"} <= set(specs)
    assert all((ROOT / spec).is_file() for spec in specs)
