import pytest

from app.main import parse_ranges


def test_parse_ranges():
    assert parse_ranges("140-180, 210,0xF4") == [(140, 180), (210, 210), (244, 244)]
    assert parse_ranges("") == []
    with pytest.raises(ValueError):
        parse_ranges("10-5")


def test_1x_options_are_migrated(tmp_path, monkeypatch):
    import json

    from app import main
    p = tmp_path / "options.json"
    p.write_text(json.dumps({"inverters": [], "ip": "10.0.0.1", "serialnumber": "123",
                             "control": {"min_soc": 20, "max_soc": 90}}))
    monkeypatch.setattr(main, "OPTIONS", p)
    opts = main.load_options()
    assert opts["inverters"] == [{"name": "inverter1", "host": "10.0.0.1", "serial": 123,
                                  "control": True}]


def test_min_soc_below_max_required(tmp_path, monkeypatch):
    import json

    from app import main
    p = tmp_path / "options.json"
    p.write_text(json.dumps({"inverters": [{"name": "a", "host": "h", "serial": 1}],
                             "control": {"min_soc": 50, "max_soc": 50}}))
    monkeypatch.setattr(main, "OPTIONS", p)
    with pytest.raises(ValueError):
        main.load_options()
