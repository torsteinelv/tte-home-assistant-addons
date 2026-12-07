import json
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import requests

from app.planner import (
    DeferrableLoad, Emhass, EmhassConfig, InputError, Plan, battery_soc, build_payload,
    price_series, publish_ids, steps_until, targets_from_plan,
)

OSLO = ZoneInfo("Europe/Oslo")
FIX = json.loads((Path(__file__).parent / "fixtures" / "payload_2026-12-03.json").read_text())
CFG = EmhassConfig(url="x")
NOW = datetime.fromisoformat(FIX["now"].replace("Z", "+00:00"))  # 13:56 Oslo


def payload(states=None, soc=49.0, now=NOW, cfg=CFG):
    return build_payload(FIX["states"] if states is None else states, cfg, soc, now, OSLO)


def test_matches_home_assistant_template_on_real_snapshot():
    """FIX['expected'] is what the HA template actually rendered (via /api/template)."""
    got, exp = payload(), FIX["expected"]
    # Tomorrow's prices were known, so the add-on looks further ahead than the
    # template's fixed 24 h; the first 24 h must be identical.
    assert got["prediction_horizon"] > 96 and got["delta_forecast_daily"] == 2
    for key in exp:
        if key in ("load_cost_forecast", "prediction_horizon"):
            continue
        g = got[key][:96] if key.endswith("_forecast") else got[key]
        assert g == exp[key], key


def test_hourly_prices_change_at_the_right_quarter():
    # The template expanded the running hour from its start, so the 22:00 price
    # change landed 45 min late. Now each quarter takes the price that covers it.
    load = payload()["load_cost_forecast"]
    first_night = next(i for i, v in enumerate(load) if v == 0.8)
    assert (NOW.replace(minute=45, second=0) + timedelta(minutes=15 * first_night)
            ).astimezone(OSLO).hour == 22
    assert FIX["expected"]["load_cost_forecast"].index(0.8) == first_night + 3


def test_price_series_stops_at_missing_values():
    start = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)
    e = [{"start": "2026-12-03T12:00:00+00:00", "end": "2026-12-03T13:00:00+00:00", "value": 1.0},
         {"start": "2026-12-03T13:00:00+00:00", "end": "2026-12-03T14:00:00+00:00", "value": None}]
    assert price_series(e, start) == [1.0] * 4


def test_refuses_to_optimise_on_missing_inputs():
    with pytest.raises(InputError):
        payload(states={})
    st = json.loads(json.dumps(FIX["states"]))
    st["sensor.solcast_pv_forecast_forecast_today"]["attributes"]["detailedForecast"] = []
    st["sensor.solcast_pv_forecast_forecast_tomorrow"]["attributes"]["detailedForecast"] = []
    with pytest.raises(InputError):
        payload(states=st)
    st = json.loads(json.dumps(FIX["states"]))  # only past PV entries = stale forecast
    for k in ("sensor.solcast_pv_forecast_forecast_today", "sensor.solcast_pv_forecast_forecast_tomorrow"):
        st[k]["attributes"]["detailedForecast"] = [
            f for f in st[k]["attributes"]["detailedForecast"] if f["period_start"] < "2026-12-03T12:00"]
    with pytest.raises(InputError):
        payload(states=st)


def test_unavailable_deferrable_hours_plan_zero():
    st = json.loads(json.dumps(FIX["states"]))
    st["sensor.def_total_hours_ev"]["state"] = "unavailable"
    assert payload(states=st)["def_total_hours"] == [0.0, 0.0]


def test_prices_start_where_emhass_starts_the_plan():
    from app.planner import plan_start
    t = datetime(2026, 12, 3, 12, 8, tzinfo=timezone.utc)
    assert plan_start(t, "first").minute == 0
    assert plan_start(t, "nearest").minute == 15
    assert plan_start(t.replace(minute=5), "nearest").minute == 0


