# web_app/telemetry.py
"""Telemetria anonima del bot (nucleo, SIN dependencias de Discord para poder probarlo solo).

Que se mide: cuantas veces se usa cada comando / boton y cuantas guilds distintas usan el bot por dia (UTC).
Que NO se guarda: usuarios, nombres de servidores, IDs de guild en claro, uuid/paginas de articulos ni ningun custom_id.

Archivos (``sys_save/telemetry/``, ignorados por git):
  state.json    contadores del dia en curso + ``_temp`` (dias cerrados pendientes de procesar).
                ``unique_guilds`` guarda solo tokens HMAC(clave, "yyyy/mm/dd_<guild_id>"): sin la clave no se puede
                comprobar si una guild concreta aparece. Al cerrar el dia los tokens se descartan y solo queda el total.
  history.json  historial general: un registro por dia con el total del bot, el de la Activity y su desglose.
  .key          clave HMAC aleatoria (se crea sola; tambien puede venir en la variable TELEMETRY_KEY).
  weekly/       informe semanal (.json + .png), ver ``telemetry_report.py``.

La Activity escribe sus contadores en Upstash (un hash por hora ``t:YYYY-MM-DDTHH``). El bot solo los LEE, una vez al
dia, despues de las 00:00 UTC (24 comandos), con el token de solo lectura.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional

import requests

TELEMETRY_DIR = Path(__file__).resolve().parent.parent / "sys_save" / "telemetry"
STATE_FILE = "state.json"
HISTORY_FILE = "history.json"
KEY_FILE = ".key"

# Lista blanca de metricas del bot. Cualquier otra cosa se cuenta como ``other_cmd`` (nunca con su nombre).
BOT_METRICS = (
    "calendar_cmd", "squad_cmd", "store_cmd", "news_cmd", "feeds_cmd", "follow_cmd", "other_cmd",
    "feed_menu", "feed_page", "feed_readmore",      # botones de los mensajes de feed (MENU / paginas / READ MORE)
    "news_int", "store_int",                        # navegacion dentro de los paneles de /news y /store
)
ACTIVITY_TOOLS = ("squad", "profile", "calendar", "articles")   # = shared/telemetryEvents.js de la Activity

COMMAND_METRIC = {
    "calendar": "calendar_cmd", "squad": "squad_cmd", "store": "store_cmd", "news": "news_cmd",
    "feed": "feeds_cmd",        # /feed setup | clear | view  (GroupCog "feed")
    "follow": "follow_cmd",
}

PENDING_GIVE_UP_DAYS = 3      # si la Activity (Upstash) no responde, se reintenta hasta este numero de dias
MAX_CATCHUP_DAYS = 14         # tope de dias atras que se rellenan tras una parada larga del bot


class ActivityUnavailable(Exception):
    """Upstash esta configurado pero no se pudo leer (red, token, respuesta rara)."""


# ------------------------------------------------------------------ clasificacion (sin guardar nada del contenido)
def metric_for_command(qualified_name: str) -> str:
    root = (qualified_name or "").split()[0] if qualified_name else ""
    return COMMAND_METRIC.get(root, "other_cmd")


def classify_component(custom_id) -> Optional[str]:
    """custom_id de un boton/select -> metrica, o None si no es de telemetria. NUNCA se guarda el custom_id."""
    if not isinstance(custom_id, str):
        return None
    if custom_id.startswith("private_gamenews_"):          # botones de los mensajes de FEED
        tail = custom_id[len("private_gamenews_"):]
        if tail == "menu":
            return "feed_menu"
        if "_index_" in tail:
            return "feed_page"
        return "feed_readmore" if tail.rsplit("_", 1)[-1] == "1" else "feed_page"   # _1 = READ MORE; _0/_2 = flechas
    if custom_id.startswith("gamenews_"):
        return "news_int"
    if custom_id.startswith("store_"):
        return "store_int"
    return None


# ------------------------------------------------------------------ utilidades de archivo
def _atomic_write(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _load_json(path: Path, default):
    """Lee un JSON; si esta corrupto lo aparta como ``.corrupt`` (no se pierde) y devuelve el valor por defecto."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except (json.JSONDecodeError, OSError):
        try:
            os.replace(path, path.with_suffix(path.suffix + ".corrupt"))
        except OSError:
            pass
        return default


def _zeros(names) -> Dict[str, int]:
    return {name: 0 for name in names}


def _day(value: datetime) -> str:
    return value.strftime("%Y-%m-%d")


# ------------------------------------------------------------------ lectura de la Activity (Upstash, solo lectura)
def aggregate_hashes(results) -> Dict[str, int]:
    """Suma varios HGETALL del REST de Upstash (lista plana [campo, valor, ...] u objeto) por herramienta."""
    totals = _zeros(ACTIVITY_TOOLS)
    for item in results:
        if isinstance(item, dict) and item.get("error"):
            raise ActivityUnavailable(str(item["error"])[:120])
        raw = item.get("result") if isinstance(item, dict) else item
        pairs = []
        if isinstance(raw, list):
            pairs = [(raw[i], raw[i + 1]) for i in range(0, len(raw) - 1, 2)]
        elif isinstance(raw, dict):
            pairs = list(raw.items())
        for field, value in pairs:
            if field in totals:
                try:
                    totals[field] += int(value)
                except (TypeError, ValueError):
                    pass
    return totals


