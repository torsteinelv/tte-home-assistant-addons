import pytest

from app import control as c
from app.control import ControlLimits, Controller, Targets
from app.inverter import InverterError


class FakeInverter:
    def __init__(self, regs=None, corrupt=None, fail_reads=False):
        self.regs = {203: 5720, 204: 330, 205: 4500, 210: 0, 244: 2, 262: 5023, **(regs or {})}
        self.writes = []
        self.corrupt = corrupt or {}
        self.fail_reads = fail_reads

    def read(self, first, last):
        if self.fail_reads:
            raise InverterError("offline")
        return {r: self.regs[r] for r in range(first, last + 1)}

    def read_one(self, r):
        return self.read(r, r)[r]

    def write_one(self, r, v):
        self.writes.append((r, v))
        self.regs[r] = self.corrupt.get(r, v)


class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


def ctl(inv, dry_run=False, **lim):
    clock = Clock()
    return Controller(inv, ControlLimits(**lim), dry_run=dry_run, clock=clock), clock


def test_soc_and_amps_written_and_verified():
    inv = FakeInverter()
    con, _ = ctl(inv)
    con.apply(Targets(soc=60, charge_amps=8))
    assert inv.writes == [(262, c.soc_to_voltage(60)), (210, 8)]
    assert con.fault is None


def test_no_write_when_unchanged():
    inv = FakeInverter()
    con, _ = ctl(inv)
    con.apply(Targets(soc=49, charge_amps=0))  # 49 % == 5023 already
    assert inv.writes == []


def test_values_are_clamped():
    inv = FakeInverter()
    con, clock = ctl(inv, max_charge_amps=20)
    con.apply(Targets(soc=100, charge_amps=999))
    assert inv.writes == [(262, c.soc_to_voltage(90)), (210, 20)]
    clock.t += 120
    con.apply(Targets(soc=0))
    assert inv.writes[-1] == (262, c.soc_to_voltage(20))


def test_voltage_never_above_battery_float():
    inv = FakeInverter({203: 5500})
    con, _ = ctl(inv)
    con.apply(Targets(soc=90))
    assert inv.writes == [(262, 5500)]


def test_bad_battery_settings_latch_fault():
    inv = FakeInverter({203: 9999})
    con, _ = ctl(inv)
    con.apply(Targets(soc=50))
    assert con.fault and "voltage" in con.fault
    assert all(r != 262 for r, _ in inv.writes)


def test_readback_mismatch_latches_and_stops_writes():
    inv = FakeInverter(corrupt={210: 17})
    con, clock = ctl(inv)
    con.apply(Targets(charge_amps=8))
    assert con.fault and "read back" in con.fault
    n = len(inv.writes)
    clock.t += 3600
    con.apply(Targets(charge_amps=5, soc=60))
    assert len(inv.writes) == n


def test_rate_limit_per_register():
    inv = FakeInverter()
    con, clock = ctl(inv)
    con.apply(Targets(charge_amps=8))
    con.apply(Targets(charge_amps=9))
    assert inv.writes == [(210, 8)]
    clock.t += 61
    con.apply(Targets(charge_amps=9))
    assert inv.writes[-1] == (210, 9)


def test_hourly_cap_latches():
    inv = FakeInverter()
    con, clock = ctl(inv)
    for i in range(c.MAX_WRITES_PER_HOUR + 1):
        clock.t += 61
        con.apply(Targets(charge_amps=i % 2 + 1))
    assert con.fault and "too many" in con.fault


def test_dry_run_never_writes():
    inv = FakeInverter()
    con, _ = ctl(inv, dry_run=True, allow_export_mode=True)
    con.apply(Targets(soc=70, charge_amps=10, export=True, plan_age_s=10))
    assert inv.writes == []


def test_export_mode_off_never_touches_244():
    inv = FakeInverter({244: 0})
    con, _ = ctl(inv)
    con.apply(Targets(export=False, charge_amps=0))
    assert all(r != 244 for r, _ in inv.writes)


def test_export_needs_fresh_plan():
    inv = FakeInverter()
    con, clock = ctl(inv, allow_export_mode=True)
    con.apply(Targets(export=True, plan_age_s=3600))
    assert inv.writes == []  # stays zero export (already 2)
    con.apply(Targets(export=True, plan_age_s=30))
    assert inv.writes == [(244, 0)]
    clock.t += 61
    con.apply(Targets(export=True, plan_age_s=3600))
    assert inv.writes[-1] == (244, 2)


def test_inputs_lost_goes_safe_after_timeout():
    inv = FakeInverter({210: 8, 244: 0})
    con, clock = ctl(inv, allow_export_mode=True)
    con.apply(None)
    assert inv.writes == []
    clock.t += 700
    con.apply(None)
    assert (244, 2) in inv.writes and (210, 0) in inv.writes


def test_comm_error_does_not_fault():
    inv = FakeInverter(fail_reads=True)
    con, _ = ctl(inv)
    con.apply(Targets(charge_amps=8))
    assert con.fault is None and inv.writes == []


def test_refuses_unknown_register():
    inv = FakeInverter()
    con, _ = ctl(inv)
    with pytest.raises(c.ControlFault):
        con._write(100, 1)
    with pytest.raises(c.ControlFault):
        con._write(244, 1)


def test_invalid_limits_rejected():
    with pytest.raises(ValueError):
        Controller(FakeInverter(), ControlLimits(max_charge_amps=41))
    with pytest.raises(ValueError):
        Controller(FakeInverter(), ControlLimits(min_soc=90, max_soc=20))
