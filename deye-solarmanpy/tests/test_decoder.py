from app.decoder import decode_all, decode_sensor, load_register_map

RMAP = load_register_map()
BY_NAME = {s.name: s for s in RMAP.sensors}

# Values read from the real inverter (dump_registers, 2026-12-03)
DUMP = {244: 2, 250: 0, 251: 2355, 252: 900, 256: 4500, 268: 80, 248: 255}


def test_map_is_complete():
    assert len(RMAP.sensors) == 83
    assert all(b - a < 125 for a, b in RMAP.read_ranges)


def test_work_mode_lookup():
    assert decode_sensor(BY_NAME["Work Mode"], DUMP) == "Zero-Export to Home&Solar Sell"
    assert decode_sensor(BY_NAME["Work Mode"], {244: 0}) == "Selling First"


def test_time_of_use():
    assert decode_sensor(BY_NAME["Time of use Time 1"], DUMP) == "00:00"
    assert decode_sensor(BY_NAME["Time of use Time 2"], DUMP) == "23:55"
    assert decode_sensor(BY_NAME["Time of Use Power 1"], DUMP) == 4500
    assert decode_sensor(BY_NAME["Time of use"], DUMP) == "Enable"


def test_signed_battery_power():
    d = BY_NAME["Battery Power"]
    reg = d.registers[0]
    assert decode_sensor(d, {reg: 65536 - 99}) == -99
    assert decode_sensor(d, {reg: 1200}) == 1200


def test_scaled_voltage_rounding():
    d = BY_NAME["Battery Voltage"]
    assert decode_sensor(d, {d.registers[0]: 5036}) == 50.36


def test_32bit_total():
    d = next(s for s in RMAP.sensors if s.rule == 3 and s.unit == "kWh")
    lo, hi = d.registers
    assert decode_sensor(d, {lo: 0x0001, hi: 0x0001}) == round((65536 + 1) * d.scale, d.decimals)


def test_missing_register_is_none():
    assert decode_sensor(BY_NAME["Battery Power"], {}) is None
    assert "battery_power" not in decode_all(RMAP, {})


def test_keys_match_old_entity_ids():
    keys = {s.key for s in RMAP.sensors}
    for k in ("pv1_power", "battery_power", "total_load_power", "work_mode",
              "time_of_use_soc_1", "total_energy_bought", "external_ct_l1_power"):
        assert k in keys
