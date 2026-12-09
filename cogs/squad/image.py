# cogs/squad/image.py
"""Imagen de /squad share con Typst: Python manda datos, ``share_template.typ`` decide como se ve.

Requiere ``pip install typst``. Los iconos de los personajes NO se guardan en el bot: se descargan de
``ICON_URL`` (repo de respaldo en jsDelivr) a una carpeta temporal que se borra al terminar la imagen.
Archivos locales que lee:
  ``sys_save/profile/icon/duo.png``            icono entre 1-2 y 3-4 de cada fila
  ``sys_save/profile/icon/and.png``            icono entre 2-3 de cada fila
  ``sys_save/profile/roboto-mono-variable.ttf``  fuente de todo el texto (titulo en negrita)
"""
import colorsys
import hashlib
import json
import os
import shutil
import struct
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from typing import Dict, Iterable, List, Optional

import requests

from .. import manifest
from ..element import color_for_char
from .codec import Build
from .render import EMPTY_NAME

TEMPLATE = os.path.join(os.path.dirname(__file__), "share_template.typ")
FONT_DIR = "sys_save/profile"
TITLE_FONT = BODY_FONT = os.path.join(FONT_DIR, "roboto-mono-variable.ttf")
SEP_DIR = os.path.join(FONT_DIR, "icon")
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


@lru_cache(maxsize=256)
def prefix_color(prefix: str) -> str:
    """Color del prefijo, siempre el mismo para el mismo texto (hash). Claro, para leerse sobre gris oscuro."""
    digest = hashlib.md5(prefix.strip().lower().encode("utf-8")).hexdigest()
    hue = int(digest[0:4], 16) % 360
    sat = 0.55 + (int(digest[4:6], 16) % 30) / 100.0
    light = 0.64 + (int(digest[6:8], 16) % 14) / 100.0
    r, g, b = (int(c * 255) for c in colorsys.hls_to_rgb(hue / 360.0, light, sat))
    return f"#{r:02x}{g:02x}{b:02x}"


@lru_cache(maxsize=8)
def font_family(path: str, default: str = "DejaVu Sans") -> str:
    """Nombre de familia de un .ttf/.otf (Typst busca la fuente por familia, no por nombre de archivo)."""
    try:
        with open(path, "rb") as fh:
            blob = fh.read(1 << 20)
        count = struct.unpack(">H", blob[4:6])[0]
        for i in range(count):
            tag, _, offset, _ = struct.unpack(">4sIII", blob[12 + 16 * i:28 + 16 * i])
            if tag != b"name":
                continue
            n, base = struct.unpack(">HH", blob[offset + 2:offset + 6])
            found: Dict[int, str] = {}
            for j in range(n):
                plat, _, _, name_id, length, off = struct.unpack(">6H", blob[offset + 6 + 12 * j:offset + 18 + 12 * j])
                if name_id in (1, 16) and plat in (0, 1, 3):
                    raw = blob[offset + base + off:offset + base + off + length]
                    text = raw.decode("utf-16-be" if plat in (0, 3) else "mac_roman", "ignore").strip()
                    if text and (name_id not in found or plat == 3):
                        found[name_id] = text
            return found.get(16) or found.get(1) or default
    except Exception:
        pass
    return default


def _cell(slot: int, uuid: int, by_uuid: Dict[int, dict], icons: Dict[int, str]) -> dict:
    char = by_uuid.get(uuid) if uuid else None
    if char:
        return {"slot": slot, "image": icons.get(uuid), "prefix": char["prev_name"], "name": char["full_name"],
                "color": color_for_char(char, prefix_color(char["prev_name"]))}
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
        "fonts": {"title": font_family(TITLE_FONT), "body": font_family(BODY_FONT)},
        "sep": {"duo": _rooted(os.path.join(SEP_DIR, "duo.png")), "amp": _rooted(os.path.join(SEP_DIR, "and.png"))},
    }


def render_png(data: dict) -> bytes:
    """Compila la plantilla. Bloquea: llamarla con ``asyncio.to_thread``."""
    import typst                                  # import tardio: el resto del cog no lo necesita
    return typst.compile(
        TEMPLATE, format="png", ppi=PPI, root=".",
        font_paths=[FONT_DIR], sys_inputs={"data": json.dumps(data, ensure_ascii=False)},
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