def test_deferrable_deadline_and_rush():
    now = datetime(2026, 12, 3, 21, tzinfo=timezone.utc)  # 22:00 Oslo -> 08:00 is 10 h away
    st = json.loads(json.dumps(FIX["states"]))
    st["sensor.def_total_hours_ev"]["state"] = "3"
    st["input_boolean.tesla_lad_na"]["state"] = "off"
    assert payload(st, now=NOW)["def_end_timestep"][1] == steps_until(NOW, 8, OSLO)
    assert steps_until(now, 8, OSLO) == 40
    st["input_boolean.tesla_lad_na"]["state"] = "on"
    assert payload(st)["def_end_timestep"] == [0, 16]
    st["sensor.def_total_hours_ev"]["state"] = "60"
    st["input_boolean.tesla_lad_na"]["state"] = "off"
    p = payload(st)
    assert p["def_end_timestep"] == [0, p["prediction_horizon"]]  # capped at the horizon


def test_configurable_deferrable_loads():
    cfg = EmhassConfig(url="x", deferrable_loads=(DeferrableLoad("sensor.def_total_hours_ev"),))
    p = payload(cfg=cfg)
    assert len(p["def_total_hours"]) == 1 and p["def_current_state"] == [0]


def test_steps_until_after_midnight_and_dst():
    assert steps_until(datetime(2026, 12, 4, 2, tzinfo=OSLO), 8, OSLO) == 24
    # Spring forward 2027-03-28: 22:00 -> 08:00 is 9 real hours
    assert steps_until(datetime(2027, 3, 27, 22, tzinfo=OSLO), 8, OSLO) == 36


def test_battery_soc_plausibility_and_rounding():
    assert battery_soc(50.23) == 49  # same as sensor.deyebattery_percentage
    assert battery_soc(40.0) == 0  # low but real: counts as empty (rescue charging)
    for v in (0, 30, 655.35, None):
        assert battery_soc(v) is None


def test_implausible_voltage_stops_export_at_once():
    plan, now = plan_with([{"P_batt": 3800, "P_grid": -3300, "SOC_opt": 0.44}])
    t = targets_from_plan(plan, now, None, 655.35, 230, 900)
    assert t.export is False and t.soc is None and t.charge_amps is None


def plan_with(rows, start_min=0, age_min=1, now_min=7):
    now = datetime(2026, 12, 3, 12, now_min, tzinfo=timezone.utc)
    start = datetime(2026, 12, 3, 12, start_min, tzinfo=timezone.utc)
    recs = [{"timestamp": (start + timedelta(minutes=15 * i)).isoformat().replace("+00:00", "Z"), **r}
            for i, r in enumerate(rows)]
    return Plan(generated_at=now - timedelta(minutes=age_min), rows=recs), now


def T(plan, now, soc=45, vb=50.0, vg=230):
    return targets_from_plan(plan, now, soc, vb, vg, 900)


def test_targets_charge():
    plan, now = plan_with([{"P_batt": -3000, "P_grid": 4000, "SOC_opt": 0.62}])
    t = T(plan, now)
    assert (t.soc, t.charge_amps, t.export) == (62, 30, False)


def test_targets_export_and_rest():
    plan, now = plan_with([{"P_batt": 3800, "P_grid": -3300, "SOC_opt": 0.44}])
    t = T(plan, now, soc=49, vb=50.2)
    assert (t.soc, t.charge_amps, t.export) == (44, 0, True)
    plan, now = plan_with([{"P_batt": 0, "P_grid": 500, "SOC_opt": 0.44}])
    assert (T(plan, now, soc=49).soc, T(plan, now, soc=49).export) == (49, False)


def test_targets_low_soc_and_grid_down():
    plan, now = plan_with([{"P_batt": 500, "P_grid": 0, "SOC_opt": 0.25}])
    assert (T(plan, now, soc=25).soc, T(plan, now, soc=25).charge_amps) == (30, 40)
    plan, now = plan_with([{"P_batt": 0, "P_grid": 900, "SOC_opt": 0.6}])
    assert T(plan, now, soc=60, vg=0).charge_amps == 40


def test_plan_rounded_to_next_quarter_is_used():
    # method_ts_round 'nearest': plan made 12:08 starts 12:15
    plan, now = plan_with([{"P_batt": 3800, "P_grid": -3300, "SOC_opt": 0.44}], start_min=15, now_min=8)
    assert T(plan, now).export is True
    plan, now = plan_with([{"P_batt": 3800, "P_grid": -3300, "SOC_opt": 0.44}], start_min=30, now_min=8)
    assert T(plan, now).soc is None


