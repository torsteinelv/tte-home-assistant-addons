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
* While selling, two settings that stop the battery from selling are switched
  off: "Grid charge" in time-of-use slot 1 (bit 0 of register 274) and
  "Grid Peak Shaving" (bit 8 of register 280). Only those bits may ever
  change. Selling starts only when both are confirmed off, and they are
  switched back on (only the ones we switched off) once export mode is
  confirmed off: when selling stops, on stop and on fault. Which bits we
  switched off is saved to disk before the first write, so a crash or a
  failed restore is repaired after the next start, also when export mode
  has been disallowed meanwhile. Dry run never switches them.
* Off-grid (grid voltage below 50 V, inverter running as UPS) the charge
  current (210) is set to max_charge_amps on every cycle, before anything
  else and also while faulted or without a plan, so the sun can charge the
  battery. Off-grid means grid-connected status 0 or grid voltage below
  50 V; a read error keeps the last known state. When the add-on stops or
  faults and it manages the charge current, 210 goes back to
  max_charge_amps, so it never leaves a 0 behind (also one from a crash).
* dry_run logs what would be written and writes nothing.
"""

from __future__ import annotations

import json
import logging
import math
import os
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
REG_GRID_V = 150  # 0.1 V, grid voltage L1 (read only)
REG_GRID_STATUS = 194  # grid-connected status, 0 = off-grid (read only)
OFF_GRID_V = 500  # below 50.0 V the grid counts as down
REG_SPECIAL_FUNCTIONS = 280  # bit 8: grid peak shaving (single-phase hybrids)
PEAK_SHAVING_BIT = 0x0100
# Bits switched off while selling (and back on afterwards), per register
SELL_CLEAR_BITS = {
    REG_TOU1_FLAGS: GRID_CHARGE_BIT,
    REG_SPECIAL_FUNCTIONS: PEAK_SHAVING_BIT,
}

WORK_MODE_EXPORT = 0
WORK_MODE_ZERO_EXPORT = 2

# Hard limits, independent of options
HARD_MAX_CHARGE_A = 40
HARD_VOLTAGE_RANGE = (4200, 5880)  # 14S li-ion: 3.00-4.20 V per cell
WRITABLE = {
    REG_MAX_CHARGE_A: lambda v: 0 <= v <= HARD_MAX_CHARGE_A,
    REG_TOU1_VOLTAGE: lambda v: HARD_VOLTAGE_RANGE[0] <= v <= HARD_VOLTAGE_RANGE[1],
    REG_WORK_MODE: lambda v: v in (WORK_MODE_EXPORT, WORK_MODE_ZERO_EXPORT),
    # Further restricted in _set: may only differ from the live value in the
    # bit from SELL_CLEAR_BITS.
    REG_TOU1_FLAGS: lambda v: 0 <= v <= 0xFF,
    REG_SPECIAL_FUNCTIONS: lambda v: 0 <= v <= 0xFFFF,
}

MIN_SECONDS_BETWEEN_WRITES = 60
SAG_DEADBAND = 15  # 0.01 V; below one SOC step (16.8), so real target changes still go through
# Fewer writes from re-planning: each new plan (every 5 min) moves the SOC target
# and charge current a little. Small changes are skipped, and a register that was
# written less than CALM_SECONDS ago waits. Not for urgent targets (rescue, grid
# down, export switching on or off) or a lower charge current (less grid power,
# so the capacity tariff is never put at risk by waiting).
SOC_DEADBAND = 34  # 0.01 V, two SOC steps
AMPS_DEADBAND = 3
CALM_SECONDS = 600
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
    # Volts to lower the voltage target by (sag while discharging), -1.5..0.
    voltage_offset: float = 0.0
    # Write at once, no deadband or calm period (rescue, grid down).
    urgent: bool = False


def soc_to_voltage(soc: float) -> int:
    """Same mapping as add-on 1.x: integer %, 0 % = 42.00 V, 100 % = 58.80 V."""
    return int(round(round(soc) / 100 * 1680 + 4200))


class ControlFault(Exception):
    pass


class Postponed(Exception):
    pass


class Controller:
    def __init__(self, inverter: Inverter, limits: ControlLimits, dry_run: bool = True,
                 clock=time.monotonic, notify=None, state_path: str | None = None,
                 controls_charging: bool = True):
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
        self._last_write: dict[int, float] = {}
        self._failures: dict[int, int] = {}
        self._writes: deque[float] = deque()
        self._last_inputs_ok = clock()
        self._bad_settings = 0
        # Registers whose sell bit we switched off and have not confirmed back
        # on yet. Kept on disk (state_path) so it survives crashes.
        self._state_path = state_path
        self._cleared: set[int] = self._load_cleared()
        if self._cleared:
            log.warning("Sell bits left off by an earlier run, will restore: %s",
                        sorted(self._cleared))
        self.last_action = "none"
        # The add-on manages 210 (so a 0 there may be ours, also from a crashed
        # run): raise it to max on stop and fault.
        self.controls_charging = controls_charging
        self._grid_was_down = False

    # -- persisted state ------------------------------------------------------
    def _load_cleared(self) -> set[int]:
        if not self._state_path:
            return set()
        try:
            with open(self._state_path) as f:
                regs = json.load(f).get("cleared", [])
        except FileNotFoundError:
            return set()
        except (OSError, ValueError, AttributeError, TypeError) as err:
            # Unknown state: assume the worst, restore both (only ever sets bits on).
            log.error("Could not read %s (%s), restoring all sell bits", self._state_path, err)
            return set(SELL_CLEAR_BITS)
        try:
            return {r for r in regs if r in SELL_CLEAR_BITS}
        except TypeError as err:
            log.error("Bad content in %s (%s), restoring all sell bits", self._state_path, err)
            return set(SELL_CLEAR_BITS)

    def _save_cleared(self) -> None:
        if not self._state_path:
            return
        if not self._cleared:
            try:
                os.remove(self._state_path)
            except FileNotFoundError:
                return
        else:
            tmp = self._state_path + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"cleared": sorted(self._cleared)}, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self._state_path)
        # Make the rename/removal itself durable (power loss right after).
        fd = os.open(os.path.dirname(os.path.abspath(self._state_path)), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    # -- public -------------------------------------------------------------
    def grid_down(self) -> bool:
        """True when the inverter runs as UPS: grid-connected status off-grid, or
        grid voltage below 50 V. On a read error the last known state is kept."""
        try:
            down = (self.inv.read_one(REG_GRID_STATUS) == 0
                    or self.inv.read_one(REG_GRID_V) < OFF_GRID_V)
        except InverterError as err:
            log.warning("Could not read grid state, keeping last (%s): %s",
                        "down" if self._grid_was_down else "up", err)
            return self._grid_was_down
        if down != self._grid_was_down:
            log.warning("Grid %s", "DOWN: running as UPS" if down else "back")
        self._grid_was_down = down
        return down

    def ensure_charging(self, reason: str) -> bool:
        """Charge current (210) to max_charge_amps, so PV can charge the battery.

        Safe direction: always reads the register, not subject to rate limits or
        caps. True when confirmed (or nothing to do).
        """
        want = int(self.limits.max_charge_amps)
        try:
            current = self.inv.read_one(REG_MAX_CHARGE_A)
            if current >= want:
                self._applied[REG_MAX_CHARGE_A] = current
                return True
            if self.dry_run:
                log.info("[dry run] would write 210: %s -> %s (%s)", current, want, reason)
                return False
            log.warning("Charge current to %s A (%s): %s -> %s", want, reason, current, want)
            self.inv.write_one(REG_MAX_CHARGE_A, want)
            if self._read_until(REG_MAX_CHARGE_A, want) is True:
                self._applied[REG_MAX_CHARGE_A] = want
                self.last_action = f"210={want}"
                return True
        except InverterError as err:
            log.error("Could not set charge current (%s): %s", reason, err)
        return False

    def release(self, reason: str) -> None:
        """Add-on stopping: no export, and if the add-on manages the charge
        current it goes back to max, so the battery can charge from PV if the
        grid fails later (also repairs a 0 left by a crashed run)."""
        self.stop_export(reason)
        if self.controls_charging:
            self.ensure_charging(reason)

    def apply(self, targets: Targets | None) -> None:
        """Bring the inverter towards targets. targets=None means inputs failed."""
        off_grid = self.grid_down()
        if off_grid:
            # Before anything else, also while faulted or without inputs.
            self.ensure_charging("grid down")
            self.stop_export("grid down", attempts=1)
            if targets is not None:
                targets.charge_amps = float(self.limits.max_charge_amps)
                targets.export = False
                targets.urgent = True
        if self.fault:
            # Keep making sure export is off, but don't hammer the inverter.
            if self._clock() >= self._next_try.get(-1, 0):
                self._next_try[-1] = self._clock() + 300
                self.stop_export("control fault")
            return
        now = self._clock()
        if self._cleared and (self.dry_run or not self.limits.allow_export_mode) \
                and now >= self._next_try.get(-2, 0):
            # Left over from a run that sold for real: repair (real writes, also
            # in dry run, only in the safe direction), then never touch.
            self._next_try[-2] = now + 60
            self.repair("left over from an earlier run")
        if targets is None:
            if now - self._last_inputs_ok > self.limits.inputs_max_age_s:
                self.stop_export("Home Assistant inputs unavailable")
            return
        self._last_inputs_ok = now
        # Selling: grid charge off and SOC floor first, then switch to export.
        # Otherwise stop export first, then grid charge back on.
        targets.export = self._want_export(targets)
        steps = (self._apply_sell_bits, self._apply_soc, self._apply_work_mode,
                 self._apply_amps) if targets.export \
            else (self._apply_work_mode, self._apply_sell_bits, self._apply_soc,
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

    def repair(self, reason: str, attempts: int = 1) -> bool:
        """Undo what an earlier run left: 244 back to zero export, then the sell
        bits on. Real writes even in dry run and without allow_export_mode, but
        only in the safe direction and only when the state file says so.
        True when nothing is left."""
        if not self._cleared:
            return True
        self.stop_export(reason, attempts=attempts)
        return not self._cleared

    def stop_export(self, reason: str, attempts: int = 3, restore: bool = True) -> bool:
        """Make sure the inverter is not selling from the battery.

        Always reads the register (something else may have changed it), retries
        with a fresh connection, and is not subject to rate limits or caps.
        Returns True when 244 is confirmed at zero export. With restore, the
        sell bits we switched off are switched back on after that (best effort,
        retried on the next call while any are left).
        """
        if not self._cleared and (self.dry_run or not self.limits.allow_export_mode):
            return False
        for attempt in range(attempts):
            try:
                if self.inv.read_one(REG_WORK_MODE) == WORK_MODE_ZERO_EXPORT:
                    self._applied[REG_WORK_MODE] = WORK_MODE_ZERO_EXPORT
                    self._forget_sell_bits()
                    if restore:
                        self._restore_sell_bits(reason)
                    return True
                log.warning("Switching off export mode: %s", reason)
                self.inv.write_one(REG_WORK_MODE, WORK_MODE_ZERO_EXPORT)
                if self._read_until(REG_WORK_MODE, WORK_MODE_ZERO_EXPORT) is True:
                    self._applied[REG_WORK_MODE] = WORK_MODE_ZERO_EXPORT
                    self.last_action = "244=2"
                    self._forget_sell_bits()
                    if restore:
                        self._restore_sell_bits(reason)
                    return True
            except InverterError as err:
                log.error("Could not switch off export mode (try %s): %s", attempt + 1, err)
            reset = getattr(self.inv, "reset", None)
            if reset:
                reset()
            time.sleep(1)
        return False

    def _restore_sell_bits(self, reason: str) -> None:
        """Best effort: switch the sell bits back on where we switched them off.

        Only called once 244 is confirmed at zero export.
        """
        for reg in sorted(self._cleared):
            bit = SELL_CLEAR_BITS[reg]
            key = -1000 - reg  # back-off slot per register
            if self._clock() < self._next_try.get(key, 0):
                continue
            try:
                current = self.inv.read_one(reg)
                if not current & bit:
                    value = current | bit
                    log.warning("Switching %s bit 0x%X back on (%s): %s -> %s",
                                reg, bit, reason, current, value)
                    self.inv.write_one(reg, value)
                    if self._read_until(reg, value) is not True:
                        self._restore_failed(reg, "not confirmed back on")
                        continue
                    current = value
                self._applied[reg] = current
                self._cleared.discard(reg)
                self._failures.pop(key, None)
                self._next_try.pop(key, None)
                self._save_cleared()
            except InverterError as err:
                self._restore_failed(reg, str(err))
            except OSError as err:
                log.error("Could not save sell-bit state: %s", err)

    def _restore_failed(self, reg: int, why: str) -> None:
        key = -1000 - reg
        fails = self._failures.get(key, 0) + 1
        self._failures[key] = fails
        self._next_try[key] = self._clock() + min(3600, 60 * 2 ** (fails - 1))
        log.error("Could not switch %s back on (%s), try %s", reg, why, fails)
        if fails == 5:
            name = "Grid-lading (274)" if reg == REG_TOU1_FLAGS else "Grid Peak Shaving (280)"
            self._notify(f"Deye: {name} ble slått av for salg og lar seg ikke slå på igjen. "
                         "Sjekk innstillingen på panelet.")

    def _forget_sell_bits(self) -> None:
        """Not selling: the next sale must read the sell bits fresh."""
        for reg in SELL_CLEAR_BITS:
            self._applied.pop(reg, None)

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

    def _apply_sell_bits(self, t: Targets) -> None:
        # Only the switching off happens here. Switching back on happens in
        # stop_export, after 244 is confirmed at zero export.
        if not self.limits.allow_export_mode or not t.export:
            return
        for reg, bit in SELL_CLEAR_BITS.items():
            try:
                current = self.inv.read_one(reg)
                if current & bit:
                    # The live value wins over what we confirmed earlier (in dry
                    # run the live bit never changes, so keep the simulated value).
                    if not (self.dry_run and self._applied.get(reg) == current & ~bit):
                        self._applied.pop(reg, None)
                    if not self.dry_run and reg not in self._cleared:
                        self._cleared.add(reg)
                        try:
                            self._save_cleared()
                        except OSError as err:
                            # Without a record we could not repair after a crash.
                            self._cleared.discard(reg)
                            raise ControlFault(f"could not save sell-bit state: {err}")
                    self._set(reg, current & ~bit)
                else:
                    self._applied[reg] = current
            except Postponed:
                pass

    def _sell_bits_off(self) -> bool:
        return all(reg in self._applied and not self._applied[reg] & bit
                   for reg, bit in SELL_CLEAR_BITS.items())

    def _apply_work_mode(self, t: Targets) -> None:
        if not self.limits.allow_export_mode:
            return  # never touch the work mode
        export = bool(t.export)
        if export and not self._sell_bits_off():
            # Grid charge / peak shaving not confirmed off (postponed, failed or
            # comm error): selling would not work anyway, so wait.
            log.warning("Grid charge / peak shaving not confirmed off yet, export waits")
            export = False
        if not export:
            # Safe direction: checked every cycle, no rate limit, cap or back-off.
            # While waiting to sell, keep the bits off (no flapping).
            if self.dry_run:
                self._set(REG_WORK_MODE, WORK_MODE_ZERO_EXPORT)
            elif not self.stop_export("plan does not sell", attempts=1,
                                      restore=not t.export):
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
        offset = t.voltage_offset
        if isinstance(offset, (int, float)) and math.isfinite(offset) and -1.5 <= offset < 0:
            # Never below the voltage of min_soc, whatever the offset says.
            volt = max(volt + int(round(offset * 100)), soc_to_voltage(self.limits.min_soc))
            applied = self._applied.get(REG_TOU1_VOLTAGE)
            if applied is not None and abs(volt - applied) < SAG_DEADBAND:
                return  # only the sag estimate moved: no write
        elif offset:
            log.warning("Ignoring voltage offset %s", offset)
        if self._applied.get(REG_TOU1_VOLTAGE) == volt:
            return
        if self._calm(REG_TOU1_VOLTAGE, volt, t, SOC_DEADBAND):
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
        value = int(amps)
        applied = self._applied.get(REG_MAX_CHARGE_A)
        if applied is not None and value < applied:
            # Less charging: at once, only tiny steps are skipped (never to 0).
            if value > 0 and applied - value < AMPS_DEADBAND and not self._urgent(t):
                return
        elif self._calm(REG_MAX_CHARGE_A, value, t, AMPS_DEADBAND):
            return
        self._set(REG_MAX_CHARGE_A, value)

    def _urgent(self, t: Targets) -> bool:
        """Rescue / grid down, or export about to switch on or off."""
        if t.urgent:
            return True
        selling = self._applied.get(REG_WORK_MODE) == WORK_MODE_EXPORT
        return t.export is not None and bool(t.export) != selling

    def _calm(self, reg: int, value: int, t: Targets, deadband: int) -> bool:
        """True when this change should wait: small, or reg was written recently."""
        applied = self._applied.get(reg)
        if applied is None or applied == value or self._urgent(t):
            return False
        if abs(value - applied) < deadband and value != 0 and applied != 0:
            return True
        return self._clock() - self._last_write.get(reg, -math.inf) < CALM_SECONDS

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
        if reg in SELL_CLEAR_BITS and (current ^ value) & ~SELL_CLEAR_BITS[reg]:
            raise ControlFault(f"refused write {reg}={value}: only bit "
                               f"0x{SELL_CLEAR_BITS[reg]:X} may change")
        if current == value:
            self._ok(reg, value)
            return
        while self._writes and now - self._writes[0] > 3600:
            self._writes.popleft()
        if len(self._writes) >= MAX_WRITES_PER_HOUR:
            log.warning("Hourly write cap reached, %s=%s postponed", reg, value)
            raise Postponed
        self._writes.append(now)
        self._last_write[reg] = now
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
        if self.controls_charging:
            self.ensure_charging("control fault")
