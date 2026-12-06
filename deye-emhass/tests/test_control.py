import math

import pytest

from app import control as c
from app.control import ControlLimits, Controller, Targets
from app.inverter import InverterError


class FakeInverter:
    def __init__(self, regs=None, corrupt=None, fail_reads=False, fail_writes=False):
        self.fail_writes = fail_writes
        self.regs = {150: 2300, 194: 1, 203: 5720, 204: 330, 205: 4500, 210: 0, 244: 2, 262: 5023, 274: 5, 280: 256, **(regs or {})}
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
        if self.fail_writes:
            raise InverterError("timeout")
        self.regs[r] = self.corrupt.get(r, v)


class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


def ctl(inv, dry_run=False, state_path=None, **lim):
    clock = Clock()
    return Controller(inv, ControlLimits(**lim), dry_run=dry_run, clock=clock,
                      state_path=state_path), clock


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



def test_voltage_never_above_battery_float():
    inv = FakeInverter({203: 5500})
    con, _ = ctl(inv)
    con.apply(Targets(soc=90))
    assert inv.writes == [(262, 5500)]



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
    con.apply(Targets(charge_amps=20))
    con.apply(Targets(charge_amps=8))
    assert inv.writes == [(210, 20)]
    clock.t += 61
    con.apply(Targets(charge_amps=8))
    assert inv.writes[-1] == (210, 8)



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
    assert inv.writes == [(274, 4), (280, 0), (244, 0)]
    clock.t += 61
    con.apply(Targets(export=True, plan_age_s=3600))
    assert inv.writes[-3:] == [(244, 2), (274, 5), (280, 256)]



def test_comm_error_does_not_fault():
    inv = FakeInverter(fail_reads=True)
    con, _ = ctl(inv)
    con.apply(Targets(charge_amps=8))
    assert con.fault is None and inv.writes == []



def test_invalid_limits_rejected():
    with pytest.raises(ValueError):
        Controller(FakeInverter(), ControlLimits(max_charge_amps=41))
    with pytest.raises(ValueError):
        Controller(FakeInverter(), ControlLimits(min_soc=90, max_soc=20))



@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(c.time, "sleep", lambda s: None)


def test_out_of_range_targets_are_ignored_not_clamped():
    inv = FakeInverter()
    con, _ = ctl(inv, max_charge_amps=20)
    for soc in (0, 5, 100, math.inf, -math.inf, math.nan):
        con.apply(Targets(soc=soc))
    for amps in (-3, 21, 1e9, math.inf, math.nan):
        con.apply(Targets(charge_amps=amps))
    assert inv.writes == []
    assert con.fault is None


def test_soc_rounded_like_old_script():
    assert c.soc_to_voltage(55.5) == 5141  # old: round(55.5)=56 -> 5141


def test_voltage_never_above_battery_float_or_below_empty():
    inv = FakeInverter({203: 5500, 205: 5300})
    con, clock = ctl(inv)
    con.apply(Targets(soc=90))
    assert inv.writes == [(262, 5500)]
    clock.t += c.CALM_SECONDS + 1
    con.apply(Targets(soc=20))
    assert inv.writes[-1] == (262, 5300)


def test_one_bad_settings_read_is_not_a_fault():
    inv = FakeInverter({203: 0, 210: 30})
    con, clock = ctl(inv)
    con.apply(Targets(soc=50, charge_amps=30))
    assert con.fault is None and inv.writes == []
    inv.regs[203] = 5720
    clock.t += 61
    con.apply(Targets(soc=50))
    assert inv.writes == [(262, c.soc_to_voltage(50))]


def test_repeated_bad_settings_fault_but_charging_untouched():
    inv = FakeInverter({203: 9999, 210: 30})
    con, clock = ctl(inv)
    for _ in range(c.BAD_SETTINGS_BEFORE_FAULT):
        clock.t += 61
        con.apply(Targets(soc=50))
    assert con.fault and "voltage" in con.fault
    # charging is never reduced by a fault, only raised so PV can charge
    assert inv.regs[210] == 40 and all(r != 262 for r, _ in inv.writes)


