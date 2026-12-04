"""Run the real main loop against the simulated logger, then stop it with SIGTERM."""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from tests.fake_logger import FakeLogger


def test_main_loop_runs_and_stops(tmp_path: Path):
    fake = FakeLogger(42, {150: 2300, 194: 1, 203: 5720, 204: 330, 205: 4500, 210: 0, 244: 2, 262: 5023})
    opts = {
        "inverters": [{"name": "inverter1", "host": "127.0.0.1", "serial": 42,
                       "port": fake.port, "control": True}], "poll_interval": 10, "publish_sensors": False,
        "control": {"enabled": True, "dry_run": True, "min_soc": 20, "max_soc": 90,
                    "max_charge_amps": 40, "allow_export_mode": False,
                    "plan_max_age_minutes": 15},
        "dump_registers": "244",
    }
    (tmp_path / "options.json").write_text(json.dumps(opts))
    env = {**os.environ, "CONFIG_PATH": str(tmp_path / "options.json"), "SUPERVISOR_TOKEN": "x"}
    proc = subprocess.Popen([sys.executable, "-m", "app.main"], cwd=Path(__file__).parents[1],
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    time.sleep(4)
    proc.send_signal(signal.SIGTERM)
    out, _ = proc.communicate(timeout=30)
    fake.close()
    assert proc.returncode == 0, out
    assert "register 244 (0x00F4) = 2" in out
    assert "Traceback" not in out
    assert fake.writes == []


def test_main_loop_emhass_source_without_ha(tmp_path: Path):
    """EMHASS source wiring runs (HA unreachable here) and never writes."""
    fake = FakeLogger(42, {150: 2300, 183: 5023, 203: 5720, 204: 330, 205: 4500,
                           210: 0, 244: 2, 262: 5023})
    opts = {
        "inverters": [{"name": "inverter1", "host": "127.0.0.1", "serial": 42,
                       "port": fake.port, "control": True}],
        "poll_interval": 10, "publish_sensors": False,
        "control": {"enabled": True, "dry_run": True, "min_soc": 20, "max_soc": 90,
                    "max_charge_amps": 40, "allow_export_mode": True,
                    "plan_max_age_minutes": 15, "source": "emhass"},
        "emhass": {"url": "http://127.0.0.1:9", "publish_prefix": "dev_"},
    }
    (tmp_path / "options.json").write_text(json.dumps(opts))
    env = {**os.environ, "CONFIG_PATH": str(tmp_path / "options.json"), "SUPERVISOR_TOKEN": "x"}
    proc = subprocess.Popen([sys.executable, "-m", "app.main"], cwd=Path(__file__).parents[1],
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    time.sleep(6)
    proc.send_signal(signal.SIGTERM)
    out, _ = proc.communicate(timeout=60)
    fake.close()
    assert proc.returncode == 0, out
    assert "Control source: EMHASS" in out
    assert "Traceback" not in out, out
    assert fake.writes == []
