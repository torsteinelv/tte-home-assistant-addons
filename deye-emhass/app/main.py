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

import requests

from .control import ControlLimits, Controller
from .decoder import decode_all, load_register_map
from .hass import HomeAssistant, read_targets
from .inverter import Inverter, InverterConfig, InverterError
from .mqtt import Publisher

log = logging.getLogger("deye")
OPTIONS = Path(os.environ.get("CONFIG_PATH", "/data/options.json"))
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


def mqtt_service(token: str) -> dict:
    r = requests.get(f"{SUPERVISOR}/services/mqtt", headers={"Authorization": f"Bearer {token}"},
                     timeout=10)
    r.raise_for_status()
    return r.json()["data"]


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
                                notify=HomeAssistant(token).notify)
        log.info("Control on %s, dry_run=%s, export mode %s", master.name,
                 controller.dry_run, "allowed" if limits.allow_export_mode else "off")
    entities = {
        "soc": ctrl.get("soc_entity", "input_text.emhass_deye_set_soc"),
        "charge_amps": ctrl.get("charge_amps_entity", "input_text.emhass_deye_charge_amps"),
        "export": ctrl.get("export_entity", ""),
        "plan": ctrl.get("plan_entity", "sensor.soc_batt_forecast"),
    }
    ha = HomeAssistant(token)
    sensor_filter = SensorFilter(rmap)
    misses = {inv.name: 0 for inv in inverters}

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())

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
            controller.apply(read_targets(ha, entities))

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
        controller.stop_export("add-on stopping")
    if publisher:
        publisher.close()
    for inv in inverters:
        inv.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
