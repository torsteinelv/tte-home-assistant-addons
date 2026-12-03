"""Decode Deye holding registers into sensor values using registers.yaml."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

REGISTERS_FILE = Path(__file__).with_name("registers.yaml")


@dataclass(frozen=True)
class SensorDef:
    name: str
    rule: int
    registers: tuple[int, ...]
    group: str = ""
    unit: str | None = None
    device_class: str | None = None
    state_class: str | None = None
    scale: float = 1
    offset: int = 0
    mask: int | None = None
    icon: str | None = None
    lookup: dict[int, str] = field(default_factory=dict)

    @property
    def key(self) -> str:
        """Stable identifier used for unique_id and entity_id."""
        out = "".join(c if c.isalnum() else "_" for c in self.name.lower())
        while "__" in out:
            out = out.replace("__", "_")
        return out.strip("_")

    @property
    def decimals(self) -> int:
        if self.scale >= 1:
            return 0
        return max(0, -math.floor(math.log10(self.scale) + 1e-9))


@dataclass(frozen=True)
class RegisterMap:
    read_ranges: tuple[tuple[int, int], ...]
    sensors: tuple[SensorDef, ...]


def load_register_map(path: Path = REGISTERS_FILE) -> RegisterMap:
    raw = yaml.safe_load(path.read_text())
    sensors = []
    for item in raw["sensors"]:
        lookup = {int(k): str(v) for k, v in (item.get("lookup") or {}).items()}
        sensors.append(
            SensorDef(
                name=item["name"],
                rule=int(item["rule"]),
                registers=tuple(int(r) for r in item["registers"]),
                group=item.get("group", ""),
                unit=item.get("unit"),
                device_class=item.get("device_class"),
                state_class=item.get("state_class"),
                scale=item.get("scale", 1),
                offset=int(item.get("offset", 0)),
                mask=item.get("mask"),
                icon=item.get("icon"),
                lookup=lookup,
            )
        )
    keys = [s.key for s in sensors]
    if len(keys) != len(set(keys)):
        raise ValueError("Duplicate sensor keys in register map")
    ranges = tuple((int(a), int(b)) for a, b in raw["read_ranges"])
    for a, b in ranges:
        if not 0 <= a <= b or b - a + 1 > 125:
            raise ValueError(f"Invalid read range {a}-{b}")
    return RegisterMap(read_ranges=ranges, sensors=tuple(sensors))


def _words(regs: dict[int, int], d: SensorDef) -> list[int] | None:
    try:
        return [regs[r] & 0xFFFF for r in d.registers]
    except KeyError:
        return None


def _combine(words: list[int]) -> int:
    """Combine registers, first register is the least significant word."""
    value = 0
    for i, w in enumerate(words):
        value |= w << (16 * i)
    return value


def _number(d: SensorDef, value: float) -> int | float:
    value = (value - d.offset) * d.scale
    if d.decimals == 0:
        return int(round(value))
    return round(value, d.decimals)


def decode_sensor(d: SensorDef, regs: dict[int, int]) -> Any:
    """Return the decoded value, or None when a register is missing."""
    words = _words(regs, d)
    if words is None:
        return None
    if d.rule in (1, 3):
        raw = _combine(words)
        if d.mask is not None:
            raw &= d.mask
        if d.lookup:
            return d.lookup.get(raw, raw)
        return _number(d, raw)
    if d.rule in (2, 4):
        raw = _combine(words)
        bits = 16 * len(words)
        if raw >= 1 << (bits - 1):
            raw -= 1 << bits
        return _number(d, raw)
    if d.rule == 5:
        text = "".join(chr(w >> 8) + chr(w & 0xFF) for w in words)
        return text.replace("\x00", "").strip()
    if d.rule == 6:
        return [hex(w) for w in words]
    if d.rule == 9:
        w = words[0]
        return f"{w // 100:02d}:{w % 100:02d}"
    raise ValueError(f"Unsupported rule {d.rule} for {d.name}")


def decode_all(rmap: RegisterMap, regs: dict[int, int]) -> dict[str, Any]:
    out = {}
    for d in rmap.sensors:
        value = decode_sensor(d, regs)
        if value is not None:
            out[d.key] = value
    return out
