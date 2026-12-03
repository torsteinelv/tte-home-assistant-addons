"""Guarded writes to the Deye inverter.

Safety rules (hard-coded, options can only make them stricter):

* Only the registers in WRITABLE can ever be written.
* Every value is checked against hard limits before it is sent.
* The charge voltage target can never exceed the battery's own float voltage
  (register 203) or go below its empty voltage (register 205), read live
  from the inverter.
* Every write is read back. A mismatch latches the controller into "fault":
  no more writes until the add-on is restarted, and it tries once to put the
  inverter back into the safe state (zero export, no grid charging).
* Writes per register are rate limited, and there is a global hourly cap.
* Export mode (selling from the battery) needs allow_export_mode, a fresh
  plan heartbeat and is dropped back to zero export when the plan goes stale.
* dry_run logs what would be written and writes nothing.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from dataclasses import dataclass

from .inverter import Inverter, InverterError

log = logging.getLogger(__name__)

REG_BATTERY_FLOAT_V = 203  # 0.01 V
REG_BATTERY_EMPTY_V = 205  # 0.01 V
REG_MAX_CHARGE_A = 210  # A
REG_WORK_MODE = 244  # 0 = selling first, 2 = zero export to CT
REG_TOU1_VOLTAGE = 262  # 0.01 V, time-of-use slot 1 battery target

WORK_MODE_EXPORT = 0
WORK_MODE_ZERO_EXPORT = 2

# Hard limits, independent of options
HARD_MAX_CHARGE_A = 40
HARD_VOLTAGE_RANGE = (4200, 5880)  # 14S li-ion: 3.00-4.20 V per cell
WRITABLE = {
    REG_MAX_CHARGE_A: lambda v: 0 <= v <= HARD_MAX_CHARGE_A,
    REG_TOU1_VOLTAGE: lambda v: HARD_VOLTAGE_RANGE[0] <= v <= HARD_VOLTAGE_RANGE[1],
    REG_WORK_MODE: lambda v: v in (WORK_MODE_EXPORT, WORK_MODE_ZERO_EXPORT),
}

MIN_SECONDS_BETWEEN_WRITES = 60
MAX_WRITES_PER_HOUR = 30


@dataclass(frozen=True)
class ControlLimits:
    min_soc: float = 20
    max_soc: float = 90
    max_charge_amps: int = 40
    allow_export_mode: bool = False
    plan_max_age_s: int = 900
    inputs_max_age_s: int = 600


@dataclass
class Targets:
    """What the plan asks for. None means 'no opinion, leave as is'."""

    soc: float | None = None
    charge_amps: int | None = None
    export: bool | None = None
    plan_age_s: float | None = None


def soc_to_voltage(soc: float) -> int:
    """Same mapping as add-on 1.x: 0 % = 42.00 V, 100 % = 58.80 V (0.01 V)."""
    return int(round(soc / 100 * 1680 + 4200))


class ControlFault(Exception):
    pass


class Controller:
    def __init__(self, inverter: Inverter, limits: ControlLimits, dry_run: bool = True,
                 clock=time.monotonic):
        if limits.max_charge_amps > HARD_MAX_CHARGE_A or limits.max_charge_amps < 0:
            raise ValueError("max_charge_amps outside hard limit")
        if not 0 < limits.min_soc < limits.max_soc < 100:
            raise ValueError("min_soc/max_soc invalid")
        self.inv = inverter
        self.limits = limits
        self.dry_run = dry_run
        self.fault: str | None = None
        self._clock = clock
        self._last_write: dict[int, float] = {}
        self._writes: deque[float] = deque()
        self._last_inputs_ok = clock()
        self.last_action = "none"

    # -- public -------------------------------------------------------------
    def apply(self, targets: Targets | None) -> None:
        """Bring the inverter towards targets. targets=None means inputs failed."""
        if self.fault:
            return
        now = self._clock()
        if targets is None:
            if now - self._last_inputs_ok > self.limits.inputs_max_age_s:
                self._safe_state("inputs unavailable")
            return
        self._last_inputs_ok = now
        try:
            self._apply_work_mode(targets)
            if targets.soc is not None:
                self._apply_soc(targets.soc)
            if targets.charge_amps is not None:
                self._apply_amps(targets.charge_amps)
        except ControlFault as err:
            self._latch(str(err))
        except InverterError as err:
            # Communication problem: nothing was confirmed, try again next cycle.
            log.warning("Control skipped this cycle: %s", err)

    def _apply_work_mode(self, t: Targets) -> None:
        if not self.limits.allow_export_mode:
            # Export control disabled: never touch the work mode.
            return
        want_export = bool(t.export)
        if want_export and (t.plan_age_s is None or t.plan_age_s > self.limits.plan_max_age_s):
            log.warning("Export requested but plan is stale (%s s), keeping zero export",
                        None if t.plan_age_s is None else int(t.plan_age_s))
            want_export = False
        self._write(REG_WORK_MODE, WORK_MODE_EXPORT if want_export else WORK_MODE_ZERO_EXPORT)

    def _apply_soc(self, soc: float) -> None:
        soc = min(max(float(soc), self.limits.min_soc), self.limits.max_soc)
        volt = soc_to_voltage(soc)
        regs = self.inv.read(REG_BATTERY_FLOAT_V, REG_BATTERY_EMPTY_V)
        floor, ceiling = regs[REG_BATTERY_EMPTY_V], regs[REG_BATTERY_FLOAT_V]
        if not HARD_VOLTAGE_RANGE[0] <= floor < ceiling <= HARD_VOLTAGE_RANGE[1]:
            raise ControlFault(f"battery voltage settings look wrong ({floor}/{ceiling})")
        volt = min(max(volt, floor), ceiling)
        self._write(REG_TOU1_VOLTAGE, volt)

    def _apply_amps(self, amps: int) -> None:
        amps = int(min(max(int(amps), 0), self.limits.max_charge_amps))
        self._write(REG_MAX_CHARGE_A, amps)

    # -- internals ----------------------------------------------------------
    def _write(self, reg: int, value: int) -> None:
        check = WRITABLE.get(reg)
        if check is None or not check(value):
            raise ControlFault(f"refused write {reg}={value}")
        current = self.inv.read_one(reg)
        if current == value:
            return
        now = self._clock()
        if now - self._last_write.get(reg, -1e9) < MIN_SECONDS_BETWEEN_WRITES:
            log.info("Rate limit: %s=%s postponed", reg, value)
            return
        while self._writes and now - self._writes[0] > 3600:
            self._writes.popleft()
        if len(self._writes) >= MAX_WRITES_PER_HOUR:
            raise ControlFault("too many writes in the last hour")
        if self.dry_run:
            log.info("[dry run] would write %s: %s -> %s", reg, current, value)
            self._last_write[reg] = now
            self.last_action = f"dry run {reg}={value}"
            return
        log.info("Writing %s: %s -> %s", reg, current, value)
        self.inv.write_one(reg, value)
        self._last_write[reg] = now
        self._writes.append(now)
        readback = self.inv.read_one(reg)
        if readback != value:
            raise ControlFault(f"read back {reg}={readback}, expected {value}")
        self.last_action = f"{reg}={value}"

    def _safe_state(self, reason: str) -> None:
        """Zero export and no grid charging. Only acts if not already safe."""
        log.warning("Going to safe state: %s", reason)
        try:
            if self.limits.allow_export_mode:
                self._write(REG_WORK_MODE, WORK_MODE_ZERO_EXPORT)
            self._write(REG_MAX_CHARGE_A, 0)
        except (ControlFault, InverterError) as err:
            log.error("Could not reach safe state: %s", err)

    def _latch(self, reason: str) -> None:
        self.fault = reason
        log.error("CONTROL FAULT, writes disabled until restart: %s", reason)
        # One attempt to leave the inverter safe, bypassing the rate limit.
        if self.dry_run:
            return
        for reg, value in ((REG_WORK_MODE, WORK_MODE_ZERO_EXPORT), (REG_MAX_CHARGE_A, 0)):
            if reg == REG_WORK_MODE and not self.limits.allow_export_mode:
                continue
            try:
                if self.inv.read_one(reg) != value:
                    self.inv.write_one(reg, value)
            except Exception as err:  # noqa: BLE001
                log.error("Safe-state write %s failed: %s", reg, err)
