"""Thread-safe Solarman V5 client for one Deye inverter.

All Modbus traffic for an inverter goes through one lock, so polling and
control never talk to the data logger at the same time.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

from pysolarmanv5 import PySolarmanV5

log = logging.getLogger(__name__)

MAX_READ = 125  # Modbus limit for one read


@dataclass(frozen=True)
class InverterConfig:
    name: str
    host: str
    serial: int
    port: int = 8899
    slave_id: int = 1
    control: bool = False


class InverterError(Exception):
    pass


class Inverter:
    def __init__(self, cfg: InverterConfig, timeout: int = 10, client_factory=PySolarmanV5):
        self.cfg = cfg
        self._timeout = timeout
        self._factory = client_factory
        self._client = None
        self._lock = threading.Lock()
        self._backoff_until = 0.0
        self._failures = 0

    @property
    def name(self) -> str:
        return self.cfg.name

    def _connect(self):
        if self._client is None:
            if time.monotonic() < self._backoff_until:
                raise InverterError(f"{self.name}: waiting before reconnect")
            self._client = self._factory(
                self.cfg.host,
                self.cfg.serial,
                port=self.cfg.port,
                mb_slave_id=self.cfg.slave_id,
                socket_timeout=self._timeout,
                verbose=False,
            )
        return self._client

    def _drop(self, err: Exception) -> None:
        self._failures += 1
        delay = min(300, 5 * 2 ** min(self._failures, 6))
        self._backoff_until = time.monotonic() + delay
        log.warning("%s: connection problem (%s), retry in %ss", self.name, err, delay)
        try:
            if self._client is not None:
                self._client.disconnect()
        except Exception:  # noqa: BLE001 - best effort
            pass
        self._client = None

    def _call(self, fn):
        with self._lock:
            try:
                result = fn(self._connect())
            except InverterError:
                raise
            except Exception as err:  # noqa: BLE001 - library raises many types
                self._drop(err)
                raise InverterError(f"{self.name}: {err}") from err
            self._failures = 0
            return result

    def read(self, first: int, last: int) -> dict[int, int]:
        """Read holding registers first..last (inclusive)."""
        out: dict[int, int] = {}
        start = first
        while start <= last:
            count = min(MAX_READ, last - start + 1)
            values = self._call(
                lambda c, s=start, n=count: c.read_holding_registers(register_addr=s, quantity=n)
            )
            if len(values) != count:
                raise InverterError(f"{self.name}: short read at {start}")
            out.update({start + i: int(v) for i, v in enumerate(values)})
            start += count
        return out

    def read_one(self, register: int) -> int:
        return self.read(register, register)[register]

    def write_one(self, register: int, value: int) -> None:
        """Write one holding register. Callers must validate first."""
        result = self._call(
            lambda c: c.write_multiple_holding_registers(register_addr=register, values=[value])
        )
        if result != 1:
            raise InverterError(f"{self.name}: write to {register} returned {result}")

    def reset(self) -> None:
        """Drop the connection and any back-off, so the next call reconnects now."""
        with self._lock:
            if self._client is not None:
                try:
                    self._client.disconnect()
                except Exception:  # noqa: BLE001
                    pass
                self._client = None
            self._backoff_until = 0.0

    def close(self) -> None:
        with self._lock:
            if self._client is not None:
                try:
                    self._client.disconnect()
                except Exception:  # noqa: BLE001
                    pass
                self._client = None
