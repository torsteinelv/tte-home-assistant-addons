"""Talk to EMHASS directly: build the MPC request, fetch the plan, derive targets.

This replaces the Home Assistant automation + rest_command + template sensors:

* build_payload() builds the naive_mpc_optim request like the template in
  homeassistant-config packages/emhass.yaml (prices, PV, deferrable loads),
  but refuses to optimise on missing or broken inputs.
* targets_from_plan() turns the plan into SOC target, charge current and an
  export flag with the same rules as the old template sensors.

Site specific things stay in Home Assistant: the price sensor (Norgespris +
grid tariff), the PV forecast, and per deferrable load (car, water heater) a
sensor with the hours it needs and an optional "run now" switch.
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

from .control import Targets

log = logging.getLogger(__name__)

STEP = timedelta(minutes=15)
HORIZON = 96  # minimum: 24 h
MAX_HORIZON = 192  # 48 h, used when tomorrow's prices are known
MIN_PRICE_STEPS = 16  # refuse to optimise with less than 4 h of real prices
BATTERY_V_RANGE = (38.0, 59.5)  # 14S: 2.7-4.25 V per cell; below 42 V counts as 0 %
MIN_PV_STEPS = 8  # 4 h of future PV forecast
TIMEOUT = (5, 180)  # connect, read
GRID_IDLE_W = 100  # plan grid import up to this counts as "not buying"
BATT_IDLE_W = 100  # plan battery power within this counts as resting
MAX_SAG_V = 1.5  # cap for the voltage correction from battery current (both ways)
RESCUE_SOC = 28  # below this (load-corrected) SOC: charge to 30 % at once
RAW_RESCUE_MARGIN = 4  # rescue also when the uncorrected SOC is this far below


class InputError(ValueError):
    """Inputs are not good enough to optimise on."""


@dataclass(frozen=True)
class DeferrableLoad:
    hours_entity: str
    rush_entity: str = ""  # "on" = must run now (deadline = run time + 1 h)


@dataclass(frozen=True)
class EmhassConfig:
    url: str
    load_cost_entity: str = "sensor.fastpris_kalkulert"
    prod_price_entity: str = "sensor.nordpool_kwh_no2_nok_3_10_0"
    pv_today_entity: str = "sensor.solcast_pv_forecast_forecast_today"
    pv_tomorrow_entity: str = "sensor.solcast_pv_forecast_forecast_tomorrow"
    pv_now_entity: str = "sensor.power_pv_all"
    deferrable_loads: tuple[DeferrableLoad, ...] = (
        DeferrableLoad("sensor.def_total_hours_vvb"),
        DeferrableLoad("sensor.def_total_hours_ev", "input_boolean.tesla_lad_na"),
    )
    def_current_state_entity: str = "sensor.def_current_state"
    deadline_hour: int = 8
    soc_final: float = 0.5
    publish_prefix: str | None = None  # None = don't publish; "" = standard names
    interval_s: int = 300
    ts_round: str = "first"  # EMHASS method_ts_round: first (floor) or nearest

    def entities(self) -> list[str]:
        out = [self.load_cost_entity, self.prod_price_entity, self.pv_today_entity,
               self.pv_tomorrow_entity, self.pv_now_entity, self.def_current_state_entity]
        for d in self.deferrable_loads:
            out += [d.hours_entity] + ([d.rush_entity] if d.rush_entity else [])
        return out


# -- inputs ------------------------------------------------------------------
def _ts(value: str) -> datetime:
    t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _num(value: Any) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def floor_step(now: datetime) -> datetime:
    now = now.astimezone(timezone.utc)
    return now.replace(minute=now.minute - now.minute % 15, second=0, microsecond=0)


def plan_start(now: datetime, ts_round: str) -> datetime:
    """Where EMHASS starts the plan (its method_ts_round), so prices line up."""
    start = floor_step(now)
    if ts_round == "nearest" and now.astimezone(timezone.utc) - start >= STEP / 2:
        start += STEP
    return start


def price_series(entries: list[dict], start: datetime) -> list[float]:
    """Price for each 15-minute step from start, until the data runs out.

    Each step takes the entry that contains it, so hourly prices change at the
    right quarter. Stops at the first gap or non-numeric value (e.g. Nord Pool
    before tomorrow's prices are published).
    """
    spans = []
    for e in entries:
        try:
            spans.append((_ts(e["start"]), _ts(e["end"]), _num(e.get("value"))))
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    out: list[float] = []
    t = start
    while len(out) < MAX_HORIZON:
        hit = next((v for a, b, v in spans if a <= t < b), None)
        if hit is None:
            break
        out.append(hit)
        t += STEP
    return out


def pv_series(forecast: list[dict], pv_now: float, now: datetime) -> list[int]:
    """Solcast 30-min forecast + current PV, interpolated to 15 minutes (as the template)."""
    future = []
    for f in forecast:
        try:
            if _ts(f["period_start"]) > now - timedelta(minutes=30):
                future.append(int((_num(f.get("pv_estimate")) or 0.0) * 1000))
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    values = [int(pv_now)] + future
    out: list[int] = []
    for a, b in zip(values, values[1:]):
        out += [a, int((a + b) / 2)]
    return out


def steps_until(now: datetime, hour: int, tz) -> int:
    """15-minute steps until the next given local hour (at least 1), DST safe."""
    local = now.astimezone(tz)
    target = local.replace(hour=hour, minute=0, second=0, microsecond=0)
    if target <= local:
        target = (target + timedelta(days=1)).replace(hour=hour)
    delta = target.astimezone(timezone.utc) - now.astimezone(timezone.utc)
    return max(1, math.ceil(delta / STEP))


def build_payload(states: dict[str, dict], cfg: EmhassConfig, soc_pct: float,
                  now: datetime, tz) -> dict:
    """Raises InputError when the inputs are not trustworthy."""
    def attr(eid: str, name: str) -> list:
        v = ((states.get(eid) or {}).get("attributes") or {}).get(name)
        return v if isinstance(v, list) else []

    def state(eid: str) -> Any:
        return (states.get(eid) or {}).get("state")

    start = plan_start(now, cfg.ts_round)
    load = price_series(attr(cfg.load_cost_entity, "raw_today")
                        + attr(cfg.load_cost_entity, "raw_tomorrow"), start)
    prod = price_series(attr(cfg.prod_price_entity, "raw_today")
                        + attr(cfg.prod_price_entity, "raw_tomorrow"), start)
    if len(load) < MIN_PRICE_STEPS or len(prod) < MIN_PRICE_STEPS:
        raise InputError(f"too few prices (buy {len(load)}, sell {len(prod)} steps)")
    forecast = attr(cfg.pv_today_entity, "detailedForecast") + attr(cfg.pv_tomorrow_entity,
                                                                    "detailedForecast")
    pv_now = _num(state(cfg.pv_now_entity))
    pv = pv_series(forecast, pv_now if pv_now is not None else 0.0, now)
    if len(pv) < 2 * MIN_PV_STEPS:
        raise InputError(f"PV forecast missing or stale ({len(pv)} steps)")

    # Look as far ahead as there are real prices (24-48 h).
    horizon = min(MAX_HORIZON, max(HORIZON, min(len(load), len(prod))))
    deadline = min(horizon, steps_until(now, cfg.deadline_hour, tz))
    hours, ends = [], []
    for d in cfg.deferrable_loads:
        h = _num(state(d.hours_entity))
        if h is None:
            log.warning("%s is not a number (%r), planning 0 hours", d.hours_entity,
                        state(d.hours_entity))
            h = 0.0
        h = max(0.0, h)
        rush = bool(d.rush_entity) and state(d.rush_entity) == "on"
        if h <= 0:
            end = 0
        elif rush:
            end = int(h * 4) + 4
        else:
            end = max(deadline, int(h * 4))
        hours.append(h)
        ends.append(min(end, horizon))
    n = len(cfg.deferrable_loads)
    current = state(cfg.def_current_state_entity)
    try:
        parsed = current if isinstance(current, list) else json.loads(current or "[]")
        current_state = [int(x) for x in parsed]
    except (ValueError, TypeError):
        current_state = []
    current_state = (current_state + [0] * n)[:n]

    # Pad like the template did; the minimum above guarantees real data first.
    return {
        "pv_power_forecast": (pv + [0] * horizon)[:horizon],
        "load_cost_forecast": (load + [load[-1]] * horizon)[:horizon],
        "prod_price_forecast": (prod + [prod[-1]] * horizon)[:horizon],
        "prediction_horizon": horizon,
        "delta_forecast_daily": math.ceil(horizon / HORIZON),
        "soc_init": round(min(max(soc_pct, 0.0), 100.0) / 100, 4),
        "soc_final": cfg.soc_final,
        "def_current_state": current_state,
        "def_total_hours": hours,
        "def_start_timestep": [0] * n,
        "def_end_timestep": ends,
        "treat_def_as_semi_cont": [False] * n,
        "set_def_constant": [True] * n,
        "continual_publish": False,
    }


def publish_ids(prefix: str, n_deferrable: int) -> dict:
    """custom_*_id runtime parameters so the plan shows up as sensor.<prefix>*."""
    def e(name, unit, dc=None):
        d = {"entity_id": f"sensor.{prefix}{name}", "unit_of_measurement": unit,
             "friendly_name": f"{prefix}{name}"}
        if dc:
            d["device_class"] = dc
        return d
    return {
        "custom_pv_forecast_id": e("p_pv_forecast", "W", "power"),
        "custom_load_forecast_id": e("p_load_forecast", "W", "power"),
        "custom_batt_forecast_id": e("p_batt_forecast", "W", "power"),
        "custom_batt_soc_forecast_id": e("soc_batt_forecast", "%", "battery"),
        "custom_grid_forecast_id": e("p_grid_forecast", "W", "power"),
        "custom_hybrid_inverter_id": e("p_hybrid_inverter", "W", "power"),
        "custom_pv_curtailment_id": e("p_pv_curtailment", "W", "power"),
        "custom_cost_fun_id": e("total_cost_fun_value", "NOK", "monetary"),
        "custom_optim_status_id": e("optim_status", ""),
        "custom_unit_load_cost_id": e("unit_load_cost", "NOK/kWh", "monetary"),
        "custom_unit_prod_price_id": e("unit_prod_price", "NOK/kWh", "monetary"),
        "custom_deferrable_forecast_id": [e(f"p_deferrable{k}", "W", "power") for k in range(n_deferrable)],
        "custom_deferrable_state_id": [
            {"entity_id": f"sensor.{prefix}p_deferrable{k}_state", "unit_of_measurement": "",
             "device_class": "enum"} for k in range(n_deferrable)],
    }


def resting_voltage(battery_v: float | None, pack_w: float | None,
                    resistance_ohm: float) -> float | None:
    """Estimate the pack voltage without load: the measured voltage sags while
    discharging and rises while charging by about current x internal resistance.

    pack_w is the battery power of the whole pack (positive = discharging). The
    correction is capped at MAX_SAG_V and the result kept inside
    BATTERY_V_RANGE (a plausible reading stays plausible). Without a usable
    power reading or with resistance 0 the measured voltage is returned.
    """
    if battery_v is None or pack_w is None or resistance_ohm <= 0 or battery_v <= 0:
        return battery_v
    corrected = battery_v + min(max(pack_w / battery_v * resistance_ohm, -MAX_SAG_V), MAX_SAG_V)
    return min(max(corrected, BATTERY_V_RANGE[0]), BATTERY_V_RANGE[1])


def battery_soc(battery_v: float | None) -> float | None:
    """SOC % from pack voltage, same linear 14S mapping as the HA sensor, rounded."""
    if battery_v is None or not BATTERY_V_RANGE[0] <= battery_v <= BATTERY_V_RANGE[1]:
        return None
    return float(_round(min(max((battery_v - 42.0) / 16.8 * 100, 0.0), 100.0)))


# -- EMHASS ------------------------------------------------------------------
@dataclass
class Plan:
    generated_at: datetime
    rows: list[dict] = field(default_factory=list)

    def row_at(self, now: datetime) -> dict | None:
        """The plan row for now.

        Normally the row whose step has started. EMHASS may round the plan start
        up to the nearest step ('nearest'), so a row starting at most half a
        step in the future is accepted too.
        """
        stamped = []
        for r in self.rows:
            try:
                stamped.append((_ts(r["timestamp"]), r))
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
        if not stamped:
            return None
        stamped.sort(key=lambda x: x[0])
        gaps = [b[0] - a[0] for a, b in zip(stamped, stamped[1:]) if b[0] > a[0]]
        step = min(gaps) if gaps else STEP
        for t, r in stamped:
            if t <= now < t + step:
                return r
        t, r = stamped[0]
        if now < t <= now + step / 2:
            return r
        return None


class Emhass:
    def __init__(self, url: str, session=None, token: str | None = None):
        self._url = url.rstrip("/")
        self._s = session or requests.Session()
        if token:  # EMHASS >= 0.19 API auth
            self._s.headers["Authorization"] = f"Bearer {token}"

    def _get_json(self, path: str) -> dict:
        r = self._s.get(f"{self._url}{path}", timeout=(5, 30))
        r.raise_for_status()
        return r.json()

    def optimize(self, payload: dict) -> None:
        r = self._s.post(f"{self._url}/action/naive-mpc-optim", json=payload, timeout=TIMEOUT)
        r.raise_for_status()

    def publish(self, ids: dict) -> None:
        r = self._s.post(f"{self._url}/action/publish-data", json=ids, timeout=TIMEOUT)
        r.raise_for_status()

    def plan(self, requested_at: datetime) -> Plan | None:
        """The plan from our own naive-mpc-optim run, or None."""
        run = self._get_json("/api/v1/last-run")
        if run.get("status") != "ok":
            log.warning("EMHASS last run not ok: %s %s", run.get("status"), run.get("error_message"))
            return None
        if run.get("action") not in (None, "naive-mpc-optim"):
            log.warning("EMHASS last run was %s, not ours", run.get("action"))
            return None
        body = self._get_json("/api/v1/plan")
        if body.get("status") != "ok" or not body.get("plan"):
            return None
        major = str(body.get("emhass_schema_version") or "0").split(".")[0]
        if major != "1":
            log.error("Unsupported EMHASS plan schema %s", body.get("emhass_schema_version"))
            return None
        generated = _ts(body["generated_at"])
        if generated < requested_at - timedelta(seconds=60):  # allow some clock skew
            log.warning("EMHASS plan is from %s, before our request", generated.isoformat())
            return None
        return Plan(generated_at=generated, rows=body["plan"])


# -- targets -----------------------------------------------------------------
def _round(x: float) -> int:
    """Round half up, like Jinja's round filter (Python's round is banker's)."""
    return int(math.floor(x + 0.5))


def grid_charge_w(row: dict, p_batt: float) -> float:
    """How much of the planned battery charging comes from the grid (W).

    Charging minus the PV left over after the load (incl. deferrable loads).
    Without PV/load columns in the plan, all charging counts as from the grid.
    """
    if p_batt >= 0:
        return 0.0
    pv, load = _num(row.get("P_PV")), _num(row.get("P_Load"))
    if pv is None or load is None:
        return -p_batt
    deferrable = sum(_num(v) or 0.0 for k, v in row.items() if str(k).startswith("P_deferrable"))
    surplus = max(0.0, pv - load - deferrable)
    return max(0.0, -p_batt - surplus)


def targets_from_plan(plan: Plan | None, now: datetime, soc_pct: float | None,
                      battery_v: float | None, grid_v: float | None,
                      max_age_s: float, max_amps: int = 40,
                      resistance_ohm: float = 0.0, pack_w: float | None = None,
                      raw_soc: float | None = None) -> Targets | None:
    """Turn the plan row for now into targets (rules below and in DOCS.md).

    None means "inputs failed" (controller goes safe after a while); a Targets
    with only plan_age_s means "no opinion" (nothing is changed, export off).
    """
    if battery_v is None:
        return None
    if soc_pct is None:
        # Implausible battery voltage: change nothing, but stop selling at once.
        return Targets(export=False, plan_age_s=None)
    if plan is None:
        return Targets(plan_age_s=None)
    age = (now - plan.generated_at).total_seconds()
    row = plan.row_at(now)
    if row is None or age > 4 * max_age_s:
        return Targets(plan_age_s=age)
    p_batt, p_grid, soc_opt = _num(row.get("P_batt")), _num(row.get("P_grid")), _num(row.get("SOC_opt"))
    if p_batt is None or p_grid is None or soc_opt is None:
        log.warning("Plan row at %s is missing values", row.get("timestamp"))
        return Targets(plan_age_s=age)
    plan_soc = soc_opt * 100
    not_buying = p_grid <= GRID_IDLE_W
    grid_charge = grid_charge_w(row, p_batt)

    # Rules, first match wins (see DOCS.md). Battery power within
    # BATT_IDLE_W counts as "resting" (EMHASS often plans e.g. -90 W).
    charging, discharging = p_batt < -BATT_IDLE_W, p_batt > BATT_IDLE_W
    low_raw = raw_soc is not None and raw_soc + RAW_RESCUE_MARGIN < RESCUE_SOC
    if soc_pct < RESCUE_SOC or low_raw:           # rescue
        soc, amps, export = 30, max_amps, False
    elif discharging and p_grid < -100:           # selling from the battery
        soc, amps, export = max(plan_soc, 30), 0, True
    elif not_buying:                              # self use: the inverter balances itself
        # Zero export covers the load from the battery and charges from PV. The
        # charge current (register 210) limits PV charging too, so it is set to
        # the maximum; with the target at 30 % there is no charging from the grid.
        soc, amps, export = 30, max_amps, False
    elif charging and grid_charge <= GRID_IDLE_W:
        # The sun charges the battery while the house buys a little: no higher
        # target, it would make the inverter top up from the grid.
        soc, amps, export = max(soc_pct, 30), max_amps, False
    elif charging:                                # buying power to charge the battery
        soc = max(plan_soc, soc_pct, 30)
        amps, export = min(abs(p_batt) / battery_v / 2, max_amps), False  # two inverters
    elif discharging:                             # battery helps while still buying
        soc, amps, export = max(plan_soc, 30), 0, False
    else:                                         # hold the battery for later
        soc, amps, export = max(soc_pct, 30), 0, False
    urgent = soc_pct < RESCUE_SOC or low_raw
    if grid_v is not None and grid_v < 50:        # grid down: charge what we can
        amps, urgent = max_amps, True

    # The inverter compares the voltage under load with the target, so while
    # discharging it stops early by the voltage sag. Lower the target by the sag
    # at the power the battery actually delivers (never more than planned), at
    # the target's nominal voltage, in 0.1 V steps so it does not follow every
    # voltage wobble. The controller keeps the target above min_soc.
    # Only while selling: the power is then steady, so the register is not
    # rewritten with every change in the house load. Capped so the loaded
    # voltage the inverter runs down to never trips the raw-SOC rescue guard.
    offset = 0.0
    if export and resistance_ohm > 0 and pack_w is not None and pack_w > 0:
        nominal_v = 42.0 + soc / 100 * 16.8
        guard_v = max(0.0, (soc - (RESCUE_SOC - RAW_RESCUE_MARGIN + 1)) * 0.168)
        sag = min(min(p_batt, pack_w) / nominal_v * resistance_ohm, MAX_SAG_V, guard_v)
        offset = -int(sag * 10) / 10  # round down to 0.1 V

    return Targets(
        soc=float(_round(soc)),
        charge_amps=float(_round(amps)),
        export=export,
        plan_age_s=age,
        voltage_offset=round(offset, 2),
        urgent=urgent,
    )