def test_no_plan_old_plan_and_missing_values_mean_no_opinion():
    assert targets_from_plan(None, datetime.now(timezone.utc), 50, 50, 230, 900).soc is None
    assert targets_from_plan(None, datetime.now(timezone.utc), None, None, 230, 900) is None
    plan, now = plan_with([{"P_batt": 0, "P_grid": 0, "SOC_opt": 0.5}] * 8)
    assert T(plan, now + timedelta(hours=3)).soc is None  # beyond the plan
    plan, now = plan_with([{"P_batt": 0, "P_grid": 0, "SOC_opt": 0.5}] * 96, age_min=61)
    assert T(plan, now).soc is None  # older than 4 x max age
    plan, now = plan_with([{"P_batt": 3800, "P_grid": -3300, "SOC_opt": None}])
    t = T(plan, now)
    assert t.soc is None and not t.export


def test_round_half_up_like_jinja():
    plan, now = plan_with([{"P_batt": -2525, "P_grid": 3000, "SOC_opt": 0.5}])
    assert T(plan, now).charge_amps == 25
    plan, now = plan_with([{"P_batt": -2550, "P_grid": 3000, "SOC_opt": 0.5}])
    assert T(plan, now).charge_amps == 26


def test_publish_ids_prefix():
    ids = publish_ids("dev_", 2)
    assert ids["custom_batt_soc_forecast_id"]["entity_id"] == "sensor.dev_soc_batt_forecast"
    assert publish_ids("", 1)["custom_batt_forecast_id"]["entity_id"] == "sensor.p_batt_forecast"


class FakeEmhass(BaseHTTPRequestHandler):
    calls = []
    last_run = {"status": "ok", "action": "naive-mpc-optim"}
    plan = {"status": "ok", "generated_at": "2026-12-03T12:06:00Z", "emhass_schema_version": "1.0",
            "plan": [{"timestamp": "2026-12-03T12:00:00Z", "P_batt": 1, "P_grid": 0, "SOC_opt": 0.5}]}
    fail_publish = False
    token = None  # set = require "Authorization: Bearer <token>" like EMHASS 0.19

    def log_message(self, *a):
        pass

    def _send(self, body, code=200):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _denied(self):
        if FakeEmhass.token and self.headers.get("Authorization") != f"Bearer {FakeEmhass.token}":
            self._send({"error": "unauthorized"}, 401)
            return True
        return False

    def do_POST(self):
        if self._denied():
            return
        n = int(self.headers.get("Content-Length", 0))
        FakeEmhass.calls.append((self.path, json.loads(self.rfile.read(n) or b"{}")))
        if self.path.endswith("publish-data") and FakeEmhass.fail_publish:
            return self._send("no", 500)
        self._send("ok")

    def do_GET(self):
        if self._denied():
            return
        self._send(FakeEmhass.last_run if self.path.endswith("last-run") else FakeEmhass.plan)


@pytest.fixture
def server():
    srv = HTTPServer(("127.0.0.1", 0), FakeEmhass)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    FakeEmhass.calls = []
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()
    FakeEmhass.token = None


def test_emhass_token(server):
    FakeEmhass.token = "s3cret"
    asked = datetime(2026, 12, 3, 12, 5, tzinfo=timezone.utc)
    with pytest.raises(requests.HTTPError):
        Emhass(server).optimize({})
    with pytest.raises(requests.HTTPError):  # 401 is an error, not "no plan"
        Emhass(server).plan(asked)
    em = Emhass(server, token="s3cret")
    em.optimize({"a": 1})
    em.publish({})
    assert em.plan(asked) is not None


def test_emhass_client(server):
    em = Emhass(server)
    asked = datetime(2026, 12, 3, 12, 5, tzinfo=timezone.utc)
    em.optimize({"a": 1})
    assert FakeEmhass.calls[0] == ("/action/naive-mpc-optim", {"a": 1})
    assert em.plan(asked) is not None
    assert em.plan(asked + timedelta(minutes=10)) is None  # plan older than our request
    FakeEmhass.last_run = {"status": "ok", "action": "dayahead-optim"}
    assert em.plan(asked) is None  # someone else's run
    FakeEmhass.last_run = {"status": "infeasible", "action": "naive-mpc-optim"}
    assert em.plan(asked) is None
    FakeEmhass.last_run = {"status": "ok", "action": "naive-mpc-optim"}
    FakeEmhass.plan = {**FakeEmhass.plan, "emhass_schema_version": "2.0"}
    assert em.plan(asked) is None
    FakeEmhass.plan = {**FakeEmhass.plan, "emhass_schema_version": "1.0"}


