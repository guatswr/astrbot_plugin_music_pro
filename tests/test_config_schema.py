import json
from pathlib import Path


def test_nodejs_cookie_is_visible_in_plugin_config():
    schema_path = Path(__file__).resolve().parents[1] / "_conf_schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))

    cookie_config = schema["nodejs_cookie"]
    assert cookie_config["type"] == "string"
    assert cookie_config.get("invisible") is not True