def test_fault_switches_export_off_but_keeps_charging():
    inv = FakeInverter({244: 0, 210: 30}, corrupt={262: 4900})
    con, _ = ctl(inv, allow_export_mode=True)
    con._applied[244] = 0
    con.apply(Targets(soc=60, export=None))
    assert con.fault
    assert inv.regs[244] == 2 and inv.regs[210] == 40


def test_single_garbled_readback_is_tolerated():
    inv = FakeInverter()
    reads = {"n": 0}
    orig = inv.read

    def flaky(first, last):
        out = orig(first, last)
        if first == last == 210 and inv.writes:
            reads["n"] += 1
            if reads["n"] == 1:
                out = {210: 999}
        return out
    inv.read = flaky
    con, _ = ctl(inv)
    con.apply(Targets(charge_amps=8))
    assert con.fault is None and inv.regs[210] == 8


def test_hourly_cap_postpones_without_fault():
    inv = FakeInverter()
    con, clock = ctl(inv)
    for i in range(c.MAX_WRITES_PER_HOUR + 10):
        clock.t += 61
        con.apply(Targets(charge_amps=10 + i % 2 * 10, urgent=True))
    assert con.fault is None
    assert len(inv.writes) == c.MAX_WRITES_PER_HOUR


def test_dry_run_counts_toward_cap():
    inv = FakeInverter()
    con, clock = ctl(inv, dry_run=True)
    for i in range(c.MAX_WRITES_PER_HOUR + 10):
        clock.t += 61
        con.apply(Targets(charge_amps=10 + i % 2 * 10, urgent=True))
    assert len(con._writes) == c.MAX_WRITES_PER_HOUR and inv.writes == []


def test_failed_writes_back_off():
    inv = FakeInverter(fail_writes=True)
    con, clock = ctl(inv)
    for _ in range(30):
        clock.t += 61
        con.apply(Targets(charge_amps=8))
    assert 3 <= len(inv.writes) <= 6
    assert con.fault is None


def test_manual_change_is_not_reverted_until_target_changes():
    inv = FakeInverter()
    con, clock = ctl(inv)
    con.apply(Targets(charge_amps=8))
    inv.regs[210] = 0  # changed on the panel
    clock.t += 61
    con.apply(Targets(charge_amps=8))
    assert inv.regs[210] == 0
    clock.t += c.CALM_SECONDS
    con.apply(Targets(charge_amps=20))
    assert inv.regs[210] == 20


def test_inputs_lost_only_switches_export_off():
    inv = FakeInverter({210: 8, 244: 0})
    con, clock = ctl(inv, allow_export_mode=True)
    con.apply(None)
    assert inv.writes == []
    clock.t += 700
    con.apply(None)
    assert inv.writes == [(244, 2)] and inv.regs[210] == 8


def test_future_plan_timestamp_is_stale():
    inv = FakeInverter()
    con, _ = ctl(inv, allow_export_mode=True)
    con.apply(Targets(export=True, plan_age_s=-3600))
    assert inv.writes == []


def test_refuses_unknown_register_and_values():
    con, _ = ctl(FakeInverter())
    for reg, val in ((100, 1), (244, 1), (210, 41), (262, 6000), (262, 50.5)):
        with pytest.raises(c.ControlFault):
            con._set(reg, val)


def test_comm_drop_during_readback_is_not_a_fault():
    inv = FakeInverter()
    orig = inv.read
    state = {"broken": False}

    def read(first, last):
        if state["broken"]:
            raise InverterError("waiting before reconnect")
        return orig(first, last)
    inv.read = read
    real_write = inv.write_one

    def write(r, v):
        real_write(r, v)
        state["broken"] = True
    inv.write_one = write
    con, clock = ctl(inv)
    con.apply(Targets(charge_amps=8))
    assert con.fault is None
    state["broken"] = False
    clock.t += 61
    con.apply(Targets(charge_amps=8))
    assert con._applied.get(210) == 8 and len(inv.writes) == 1


