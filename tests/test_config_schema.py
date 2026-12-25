import json
from pathlib import Path


def test_nodejs_cookie_is_visible_in_plugin_config():
    schema_path = Path(__file__).resolve().parents[1] / "_conf_schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))

    cookie_config = schema["nodejs_cookie"]
    assert cookie_config["type"] == "string"
    assert cookie_config.get("invisible") is not True


def test_download_quality_is_configurable():
    schema_path = Path(__file__).resolve().parents[1] / "_conf_schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))

    download_quality = schema["download_quality"]
    assert download_quality["default"] == "lossless"
    assert "hires" in download_quality["options"]


def test_broadcast_settings_are_configurable():
    schema_path = Path(__file__).resolve().parents[1] / "_conf_schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))

    exclude = schema["broadcast_exclude_groups"]
    assert exclude["type"] == "string"
    assert exclude["default"] == ""

    interval = schema["broadcast_interval_seconds"]
    assert interval["type"] == "int"
    assert interval["default"] == 3
