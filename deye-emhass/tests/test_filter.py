from app.decoder import load_register_map
from app.main import SensorFilter


def run(f, key, seq):
    out = []
    for v in seq:
        vals = {key: v}
        f.apply("inv", vals)
        out.append(vals[key])
    return out


def test_daily_reset_accepted():
    f = SensorFilter(load_register_map())
    key = next(k for k in f._keys if k.startswith("daily_"))
    assert run(f, key, [12.3, 0.0, 0.1, 0.2]) == [12.3, 0.0, 0.1, 0.2]


def test_glitch_held_then_new_level_confirmed():
    f = SensorFilter(load_register_map())
    key = next(k for k in f._keys if k.startswith("total_"))
    assert run(f, key, [1000, 0, 1000.1]) == [1000, 1000, 1000.1]
    assert run(f, key, [1100, 1100.1, 1100.2, 1100.3]) == [1000.1, 1000.1, 1100.2, 1100.3]
