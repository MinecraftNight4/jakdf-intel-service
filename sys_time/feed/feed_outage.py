"""
Caida y recuperacion del servicio del juego.

Los scrapers (web_get/outage.py) dicen si vieron el juego caido: la web de noticias con un 503 o la tienda en
mantenimiento. Aqui se convierte eso en UN dato persistente, ``game_offline`` (unix de la deteccion) dentro de
sys_save/feed/system_data.json, y en un aviso a los feeds ``feed_game_service`` y ``feed_game_general``:

    cae el servicio y ``game_offline`` NO existe  -> se escribe (SOLO esta vez) y se envia OFFLINE MESSAGE
    cae y ya existe                               -> no se hace nada (nunca se sobreescribe ni se repite el aviso)
    vuelve y ``game_offline`` existe              -> se borra y se envia SERVICE RESTORED
    vuelve y no existe                            -> nada

"Vuelve" = en este ciclo NINGUNA fuente esta caida y TODAS leyeron bien. Si una fuente fallo por otro motivo
(red, timeout...) no se da por restaurado: se espera a una lectura limpia.

``publish_latest`` copia el mismo valor a last.json (y lo incluye en su checksum), asi la Activity lo ve.
Se escribe/borra ANTES de enviar: si el bot cae a mitad, el aviso se pierde pero nunca se duplica ni se corrompe el dato.
"""
import json
import os
import time
from typing import Dict, List, Optional, Tuple

import discord

from logger import log
from web_get import outage

from . import __setup as feed_setup
from .__feed import DATA_FILE, Message, deliver, save_json

KEY = "game_offline"
NAMESPACES = ("feed_game_service", "feed_game_general")
TAG = "OUTAGE"

COLOUR_OFFLINE = 0xFCD703      # el mismo amarillo que toma el fondo de la Activity
COLOUR_RESTORED = 0x43A047


# -------------------------------------------------
# system_data.json (clave game_offline)
# -------------------------------------------------
def _read_all() -> Optional[dict]:
    """Todo el archivo, {} si no existe, None si existe pero no se puede leer (NO se debe reescribir encima)."""
    if not os.path.exists(DATA_FILE):
        return {}
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _valid(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def read_game_offline() -> int:
    """Unix de la deteccion, 0 si el servicio no esta marcado como caido."""
    return _valid((_read_all() or {}).get(KEY))


def write_once(ts: int) -> bool:
    """Escribe ``game_offline`` solo si no existia. True si lo escribio."""
    data = _read_all()
    if data is None:
        log(f"[FEED - {TAG}]: system_data.json unreadable; game_offline NOT written", "feed", level="CRIT", show=False)
        return False
    if _valid(data.get(KEY)):
        return False
    data[KEY] = int(ts)
    save_json(DATA_FILE, data)
    return True


def clear() -> bool:
    data = _read_all()
    if not data or KEY not in data:
        return False
    data.pop(KEY, None)
    save_json(DATA_FILE, data)
    return True


# -------------------------------------------------
# DECISION (pura: sin disco ni red)
# -------------------------------------------------
def decide(snapshot: Dict[str, dict], current: int) -> Optional[Tuple[str, int, List[str]]]:
    """('down', unix, fuentes_caidas) | ('up', 0, []) | None."""
    down = {name: info for name, info in snapshot.items() if info.get("state") == outage.OFFLINE}
    if down:
        if current:
            return None
        return "down", min(info["since"] for info in down.values()), sorted(down)
    clean = all(snapshot.get(name, {}).get("state") == outage.OK for name in outage.SOURCES)
    if current and clean:
        return "up", 0, []
    return None


# -------------------------------------------------
# EMBEDS
# -------------------------------------------------
SOURCE_LABEL = {"news": "News site (HTTP 503)", "store": "Web store (maintenance)"}


def duration_text(seconds: int) -> str:
    seconds = max(0, int(seconds))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    parts = [f"{days}d" if days else "", f"{hours}h" if hours else "", f"{minutes}m" if minutes or not (days or hours) else ""]
    return " ".join(p for p in parts if p)


def offline_embed(ts: int, sources: List[str]) -> discord.Embed:
    embed = discord.Embed(
        title="# 🖥️ __A KAIJU ATE THE SERVER AGAIN!?__ 🚫",
        description=(
            "We have detected a disconnection from the “Kaiju No. 8 The Game” services on our end, which may be due to maintenance...\n"
            "\n"
            "## SERVICE REPORT\n"
            f"**Detected:** <t:{ts}:f> (<t:{ts}:R>)\n"
            f"**Source:** {', '.join(SOURCE_LABEL.get(s, s) for s in sources)}\n"
            "\n"
            "## OFFICAL LINKS\n"
            "> 🔴 [`YouTube - Feed`](https://www.youtube.com/@kj8-thegame-en/posts)\n"
            "> ⚫ [`Twitter/X - Posts`](https://x.com/kj8_thegame_en)\n"
            "> 🔵 [`Facebook - Articles`](https://www.facebook.com/kaijuno8.thegame.en)"
        ),
        colour=COLOUR_OFFLINE,
    )
    embed.set_footer(text="#jakdf_intel-service_offline")
    return embed


def restored_embed(ts: int, now: int) -> discord.Embed:
    embed = discord.Embed(
        title="# 🖥️ __SOMEONE HAVE THE NUMBER OF MONSTER SWEEPER?__ ✅",
        description=(
            "Check your platform's store for updates or to see if you have any pending data updates in-game.\n\n"
            f"**Downtime:** <t:{ts}:f> (<t:{ts}:R>)\n"
            f"**Restoration:** <t:{now}:f> (<t:{now}:R>)"
        ),
        colour=COLOUR_RESTORED,
    )
    embed.set_footer(text="#jakdf_intel-service_online")
    return embed


def _targets() -> Dict[str, dict]:
    """Canales de los dos feeds sin repetir (un canal suscrito a ambos recibe un solo aviso)."""
    merged: Dict[str, dict] = {}
    for namespace in NAMESPACES:
        merged.update(feed_setup.targets(namespace))
    return merged


# -------------------------------------------------
# CICLO
# -------------------------------------------------
async def process_outage(bot, now: Optional[int] = None) -> Optional[str]:
    """Primera cosa de la fase de feeds. Devuelve 'down', 'up' o None."""
    now = int(now if now is not None else time.time())
    snapshot = outage.snapshot()
    action = decide(snapshot, read_game_offline())
    if action is None:
        return None
    kind, ts, sources = action

    if kind == "down":
        if not write_once(ts):
            return None
        embed = offline_embed(ts, sources)
        label = "OFFLINE MESSAGE"
    else:
        ts = read_game_offline()
        clear()
        embed = restored_embed(ts, now)
        label = "SERVICE RESTORED"

    log(f"[FEED - {TAG}]: {label} | game_offline={ts if kind == 'down' else 'cleared'}", "feed", show=False)
    targets = _targets()
    if targets:
        message = Message(uid=f"{KEY}_{kind}_{ts}", label=label, make=lambda: {"embed": embed})
        sent = await deliver(bot, TAG, targets, [message])
        log(f"[FEED - {TAG}]: [SENT: {sent}/{len(targets)}]", "feed", show=False)
    return kind
