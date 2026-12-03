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
    if not invs:
        raise ValueError("no inverters configured")
    names = [i["name"] for i in invs]
    if len(set(names)) != len(names):
        raise ValueError("inverter names must be unique")
    if sum(1 for i in invs if i.get("control")) > 1:
        raise ValueError("only one inverter (the parallel master) may have control: true")
    return opts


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
    if opts.get("publish_sensors", False):
        try:
            m = mqtt_service(token)
            publisher = Publisher(m["host"], int(m["port"]), m.get("username"), m.get("password"))
        except (requests.RequestException, KeyError) as err:
            log.error("MQTT not available, sensors will not be published: %s", err)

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
        controller = Controller(master, limits, dry_run=bool(ctrl.get("dry_run", True)))
        log.info("Control on %s, dry_run=%s, export mode %s", master.name,
                 controller.dry_run, "allowed" if limits.allow_export_mode else "off")
    entities = {
        "soc": ctrl.get("soc_entity", "input_text.emhass_deye_set_soc"),
        "charge_amps": ctrl.get("charge_amps_entity", "input_text.emhass_deye_charge_amps"),
        "export": ctrl.get("export_entity", ""),
        "plan": ctrl.get("plan_entity", "sensor.optim_status"),
    }
    ha = HomeAssistant(token)

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())

    poll = max(10, int(opts.get("poll_interval", 30)))
    control_every = 60
    next_control = 0.0
    while not stop.is_set():
        started = time.monotonic()
        for inv in inverters:
            values: dict = {}
            online = True
            try:
                regs: dict[int, int] = {}
                for first, last in rmap.read_ranges:
                    regs.update(inv.read(first, last))
                values = decode_all(rmap, regs)
                values["last_update"] = datetime.now(timezone.utc).isoformat()
                values["connection"] = "Connected"
            except InverterError as err:
                online = False
                values = {"connection": "Disconnected"}
                log.warning("Polling %s failed: %s", inv.name, err)
            if controller and inv is master:
                values["control_status"] = controller.fault and f"fault: {controller.fault}" or (
                    "dry run" if controller.dry_run else "active")
            if publisher:
                publisher.announce(inv.name, inv.cfg.serial, rmap)
                publisher.state(inv.name, values, online)
        if controller and time.monotonic() >= next_control:
            controller.apply(read_targets(ha, entities))
            next_control = time.monotonic() + control_every
        stop.wait(max(1.0, poll - (time.monotonic() - started)))

    log.info("Stopping")
    if publisher:
        publisher.close()
    for inv in inverters:
        inv.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