class FakeHA:
    def __init__(self, states, tz="Europe/Oslo"):
        self.states, self.tz = states, tz

    def state(self, e):
        return self.states.get(e)

    def config(self):
        if self.tz is None:
            raise OSError("not up")
        return {"time_zone": self.tz}


def test_worker_keeps_plan_when_publish_fails_and_waits_for_tz(server, monkeypatch):
    from app import main
    plan_time = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    FakeEmhass.plan = {**FakeEmhass.plan, "generated_at": plan_time}
    FakeEmhass.fail_publish = True
    cfg = EmhassConfig(url=server, publish_prefix="dev_")
    monkeypatch.setattr("app.planner.floor_step", lambda now: NOW.replace(minute=45, second=0))
    import app.planner as pl
    real_build = pl.build_payload
    monkeypatch.setattr(main, "build_payload", lambda st, c, soc, now, tz: real_build(st, c, soc, NOW, tz))
    w = main.PlanWorker(cfg, Emhass(server), FakeHA(FIX["states"], tz=None), lambda: (50.2, 49.0, 230))
    assert w.refresh() is False and w.plan is None  # no time zone yet: don't guess
    w._ha.tz = "Europe/Oslo"
    assert w.refresh() is True and w.plan is not None
    assert [c[0] for c in FakeEmhass.calls] == ["/action/naive-mpc-optim", "/action/publish-data"]
    FakeEmhass.fail_publish = False


def test_worker_skips_on_implausible_voltage(server):
    from app import main
    w = main.PlanWorker(EmhassConfig(url=server), Emhass(server), FakeHA(FIX["states"]),
                        lambda: (655.35, None, 230))
    assert w.refresh() is False and FakeEmhass.calls == []


def test_not_buying_means_self_use_with_full_charge_current():
    # sun charging, idle, covering the load, and solar export without battery
    for p_batt, p_grid in ((-2500, 40), (0, 0), (1500, 0), (0, -2000), (-1000, -800)):
        plan, now = plan_with([{"P_batt": p_batt, "P_grid": p_grid, "SOC_opt": 0.8}])
        t = T(plan, now, soc=60)
        # 40 A so PV can charge (register 210 limits PV charging too)
        assert (t.soc, t.charge_amps, t.export) == (30, 40, False), (p_batt, p_grid)
    plan, now = plan_with([{"P_batt": 0, "P_grid": 0, "SOC_opt": 0.8}])
    assert targets_from_plan(plan, now, 60, 50, 230, 900, max_amps=20).charge_amps == 20


def test_hold_only_when_buying_from_grid():
    plan, now = plan_with([{"P_batt": 0, "P_grid": 1500, "SOC_opt": 0.6}])
    assert T(plan, now, soc=60).soc == 60  # winter: save the battery for later
    plan, now = plan_with([{"P_batt": 800, "P_grid": 1500, "SOC_opt": 0.55}])
    t = T(plan, now, soc=60)
    assert (t.soc, t.charge_amps) == (55, 0)  # discharging part of the load
    plan, now = plan_with([{"P_batt": 60, "P_grid": 1500, "SOC_opt": 0.55}])
    assert T(plan, now, soc=60).soc == 60  # tiny discharge = resting: hold



def test_sun_charging_while_buying_a_little_is_self_use():
    # PV 5 kW, house 1.5 kW + car 3.8 kW: no PV left over, so charging is from the grid
    row = {"P_batt": -2000, "P_grid": 300, "SOC_opt": 0.7, "P_PV": 5000, "P_Load": 1500,
           "P_deferrable0": 0, "P_deferrable1": 3800}
    plan, now = plan_with([row])
    t = T(plan, now, soc=50)
    assert (t.soc, t.charge_amps) == (70, 20)  # no surplus: all 2 kW from grid, target raised
    row = {"P_batt": -2000, "P_grid": 300, "SOC_opt": 0.7, "P_PV": 5000, "P_Load": 1500}
    plan, now = plan_with([row])
    t = T(plan, now, soc=50)
    assert (t.soc, t.charge_amps) == (50, 40)  # 3.5 kW surplus covers the 2 kW: sun