class UpstashReader:
    """Lee los contadores de la Activity de un dia (24 claves horarias, un unico POST /pipeline)."""

    def __init__(self, url: Optional[str] = None, token: Optional[str] = None):
        self.url = (url or os.getenv("UPSTASH_REDIS_REST_URL") or "").rstrip("/")
        self.token = (token or os.getenv("UPSTASH_REDIS_REST_READONLY_TOKEN")
                      or os.getenv("UPSTASH_REDIS_REST_TOKEN") or "")

    @property
    def configured(self) -> bool:
        return bool(self.url and self.token)

    def day(self, day: str) -> Dict[str, int]:
        keys = [f"t:{day}T{hour:02d}" for hour in range(24)]
        try:
            reply = requests.post(
                f"{self.url}/pipeline",
                json=[["HGETALL", key] for key in keys],
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=15,
            )
        except requests.RequestException as err:
            raise ActivityUnavailable(f"network: {type(err).__name__}") from err
        if not reply.ok:
            raise ActivityUnavailable(f"HTTP {reply.status_code}")
        try:
            data = reply.json()
        except ValueError as err:
            raise ActivityUnavailable("invalid JSON") from err
        if not isinstance(data, list) or len(data) != len(keys):
            raise ActivityUnavailable("unexpected pipeline reply")
        return aggregate_hashes(data)


# ------------------------------------------------------------------ nucleo
class Telemetry:
    def __init__(self, directory: Optional[Path] = None, clock: Optional[Callable[[], datetime]] = None):
        self.dir = Path(directory) if directory else TELEMETRY_DIR
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = threading.RLock()
        self._key = self._load_key()
        state = _load_json(self.dir / STATE_FILE, {})
        self._date: str = state.get("date") or _day(self._clock())
        self._guilds = set(state.get("unique_guilds") or [])
        self._interactions: Dict[str, int] = _zeros(BOT_METRICS)
        for name, value in (state.get("interactions") or {}).items():
            if name in self._interactions and isinstance(value, int):
                self._interactions[name] = value
        self._temp: Dict[str, dict] = dict(state.get("_temp") or {})
        self._dirty = False
        self.rollover()

    # -------- clave y tokens
    def _load_key(self) -> bytes:
        env = os.getenv("TELEMETRY_KEY")
        if env:
            return env.encode("utf-8")
        path = self.dir / KEY_FILE
        try:
            return path.read_text(encoding="utf-8").strip().encode("utf-8")
        except FileNotFoundError:
            self.dir.mkdir(parents=True, exist_ok=True)
            key = secrets.token_hex(32)
            path.write_text(key, encoding="utf-8")
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            return key.encode("utf-8")

    def guild_token(self, guild_id: int, day: str) -> str:
        """HMAC(clave, "yyyy/mm/dd_<guild_id>"): estable durante el dia, distinto cada dia, no reversible sin la clave."""
        message = f"{day.replace('-', '/')}_{guild_id}".encode("utf-8")
        return hmac.new(self._key, message, hashlib.sha256).hexdigest()[:32]

    # -------- registro
    def record(self, metric: str, guild_id: Optional[int] = None) -> None:
        with self._lock:
            self._rollover_locked()
            if metric not in self._interactions:
                metric = "other_cmd"
            self._interactions[metric] += 1
            if guild_id:
                self._guilds.add(self.guild_token(int(guild_id), self._date))
            self._dirty = True

    def rollover(self) -> bool:
        with self._lock:
            return self._rollover_locked()

    def _rollover_locked(self) -> bool:
        today = _day(self._clock())
        if today == self._date:
            return False
        closed = {"unique_guilds": len(self._guilds), "interactions": dict(self._interactions)}
        previous = self._temp.get(self._date)
        if previous:                                   # el dia ya estaba cerrado (reinicio raro): se suma, no se pisa
            closed["interactions"] = {k: closed["interactions"].get(k, 0) + previous["interactions"].get(k, 0)
                                      for k in set(closed["interactions"]) | set(previous["interactions"])}
            closed["unique_guilds"] = max(closed["unique_guilds"], int(previous.get("unique_guilds", 0)))
        self._temp[self._date] = closed
        self._date = today
        self._guilds = set()
        self._interactions = _zeros(BOT_METRICS)
        self._dirty = True
        return True

    # -------- persistencia
    def save(self, force: bool = False) -> bool:
        with self._lock:
            if not (self._dirty or force):
                return False
            payload = {
                "version": 1,
                "date": self._date,
                "unique_guilds": sorted(self._guilds),
                "interactions": dict(self._interactions),
                "_temp": self._temp,
            }
            self._dirty = False
        try:
            _atomic_write(self.dir / STATE_FILE, payload)
        except OSError:
            with self._lock:
                self._dirty = True
            raise
        return True

    def history(self) -> dict:
        return _load_json(self.dir / HISTORY_FILE, {"version": 1, "last_processed": None, "days": {}})

    # -------- procesado diario
    def needs_processing(self) -> bool:
        with self._lock:
            self._rollover_locked()
            if self._temp:
                return True
        last = self.history().get("last_processed")
        return bool(last) and last < _day(self._clock() - timedelta(days=1))

    def process_pending(self, fetch_activity: Callable[[str], Optional[Dict[str, int]]]) -> List[dict]:
        """Cierra los dias pendientes: une lo del bot (``_temp``) con lo de la Activity y lo guarda en el historial.

        ``fetch_activity(dia)`` devuelve {herramienta: total}, ``None`` si la Activity no esta configurada, o lanza
        ``ActivityUnavailable``: entonces el dia queda pendiente y se reintenta, hasta ``PENDING_GIVE_UP_DAYS`` dias.
        Devuelve una lista de {"date", "entry", "activity": "ok"|"off"|"gave_up"|"retry"}.
        """
        with self._lock:
            self._rollover_locked()
            now = self._clock()
            yesterday = _day(now - timedelta(days=1))
            history = self.history()
            last = history.get("last_processed")
            wanted = set(self._temp)
            if last:
                cursor = date.fromisoformat(last) + timedelta(days=1)
                floor = (now - timedelta(days=MAX_CATCHUP_DAYS)).date()
                while cursor.isoformat() <= yesterday:
                    if cursor >= floor:
                        wanted.add(cursor.isoformat())
                    cursor += timedelta(days=1)
            results: List[dict] = []
            for day in sorted(wanted):
                if day > yesterday:
                    continue
                bot = self._temp.get(day) or {"unique_guilds": 0, "interactions": _zeros(BOT_METRICS)}
                try:
                    activity = fetch_activity(day)
                    state = "off" if activity is None else "ok"
                except ActivityUnavailable:
                    age = (now.date() - date.fromisoformat(day)).days
                    if age <= PENDING_GIVE_UP_DAYS:
                        results.append({"date": day, "entry": None, "activity": "retry"})
                        continue
                    activity, state = None, "gave_up"
                entry = make_entry(bot, activity, missing_activity=(state == "gave_up"))
                history.setdefault("days", {})[day] = entry
                history["last_processed"] = max(history.get("last_processed") or day, day)
                self._temp.pop(day, None)
                self._dirty = True
                results.append({"date": day, "entry": entry, "activity": state})
            if any(item["entry"] for item in results):
                _atomic_write(self.dir / HISTORY_FILE, history)
        self.save()
        return results