def test_stop_export_retried_while_faulted():
    inv = FakeInverter({244: 0}, corrupt={262: 4900})
    con, clock = ctl(inv, allow_export_mode=True)
    con._applied[244] = 0
    real_write = inv.write_one
    inv.write_one = lambda r, v: (_ for _ in ()).throw(InverterError("down")) if r == 244 else real_write(r, v)
    con.apply(Targets(soc=60))
    assert con.fault and inv.regs[244] == 0
    inv.write_one = real_write
    clock.t += 61
    con.apply(Targets(soc=60))
    assert inv.regs[244] == 2


def test_off_direction_is_checked_every_cycle_and_not_rate_limited():
    inv = FakeInverter()
    con, clock = ctl(inv, allow_export_mode=True)
    con.apply(Targets(export=True, plan_age_s=5))
    assert inv.regs[244] == 0
    clock.t += 1  # well within the 60 s rate limit
    con.apply(Targets(export=False, plan_age_s=5))
    assert inv.regs[244] == 2
    inv.regs[244] = 0  # changed elsewhere (panel, old add-on)
    clock.t += 1
    con.apply(Targets(export=False, plan_age_s=5))
    assert inv.regs[244] == 2


def test_stop_export_retries_with_fresh_connection():
    inv = FakeInverter({244: 0})
    fails = {"n": 2}
    resets = []
    real_read = inv.read

    def read(a, b):
        if fails["n"]:
            fails["n"] -= 1
            raise InverterError("Connection already closed")
        return real_read(a, b)
    inv.read = read
    inv.reset = lambda: resets.append(1)
    con, _ = ctl(inv, allow_export_mode=True)
    assert con.stop_export("stopping") is True
    assert inv.regs[244] == 2 and len(resets) == 2


def test_export_refused_when_soc_target_not_allowed():
    inv = FakeInverter()
    con, _ = ctl(inv, allow_export_mode=True)
    con.apply(Targets(export=True, soc=95, plan_age_s=5))
    assert inv.regs[244] == 2


def test_selling_sets_soc_floor_before_export():
    inv = FakeInverter()
    con, _ = ctl(inv, allow_export_mode=True)
    con.apply(Targets(export=True, soc=60, plan_age_s=5))
    assert [r for r, _ in inv.writes] == [274, 280, 262, 244]


def test_fault_keeps_export_off_without_hammering():
    inv = FakeInverter({244: 0}, corrupt={262: 4900})
    con, clock = ctl(inv, allow_export_mode=True)
    con._applied[244] = 0
    con.apply(Targets(soc=60))
    assert con.fault and inv.regs[244] == 2
    n = len(inv.writes)
    for _ in range(10):
        clock.t += 60
        con.apply(Targets(soc=60))
    assert len(inv.writes) == n


# -- grid charge (register 274 bit 0) ------------------------------------------

def test_grid_charge_off_while_selling_and_back_on_after():
    inv = FakeInverter()
    con, clock = ctl(inv, allow_export_mode=True)
    con.apply(Targets(export=True, soc=40, plan_age_s=5))
    assert inv.regs[274] == 4 and inv.regs[244] == 0
    clock.t += 1
    con.apply(Targets(export=False, soc=40, plan_age_s=5))
    assert inv.regs[244] == 2 and inv.regs[274] == 5
    # 244 goes back before grid charge
    assert inv.writes[-3:] == [(244, 2), (274, 5), (280, 256)]


def test_grid_charge_untouched_without_export_mode():
    inv = FakeInverter()
    con, _ = ctl(inv)
    con.apply(Targets(export=True, soc=40, plan_age_s=5))
    con.apply(Targets(export=False, soc=40, plan_age_s=5))
    assert all(r != 274 for r, _ in inv.writes)


def test_grid_charge_not_touched_when_not_selling():
    inv = FakeInverter({274: 5})
    con, _ = ctl(inv, allow_export_mode=True)
    con.apply(Targets(export=False, soc=40, plan_age_s=5))
    assert all(r != 274 for r, _ in inv.writes)
    con.apply(Targets(export=False, soc=40, plan_age_s=5))
    inv.regs[274] = 4  # user switched it off on the panel: we leave it
    con.apply(Targets(export=False, soc=40, plan_age_s=5))
    assert inv.regs[274] == 4


