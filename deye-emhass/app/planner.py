"""Talk to EMHASS directly: build the MPC request, fetch the plan, derive targets.

This replaces the Home Assistant automation + rest_command + template sensors:

* build_payload() mirrors the naive_mpc_optim payload template in
  homeassistant-config packages/emhass.yaml (prices, PV, deferrable loads).
* targets_from_plan() mirrors the template sensors / automation that turned
  the published plan into SOC target, charge current and export flag.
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
HORIZON = 96


@dataclass(frozen=True)
class EmhassConfig:
    url: str
    load_cost_entity: str = "sensor.fastpris_kalkulert"
    prod_price_entity: str = "sensor.nordpool_kwh_no2_nok_3_10_0"
    pv_today_entity: str = "sensor.solcast_pv_forecast_forecast_today"
    pv_tomorrow_entity: str = "sensor.solcast_pv_forecast_forecast_tomorrow"
    pv_now_entity: str = "sensor.power_pv_all"
    def_hours_entities: tuple[str, ...] = ("sensor.def_total_hours_vvb", "sensor.def_total_hours_ev")
    def_current_state_entity: str = "sensor.def_current_state"
    # Per deferrable load: entity that is "on" when it must run now ("" = none)
    def_rush_entities: tuple[str, ...] = ("", "input_boolean.tesla_lad_na")
    deadline_hour: int = 8
    soc_final: float = 0.5
    publish_prefix: str = ""  # e.g. "dev_" to publish the plan to HA as sensor.dev_*
    interval_s: int = 300


# -- inputs ------------------------------------------------------------------
def _ts(value: str) -> datetime:
    t = datetime.fromisoformat(value)
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _float(value: Any, default: float) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) else default


def price_series(entries: list[dict], now: datetime) -> list[float]:
    """Expand {start, end, value} price entries into 15-minute steps from now."""
    out: list[float] = []
    for e in entries:
        start, end = _ts(e["start"]), _ts(e["end"])
        if end <= now:
            continue
        steps = int((end - start) / STEP)
        out += [_float(e.get("value"), 0.0)] * (steps if steps > 0 else 1)
    return out


def pv_series(forecast: list[dict], pv_now: float, now: datetime) -> list[int]:
    """Solcast 30-min forecast + current PV, interpolated to 15 minutes."""
    future = [
        int(_float(f.get("pv_estimate"), 0.0) * 1000)
        for f in forecast
        if _ts(f["period_start"]) > now - timedelta(minutes=30)
    ]
    values = [int(pv_now)] + future
    out: list[int] = []
    for a, b in zip(values, values[1:]):
        out += [a, int((a + b) / 2)]
    return out


def steps_until(now_local: datetime, hour: int) -> int:
    """15-minute steps until the next given local hour (at least 1)."""
    target = now_local.replace(hour=hour, minute=0, second=0, microsecond=0)
    if target <= now_local:
        target += timedelta(days=1)
    return max(1, math.ceil((target - now_local) / STEP))


def build_payload(states: dict[str, dict], cfg: EmhassConfig, soc_pct: float,
                  now: datetime, now_local: datetime) -> dict:
    def attr(eid: str, name: str) -> list:
        return ((states.get(eid) or {}).get("attributes") or {}).get(name) or []

    def state(eid: str) -> Any:
        return (states.get(eid) or {}).get("state")

    load = price_series(attr(cfg.load_cost_entity, "raw_today")
                        + attr(cfg.load_cost_entity, "raw_tomorrow"), now)
    prod = price_series(attr(cfg.prod_price_entity, "raw_today")
                        + attr(cfg.prod_price_entity, "raw_tomorrow"), now)
    pv = pv_series(attr(cfg.pv_today_entity, "detailedForecast")
                   + attr(cfg.pv_tomorrow_entity, "detailedForecast"),
                   _float(state(cfg.pv_now_entity), 0.0), now)
    if len(load) < HORIZON or len(prod) < HORIZON:
        log.info("Price forecast shorter than horizon (%s/%s steps), padding", len(load), len(prod))

    deadline = min(HORIZON, steps_until(now_local, cfg.deadline_hour))
    hours, ends = [], []
    for i, eid in enumerate(cfg.def_hours_entities):
        h = max(0.0, _float(state(eid), 0.0))
        rush = i < len(cfg.def_rush_entities) and cfg.def_rush_entities[i] and \
            state(cfg.def_rush_entities[i]) == "on"
        if h <= 0:
            end = 0
        elif rush:
            end = int(h * 4) + 4  # must run now: deadline = run time + 1 h
        else:
            end = max(deadline, int(h * 4))
        hours.append(h)
        ends.append(min(end, HORIZON))
    n = len(cfg.def_hours_entities)
    current = state(cfg.def_current_state_entity)
    try:
        current_state = [int(x) for x in (current if isinstance(current, list)
                                           else json.loads(current or "[]"))]
    except (ValueError, TypeError):
        current_state = []
    current_state = (current_state + [0] * n)[:n]

    return {
        "pv_power_forecast": (pv + [0] * HORIZON)[:HORIZON],
        "load_cost_forecast": (load + [1.0] * HORIZON)[:HORIZON],
        "prod_price_forecast": (prod + [0.5] * HORIZON)[:HORIZON],
        "prediction_horizon": HORIZON,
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


# -- EMHASS ------------------------------------------------------------------
@dataclass
class Plan:
    generated_at: datetime
    rows: list[dict] = field(default_factory=list)

    def row_at(self, now: datetime) -> dict | None:
        """The plan row whose 15-minute step contains now."""
        best = None
        for r in self.rows:
            t = _ts(r["timestamp"])
            if t <= now < t + STEP:
                return r
            if t <= now:
                best = r
        return None if best is None or now - _ts(best["timestamp"]) > STEP else best


class Emhass:
    def __init__(self, url: str, session=None):
        self._url = url.rstrip("/")
        self._s = session or requests.Session()

    def optimize(self, payload: dict) -> None:
        r = self._s.post(f"{self._url}/action/naive-mpc-optim", json=payload, timeout=300)
        r.raise_for_status()

    def publish(self, ids: dict) -> None:
        r = self._s.post(f"{self._url}/action/publish-data", json=ids, timeout=120)
        r.raise_for_status()

    def plan(self) -> Plan | None:
        run = self._s.get(f"{self._url}/api/v1/last-run", timeout=30).json()
        if run.get("status") != "ok":
            log.warning("EMHASS last run not ok: %s %s", run.get("status"), run.get("error_message"))
            return None
        body = self._s.get(f"{self._url}/api/v1/plan", timeout=30).json()
        if body.get("status") != "ok" or not body.get("plan"):
            return None
        major = str(body.get("emhass_schema_version") or "0").split(".")[0]
        if major != "1":
            log.error("Unsupported EMHASS plan schema %s", body.get("emhass_schema_version"))
            return None
        return Plan(generated_at=_ts(body["generated_at"]), rows=body["plan"])


# -- targets -----------------------------------------------------------------
def _round(x: float) -> int:
    """Round half up, like Jinja's round filter (Python's round is banker's)."""
    return int(math.floor(x + 0.5))


