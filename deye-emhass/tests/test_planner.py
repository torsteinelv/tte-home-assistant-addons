import json
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

from app.planner import (
    Emhass, EmhassConfig, Plan, build_payload, publish_ids, steps_until, targets_from_plan,
)

OSLO = ZoneInfo("Europe/Oslo")
FIX = json.loads((Path(__file__).parent / "fixtures" / "payload_2026-12-03.json").read_text())


def test_payload_identical_to_home_assistant_template():
    """Snapshot of the real HA states and what the HA template sent to EMHASS."""
    now = datetime.fromisoformat(FIX["now"].replace("Z", "+00:00"))
    states = FIX["states"]
    soc = float(states["sensor.deyebattery_percentage"]["state"])
    got = build_payload(states, EmhassConfig(url="x"), soc, now, now.astimezone(OSLO))
    assert got == FIX["expected"]


def test_missing_entities_give_padded_payload():
    now = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)
    p = build_payload({}, EmhassConfig(url="x"), 49, now, now.astimezone(OSLO))
    assert len(p["pv_power_forecast"]) == 96 and p["load_cost_forecast"][0] == 1.0
    assert p["def_total_hours"] == [0.0, 0.0] and p["def_end_timestep"] == [0, 0]


def test_deferrable_deadline_and_rush():
    now = datetime(2026, 12, 3, 21, tzinfo=timezone.utc)  # 22:00 Oslo -> 08:00 is 10 h away
    states = {"sensor.def_total_hours_ev": {"state": "3"},
              "input_boolean.tesla_lad_na": {"state": "off"}}
    p = build_payload(states, EmhassConfig(url="x"), 50, now, now.astimezone(OSLO))
    assert p["def_end_timestep"] == [0, 40]
    states["input_boolean.tesla_lad_na"] = {"state": "on"}
    p = build_payload(states, EmhassConfig(url="x"), 50, now, now.astimezone(OSLO))
    assert p["def_end_timestep"] == [0, 16]
    states["sensor.def_total_hours_ev"] = {"state": "40"}  # longer than the horizon
    states["input_boolean.tesla_lad_na"] = {"state": "off"}
    p = build_payload(states, EmhassConfig(url="x"), 50, now, now.astimezone(OSLO))
    assert p["def_end_timestep"] == [0, 96]


def test_steps_until_after_midnight_is_not_too_long():
    t = datetime(2026, 12, 4, 2, 0, tzinfo=OSLO)
    assert steps_until(t, 8) == 24  # 6 h, the HA template said 30 h here


def plan_with(rows, age_min=1):
    now = datetime(2026, 12, 3, 12, 7, tzinfo=timezone.utc)
    start = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
    recs = [{"timestamp": (start + timedelta(minutes=15 * i)).isoformat().replace("+00:00", "Z"), **r}
            for i, r in enumerate(rows)]
    return Plan(generated_at=now - timedelta(minutes=age_min), rows=recs), now


def test_targets_charge():
    plan, now = plan_with([{"P_batt": -3000, "P_grid": 4000, "SOC_opt": 0.62}])
    t = targets_from_plan(plan, now, 45, 50.0, 230)
    assert (t.soc, t.charge_amps, t.export) == (62, 30, False)


def test_targets_export_and_rest():
    plan, now = plan_with([{"P_batt": 3800, "P_grid": -3300, "SOC_opt": 0.44}])
    t = targets_from_plan(plan, now, 49, 50.2, 230)
    assert (t.soc, t.charge_amps, t.export) == (44, 0, True)
    plan, now = plan_with([{"P_batt": 0, "P_grid": 500, "SOC_opt": 0.44}])
    t = targets_from_plan(plan, now, 49, 50.2, 230)
    assert (t.soc, t.charge_amps, t.export) == (49, 0, False)


def test_targets_low_soc_and_grid_down():
    plan, now = plan_with([{"P_batt": 500, "P_grid": 0, "SOC_opt": 0.25}])
    t = targets_from_plan(plan, now, 25, 48.0, 230)
    assert (t.soc, t.charge_amps) == (30, 40)
    t = targets_from_plan(plan, now, 60, 52.0, 0)
    assert t.charge_amps == 40


def test_targets_no_plan_or_old_row():
    assert targets_from_plan(None, datetime.now(timezone.utc), 50, 50, 230) is None
    plan, now = plan_with([{"P_batt": 0, "SOC_opt": 0.5}])
    t = targets_from_plan(plan, now + timedelta(hours=2), 50, 50, 230)
    assert t.soc is None and t.charge_amps is None and t.plan_age_s is None


def test_round_half_up_like_jinja():
    plan, now = plan_with([{"P_batt": -2525, "P_grid": 0, "SOC_opt": 0.5}])
    t = targets_from_plan(plan, now, 45, 50.0, 230)  # 2525/50/2 = 25.25 -> 25
    assert t.charge_amps == 25
    plan, now = plan_with([{"P_batt": -2550, "P_grid": 0, "SOC_opt": 0.5}])
    assert targets_from_plan(plan, now, 45, 50.0, 230).charge_amps == 26  # 25.5 -> 26


def test_publish_ids_prefix():
    ids = publish_ids("dev_", 2)
    assert ids["custom_batt_soc_forecast_id"]["entity_id"] == "sensor.dev_soc_batt_forecast"
    assert [d["entity_id"] for d in ids["custom_deferrable_state_id"]] == [
        "sensor.dev_p_deferrable0_state", "sensor.dev_p_deferrable1_state"]


class FakeEmhass(BaseHTTPRequestHandler):
    calls = []
    last_run = {"status": "ok"}
    plan = {"status": "ok", "generated_at": "2026-12-03T12:06:00Z", "emhass_schema_version": "1.0",
            "plan": [{"timestamp": "2026-12-03T12:00:00Z", "P_batt": 1, "SOC_opt": 0.5}]}

    def log_message(self, *a):
        pass

    def _send(self, body):
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        FakeEmhass.calls.append((self.path, json.loads(self.rfile.read(n) or b"{}")))
        self._send("ok")

    def do_GET(self):
        self._send(FakeEmhass.last_run if self.path.endswith("last-run") else FakeEmhass.plan)


def test_emhass_client_roundtrip():
    srv = HTTPServer(("127.0.0.1", 0), FakeEmhass)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    em = Emhass(f"http://127.0.0.1:{srv.server_port}")
    em.optimize({"a": 1})
    em.publish(publish_ids("dev_", 2))
    plan = em.plan()
    assert plan and len(plan.rows) == 1 and FakeEmhass.calls[0] == ("/action/naive-mpc-optim", {"a": 1})
    FakeEmhass.last_run = {"status": "infeasible"}
    assert em.plan() is None
    FakeEmhass.last_run = {"status": "ok"}
    FakeEmhass.plan = {**FakeEmhass.plan, "emhass_schema_version": "2.0"}
    assert em.plan() is None
    srv.shutdown()
