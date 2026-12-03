"""Guarded writes to the Deye inverter.

Safety rules (hard-coded, options can only make them stricter):

* Only the registers in WRITABLE can ever be written, and every value is
  checked against hard limits right before it is sent.
* Out-of-range or non-finite targets are ignored (logged), never clamped into
  range, so a bad input can not drive the battery anywhere.
* The charge voltage target can never exceed the battery's float voltage
  (register 203) or go below its empty voltage (register 205), read live.
  Implausible readings skip the cycle; only repeated ones count as a fault.
* A register is only written when its target changes (like add-on 1.x), so
  manual changes on the inverter panel stay until the plan asks for a new
  value. Before writing, the register is read; after writing it is read back
  (with re-reads to ride out a garbled frame). A confirmed mismatch latches a
  fault: no more writes until restart, and export mode is switched off.
  Charging settings are left alone on a fault, so the battery keeps charging.
* Each register is written at most once a minute and all writes together at
  most MAX_WRITES_PER_HOUR an hour; above that, writes are postponed.
  Failed write attempts count too, with growing back-off per register.
* Export mode (selling from the battery) needs allow_export_mode and a fresh
  plan heartbeat. It is switched off when the plan or Home Assistant goes
  away, on a fault, and when the add-on stops.
* While selling, "Grid charge" in time-of-use slot 1 (bit 0 of register 274)
  is switched off: with it on, Selling First only covers the inverter's own
  load output and sells nothing. Only that one bit may ever change; it is
  switched back on whenever export mode is switched off (when selling stops,
  on stop or fault, and when export mode is found on at start-up after a
  crash), so charging from the grid works as before.
* dry_run logs what would be written and writes nothing.
"""

from __future__ import annotations

import logging
import math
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
REG_TOU1_FLAGS = 274  # time-of-use slot 1: bit 0 grid charge, bit 2 gen charge
GRID_CHARGE_BIT = 0x01

WORK_MODE_EXPORT = 0
WORK_MODE_ZERO_EXPORT = 2

# Hard limits, independent of options
HARD_MAX_CHARGE_A = 40
HARD_VOLTAGE_RANGE = (4200, 5880)  # 14S li-ion: 3.00-4.20 V per cell
WRITABLE = {
    REG_MAX_CHARGE_A: lambda v: 0 <= v <= HARD_MAX_CHARGE_A,
    REG_TOU1_VOLTAGE: lambda v: HARD_VOLTAGE_RANGE[0] <= v <= HARD_VOLTAGE_RANGE[1],
    REG_WORK_MODE: lambda v: v in (WORK_MODE_EXPORT, WORK_MODE_ZERO_EXPORT),
    # Further restricted in _set: may only differ from the live value in bit 0.
    REG_TOU1_FLAGS: lambda v: 0 <= v <= 0xFF,
}

MIN_SECONDS_BETWEEN_WRITES = 60
MAX_WRITES_PER_HOUR = 40
READBACK_TRIES = 3
BAD_SETTINGS_BEFORE_FAULT = 3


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
    charge_amps: float | None = None
    export: bool | None = None
    plan_age_s: float | None = None


def soc_to_voltage(soc: float) -> int:
    """Same mapping as add-on 1.x: integer %, 0 % = 42.00 V, 100 % = 58.80 V."""
    return int(round(round(soc) / 100 * 1680 + 4200))


class ControlFault(Exception):
    pass


class Postponed(Exception):
    pass