def test_only_grid_charge_bit_changes():
    inv = FakeInverter({274: 0b110101})
    con, clock = ctl(inv, allow_export_mode=True)
    con.apply(Targets(export=True, plan_age_s=5))
    assert inv.regs[274] == 0b110100
    clock.t += 1
    con.apply(Targets(export=False, plan_age_s=5))
    assert inv.regs[274] == 0b110101


def test_other_flag_bits_can_never_be_written():
    inv = FakeInverter()
    con, _ = ctl(inv, allow_export_mode=True)
    with pytest.raises(c.ControlFault):
        con._set(274, 1)  # live value 5: would clear gen charge too


def test_no_export_when_grid_charge_write_fails():
    inv = FakeInverter()
    real_write = inv.write_one
    inv.write_one = lambda r, v: (_ for _ in ()).throw(InverterError("down")) if r == 274 else real_write(r, v)
    con, _ = ctl(inv, allow_export_mode=True)
    con.apply(Targets(export=True, soc=40, plan_age_s=5))
    assert inv.regs[244] == 2 and con.fault is None


def test_no_export_when_grid_charge_readback_wrong():
    inv = FakeInverter(corrupt={274: 5})
    con, _ = ctl(inv, allow_export_mode=True)
    con.apply(Targets(export=True, soc=40, plan_age_s=5))
    assert con.fault and inv.regs[244] == 2


def test_stop_restores_grid_charge():
    inv = FakeInverter()
    con, _ = ctl(inv, allow_export_mode=True)
    con.apply(Targets(export=True, soc=40, plan_age_s=5))
    assert inv.regs[274] == 4
    assert con.stop_export("add-on stopping") is True
    assert inv.regs[244] == 2 and inv.regs[274] == 5


def test_restore_retried_when_it_fails_first():
    inv = FakeInverter()
    con, clock = ctl(inv, allow_export_mode=True)
    con.apply(Targets(export=True, soc=40, plan_age_s=5))
    real_write = inv.write_one
    inv.write_one = lambda r, v: (_ for _ in ()).throw(InverterError("down")) if r == 274 else real_write(r, v)
    clock.t += 1
    con.apply(Targets(export=False, soc=40, plan_age_s=5))
    assert inv.regs[244] == 2 and inv.regs[274] == 4
    inv.write_one = real_write
    clock.t += 300
    con.apply(Targets(export=False, soc=40, plan_age_s=5))
    assert inv.regs[274] == 5


def test_fault_restores_grid_charge():
    inv = FakeInverter(corrupt={262: 4900})
    con, clock = ctl(inv, allow_export_mode=True)
    inv.corrupt = {}
    con.apply(Targets(export=True, soc=40, plan_age_s=5))
    assert inv.regs[274] == 4
    inv.corrupt = {262: 4900}
    clock.t += c.CALM_SECONDS + 1
    con.apply(Targets(export=True, soc=60, plan_age_s=5))
    assert con.fault and inv.regs[244] == 2 and inv.regs[274] == 5



# -- peak shaving (register 280 bit 8) -----------------------------------------

def test_peak_shaving_off_while_selling_and_back_on():
    inv = FakeInverter({280: 0x0156})
    con, clock = ctl(inv, allow_export_mode=True)
    con.apply(Targets(export=True, soc=40, plan_age_s=5))
    assert inv.regs[280] == 0x0056 and inv.regs[244] == 0
    clock.t += 1
    con.apply(Targets(export=False, soc=40, plan_age_s=5))
    assert inv.regs[280] == 0x0156 and inv.regs[244] == 2


def test_peak_shaving_other_bits_can_never_be_written():
    inv = FakeInverter()
    con, _ = ctl(inv, allow_export_mode=True)
    with pytest.raises(c.ControlFault):
        con._set(280, 0x0101)