def test_grid_charge_needs_pv_and_load_columns_else_counts_as_grid():
    from app.planner import grid_charge_w
    assert grid_charge_w({}, -1500) == 1500
    assert grid_charge_w({"P_PV": 3000, "P_Load": 500}, -1500) == 0
    assert grid_charge_w({"P_PV": 1000, "P_Load": 500}, -1500) == 1000
    assert grid_charge_w({"P_PV": 3000, "P_Load": 500}, 800) == 0



def test_horizon_follows_available_prices():
    p = payload()
    n = p["prediction_horizon"]
    assert 96 < n <= 192
    assert all(len(p[k]) == n for k in ("pv_power_forecast", "load_cost_forecast", "prod_price_forecast"))
    st = json.loads(json.dumps(FIX["states"]))  # without tomorrow's prices: 24 h, padded
    for k in ("sensor.fastpris_kalkulert", "sensor.nordpool_kwh_no2_nok_3_10_0"):
        st[k]["attributes"]["raw_tomorrow"] = []
    p = payload(st)
    assert p["prediction_horizon"] == 96 and p["delta_forecast_daily"] == 1



def test_tiny_planned_charge_while_buying_is_hold_not_self_use():
    """Live 2026-12-03 16:24: plan P_batt -90 W, grid +3534 W, no sun.
    Must hold the battery (save it for tomorrow's peak), not drop to 30 %."""
    row = {"P_batt": -90, "P_grid": 3534, "SOC_opt": 0.4911, "P_PV": 0, "P_Load": 3444}
    plan, now = plan_with([row])
    t = T(plan, now, soc=49)
    assert (t.soc, t.charge_amps, t.export) == (49, 0, False)


def test_sun_charging_while_buying_keeps_current_target():
    row = {"P_batt": -2000, "P_grid": 300, "SOC_opt": 0.7, "P_PV": 5000, "P_Load": 1500}
    plan, now = plan_with([row])
    t = T(plan, now, soc=50)
    assert (t.soc, t.charge_amps) == (50, 40)  # PV may charge, no grid top-up


# -- voltage sag compensation ----------------------------------------------------

def test_resting_voltage_corrects_both_ways():
    from app.planner import resting_voltage
    # 3800 W pack discharge at 48 V = ~79 A, x 0.010 ohm = +0.79 V
    assert abs(resting_voltage(48.0, 3800, 0.010) - 48.79) < 0.01
    assert abs(resting_voltage(50.0, -4000, 0.010) - 49.2) < 0.01   # charging reads high
    assert resting_voltage(48.0, 40000, 0.010) == 49.5                # capped
    assert resting_voltage(39.0, -8000, 0.010) == 38.0                # kept in range
    assert resting_voltage(48.0, 3800, 0.0) == 48.0
    assert resting_voltage(48.0, None, 0.010) == 48.0
    assert resting_voltage(None, 3800, 0.010) is None


def _plan(p_batt, p_grid, soc_opt):
    from datetime import datetime, timezone
    from app.planner import Plan
    now = datetime(2026, 12, 4, 13, 0, tzinfo=timezone.utc)
    row = {"timestamp": now.isoformat(), "P_batt": p_batt, "P_grid": p_grid, "SOC_opt": soc_opt}
    return Plan(generated_at=now, rows=[row]), now


def test_sell_offset_follows_measured_power_not_plan():
    from app.planner import targets_from_plan
    plan, now = _plan(3800, -1500, 0.40)
    t = targets_from_plan(plan, now, 45, 48.0, 230, 900, 40, 0.010, pack_w=3800, raw_soc=40)
    assert t.export is True and t.voltage_offset == -0.7     # 3800/48.72*0.01 = 0.78 -> 0.7
    t = targets_from_plan(plan, now, 45, 48.0, 230, 900, 40, 0.010, pack_w=600, raw_soc=44)
    assert t.voltage_offset == -0.1                           # light real load: small offset
    t = targets_from_plan(plan, now, 45, 48.0, 230, 900, 40, 0.010, pack_w=-200, raw_soc=46)
    assert t.voltage_offset == 0                              # not actually discharging


