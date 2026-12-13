# cmd_app/calendar/helpers.py
import json
import os
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from calendar import monthrange
from typing import Dict, Any, List, Optional, Tuple

JST = ZoneInfo("Asia/Tokyo")
UTC = timezone.utc

NEWS_FILE = "sys_save/http/news.json"
XCOM_FILE = "sys_save/http/xcom.json"
RMAP_FILE = "sys_save/http/rmap.json"
PUBLIC_COOLDOWN = 60


def fetchjson(path: str, default=None):
    if default is None:
        default = {}
    if not os.path.exists(path):
        return default.copy() if isinstance(default, dict) else default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default.copy() if isinstance(default, dict) else default



def now_as_jst() -> datetime:
    return datetime.now(JST)

def now_as_unix() -> int:
    return int(time.time())

def date_2_unix(dt: datetime) -> int:
    return int(dt.astimezone(UTC).timestamp())



def generate_as_unix_day(h: int = 0, m: int = 0, s: int = 0) -> int:
    n = now_as_jst()
    target = n.replace(hour=h, minute=m, second=s, microsecond=0)
    if target <= n:
        target += timedelta(days=1)
    return date_2_unix(target)

def generate_as_unix_week(weekday: int = 7, h: int = 0, m: int = 0, s: int = 0) -> int:
    n = now_as_jst()
    target_weekday = (weekday - 1) % 7
    days_ahead = (target_weekday - n.weekday()) % 7
    target = (n + timedelta(days=days_ahead)).replace(hour=h, minute=m, second=s, microsecond=0)
    if target <= n:
        target += timedelta(weeks=1)
    return date_2_unix(target)

def generate_as_unix_month(h: int = 0, m: int = 0, s: int = 0) -> int:
    n = now_as_jst()
    last_day = monthrange(n.year, n.month)[1]
    target = n.replace(day=last_day, hour=h, minute=m, second=s, microsecond=0)
    if target <= n:
        if n.month == 12:
            next_year, next_month = n.year + 1, 1
        else:
            next_year, next_month = n.year, n.month + 1
        last_day = monthrange(next_year, next_month)[1]
        target = datetime(next_year, next_month, last_day, h, m, s, tzinfo=JST)
    return date_2_unix(target)



def format_time_view(ts: int, relative: bool = False, style: str = "f") -> str:
    if relative:
        return f"<t:{ts}:R>"
    return f"<t:{ts}:{style}>"

def format_text_view(ts: int, pass_txt: str, ends_txt: str = "") -> str:
    now = now_as_unix()
    txt = ends_txt if ts < now else pass_txt
    return txt.replace("{time}", str(ts))

def format_full_text(art: dict) -> str:
    parts = []
    items = art.get("article_item") or []
    if isinstance(items, list):
        parts.extend(str(x) for x in items)
    return "".join(parts).lower()



def _roadmap_end(rmap_entry: dict, xcom_entry: Optional[dict]) -> Optional[int]:
    """``ends_at`` del roadmap (rmap.json); si falta, el mayor unix listado, y como último recurso el de xcom.json."""
    ends = (rmap_entry or {}).get("ends_at")
    if ends:
        return int(ends)
    stamps = []
    for item in (rmap_entry or {}).get("listed") or []:
        try:
            stamps.append(int(item.get("timestamp") or 0))
        except (TypeError, ValueError, AttributeError):
            continue
    if stamps:
        return max(stamps)
    ends = (xcom_entry or {}).get("ends_at")
    return int(ends) if ends else None


def current_roadmap() -> Optional[dict]:
    """
    El roadmap vigente: de los que todavía no terminaron, el que TERMINA ANTES
    (``ends_at`` más bajo). Así el calendario actual se mantiene hasta que
    acaba y recién entonces pasa al siguiente. Los que aún no se transcribieron
    (sin ``ends_at``) solo se usan si no hay ninguno transcrito.
    Devuelve {"id", "preview", "format"} o None si no hay ninguno.
    """
    now = now_as_unix()
    xcom = fetchjson(XCOM_FILE, {})
    rmap = fetchjson(RMAP_FILE, {})

    posts: Dict[str, dict] = {}
    for account in xcom.values():
        if not isinstance(account, dict):      # claves setup_* (setup_tracker es una lista)
            continue
        for rid, entry in (account.get("roadmap") or {}).items():
            posts[str(rid)] = entry
    for rid in rmap:
        posts.setdefault(str(rid), {})

    best_key, best = None, None
    for rid, entry in posts.items():
        done = rmap.get(rid) or {}
        end = _roadmap_end(done, entry)
        if end is not None and end <= now:
            continue                                    # ya terminó
        preview = done.get("display") or entry.get("preview")
        if not preview:
            continue
        posted = int(entry.get("post_at") or 0)
        # Menor ends_at primero; sin transcribir al final; a igualdad, el más nuevo.
        order = (end is None, end or 0, -posted, -(int(rid) if rid.isdigit() else 0))
        if best_key is None or order < best_key:
            best_key = order
            best = {"id": rid, "preview": preview, "format": done.get("format") or {}}
    return best


def calendar_unix_list(limit: int = 3) -> List[Tuple[int, str]]:
    roadmap = current_roadmap()
    if not roadmap:
        return []
    candidates = []
    for ts_str, text in roadmap["format"].items():
        try:
            ts = int(ts_str)
        except ValueError:
            continue
        if ts > now_as_unix():
            candidates.append((ts, text))
    candidates.sort(key=lambda x: x[0])
    return candidates[:limit]

def calendar_rmap_view() -> Optional[str]:
    roadmap = current_roadmap()
    return roadmap["preview"] if roadmap else None



def get_active_service_notice() -> Optional[dict]:
    """Devuelve la noticia maintenance/update más reciente si tiene una ventana activa en metadata."""
    news = fetchjson(NEWS_FILE, {})
    now = now_as_unix()
    candidate_data = None
    candidate_time = 0

    for art in news.values():
        if art.get("article_type") in ("update", "maintenance"):
            art_time = art.get("article_time", 0)
            if art_time > candidate_time:
                candidate_time = art_time
                candidate_data = art

    if not candidate_data:
        return None

    meta = candidate_data.get("metadata") or {}
    time_down = meta.get("time_down")
    time_back = meta.get("time_back")
    time_post = meta.get("time_post")

    if time_back and int(time_back) > now:
        return candidate_data
    if time_post and int(time_post) > now:
        return candidate_data
    return None


def status_show_display() -> bool:
    return get_active_service_notice() is not None