class Controller:
    def __init__(self, inverter: Inverter, limits: ControlLimits, dry_run: bool = True,
                 clock=time.monotonic, notify=None):
        if not 0 <= limits.max_charge_amps <= HARD_MAX_CHARGE_A:
            raise ValueError("max_charge_amps outside hard limit")
        if not 0 < limits.min_soc < limits.max_soc < 100:
            raise ValueError("min_soc must be below max_soc, both between 0 and 100")
        self.inv = inverter
        self.limits = limits
        self.dry_run = dry_run
        self.fault: str | None = None
        self._clock = clock
        self._notify = notify or (lambda msg: None)
        self._applied: dict[int, int] = {}  # last value we confirmed per register
        self._next_try: dict[int, float] = {}
        self._failures: dict[int, int] = {}
        self._writes: deque[float] = deque()
        self._last_inputs_ok = clock()
        self._bad_settings = 0
        # True while grid charge may be off because of us (also set when export
        # mode is found on, e.g. after a crash in the middle of selling).
        self._grid_charge_cleared = False
        self.last_action = "none"

    # -- public -------------------------------------------------------------
    def apply(self, targets: Targets | None) -> None:
        """Bring the inverter towards targets. targets=None means inputs failed."""
        if self.fault:
            # Keep making sure export is off, but don't hammer the inverter.
            if self._clock() >= self._next_try.get(-1, 0):
                self._next_try[-1] = self._clock() + 300
                self.stop_export("control fault")
            return
        now = self._clock()
        if targets is None:
            if now - self._last_inputs_ok > self.limits.inputs_max_age_s:
                self.stop_export("Home Assistant inputs unavailable")
            return
        self._last_inputs_ok = now
        # Selling: grid charge off and SOC floor first, then switch to export.
        # Otherwise stop export first, then grid charge back on.
        targets.export = self._want_export(targets)
        steps = (self._apply_grid_charge, self._apply_soc, self._apply_work_mode,
                 self._apply_amps) if targets.export \
            else (self._apply_work_mode, self._apply_grid_charge, self._apply_soc,
                  self._apply_amps)
        for step in steps:
            try:
                step(targets)
            except Postponed:
                pass
            except ControlFault as err:
                self._latch(str(err))
                return
            except InverterError as err:
                # Communication problem: nothing confirmed, try again next cycle.
                log.warning("Control step skipped: %s", err)

    def stop_export(self, reason: str, attempts: int = 3) -> bool:
        """Make sure the inverter is not selling from the battery.

        Always reads the register (something else may have changed it), retries
        with a fresh connection, and is not subject to rate limits or caps.
        Returns True when 244 is confirmed at zero export.
        """
        if not self.limits.allow_export_mode or self.dry_run:
            return False
        for attempt in range(attempts):
            try:
                if self.inv.read_one(REG_WORK_MODE) == WORK_MODE_ZERO_EXPORT:
                    self._applied[REG_WORK_MODE] = WORK_MODE_ZERO_EXPORT
                    self._restore_grid_charge(reason)
                    return True
                log.warning("Switching off export mode: %s", reason)
                self._grid_charge_cleared = True
                self.inv.write_one(REG_WORK_MODE, WORK_MODE_ZERO_EXPORT)
                if self._read_until(REG_WORK_MODE, WORK_MODE_ZERO_EXPORT) is True:
                    self._applied[REG_WORK_MODE] = WORK_MODE_ZERO_EXPORT
                    self.last_action = "244=2"
                    self._restore_grid_charge(reason)
                    return True
            except InverterError as err:
                log.error("Could not switch off export mode (try %s): %s", attempt + 1, err)
            reset = getattr(self.inv, "reset", None)
            if reset:
                reset()
            time.sleep(1)
        return False

    def _restore_grid_charge(self, reason: str) -> None:
        """Best effort: switch grid charge back on if we switched it off."""
        if not self._grid_charge_cleared:
            return
        try:
            current = self.inv.read_one(REG_TOU1_FLAGS)
            if not current & GRID_CHARGE_BIT:
                value = current | GRID_CHARGE_BIT
                log.warning("Switching grid charge back on (%s): %s -> %s", reason, current, value)
                self.inv.write_one(REG_TOU1_FLAGS, value)
                if self._read_until(REG_TOU1_FLAGS, value) is not True:
                    log.error("Grid charge not confirmed back on, retrying later")
                    return
                current = value
            self._applied[REG_TOU1_FLAGS] = current
            self._grid_charge_cleared = False
        except InverterError as err:
            log.error("Could not switch grid charge back on: %s", err)

    # -- steps --------------------------------------------------------------
    def _want_export(self, t: Targets) -> bool:
        if not self.limits.allow_export_mode or not t.export:
            return False
        age = t.plan_age_s
        if age is None or not -60 <= age <= self.limits.plan_max_age_s:
            log.warning("Export requested but plan heartbeat is stale (%s s)", age)
            return False
        if t.soc is not None and not self._soc_ok(t.soc):
            log.warning("Export requested but SOC target %s is not allowed, not selling", t.soc)
            return False
        return True

    def _apply_grid_charge(self, t: Targets) -> None:
        if not self.limits.allow_export_mode:
            return  # never touch time-of-use flags
        if t.export:
            current = self.inv.read_one(REG_TOU1_FLAGS)
            if current & GRID_CHARGE_BIT:
                self._grid_charge_cleared = True
                self._set(REG_TOU1_FLAGS, current & ~GRID_CHARGE_BIT)
            else:
                self._applied[REG_TOU1_FLAGS] = current
        else:
            self._restore_grid_charge("plan does not sell")

    def _apply_work_mode(self, t: Targets) -> None:
        if not self.limits.allow_export_mode:
            return  # never touch the work mode
        export = bool(t.export)
        if export and self._applied.get(REG_TOU1_FLAGS, GRID_CHARGE_BIT) & GRID_CHARGE_BIT:
            # Grid charge not confirmed off (postponed, failed or comm error):
            # selling would not work anyway, so wait.
            log.warning("Grid charge not confirmed off yet, export waits")
            export = False
        if not export:
            # Safe direction: checked every cycle, no rate limit, cap or back-off.
            if self.dry_run:
                self._set(REG_WORK_MODE, WORK_MODE_ZERO_EXPORT)
            elif not self.stop_export("plan does not sell", attempts=1):
                log.warning("Export mode not confirmed off yet, retrying next cycle")
            return
        self._set(REG_WORK_MODE, WORK_MODE_EXPORT)

    def _apply_soc(self, t: Targets) -> None:
        soc = t.soc
        if soc is None:
            return
        if not self._soc_ok(soc):
            log.warning("Ignoring SOC target %s (allowed %s-%s)", soc,
                        self.limits.min_soc, self.limits.max_soc)
            return
        volt = soc_to_voltage(soc)
        if self._applied.get(REG_TOU1_VOLTAGE) == volt:
            return
        regs = self.inv.read(REG_BATTERY_FLOAT_V, REG_BATTERY_EMPTY_V)
        floor, ceiling = regs[REG_BATTERY_EMPTY_V], regs[REG_BATTERY_FLOAT_V]
        if not HARD_VOLTAGE_RANGE[0] <= floor < ceiling <= HARD_VOLTAGE_RANGE[1]:
            self._bad_settings += 1
            if self._bad_settings >= BAD_SETTINGS_BEFORE_FAULT:
                raise ControlFault(f"battery voltage settings look wrong ({floor}/{ceiling})")
            log.warning("Implausible battery settings %s/%s, skipping", floor, ceiling)
            return
        self._bad_settings = 0
        self._set(REG_TOU1_VOLTAGE, min(max(volt, floor), ceiling))

    def _soc_ok(self, soc: float) -> bool:
        return math.isfinite(soc) and self.limits.min_soc <= round(soc) <= self.limits.max_soc

    def _apply_amps(self, t: Targets) -> None:
        amps = t.charge_amps
        if amps is None:
            return
        if not (math.isfinite(amps) and 0 <= amps <= self.limits.max_charge_amps):
            log.warning("Ignoring charge current %s (allowed 0-%s)", amps,
                        self.limits.max_charge_amps)
            return
        self._set(REG_MAX_CHARGE_A, int(amps))

    # -- internals ----------------------------------------------------------
    def _set(self, reg: int, value: int) -> None:
        check = WRITABLE.get(reg)
        if check is None or not isinstance(value, int) or not check(value):
            raise ControlFault(f"refused write {reg}={value}")
        if self._applied.get(reg) == value:
            return
        now = self._clock()
        if now < self._next_try.get(reg, 0):
            raise Postponed
        current = self.inv.read_one(reg)
        if reg == REG_TOU1_FLAGS and (current ^ value) & ~GRID_CHARGE_BIT:
            raise ControlFault(f"refused write {reg}={value}: only grid charge may change")
        if current == value:
            self._ok(reg, value)
            return
        while self._writes and now - self._writes[0] > 3600:
            self._writes.popleft()
        if len(self._writes) >= MAX_WRITES_PER_HOUR:
            log.warning("Hourly write cap reached, %s=%s postponed", reg, value)
            raise Postponed
        self._writes.append(now)
        self._next_try[reg] = now + MIN_SECONDS_BETWEEN_WRITES
        if self.dry_run:
            log.info("[dry run] would write %s: %s -> %s", reg, current, value)
            self._applied[reg] = value
            self.last_action = f"dry run {reg}={value}"
            return
        log.info("Writing %s: %s -> %s", reg, current, value)
        try:
            self.inv.write_one(reg, value)
        except InverterError as err:
            fails = self._failures.get(reg, 0) + 1
            self._failures[reg] = fails
            self._next_try[reg] = now + min(3600, MIN_SECONDS_BETWEEN_WRITES * 2 ** fails)
            log.warning("Write %s=%s failed (%s in a row): %s", reg, value, fails, err)
            # The frame may still have arrived; the read below settles it.
            if self._read_until(reg, value) is True:
                self._ok(reg, value)
            return
        result = self._read_until(reg, value)
        if result is None:
            # Could not read at all: verify next cycle (target is not marked applied).
            log.warning("Could not read back %s, will verify next cycle", reg)
            return
        if result is False:
            raise ControlFault(f"read back of {reg} does not match {value}")
        self._ok(reg, value)

    def _ok(self, reg: int, value: int) -> None:
        self._failures.pop(reg, None)
        self._applied[reg] = value
        self.last_action = f"{reg}={value}"

    def _read_until(self, reg: int, value: int) -> bool | None:
        """True: matches. False: read fine but different every time. None: no read worked."""
        seen_other = False
        for _ in range(READBACK_TRIES):
            try:
                if self.inv.read_one(reg) == value:
                    return True
                seen_other = True
            except InverterError as err:
                log.warning("Read back of %s failed: %s", reg, err)
            time.sleep(0.5)
        return False if seen_other else None

    def _latch(self, reason: str) -> None:
        self.fault = reason
        log.error("CONTROL FAULT, writes disabled until restart: %s", reason)
        self._notify(f"Deye-styringen er stoppet: {reason}. Start add-on på nytt etter sjekk.")
        self._applied.pop(REG_WORK_MODE, None)  # force a real check of 244
        self.stop_export("control fault")