def test_no_export_while_peak_shaving_still_on():
    inv = FakeInverter()
    real_write = inv.write_one
    inv.write_one = lambda r, v: (_ for _ in ()).throw(InverterError("down")) if r == 280 else real_write(r, v)
    con, clock = ctl(inv, allow_export_mode=True)
    con.apply(Targets(export=True, soc=40, plan_age_s=5))
    assert inv.regs[244] == 2 and inv.regs[280] == 256
    clock.t += 1
    con.apply(Targets(export=False, soc=40, plan_age_s=5))
    assert inv.regs[274] == 5


def test_peak_shaving_already_off_is_left_off():
    inv = FakeInverter({280: 0})
    con, clock = ctl(inv, allow_export_mode=True)
    con.apply(Targets(export=True, soc=40, plan_age_s=5))
    assert inv.regs[244] == 0
    clock.t += 1
    con.apply(Targets(export=False, soc=40, plan_age_s=5))
    assert inv.regs[280] == 0 and all(r != 280 for r, _ in inv.writes)


def test_stop_restores_peak_shaving():
    inv = FakeInverter()
    con, _ = ctl(inv, allow_export_mode=True)
    con.apply(Targets(export=True, soc=40, plan_age_s=5))
    assert con.stop_export("add-on stopping") is True
    assert inv.regs[244] == 2 and inv.regs[274] == 5 and inv.regs[280] == 256



# -- persisted sell bits and review findings (Fable review 2026-12-04) ---------

SELL = dict(export=True, plan_age_s=10)


def _sell():
    return Targets(**SELL)


def _idle():
    return Targets(export=False, plan_age_s=10)


@pytest.fixture
def state(tmp_path):
    return str(tmp_path / "sell_bits.json")


def test_crash_while_selling_and_plan_still_sells_after_restart(state):
    inv = FakeInverter()
    con, _ = ctl(inv, state_path=state, allow_export_mode=True)
    con.apply(_sell())
    assert inv.regs[244] == 0 and inv.regs[274] == 4 and inv.regs[280] == 0
    con2, clock = ctl(inv, state_path=state, allow_export_mode=True)  # crash + restart
    con2.apply(_sell())
    clock.t += 61
    con2.apply(_idle())
    assert inv.regs[244] == 2 and inv.regs[274] == 5 and inv.regs[280] == 256


def test_user_turns_bit_on_between_sales_no_export_with_bit_on():
    inv = FakeInverter({274: 4, 280: 0})
    con, clock = ctl(inv, allow_export_mode=True)
    con.apply(_sell())
    clock.t += 120
    con.apply(_idle())
    clock.t += 120
    inv.regs[274] = 5
    con.apply(_sell())
    assert not (inv.regs[244] == 0 and inv.regs[274] & 1)


def test_fault_never_switches_on_bits_the_user_had_off():
    inv = FakeInverter({280: 0}, corrupt={210: 17})
    con, _ = ctl(inv, allow_export_mode=True)
    con.apply(Targets(export=True, plan_age_s=10, charge_amps=8))
    assert con.fault and inv.regs[244] == 2 and inv.regs[280] == 0 and inv.regs[274] == 5


def test_selling_first_from_the_panel_leaves_bits_alone():
    inv = FakeInverter({244: 0, 274: 4, 280: 0})
    con, _ = ctl(inv, allow_export_mode=True)
    con.apply(_idle())
    assert inv.regs[244] == 2 and inv.regs[274] == 4 and inv.regs[280] == 0


def test_no_flapping_when_one_bit_can_not_be_cleared():
    class Inv(FakeInverter):
        def write_one(self, r, v):
            if r == 280 and not v & 256:
                self.writes.append((r, v))
                raise InverterError("timeout")
            super().write_one(r, v)
    inv = Inv()
    con, clock = ctl(inv, allow_export_mode=True)
    for _ in range(10):
        con.apply(_sell())
        clock.t += 61
    assert len([w for w in inv.writes if w[0] == 274]) <= 2
    assert inv.regs[244] == 2


