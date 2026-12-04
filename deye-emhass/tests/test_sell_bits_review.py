"""Regression tests from the Fable review of the sell bits (2026-12-04)."""
import json, pytest
from app import control as c
from app.control import ControlLimits, Controller, Targets
from app.inverter import InverterError
from tests.test_control import FakeInverter, Clock


@pytest.fixture(autouse=True)
def nosleep(monkeypatch):
    monkeypatch.setattr(c.time, "sleep", lambda s: None)

def mk(inv, path, dry_run=False, **lim):
    clock = Clock()
    return Controller(inv, ControlLimits(**lim), dry_run=dry_run, clock=clock, state_path=str(path)), clock
def sell(): return Targets(export=True, plan_age_s=10)
def idle(): return Targets(export=False, plan_age_s=10)


def test_J_transient_read_error_stale_applied(tmp_path):
    inv = FakeInverter({274: 4, 280: 0})  # user has both off
    con, clock = mk(inv, tmp_path / "s.json", allow_export_mode=True)
    con.apply(sell()); clock.t += 120
    con.apply(idle()); clock.t += 120
    inv.regs[274] = 5  # user enables grid charge
    orig = inv.read
    def rd(a, b):
        if a == 274:
            inv.read = orig
            raise InverterError("one garbled frame")
        return orig(a, b)
    inv.read = rd
    con.apply(sell())
    assert not (inv.regs[244] == 0 and inv.regs[274] & 1)


@pytest.mark.parametrize("content", ['{"cleared": null}', '{"cleared": 5}', '{"cleared": [[274]]}'])
def test_K_bad_state_file(tmp_path, content):
    p = tmp_path / "s.json"; p.write_text(content)
    con, _ = mk(FakeInverter(), p, allow_export_mode=True)
    assert con._cleared == set(c.SELL_CLEAR_BITS)


@pytest.mark.parametrize("dry", [True])
def test_L_leftover_in_dry_run(tmp_path, dry):
    p = tmp_path / "s.json"; p.write_text('{"cleared": [274, 280]}')
    inv = FakeInverter({244: 0, 274: 4, 280: 0})
    con, clock = mk(inv, p, dry_run=dry, allow_export_mode=True)
    for _ in range(5):
        con.apply(idle()); clock.t += 61
    assert inv.regs[274] & 1


def test_M_restore_never_confirms_write_count(tmp_path):
    p = tmp_path / "s.json"
    inv = FakeInverter()
    con, clock = mk(inv, p, allow_export_mode=True)
    con.apply(sell()); clock.t += 61
    inv.corrupt = {280: 0}   # inverter refuses to set bit 8 again
    for _ in range(60):
        con.apply(idle()); clock.t += 61
    n = len([w for w in inv.writes if w[0] == 280])
    assert n < 10


def test_N_dry_run_cap(tmp_path):
    inv = FakeInverter()
    con, clock = mk(inv, tmp_path / "s.json", dry_run=True, allow_export_mode=True)
    for _ in range(40):
        con.apply(Targets(export=True, plan_age_s=10, soc=60)); clock.t += 61


def test_O_save_fails_on_second_reg(tmp_path, monkeypatch):
    inv = FakeInverter()
    con, clock = mk(inv, tmp_path / "s.json", allow_export_mode=True)
    real = con._save_cleared
    calls = []
    def sv():
        calls.append(1)
        if len(calls) == 2: raise OSError("disk full")
        real()
    con._save_cleared = sv
    con.apply(sell())
    assert inv.regs[274] == 5 and inv.regs[280] == 256 and inv.regs[244] == 2
