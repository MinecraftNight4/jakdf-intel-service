# cmd_app/squad/image.py
"""Imagen de /squad share con Typst: Python manda datos, ``share_template.typ`` decide como se ve.

Requiere ``pip install typst``. Los iconos de los personajes NO se guardan en el bot: se descargan de
``ICON_URL`` (repo de respaldo en jsDelivr) a una carpeta temporal que se borra al terminar la imagen.
Archivos locales que lee:
  ``web_app/icon/duo.png``                     icono entre 1-2 y 3-4 de cada fila
  ``web_app/icon/and.png``                     icono entre 2-3 de cada fila
  ``web_app/prefix_colors.json``               color del prefijo segun elemento/tipo de dano (lo lee tambien la Activity)
Fuente de todo el texto (titulo en negrita): Roboto Mono, ``web_app/roboto-mono-variable.ttf``.
"""
import colorsys
import hashlib
import json
import os
import shutil
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from typing import Dict, Iterable, List, Optional

import requests

from web_app import manifest
from .codec import Build
from .render import EMPTY_NAME

TEMPLATE = os.path.join(os.path.dirname(__file__), "share_template.typ")
SEP_DIR = "web_app/icon"
COLORS_FILE = "web_app/prefix_colors.json"
FONT_FAMILY = "Roboto Mono"
FONT_FILE = "web_app/roboto-mono-variable.ttf"
ICON_URL = manifest.CDN + "/asset/character/{uuid}.png"
ICON_TTL = 3600                 # segundos que se recuerda un icono ya descargado (solo en memoria)
TMP_ROOT = "sys_save"           # dentro de la raiz del proyecto: Typst solo lee archivos de ahi
PPI = 144                       # 2x: nitido al verse en Discord


def _rooted(path: str) -> Optional[str]:
    """Ruta relativa a la raiz del proyecto con ``/`` inicial (como la quiere Typst), o None si no existe."""
    return "/" + os.path.relpath(path).replace(os.sep, "/") if os.path.isfile(path) else None


_icon_cache: Dict[int, tuple] = {}      # uuid -> (momento, bytes)


def _download_icon(uuid: int) -> Optional[bytes]:
    hit = _icon_cache.get(uuid)
    if hit and time.time() - hit[0] < ICON_TTL:
        return hit[1]
    try:
        reply = requests.get(ICON_URL.format(uuid=uuid), timeout=10)
        if reply.status_code != 200 or not reply.content:
            return None
        _icon_cache[uuid] = (time.time(), reply.content)
        return reply.content
    except requests.RequestException:
        return None


def fetch_icons(uuids: Iterable[int], folder: str) -> Dict[int, str]:
    """Descarga los iconos a ``folder`` y devuelve {uuid: ruta estilo Typst}. Los que fallan no aparecen."""
    wanted = sorted({u for u in uuids if u})
    found: Dict[int, str] = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        for uuid, blob in zip(wanted, pool.map(_download_icon, wanted)):
            if not blob:
                continue
            path = os.path.join(folder, f"{uuid}.png")
            with open(path, "wb") as fh:
                fh.write(blob)
            rooted = _rooted(path)
            if rooted:
                found[uuid] = rooted
    return found


_DEFAULT_COLORS = {
    "water": "#73716b", "lightning": "#cdb800", "wind": "#42932c", "ice": "#29a4cd",
    "fire": "#a52131", "pierce": "#5d8299", "blunt": "#8c5921", "slash": "#73716b",
}
_colors = {"mtime": None, "table": dict(_DEFAULT_COLORS)}


def damage_colors() -> Dict[str, str]:
    """Color por elemento / tipo de dano (``web_app/prefix_colors.json``, clave ``damage_colors``). Se vuelve a leer
    solo si el archivo cambia; sin archivo, o a medio editar, se usa la ultima tabla buena (o la de por defecto)."""
    try:
        mtime = os.path.getmtime(COLORS_FILE)
        if mtime != _colors["mtime"]:
            with open(COLORS_FILE, encoding="utf-8") as fh:
                custom = (json.load(fh) or {}).get("damage_colors") or {}
            table = dict(_DEFAULT_COLORS)
            table.update({str(k).strip().lower(): str(v).strip() for k, v in custom.items() if str(v).strip()})
            _colors.update(mtime=mtime, table=table)
    except (OSError, ValueError, AttributeError):
        pass
    return _colors["table"]


