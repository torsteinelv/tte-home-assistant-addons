"""Deye Solarman add-on: read sensors, publish over MQTT, guarded control."""

from __future__ import annotations

import json
import logging
import os
import signal
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

from .control import ControlLimits, Controller
from .decoder import decode_all, decode_sensor, load_register_map
from .hass import HomeAssistant, read_targets
from .inverter import Inverter, InverterConfig, InverterError
from .mqtt import Publisher
from .planner import (DeferrableLoad, InputError, Emhass, EmhassConfig, battery_soc, build_payload,
                      resting_voltage,
                      publish_ids, targets_from_plan)

log = logging.getLogger("deye")
OPTIONS = Path(os.environ.get("CONFIG_PATH", "/data/options.json"))
SELL_BITS_STATE = str(OPTIONS.parent / "sell_bits.json")  # survives restarts (/data)
SUPERVISOR = "http://supervisor"


def parse_ranges(spec: str) -> list[tuple[int, int]]:
    out = []
    for part in str(spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        a, _, b = part.partition("-")
        first, last = int(a, 0), int(b or a, 0)
        if not 0 <= first <= last <= 0xFFFF:
            raise ValueError(f"invalid register range {part}")
        out.append((first, last))
    return out


def load_options() -> dict:
    opts = json.loads(OPTIONS.read_text())
    invs = opts.get("inverters") or []
    if not invs and opts.get("ip") and opts.get("serialnumber"):
        # Options from add-on 1.x: one inverter, controlled
        log.warning("Using 1.x options ip/serialnumber; please move them to 'inverters'")
        invs = [{"name": "inverter1", "host": opts["ip"], "serial": int(opts["serialnumber"]),
                 "control": True}]
        opts["inverters"] = invs
    if not invs:
        raise ValueError("no inverters configured")
    ctrl = opts.get("control") or {}
    if float(ctrl.get("min_soc", 20)) >= float(ctrl.get("max_soc", 90)):
        raise ValueError("control.min_soc must be below control.max_soc")
    em = opts.get("emhass") or {}
    if ctrl.get("source") == "emhass" and \
            int(em.get("interval_minutes", 5)) >= int(ctrl.get("plan_max_age_minutes", 15)):
        raise ValueError("emhass.interval_minutes must be below control.plan_max_age_minutes")
    names = [i["name"] for i in invs]
    if len(set(names)) != len(names):
        raise ValueError("inverter names must be unique")
    if sum(1 for i in invs if i.get("control")) > 1:
        raise ValueError("only one inverter (the parallel master) may have control: true")
    return opts


class SensorFilter:
    """Smooth over glitches on total_increasing sensors (Energy dashboard spikes).

    A reading that goes backwards or jumps more than MAX_STEP is replaced by the
    last good value, unless the new level is seen CONFIRM polls in a row
    (counter reset, or the logger was offline for a while). Daily counters may
    always drop to near zero (midnight reset).
    """

    MAX_STEP = 50  # kWh between two polls
    CONFIRM = 3

    def __init__(self, rmap):
        self._keys = {s.key for s in rmap.sensors if s.state_class == "total_increasing"}
        self._last: dict[tuple[str, str], float] = {}
        self._pending: dict[tuple[str, str], tuple[float, int]] = {}

    def apply(self, name: str, values: dict) -> None:
        for key in self._keys & values.keys():
            k = (name, key)
            new, old = values[key], self._last.get(k)
            ok = old is None or old <= new <= old + self.MAX_STEP
            if not ok and key.startswith("daily_") and new <= 1:
                ok = True
            if not ok:
                cand, seen = self._pending.get(k, (None, 0))
                if cand is not None and cand <= new <= cand + self.MAX_STEP:
                    seen += 1
                else:
                    seen = 1
                self._pending[k] = (new, seen)
                if seen < self.CONFIRM:
                    log.warning("%s %s: holding %s, got %s", name, key, old, new)
                    values[key] = old
                    continue
            self._pending.pop(k, None)
            self._last[k] = new


class PlanWorker:
    """Runs the EMHASS optimisation in the background; the main loop only reads .plan."""

    def __init__(self, cfg, emhass, ha, volts, shadow=None, shadow_prefix="dev_"):
        self.cfg, self._em, self._ha, self._volts = cfg, emhass, ha, volts
        # A second EMHASS (dev) that gets the same payload and publishes its plan
        # under shadow_prefix. Only for comparing; nothing is ever controlled by it.
        self._shadow, self._shadow_prefix = shadow, shadow_prefix
        self._lock = threading.Lock()
        self._plan = None
        self._tz = None

    @property
    def plan(self):
        with self._lock:
            return self._plan

    def start(self, stop: threading.Event) -> None:
        threading.Thread(target=self._run, args=(stop,), name="emhass", daemon=True).start()

    def _run(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                ok = self.refresh()
            except (requests.RequestException, InverterError, ValueError) as err:
                log.warning("EMHASS optimisation failed, retrying in 60 s: %s", err)
                ok = False
            except Exception:  # noqa: BLE001 - never kill the worker
                log.exception("EMHASS optimisation failed")
                ok = False
            stop.wait(self.cfg.interval_s if ok else 60)

    def refresh(self) -> bool:
        if self._tz is None:
            try:
                self._tz = ZoneInfo(self._ha.config()["time_zone"])
                log.info("Deadlines use time zone %s", self._tz)
            except Exception as err:  # noqa: BLE001
                log.warning("Home Assistant time zone not available yet: %s", err)
                return False
        soc = self._volts()[1]
        if soc is None:
            return False
        states = {e: self._ha.state(e) for e in self.cfg.entities()}
        now = datetime.now(timezone.utc)
        try:
            payload = build_payload(states, self.cfg, soc, now, self._tz)
        except InputError as err:
            log.warning("Not optimising: %s", err)
            return False
        try:
            return self._refresh_main(payload, now)
        finally:
            self._refresh_shadow(payload)

    def _refresh_shadow(self, payload: dict) -> None:
        """Same payload to the dev EMHASS; its failures never touch the real plan."""
        if self._shadow is None:
            return
        try:
            self._shadow.optimize(payload)
            self._shadow.publish(publish_ids(self._shadow_prefix, len(self.cfg.deferrable_loads)))
        except Exception as err:  # noqa: BLE001 - dev must never break control
            log.warning("Dev EMHASS failed: %s", err)

    def _refresh_main(self, payload: dict, now: datetime) -> bool:
        self._em.optimize(payload)
        plan = self._em.plan(now)
        if plan is None:
            return False
        with self._lock:
            self._plan = plan
        log.info("New EMHASS plan from %s (%s steps)", plan.generated_at.isoformat(), len(plan.rows))
        if self.cfg.publish_prefix is not None:
            try:
                self._em.publish(publish_ids(self.cfg.publish_prefix, len(self.cfg.deferrable_loads)))
            except requests.RequestException as err:
                log.warning("Publishing the plan to Home Assistant failed: %s", err)
        return True


def mqtt_service(token: str) -> dict:
    r = requests.get(f"{SUPERVISOR}/services/mqtt", headers={"Authorization": f"Bearer {token}"},
                     timeout=10)
    r.raise_for_status()
    return r.json()["data"]



def repair_leftover_sell_bits(master, token) -> None:
    """Control is off now, but an earlier run left sell bits off: repair them."""
    msg = ("Deye: en tidligere kjøring slo av Grid-lading/peak shaving for salg, "
           "og styringen er nå av. ")
    if master is None:
        log.error("Sell bits left off by an earlier run, but no inverter has control: true")
        HomeAssistant(token).notify(msg + "Ingen inverter har control: true, sjekk panelet.")
        return
    fixer = Controller(master, ControlLimits(), dry_run=False, state_path=SELL_BITS_STATE)
    for _ in range(5):
        if fixer.repair("control is off, repairing an earlier run", attempts=3):
            log.info("Sell bits left by an earlier run are restored")
            return
        time.sleep(10)
    HomeAssistant(token).notify(msg + "Klarte ikke å slå dem på igjen, sjekk panelet.")

def main() -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        opts = load_options()
    except (OSError, ValueError, KeyError) as err:
        log.error("Invalid options: %s", err)
        return 1
    token = os.environ.get("SUPERVISOR_TOKEN", "")
    rmap = load_register_map()

    inverters = [
        Inverter(InverterConfig(name=i["name"], host=i["host"], serial=int(i["serial"]),
                                port=int(i.get("port", 8899)), control=bool(i.get("control"))))
        for i in opts["inverters"]
    ]
    for inv in inverters:
        log.info("Inverter %s at %s:%s%s", inv.name, inv.cfg.host, inv.cfg.port,
                 " (control)" if inv.cfg.control else "")

    # Read-only diagnostics
    for first, last in parse_ranges(opts.get("dump_registers")):
        for inv in inverters:
            try:
                for reg, val in sorted(inv.read(first, last).items()):
                    log.info("%s register %d (0x%04X) = %d", inv.name, reg, reg, val)
            except InverterError as err:
                log.error("dump_registers: %s", err)

    publisher = None
    next_mqtt_try = 0.0

    def connect_mqtt():
        nonlocal publisher, next_mqtt_try
        if publisher or not opts.get("publish_sensors", False) or time.monotonic() < next_mqtt_try:
            return
        try:
            m = mqtt_service(token)
            publisher = Publisher(m["host"], int(m["port"]), m.get("username"), m.get("password"),
                                  tls=bool(m.get("ssl")))
        except (requests.RequestException, KeyError, ValueError) as err:
            next_mqtt_try = time.monotonic() + 60
            log.error("MQTT not available yet, retrying in 60 s: %s", err)

    controller = None
    ctrl = opts.get("control") or {}
    master = next((i for i in inverters if i.cfg.control), None)
    if ctrl.get("enabled") and master:
        limits = ControlLimits(
            min_soc=float(ctrl.get("min_soc", 20)),
            max_soc=float(ctrl.get("max_soc", 90)),
            max_charge_amps=int(ctrl.get("max_charge_amps", 40)),
            allow_export_mode=bool(ctrl.get("allow_export_mode", False)),
            plan_max_age_s=int(ctrl.get("plan_max_age_minutes", 15)) * 60,
        )
        controller = Controller(master, limits, dry_run=bool(ctrl.get("dry_run", True)),
                                notify=HomeAssistant(token).notify,
                                state_path=SELL_BITS_STATE,
                                controls_charging=(ctrl.get("source") == "emhass"
                                                   or bool(ctrl.get("charge_amps_entity"))))
        log.info("Control on %s, dry_run=%s, export mode %s", master.name,
                 controller.dry_run, "allowed" if limits.allow_export_mode else "off")
    entities = {
        # A missing or empty key means "not used" (never a built-in default), so a
        # form that drops empty fields can not switch on SOC or current control.
        "soc": ctrl.get("soc_entity") or "",
        "charge_amps": ctrl.get("charge_amps_entity") or "",
        "export": ctrl.get("export_entity") or "",
        "plan": ctrl.get("plan_entity") or "",
    }
    if controller and ctrl.get("source", "home_assistant") == "home_assistant":
        log.info("Inputs: soc=%s charge_amps=%s export=%s plan=%s",
                 *(entities[k] or "-" for k in ("soc", "charge_amps", "export", "plan")))
    ha = HomeAssistant(token)
    sensor_filter = SensorFilter(rmap)
    misses = {inv.name: 0 for inv in inverters}

    # Source "emhass": the add-on runs the optimisation itself (no HA automations).
    source = ctrl.get("source", "home_assistant")
    em_opts = opts.get("emhass") or {}
    worker = None
    by_name = {d.name: d for d in rmap.sensors}
    v_batt_def, v_grid_def = by_name["Battery Voltage"], by_name["Grid Voltage L1"]
    p_batt_def = by_name["Battery Power"]
    resistance_ohm = float(em_opts.get("battery_resistance_mohm", 10)) / 1000  # 0 = off

    def inverter_volts():
        """(battery V, SOC %, grid V, uncorrected SOC %, pack W); SOCs None when
        the voltage is implausible.

        The SOC uses the voltage corrected for the battery current (resting
        voltage), so it does not jump with the load. Pack power is the master's
        battery power times the inverters currently answering (they share the
        load in parallel).
        """
        first = min(v_grid_def.registers[0], v_batt_def.registers[0], p_batt_def.registers[0])
        last = max(v_grid_def.registers[0], v_batt_def.registers[0], p_batt_def.registers[0])
        regs = master.read(first, last)
        vb, vg = decode_sensor(v_batt_def, regs), decode_sensor(v_grid_def, regs)
        pw = decode_sensor(p_batt_def, regs)
        pack_w = pw
        reg_p = p_batt_def.registers[0]
        for other in inverters:
            if other is master or pack_w is None:
                continue
            try:  # an inverter that does not answer counts as 0 W
                pack_w += decode_sensor(p_batt_def, other.read(reg_p, reg_p)) or 0
            except InverterError:
                pass
        raw = soc = battery_soc(vb)
        if soc is not None:
            soc = battery_soc(resting_voltage(vb, pack_w, resistance_ohm))
        if soc is None:
            log.warning("Implausible battery voltage %s V", vb)
        return vb, soc, vg, raw, pack_w

    if controller and source == "emhass":
        if not em_opts.get("url"):
            log.error("control.source is emhass but emhass.url is not set; control disabled")
            controller = None
        else:
            loads = tuple(
                DeferrableLoad(d["hours_entity"], d.get("rush_entity") or "")
                for d in (em_opts.get("deferrable_loads") or [])
            ) or EmhassConfig(url="").deferrable_loads
            prefix = em_opts.get("publish_prefix")
            em_cfg = EmhassConfig(
                url=em_opts["url"],
                publish_prefix=None if prefix in (None, "none") else prefix,
                interval_s=max(60, int(em_opts.get("interval_minutes", 5)) * 60),
                deadline_hour=int(em_opts.get("deadline_hour", 8)),
                soc_final=float(em_opts.get("soc_final", 0.5)),
                deferrable_loads=loads,
                ts_round=em_opts.get("ts_round", "first"),
            )
            emhass = Emhass(em_cfg.url, token=em_opts.get("api_token") or None)
            shadow = None
            if em_opts.get("dev_url"):
                shadow = Emhass(em_opts["dev_url"], token=em_opts.get("dev_api_token") or None)
                log.info("Dev EMHASS at %s gets the same payload, published as sensor.%s*",
                         em_opts["dev_url"], em_opts.get("dev_publish_prefix") or "dev_")
            worker = PlanWorker(em_cfg, emhass, ha, inverter_volts, shadow=shadow,
                                shadow_prefix=em_opts.get("dev_publish_prefix") or "dev_")
            log.info("Control source: EMHASS at %s, every %s s, %s deferrable loads",
                     em_cfg.url, em_cfg.interval_s, len(loads))

    if controller is None and os.path.exists(SELL_BITS_STATE):
        repair_leftover_sell_bits(master, token)

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    if worker:
        worker.start(stop)

    def poll_one(inv: Inverter) -> None:
        values: dict = {}
        try:
            regs: dict[int, int] = {}
            for first, last in rmap.read_ranges:
                regs.update(inv.read(first, last))
            values = decode_all(rmap, regs)
            sensor_filter.apply(inv.name, values)
            values["last_update"] = datetime.now(timezone.utc).isoformat()
            misses[inv.name] = 0
        except InverterError as err:
            misses[inv.name] += 1
            values = {}
            log.warning("Polling %s failed (%s in a row): %s", inv.name, misses[inv.name], err)
        status = {"connection": "Connected" if misses[inv.name] == 0 else "Disconnected"}
        if controller and inv is master:
            status["control_status"] = (f"fault: {controller.fault}" if controller.fault
                                        else "dry run" if controller.dry_run else "active")
        publisher.announce(inv.name, inv.cfg.serial, rmap, control=inv is master)
        publisher.state(inv.name, values, status, online=misses[inv.name] < 3)

    poll = max(10, int(opts.get("poll_interval", 30)))
    control_every = 60
    next_control = 0.0
    def guarded(what, fn, *args):
        try:
            fn(*args)
        except Exception:  # noqa: BLE001 - keep running, never die silently
            log.exception("Unexpected error in %s", what)
            if controller:
                controller.stop_export(f"unexpected error in {what}")

    def control_step():
        nonlocal next_control
        if controller and time.monotonic() >= next_control:
            next_control = time.monotonic() + control_every
            if worker is None:
                controller.apply(read_targets(ha, entities))
                return
            try:
                vb, soc, vg, raw_soc, pack_w = inverter_volts()
            except InverterError as err:
                log.warning("Could not read battery voltage: %s", err)
                controller.apply(None)
                return
            controller.apply(targets_from_plan(worker.plan, datetime.now(timezone.utc), soc,
                                               vb, vg,
                                               controller.limits.plan_max_age_s,
                                               controller.limits.max_charge_amps,
                                               resistance_ohm, pack_w, raw_soc))

    while not stop.is_set():
        started = time.monotonic()
        guarded("MQTT", connect_mqtt)
        if publisher:
            for inv in inverters:
                guarded(f"polling {inv.name}", poll_one, inv)
        guarded("control", control_step)
        stop.wait(max(1.0, poll - (time.monotonic() - started)))

    log.info("Stopping")
    if controller:
        controller.release("add-on stopping")
    if publisher:
        publisher.close()
    for inv in inverters:
        inv.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
