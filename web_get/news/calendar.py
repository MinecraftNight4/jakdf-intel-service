"""
Calendario de eventos: news.json  →  sys_save/http/date.json

Se escribe justo después de leer las noticias (igual que los metadatos de
service/gacha) para que los cogs solo lean un JSON ya masticado.

    {
      "calendar": [
        {
          "article_uuid": "1004410",    # UUID de la noticia
          "article_type": 6,            # ID interno (ver EVENT_*; -1 = sin categoría)
          "article_name": "…",          # nombre limpio
          "start_date": 1796353200,     # inicio aproximado (-1 = desconocido)
          "expire_date": 1796842799,    # cuándo se retira (-1 = sin fecha)
          "extra_date": [1796353200],   # fechas extra útiles para ese modo de juego
          "extra_text": "ARMORED α, WOLF β"   # texto extra útil para ese evento ("" si no hay)
        }
      ],
      "sorting": [2, 0, 1]              # índices de "calendar": primero lo que termina antes
    }

Qué guarda cada tipo en expire_date / extra_date (sale de las reglas que antes
vivían en cmd_app/calendar/item_events.py; "hvN" = N-ésima fecha del artículo,
o la mayor si no hay tantas):

    1  RAID BATTLE (activa)        expire = mayor             extra = []
    2  RAID BATTLE ([UPDATED])     expire = mayor             extra = [hv1]   (inicio de recompensas)
    3  KAIJU RUSH                  expire = hv2               extra = todas las fechas ordenadas (aperturas)
    4  DEFENSE FRONTLINE           expire = hv2               extra = []
    5  TOTAL WAR                   expire = hv3               extra = [hv2]   (fin de juego)
    6  SPECIAL EVENT / MINI        expire = hv3               extra = [hv2]
    7  MOP-UP                      expire = hv1               extra = []
    8  BATTLE AREA (LIMITED)       expire = hv2               extra = []
    9  MAIN STORY                  expire = hv2               extra = []
    10 TRAINING                    expire = hv2               extra = []
    11 LARGE CONQUEST              expire = hv2               extra = []
    12 DIMENSIONAL SWARM DISASTER  expire = mayor             extra = []
    -1 cualquier otro              expire = mayor             extra = []
"""
import json
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from logger import log

DATE_FILE = "sys_save/http/date.json"

EVENT_OTHER = -1
EVENT_RAID_ALIVE = 1
EVENT_RAID_DEAD = 2
EVENT_KAIJU_RUSH = 3
EVENT_DEFENSE_FRONTLINE = 4
EVENT_TOTAL_WAR = 5
EVENT_SPECIAL = 6
EVENT_MOP_UP = 7
EVENT_BATTLE_AREA_LIMITED = 8
EVENT_MAIN_STORY = 9
EVENT_TRAINING = 10
EVENT_LARGE_CONQUEST = 11
EVENT_SWARM_DISASTER = 12

# Texto que sobra en los títulos (se borra sobre el resultado de la anterior).
_EVENT_NOISE = (r"\[UPDATED\]\s*", r"\s*NOW AVAILABLE!", r"TRAINING:\s*")

# Texto que sobra en los títulos de gacha (el orden importa).
GACHA_NAME_NOISE = (
    "PAID-ONLY ★5 ",
    "PAID-ONLY ",
    "[LIMITED] ",
    " PICKUP",
    " GACHA",
    " RERUN",
    " NOW AVAILABLE!",
    "ANNIVERSARY ",
    " EVENT",
)


def clean_gacha_name(name: str) -> str:
    for noise in GACHA_NAME_NOISE:
        name = name.replace(noise, "")
    return name.strip()


def clean_event_name(name: str) -> str:
    for pattern in _EVENT_NOISE:
        name = re.sub(pattern, "", name, flags=re.IGNORECASE)
    return name.strip()


def classify_event(name_upper: str) -> int:
    """ID interno según el título (mismo orden de prioridad que antes)."""
    if "RAID BATTLE" in name_upper:
        return EVENT_RAID_DEAD if name_upper.startswith("[UPDATED]") else EVENT_RAID_ALIVE
    if "KAIJU RUSH" in name_upper:
        return EVENT_KAIJU_RUSH
    if "DEFENSE FRONTLINE" in name_upper:
        return EVENT_DEFENSE_FRONTLINE
    if "TOTAL WAR" in name_upper:
        return EVENT_TOTAL_WAR
    if "SPECIAL EVENT" in name_upper:          # incluye "MINI SPECIAL EVENT"
        return EVENT_SPECIAL
    if "MOP-UP" in name_upper:
        return EVENT_MOP_UP
    if "BATTLE AREA (LIMITED)" in name_upper:
        return EVENT_BATTLE_AREA_LIMITED
    if "MAIN STORY" in name_upper:
        return EVENT_MAIN_STORY
    if "TRAINING:" in name_upper:
        return EVENT_TRAINING
    if "LARGE CONQUEST:" in name_upper:
        return EVENT_LARGE_CONQUEST
    if "DIMENSIONAL SWARM DISASTER" in name_upper:
        return EVENT_SWARM_DISASTER
    return EVENT_OTHER