def test_bits_not_restored_before_244_is_confirmed_off():
    inv = FakeInverter()
    con, clock = ctl(inv, allow_export_mode=True)
    con.apply(_sell())
    clock.t += 61
    real = inv.write_one

    def w(r, v):
        if r == 244:
            inv.writes.append((r, v))
            raise InverterError("timeout")
        real(r, v)
    inv.write_one = w
    con.apply(_idle())
    assert not (inv.regs[244] == 0 and inv.regs[274] & 1)


def test_dry_run_never_writes_sell_bits():
    inv = FakeInverter()
    con, clock = ctl(inv, dry_run=True, allow_export_mode=True)
    con.apply(_sell())
    clock.t += 61
    inv.regs[274] = 4
    con.apply(_idle())
    assert inv.writes == []


def test_failed_restore_on_shutdown_is_repaired_after_restart(state):
    inv = FakeInverter()
    con, _ = ctl(inv, state_path=state, allow_export_mode=True)
    con.apply(_sell())
    real = inv.write_one

    def w(r, v):
        if r != 244:
            raise InverterError("timeout")
        real(r, v)
    inv.write_one = w
    assert con.stop_export("add-on stopping") is True
    inv.write_one = real
    con2, _ = ctl(inv, state_path=state, allow_export_mode=True)
    con2.apply(_idle())
    assert inv.regs[274] == 5 and inv.regs[280] == 256


def test_crash_between_bits_and_244_is_repaired(state):
    inv = FakeInverter()
    con, clock = ctl(inv, state_path=state, allow_export_mode=True)
    con._writes.extend([clock.t] * (c.MAX_WRITES_PER_HOUR - 2))  # cap hits at 244
    con.apply(_sell())
    assert inv.regs[244] == 2 and inv.regs[274] == 4
    con2, _ = ctl(inv, state_path=state, allow_export_mode=True)
    con2.apply(_idle())
    assert inv.regs[274] == 5 and inv.regs[280] == 256


def test_repaired_even_when_export_mode_disallowed_after_crash(state):
    inv = FakeInverter()
    con, _ = ctl(inv, state_path=state, allow_export_mode=True)
    con.apply(_sell())
    con2, _ = ctl(inv, state_path=state, allow_export_mode=False)
    con2.apply(Targets(soc=40))
    assert inv.regs[244] == 2 and inv.regs[274] == 5 and inv.regs[280] == 256
    import os
    assert not os.path.exists(state)
    # afterwards it never touches 244/274/280 again
    n = len(inv.writes)
    inv.regs[274] = 4
    con2.apply(Targets(soc=40))
    assert all(r not in (244, 274, 280) for r, _ in inv.writes[n:])


def test_state_file_cleared_after_normal_sale(state):
    import os
    inv = FakeInverter()
    con, clock = ctl(inv, state_path=state, allow_export_mode=True)
    con.apply(_sell())
    assert os.path.exists(state)
    clock.t += 61
    con.apply(_idle())
    assert not os.path.exists(state)


def test_unreadable_state_file_restores_both(state):
    open(state, "w").write("garbage")
    inv = FakeInverter({274: 4, 280: 0})
    con, _ = ctl(inv, state_path=state, allow_export_mode=True)
    con.apply(_idle())
    assert inv.regs[274] == 5 and inv.regs[280] == 256


def test_no_export_if_state_can_not_be_saved(tmp_path):
    inv = FakeInverter()
    con, _ = ctl(inv, state_path=str(tmp_path / "missing" / "x.json"), allow_export_mode=True)
    con.apply(_sell())
    assert con.fault and inv.regs[244] == 2 and inv.regs[274] == 5


# -- voltage offset (sag while discharging) ---------------------------------------

def test_voltage_offset_lowers_target():
    inv = FakeInverter()
    con, _ = ctl(inv)
    con.apply(Targets(soc=40, voltage_offset=-0.8))
    assert inv.regs[262] == c.soc_to_voltage(40) - 80