def test_no_offset_without_resistance_or_when_charging():
    from app.planner import targets_from_plan
    plan, now = _plan(3800, -1500, 0.40)
    assert targets_from_plan(plan, now, 45, 48.0, 230, 900, 40, pack_w=3800).voltage_offset == 0
    plan, now = _plan(-3500, 6000, 0.6)
    assert targets_from_plan(plan, now, 45, 48.0, 230, 900, 40, 0.010,
                             pack_w=-3500).voltage_offset == 0


def test_rescue_margin_and_raw_guard():
    from app.planner import targets_from_plan
    plan, now = _plan(3800, -1500, 0.30)
    t = targets_from_plan(plan, now, 29, 47.0, 230, 900, 40, 0.010, pack_w=3800, raw_soc=25)
    assert t.export is True                                   # 29 >= 28 and raw 25+4 >= 28
    assert not t.urgent
    t = targets_from_plan(plan, now, 27, 47.0, 230, 900, 40, 0.010, pack_w=3800, raw_soc=25)
    assert t.soc == 30 and t.charge_amps == 40 and not t.export and t.urgent
    t = targets_from_plan(plan, now, 30, 46.0, 230, 900, 40, 0.010, pack_w=8000, raw_soc=21)
    assert t.charge_amps == 40 and t.urgent                   # big sag hides a low battery: raw guard
    t = targets_from_plan(plan, now, 60, 50.0, 20, 900, 40, 0.010, pack_w=0, raw_soc=60)
    assert t.charge_amps == 40 and t.urgent                   # grid down


def test_offset_capped_so_raw_guard_never_trips():
    from app.planner import targets_from_plan
    plan, now = _plan(5500, -3500, 0.30)
    t = targets_from_plan(plan, now, 32, 47.0, 230, 900, 40, 0.020, pack_w=5500, raw_soc=28)
    assert t.export is True and t.voltage_offset == -0.8   # cap (30-25)*0.168 = 0.84 -> 0.8


def test_no_offset_in_load_following_rule():
    from app.planner import targets_from_plan
    plan, now = _plan(4000, 800, 0.30)   # battery helps while still buying
    t = targets_from_plan(plan, now, 45, 48.0, 230, 900, 40, 0.010, pack_w=4000, raw_soc=40)
    assert t.export is False and t.voltage_offset == 0


class FakeShadow:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def optimize(self, payload):
        self.calls.append(("optimize", payload))
        if self.fail:
            raise RuntimeError("dev is down")

    def publish(self, ids):
        self.calls.append(("publish", ids))


def _worker_with_shadow(server, monkeypatch, shadow):
    from app import main
    plan_time = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    FakeEmhass.plan = {**FakeEmhass.plan, "generated_at": plan_time}
    monkeypatch.setattr("app.planner.floor_step", lambda now: NOW.replace(minute=45, second=0))
    import app.planner as pl
    real_build = pl.build_payload
    monkeypatch.setattr(main, "build_payload", lambda st, c, soc, now, tz: real_build(st, c, soc, NOW, tz))
    return main.PlanWorker(EmhassConfig(url=server, publish_prefix=""), Emhass(server),
                           FakeHA(FIX["states"]), lambda: (50.2, 49.0, 230), shadow=shadow)


def test_shadow_gets_same_payload_and_publishes_with_dev_prefix(server, monkeypatch):
    shadow = FakeShadow()
    w = _worker_with_shadow(server, monkeypatch, shadow)
    assert w.refresh() is True and w.plan is not None
    real_payload = next(p for path, p in FakeEmhass.calls if path == "/action/naive-mpc-optim")
    assert shadow.calls[0] == ("optimize", real_payload)
    assert shadow.calls[1][1]["custom_load_forecast_id"]["entity_id"] == "sensor.dev_p_load_forecast"


def test_shadow_failure_does_not_touch_real_plan(server, monkeypatch):
    w = _worker_with_shadow(server, monkeypatch, FakeShadow(fail=True))
    assert w.refresh() is True and w.plan is not None
