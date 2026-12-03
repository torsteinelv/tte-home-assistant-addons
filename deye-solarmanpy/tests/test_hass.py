from app.hass import _age, _number, read_targets


class FakeHA:
    def __init__(self, states):
        self.states = states

    def state(self, e):
        return self.states.get(e)


def st(v, ts="2026-01-01T00:00:00+00:00"):
    return {"state": v, "last_reported": ts}


def test_non_finite_and_text_values_are_none():
    for v in ("inf", "-inf", "nan", "abc", "", None, "unavailable"):
        assert _number(st(v)) is None
    assert _number(st("49")) == 49


def test_naive_timestamp_does_not_crash():
    assert _age(st("1", "2026-01-01T00:00:00")) > 0


def test_read_targets():
    ha = FakeHA({"s": st("55"), "a": st("inf"), "x": st("on"), "p": st("Optimal")})
    t = read_targets(ha, {"soc": "s", "charge_amps": "a", "export": "x", "plan": "p"})
    assert t.soc == 55 and t.charge_amps is None and t.export is True and t.plan_age_s > 0
