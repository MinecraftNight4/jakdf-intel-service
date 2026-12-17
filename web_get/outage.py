"""Estado de los servicios del juego segun los scrapers (solo en RAM, sin disco).

Cada scraper informa de lo que vio en su ULTIMA lectura:
    news   -> la web de noticias respondio 503                (OFFLINE)
    store  -> la tienda muestra una pagina de mantenimiento   (OFFLINE)
    OK       leyo bien;  UNKNOWN = fallo que NO es una caida (red, timeout, HTML raro...): ni confirma ni descarta.

``since`` es el unix de la PRIMERA lectura OFFLINE de la racha actual: mientras la fuente siga caida no se actualiza,
asi la hora de deteccion no se corre en cada ciclo. Quien decide que hacer con esto (escribir ``game_offline``, avisar
a los feeds) es ``sys_time/feed/feed_outage.py``.
"""
from __future__ import annotations

import threading
import time
from typing import Dict, Optional

OK, OFFLINE, UNKNOWN = "ok", "offline", "unknown"
SOURCES = ("news", "store")

_lock = threading.Lock()
_status: Dict[str, dict] = {}


def report(source: str, state: str, note: str = "", now: Optional[int] = None) -> None:
    if source not in SOURCES or state not in (OK, OFFLINE, UNKNOWN):
        return
    now = int(now if now is not None else time.time())
    with _lock:
        previous = _status.get(source)
        since = previous["since"] if (state == OFFLINE and previous and previous["state"] == OFFLINE) else now
        _status[source] = {"state": state, "since": since, "note": note[:120]}


def snapshot() -> Dict[str, dict]:
    with _lock:
        return {name: dict(value) for name, value in _status.items()}


def reset() -> None:
    """Solo para pruebas."""
    with _lock:
        _status.clear()