def _dates_for(kind: int, unix: List[int]) -> Tuple[int, List[int]]:
    """(expire_date, extra_date) de un evento."""
    if not unix:
        return -1, []
    top = max(unix)
    hv1 = unix[0]
    hv2 = unix[1] if len(unix) > 1 else top
    hv3 = unix[2] if len(unix) > 2 else top

    if kind == EVENT_RAID_DEAD:
        return top, [hv1]
    if kind == EVENT_KAIJU_RUSH:
        return hv2, sorted(unix)
    if kind in (EVENT_TOTAL_WAR, EVENT_SPECIAL):
        return hv3, [hv2]
    if kind == EVENT_MOP_UP:
        return hv1, []
    if kind in (EVENT_DEFENSE_FRONTLINE, EVENT_BATTLE_AREA_LIMITED, EVENT_MAIN_STORY,
                EVENT_TRAINING, EVENT_LARGE_CONQUEST):
        return hv2, []
    return top, []          # raid activa, swarm disaster y cualquier otro


_UNIPART_TYPES = ("armored", "caudata", "fungal", "wyvern", "wolf", "paraves", "plant", "mole", "lizard", "bovine", "spider", "ant")
_UNIPART_GRADES = ("α", "β")


def unipart_list(art: dict) -> str:
    """Uniparts activas que nombra una noticia (MOP-UP): ``"ARMORED α, WOLF β"``; "" si no menciona ninguna."""
    items = art.get("article_item") or []
    text = "".join(str(x) for x in items).lower() if isinstance(items, list) else ""
    found = []
    for kind in _UNIPART_TYPES:
        for grade in _UNIPART_GRADES:
            if f"[{kind}-type unipart {grade}]" in text or f"[{kind}-type kaiju {grade}]" in text:
                found.append(f"{kind.upper()} {grade}")
    return ", ".join(found)


def extra_text_for(kind: int, art: dict) -> str:
    """Texto extra del evento. Hoy: las uniparts del MOP-UP."""
    return unipart_list(art) if kind == EVENT_MOP_UP else ""


def build_calendar(news: Dict[str, dict], now: Optional[int] = None) -> Dict[str, Any]:
    """Arma {"calendar": [...], "sorting": [...]} con los eventos que siguen vigentes."""
    now = int(now if now is not None else time.time())
    calendar: List[dict] = []

    for art in news.values():
        if (art.get("article_type") or "").lower() != "event":
            continue
        unix = [int(u) for u in (art.get("article_unix") or []) if isinstance(u, (int, float))]
        if unix and max(unix) <= now:
            continue            # ya terminó

        name = (art.get("article_name") or "").upper()
        kind = classify_event(name)
        expire, extra = _dates_for(kind, unix)
        calendar.append({
            "article_uuid": str(art.get("article_uuid") or ""),
            "article_type": kind,
            "article_name": clean_event_name(name),
            "start_date": min(unix) if len(unix) > 1 else -1,   # inicio aproximado (-1 = desconocido)
            "expire_date": expire,
            "extra_date": extra,
            "extra_text": extra_text_for(kind, art),
        })

    # Lo que termina antes, primero; lo que no tiene fecha (-1), al final.
    order = sorted(range(len(calendar)),
                   key=lambda i: (calendar[i]["expire_date"] == -1, calendar[i]["expire_date"]))
    return {"calendar": calendar, "sorting": order}


def write_calendar(news: Dict[str, dict], path: str = DATE_FILE) -> bool:
    """Escribe date.json. Si no hay noticias (lectura fallida) no pisa el archivo anterior."""
    if not news:
        log("CALENDAR: no news read; date.json left untouched.", "news", level="WARN", show=False)
        return False
    try:
        data = build_calendar(news)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=4)
        os.replace(tmp, path)
        log(f"DATABASE: [x{len(data['calendar'])} events] SUCCESS!", "news", show=False)
        return True
    except Exception as e:
        log(f"DATABASE: [calendar] FAILURE! | {e}", "news", level="CRIT", show=False)
        return False