def char_color(char: dict, fallback: str) -> str:
    """Color del PRIMER ``element`` del personaje con color; si no tiene, el primer ``damage_type``; si no, ``fallback``."""
    table = damage_colors()
    for kind in list(char.get("element") or []) + list(char.get("damage_type") or []):
        color = table.get(str(kind).strip().lower())
        if color:
            return color
    return fallback


@lru_cache(maxsize=256)
def prefix_color(prefix: str) -> str:
    """Color del prefijo, siempre el mismo para el mismo texto (hash). Claro, para leerse sobre gris oscuro."""
    digest = hashlib.md5(prefix.strip().lower().encode("utf-8")).hexdigest()
    hue = int(digest[0:4], 16) % 360
    sat = 0.55 + (int(digest[4:6], 16) % 30) / 100.0
    light = 0.64 + (int(digest[6:8], 16) % 14) / 100.0
    r, g, b = (int(c * 255) for c in colorsys.hls_to_rgb(hue / 360.0, light, sat))
    return f"#{r:02x}{g:02x}{b:02x}"


def _cell(slot: int, uuid: int, by_uuid: Dict[int, dict], icons: Dict[int, str]) -> dict:
    char = by_uuid.get(uuid) if uuid else None
    if char:
        return {"slot": slot, "image": icons.get(uuid), "prefix": char["prev_name"], "name": char["full_name"],
                "color": char_color(char, prefix_color(char["prev_name"]))}
    return {"slot": slot, "image": None, "prefix": "", "name": EMPTY_NAME if not uuid else f"Unknown #{uuid}",
            "color": "#ffffff"}


def build_data(build: Build, by_uuid: Dict[int, dict], creator: str, account: Optional[str],
               icons: Optional[Dict[int, str]] = None) -> dict:
    """Lo unico que ve la plantilla. ``creator``/``account``: nombres de usuario (sin ``@``). ``icons``: ver fetch_icons."""
    icons = icons or {}
    title = f"BUILD MADE BY @{creator}"
    if build.account_id:
        title += f" - @{account or build.account_id} ACCOUNT"
    cells: List[dict] = [_cell(i + 1, u, by_uuid, icons) for i, u in enumerate(build.slots)]
    return {
        "title": title, "description": build.description or None, "cells": cells,
        "font": FONT_FAMILY,
        "sep": {"duo": _rooted(os.path.join(SEP_DIR, "duo.png")), "amp": _rooted(os.path.join(SEP_DIR, "and.png"))},
    }


def render_png(data: dict) -> bytes:
    """Compila la plantilla. Bloquea: llamarla con ``asyncio.to_thread``."""
    import typst                                  # import tardio: el resto del cog no lo necesita
    if not os.path.isfile(FONT_FILE):             # sin ella Typst dibujaria con otra fuente sin avisar
        raise FileNotFoundError(f"falta la fuente {FONT_FILE}")
    return typst.compile(
        TEMPLATE, format="png", ppi=PPI, root=".",
        font_paths=[os.path.dirname(FONT_FILE)], sys_inputs={"data": json.dumps(data, ensure_ascii=False)},
    )


def render_build(build: Build, by_uuid: Dict[int, dict], creator: str, account: Optional[str]) -> bytes:
    """Descarga los iconos, dibuja la imagen y borra los archivos temporales. Bloquea: usar ``asyncio.to_thread``."""
    os.makedirs(TMP_ROOT, exist_ok=True)
    folder = tempfile.mkdtemp(prefix="squad_", dir=TMP_ROOT)
    try:
        icons = fetch_icons(build.slots, folder)
        return render_png(build_data(build, by_uuid, creator, account, icons))
    finally:
        shutil.rmtree(folder, ignore_errors=True)
