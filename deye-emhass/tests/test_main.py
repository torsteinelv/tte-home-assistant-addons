import pytest

from app.main import parse_ranges


def test_parse_ranges():
    assert parse_ranges("140-180, 210,0xF4") == [(140, 180), (210, 210), (244, 244)]
    assert parse_ranges("") == []
    with pytest.raises(ValueError):
        parse_ranges("10-5")


def test_1x_options_are_migrated(tmp_path, monkeypatch):
    import json

    from app import main
    p = tmp_path / "options.json"
    p.write_text(json.dumps({"inverters": [], "ip": "10.0.0.1", "serialnumber": "123",
                             "control": {"min_soc": 20, "max_soc": 90}}))
    monkeypatch.setattr(main, "OPTIONS", p)
    opts = main.load_options()
    assert opts["inverters"] == [{"name": "inverter1", "host": "10.0.0.1", "serial": 123,
                                  "control": True}]


def test_min_soc_below_max_required(tmp_path, monkeypatch):
    import json

    from app import main
    p = tmp_path / "options.json"
    p.write_text(json.dumps({"inverters": [{"name": "a", "host": "h", "serial": 1}],
                             "control": {"min_soc": 50, "max_soc": 50}}))
    monkeypatch.setattr(main, "OPTIONS", p)
    with pytest.raises(ValueError):
        main.load_options()


def test_missing_entity_keys_mean_not_used(tmp_path):
    """A form that drops empty fields must not switch on SOC/current control."""
    import json
    import os
    import signal
    import subprocess
    import sys
    import time
    from pathlib import Path

    from tests.fake_logger import FakeLogger
    fake = FakeLogger(7, {150: 2300, 194: 1, 203: 5720, 204: 330, 205: 4500, 210: 0, 244: 2, 262: 5023})
    opts = {"inverters": [{"name": "inverter1", "host": "127.0.0.1", "serial": 7,
                           "port": fake.port, "control": True}],
            "poll_interval": 10, "publish_sensors": False,
            "control": {"enabled": True, "dry_run": False, "min_soc": 20, "max_soc": 90,
                        "max_charge_amps": 40, "allow_export_mode": True,
                        "export_entity": "input_boolean.x", "plan_max_age_minutes": 15}}
    (tmp_path / "o.json").write_text(json.dumps(opts))
    env = {**os.environ, "CONFIG_PATH": str(tmp_path / "o.json"), "SUPERVISOR_TOKEN": "x"}
    p = subprocess.Popen([sys.executable, "-m", "app.main"], cwd=Path(__file__).parents[1],
                         env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    time.sleep(4)
    p.send_signal(signal.SIGTERM)
    out, _ = p.communicate(timeout=60)
    fake.close()
    assert "Inputs: soc=- charge_amps=- export=input_boolean.x" in out, out
    assert all(r == 244 for r, _ in fake.writes), fake.writes
