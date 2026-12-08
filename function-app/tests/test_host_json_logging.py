"""host.json log levels name real functions, and every background function logs its activity."""
import json
from pathlib import Path

APP = Path(__file__).resolve().parents[1]
LEVELS = json.loads((APP / "host.json").read_text())["logging"]["logLevel"]


def _functions():
    out = {}
    for spec in APP.glob("*/function.json"):
        bindings = json.loads(spec.read_text())["bindings"]
        out[spec.parent.name] = {b["type"] for b in bindings}
    return out


def test_host_json_log_levels_name_existing_functions():
    names = set(_functions())
    for key in LEVELS:
        if key.startswith("Function."):
            assert key.split(".")[1] in names, f"host.json names a missing function: {key}"


def test_background_functions_log_information():
    for name, types in _functions().items():
        if types & {"timerTrigger", "queueTrigger"}:
            assert LEVELS.get(f"Function.{name}.User") == "Information", name