def make_entry(bot: dict, activity: Optional[Dict[str, int]], missing_activity: bool = False) -> dict:
    bot_interactions = {name: int(bot.get("interactions", {}).get(name, 0)) for name in BOT_METRICS}
    bot_total = sum(bot_interactions.values())
    entry = {
        "bot": {"unique_guilds": int(bot.get("unique_guilds", 0)), "interactions": bot_interactions, "total": bot_total},
        "activity": None,
        "total": bot_total,
    }
    if activity is not None:
        tools = {name: int(activity.get(name, 0)) for name in ACTIVITY_TOOLS}
        entry["activity"] = {"interactions": tools, "total": sum(tools.values())}
        entry["total"] += entry["activity"]["total"]
    if missing_activity:
        entry["activity_missing"] = True
    return entry


def format_daily_report(day: str, entry: dict) -> List[str]:
    """Lineas del log de telemetria: uso total de TODOS los servicios de ese dia (UTC)."""
    bot, act = entry["bot"], entry.get("activity")
    head = f"[TELEMETRY]: {day} (UTC) total={entry['total']} bot={bot['total']} " \
           f"activity={act['total'] if act else 'n/a'} unique_guilds={bot['unique_guilds']}"
    lines = [head]
    used = {k: v for k, v in bot["interactions"].items() if v}
    lines.append("[TELEMETRY]:   bot      " + (", ".join(f"{k}={v}" for k, v in sorted(used.items(), key=lambda i: -i[1])) or "(no activity)"))
    if act:
        used = {k: v for k, v in act["interactions"].items() if v}
        lines.append("[TELEMETRY]:   activity " + (", ".join(f"{k}={v}" for k, v in sorted(used.items(), key=lambda i: -i[1])) or "(no activity)"))
    else:
        lines.append("[TELEMETRY]:   activity (not available: Upstash not configured or unreachable)")
    return lines


_instance: Optional[Telemetry] = None


def get_telemetry() -> Telemetry:
    """UNA sola instancia por proceso."""
    global _instance
    if _instance is None:
        _instance = Telemetry()
    return _instance
