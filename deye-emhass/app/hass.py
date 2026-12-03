"""Read control inputs from Home Assistant through the Supervisor proxy."""

from __future__ import annotations

import logging
import math
from datetime import datetime, timezone

import requests

from .control import Targets

log = logging.getLogger(__name__)

API = "http://supervisor/core/api"
TRUE_STATES = {"on", "true", "1", "yes", "export"}


class HomeAssistant:
    def __init__(self, token: str, base: str = API, session=None):
        self._base = base
        self._s = session or requests.Session()
        self._s.headers.update({"Authorization": f"Bearer {token}"})

    def state(self, entity_id: str) -> dict | None:
        r = self._s.get(f"{self._base}/states/{entity_id}", timeout=10)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()

    def config(self) -> dict:
        r = self._s.get(f"{self._base}/config", timeout=10)
        r.raise_for_status()
        return r.json()

    def notify(self, message: str) -> None:
        try:
            self._s.post(f"{self._base}/services/persistent_notification/create",
                         json={"title": "Deye EMHASS", "message": message,
                               "notification_id": "deye_emhass"}, timeout=10)
        except requests.RequestException as err:
            log.warning("Could not create notification: %s", err)


def _number(st: dict | None) -> float | None:
    """Finite float from an entity state, otherwise None."""
    if not st:
        return None
    try:
        value = float(st["state"])
    except (KeyError, TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _age(st: dict | None) -> float | None:
    if not st:
        return None
    stamp = st.get("last_reported") or st.get("last_updated")
    try:
        t = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - t).total_seconds()


def read_targets(ha: HomeAssistant, entities: dict[str, str]) -> Targets | None:
    """Return Targets, or None if Home Assistant could not be reached."""
    try:
        got = {k: ha.state(e) if e else None for k, e in entities.items()}
    except (requests.RequestException, ValueError) as err:
        log.warning("Home Assistant not reachable: %s", err)
        return None
    export_value = None
    export = got.get("export")
    if export is not None and export.get("state") not in ("unknown", "unavailable", None):
        export_value = str(export["state"]).lower() in TRUE_STATES
    return Targets(
        soc=_number(got.get("soc")),
        charge_amps=_number(got.get("charge_amps")),
        export=export_value,
        plan_age_s=_age(got.get("plan")),
    )
