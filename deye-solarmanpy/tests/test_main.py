import pytest

from app.main import parse_ranges


def test_parse_ranges():
    assert parse_ranges("140-180, 210,0xF4") == [(140, 180), (210, 210), (244, 244)]
    assert parse_ranges("") == []
    with pytest.raises(ValueError):
        parse_ranges("10-5")