def test_voltage_offset_never_below_min_soc():
    inv = FakeInverter()
    con, _ = ctl(inv, min_soc=30)
    con.apply(Targets(soc=31, voltage_offset=-1.5))
    assert inv.regs[262] == c.soc_to_voltage(30)


def test_bad_voltage_offset_ignored():
    for bad in (-5.0, 0.5, float("nan"), "x"):
        inv = FakeInverter()
        con, _ = ctl(inv)
        con.apply(Targets(soc=40, voltage_offset=bad))
        assert inv.regs[262] == c.soc_to_voltage(40)


def test_sag_wobble_does_not_rewrite_target():
    inv = FakeInverter()
    con, clock = ctl(inv)
    con.apply(Targets(soc=40, voltage_offset=-0.7))
    n = len(inv.writes)
    for off in (-0.8, -0.7, -0.6, -0.8):
        clock.t += 61
        con.apply(Targets(soc=40, voltage_offset=off))
    assert len(inv.writes) == n
    clock.t += c.CALM_SECONDS
    con.apply(Targets(soc=37, voltage_offset=-0.7))        # a real SOC change still goes through
    assert inv.regs[262] == c.soc_to_voltage(37) - 70


# -- off-grid (UPS) charging guard ----------------------------------------------

def test_off_grid_forces_max_charge_current_over_plan():
    inv = FakeInverter({150: 0, 210: 0})
    con, _ = ctl(inv, allow_export_mode=True)
    con.apply(Targets(soc=40, charge_amps=0, export=True, plan_age_s=5))
    assert inv.regs[210] == 40 and inv.regs[244] == 2


def test_off_grid_forces_charging_even_while_faulted_or_without_inputs():
    inv = FakeInverter({150: 0, 210: 0})
    con, _ = ctl(inv)
    con.fault = "something"
    con.apply(None)
    assert inv.regs[210] == 40
    inv.regs[210] = 0
    con.fault = None
    con.apply(None)
    assert inv.regs[210] == 40


def test_grid_up_leaves_planned_current():
    inv = FakeInverter({150: 2300, 210: 0})
    con, _ = ctl(inv)
    con.apply(Targets(charge_amps=0))
    assert inv.regs[210] == 0


def test_grid_voltage_read_error_does_not_block_control():
    inv = FakeInverter({210: 0})
    real = inv.read_one
    inv.read_one = lambda r: (_ for _ in ()).throw(InverterError("x")) if r == 150 else real(r)
    con, _ = ctl(inv)
    con.apply(Targets(soc=60, charge_amps=8))
    assert inv.regs[210] == 8


def test_release_raises_charge_current_we_lowered():
    inv = FakeInverter({210: 30})
    con, _ = ctl(inv, allow_export_mode=True)
    con.apply(Targets(charge_amps=0))
    assert inv.regs[210] == 0
    con.release("add-on stopping")
    assert inv.regs[210] == 40 and inv.regs[244] == 2


def test_release_leaves_charge_current_when_not_managed():
    inv = FakeInverter({210: 0})
    con = Controller(inv, ControlLimits(allow_export_mode=True), dry_run=False,
                     clock=Clock(), controls_charging=False)
    con.release("add-on stopping")
    assert inv.regs[210] == 0


def test_release_repairs_zero_left_by_crashed_run():
    inv = FakeInverter({210: 0})
    con, _ = ctl(inv, allow_export_mode=True)
    con.apply(Targets(plan_age_s=None))   # no plan yet
    con.release("add-on stopping")
    assert inv.regs[210] == 40


def test_off_grid_detected_by_status_even_with_voltage():
    inv = FakeInverter({150: 1400, 194: 0, 210: 0})
    con, _ = ctl(inv)
    con.apply(Targets(charge_amps=0))
    assert inv.regs[210] == 40


def test_read_error_keeps_last_grid_state():
    inv = FakeInverter({150: 0, 194: 0, 210: 0})
    con, clock = ctl(inv)
    con.apply(Targets(charge_amps=0))
    assert inv.regs[210] == 40
    real = inv.read_one
    inv.read_one = lambda r: (_ for _ in ()).throw(InverterError("x")) if r in (150, 194) else real(r)
    clock.t += 61
    con.apply(Targets(charge_amps=0))
    assert inv.regs[210] == 40          # still treated as off-grid