def targets_from_plan(plan: Plan | None, now: datetime, soc_pct: float | None,
                      battery_v: float | None, grid_v: float | None) -> Targets | None:
    """Same rules as the HA template sensors (dev_deye_set_soc / charge_amps / export)."""
    if plan is None or soc_pct is None or battery_v is None or battery_v <= 0:
        return None
    row = plan.row_at(now)
    if row is None:
        return Targets(plan_age_s=None)
    p_batt = _float(row.get("P_batt"), 0.0)
    p_grid = _float(row.get("P_grid"), 0.0)
    plan_soc = _float(row.get("SOC_opt"), 0.3) * 100
    age = (now - plan.generated_at).total_seconds()

    if soc_pct < 30:
        soc = 30
    elif p_batt < -10:
        soc = max(plan_soc, soc_pct, 30)
    elif p_batt <= 10:
        soc = max(soc_pct, 30)
    else:
        soc = max(plan_soc, 30)

    if (grid_v is not None and grid_v < 50) or soc_pct < 30:
        amps = 40
    elif p_batt < -10:
        amps = min(abs(p_batt) / battery_v / 2, 40)  # two inverters in parallel
    else:
        amps = 0

    return Targets(
        soc=float(_round(soc)),
        charge_amps=float(_round(amps)),
        export=p_batt > 100 and p_grid < -100,
        plan_age_s=age,
    )
