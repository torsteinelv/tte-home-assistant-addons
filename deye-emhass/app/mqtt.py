"""Publish inverter sensors to Home Assistant with MQTT discovery."""

from __future__ import annotations

import json
import logging
from typing import Any

import paho.mqtt.client as mqtt

from .decoder import RegisterMap

log = logging.getLogger(__name__)

PREFIX = "deye_emhass"
DISCOVERY = "homeassistant"


class Publisher:
    def __init__(self, host: str, port: int, username: str | None, password: str | None,
                 client_id: str = PREFIX, tls: bool = False):
        self._client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id)
        if username:
            self._client.username_pw_set(username, password)
        if tls:
            self._client.tls_set()
        self._client.will_set(f"{PREFIX}/status", "offline", qos=1, retain=True)
        self._client.on_connect = self._on_connect
        self._client.connect_async(host, port, keepalive=60)
        self._client.loop_start()
        self._announced: set[str] = set()

    def _on_connect(self, client, _userdata, _flags, reason, _props=None):
        if reason == 0 or getattr(reason, "value", 1) == 0:
            log.info("MQTT connected")
            client.publish(f"{PREFIX}/status", "online", qos=1, retain=True)
            self._announced.clear()  # re-send discovery after reconnects
        else:
            log.error("MQTT connect failed: %s", reason)

    def announce(self, name: str, serial: int, rmap: RegisterMap, control: bool = False) -> None:
        """Send discovery config for one inverter (once per connection)."""
        if name in self._announced:
            return
        device = {
            "identifiers": [f"{PREFIX}_{serial}"],
            "name": name.capitalize(),
            "manufacturer": "Deye",
            "model": "Hybrid inverter (Solarman V5)",
        }
        state_topic = f"{PREFIX}/{name}/state"
        avail = [
            {"topic": f"{PREFIX}/status"},
            {"topic": f"{PREFIX}/{name}/availability"},
        ]
        extra = [
            ("connection", "Connection", None, None, "mdi:lan-connect"),
            ("last_update", "Last update", "timestamp", None, "mdi:clock-outline"),
        ]
        if control:
            extra.append(("control_status", "Control status", None, None, "mdi:shield-check"))
        entries = [(d.key, d.name, d.device_class, d.unit, d.icon, d.state_class) for d in rmap.sensors]
        entries += [(k, n, dc, u, i, None) for k, n, dc, u, i in extra]
        for key, label, dclass, unit, icon, sclass in entries:
            cfg: dict[str, Any] = {
                "name": label,
                "unique_id": f"{PREFIX}_{serial}_{key}",
                "default_entity_id": f"sensor.{name}_{key}",
                "state_topic": state_topic,
                "value_template": f"{{{{ value_json['{key}'] if '{key}' in value_json else none }}}}",
                "availability": avail,
                "availability_mode": "all",
                "device": device,
            }
            if key in ("connection", "control_status"):
                cfg["availability"] = [{"topic": f"{PREFIX}/status"}]
                cfg["state_topic"] = f"{PREFIX}/{name}/status"
            if dclass:
                cfg["device_class"] = dclass
            if unit:
                cfg["unit_of_measurement"] = unit
            if sclass:
                cfg["state_class"] = sclass
            if icon:
                cfg["icon"] = icon
            self._client.publish(
                f"{DISCOVERY}/sensor/{PREFIX}_{serial}/{key}/config",
                json.dumps(cfg), qos=1, retain=True,
            )
        self._announced.add(name)

    def state(self, name: str, values: dict[str, Any], status: dict[str, Any],
              online: bool) -> None:
        self._client.publish(f"{PREFIX}/{name}/availability",
                             "online" if online else "offline", qos=1, retain=True)
        self._client.publish(f"{PREFIX}/{name}/status", json.dumps(status), qos=0, retain=True)
        if values:
            # Only the latest reading matters; not retained so a restart never
            # replays an old reading as current.
            self._client.publish(f"{PREFIX}/{name}/state", json.dumps(values), qos=0, retain=False)

    def close(self) -> None:
        self._client.publish(f"{PREFIX}/status", "offline", qos=1, retain=True)
        self._client.loop_stop()
        self._client.disconnect()