def test_grid_drop_mid_sale_stops_export_without_inputs():
    inv = FakeInverter()
    con, clock = ctl(inv, allow_export_mode=True)
    con.apply(Targets(export=True, soc=40, plan_age_s=5))
    assert inv.regs[244] == 0
    inv.regs[150], inv.regs[194] = 0, 0
    clock.t += 30
    con.apply(None)
    assert inv.regs[244] == 2 and inv.regs[274] == 5 and inv.regs[280] == 256
    assert inv.regs[210] == 40


def test_dry_run_never_writes_charge_guard():
    inv = FakeInverter({150: 0, 210: 0})
    con, _ = ctl(inv, dry_run=True)
    con.apply(Targets(charge_amps=0))
    con.release("stop")
    assert inv.writes == []


def test_fault_raises_charge_current_we_lowered():
    inv = FakeInverter({210: 30}, corrupt={262: 4900})
    con, clock = ctl(inv)
    con.apply(Targets(charge_amps=0))
    assert inv.regs[210] == 0
    clock.t += 61
    con.apply(Targets(soc=60))
    assert con.fault and inv.regs[210] == 40


# -- fewer writes from re-planning ---------------------------------------------

def test_small_soc_change_is_skipped():
    inv = FakeInverter()
    con, clock = ctl(inv)
    con.apply(Targets(soc=50))
    n = len(inv.writes)
    for soc in (51, 49, 51):                    # one SOC step, every new plan
        clock.t += c.CALM_SECONDS + 1
        con.apply(Targets(soc=soc))
    assert len(inv.writes) == n


def test_large_soc_change_waits_for_calm_period():
    inv = FakeInverter()
    con, clock = ctl(inv)
    con.apply(Targets(soc=50))
    clock.t += 61
    con.apply(Targets(soc=60))
    assert inv.regs[262] == c.soc_to_voltage(50)
    clock.t += c.CALM_SECONDS
    con.apply(Targets(soc=60))
    assert inv.regs[262] == c.soc_to_voltage(60)


def test_urgent_target_skips_deadband_and_calm_period():
    inv = FakeInverter()
    con, clock = ctl(inv)
    con.apply(Targets(soc=31, charge_amps=0))
    clock.t += 61
    con.apply(Targets(soc=30, charge_amps=40, urgent=True))   # rescue
    assert inv.regs[262] == c.soc_to_voltage(30) and inv.regs[210] == 40


def test_lower_charge_current_at_once_higher_waits():
    inv = FakeInverter()
    con, clock = ctl(inv)
    con.apply(Targets(charge_amps=39))
    clock.t += 61
    con.apply(Targets(charge_amps=38))          # tiny step: skipped
    assert inv.regs[210] == 39
    con.apply(Targets(charge_amps=19))          # less grid power: at once
    assert inv.regs[210] == 19
    clock.t += 61
    con.apply(Targets(charge_amps=39))          # more grid power: waits
    assert inv.regs[210] == 19
    clock.t += c.CALM_SECONDS
    con.apply(Targets(charge_amps=39))
    assert inv.regs[210] == 39
    clock.t += 61
    con.apply(Targets(charge_amps=1))           # stopping goes through, any size
    con.apply(Targets(charge_amps=0))
    clock.t += 61
    con.apply(Targets(charge_amps=0))
    assert inv.regs[210] == 0


def test_soc_floor_written_at_once_when_selling_starts():
    inv = FakeInverter()
    con, clock = ctl(inv, allow_export_mode=True)
    con.apply(Targets(soc=80, charge_amps=0, export=False, plan_age_s=5))
    clock.t += 61
    con.apply(Targets(soc=60, charge_amps=0, export=True, plan_age_s=5))
    assert inv.regs[262] == c.soc_to_voltage(60) and inv.regs[244] == 0
