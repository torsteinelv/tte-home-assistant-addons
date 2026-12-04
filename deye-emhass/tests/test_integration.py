"""End-to-end through pysolarmanv5 against a simulated data logger."""

from app.control import ControlLimits, Controller, Targets
from app.decoder import decode_all, load_register_map
from app.inverter import Inverter, InverterConfig
from tests.fake_logger import FakeLogger

SERIAL = 1234567890


def make(regs):
    fake = FakeLogger(SERIAL, regs)
    inv = Inverter(InverterConfig(name="inverter1", host="127.0.0.1", serial=SERIAL, port=fake.port))
    return fake, inv


def test_poll_and_decode():
    regs = {244: 2, 250: 0, 251: 2355, 190: 65536 - 150}
    fake, inv = make(regs)
    rmap = load_register_map()
    data = {}
    for a, b in rmap.read_ranges:
        data.update(inv.read(a, b))
    values = decode_all(rmap, data)
    assert values["work_mode"] == "Zero-Export to Home&Solar Sell"
    assert values["time_of_use_time_2"] == "23:55"
    inv.close()
    fake.close()


def test_guarded_write_roundtrip():
    fake, inv = make({150: 2300, 194: 1, 203: 5720, 204: 330, 205: 4500, 210: 0, 244: 2, 262: 5023})
    con = Controller(inv, ControlLimits(allow_export_mode=True), dry_run=False)
    con.apply(Targets(soc=60, charge_amps=8, export=True, plan_age_s=5))
    assert fake.writes == [(262, 5208), (244, 0), (210, 8)]  # SOC floor before selling
    assert con.fault is None
    inv.close()
    fake.close()
