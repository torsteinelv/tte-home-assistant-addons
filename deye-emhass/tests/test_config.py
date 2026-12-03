"""config.yaml defaults must satisfy the schema (Supervisor refuses to start otherwise)."""

from pathlib import Path

import yaml

CFG = yaml.safe_load((Path(__file__).parents[1] / "config.yaml").read_text())


def required(schema, options, path=""):
    for key, spec in schema.items():
        here = f"{path}{key}"
        optional = isinstance(spec, str) and spec.endswith("?")
        if optional:
            continue
        assert key in options, f"option {here} has no default but is required"
        if isinstance(spec, dict):
            required(spec, options[key], here + ".")


def test_defaults_cover_required_schema_keys():
    required(CFG["schema"], CFG["options"])


def test_versions_and_slug():
    assert CFG["slug"] == "deye-emhass"
    assert CFG["timeout"] >= 30
