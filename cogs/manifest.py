# cogs/manifest.py
"""Manifiestos del repositorio de datos (``MinecraftNight4/jakdf-backup-data``).

    manifest/manifest_characters.json  {"meta": {...}, "characters": {"<entry_uuid>": {char_name_full, char_name_base,
                                          char_name_pref, icon_data_file, comb_damg_type[], comb_damg_elem[], entry_tier,
                                          entry_uuid, character_rule[], stats{...}}}, "tables": {...}}
    manifest/manifest_weapons.json     {"meta": {...}, "weapons": {"<entry_uuid>": {gear_name_full, ...}}, "tables": {...}}
    manifest/manifest_uniparts.json    {"unipart_material": ..., "unipart_data": ..., "unipart_definitions": ...}
    asset/character|weapon|unipart/{entry_uuid}.png

El de personajes pesa ~9 MB (casi todo es ``stats``, que el bot no usa). Aqui se lee, se normaliza al formato interno
que usa el bot (``full_name``/``prev_name``/``uuid``...) y se descarga a ``sys_save/profile/`` (el bot guarda una copia
local por si GitHub no responde). Armas y uniparts no los usa ningun cog: ``normalize_gear``/``load_gear`` siguen con el
formato ANTERIOR (lista) y hay que revisarlos antes de usarlos.
"""
import json
import os
import threading
from typing import Dict, List, Optional

import requests

RAW = "https://raw.githubusercontent.com/MinecraftNight4/jakdf-backup-data/refs/heads/main"
CDN = "https://cdn.jsdelivr.net/gh/MinecraftNight4/jakdf-backup-data@HEAD"
SAVE_DIR = "sys_save/profile"
KINDS = ("character", "weapon", "unipart")
MANIFEST_PATH = {k: f"manifest/manifest_{k}s.json" for k in KINDS}       # character -> manifest_characters.json
LOCAL_FILE = {k: os.path.join(SAVE_DIR, os.path.basename(MANIFEST_PATH[k])) for k in KINDS}
REFRESH_SECONDS = 3600


def asset_url(kind: str, uuid: int, base: str = CDN) -> str:
    """Icono de un personaje (``character``), arma (``weapon``) o uniparte (``unipart``)."""
    return f"{base}/asset/{kind}/{int(uuid)}.png"


def _bracketed(text: str) -> str:
    text = (text or "").strip()
    return f"[{text.strip('[]')}]" if text else ""


def _tier_list(value) -> list:
    return [str(v) for v in value] if isinstance(value, list) else []


def normalize_character(entry) -> Optional[dict]:
    """Una entrada del manifiesto -> ``{full_name, prev_name, name, uuid, rarity, damage_type, element}`` (sin ``icon``).

    ``full_name`` = ``char_name_base`` (Kafka Hibino), ``prev_name`` = ``[char_name_pref]`` (``[The Man Who Became a Kaiju]``).
    """
    if not isinstance(entry, dict):
        return None
    uuid = entry.get("entry_uuid")
    if not isinstance(uuid, int) or isinstance(uuid, bool) or uuid < 1:
        return None
    full = str(entry.get("char_name_base") or "").strip()
    prev = _bracketed(str(entry.get("char_name_pref") or ""))
    if not full:
        return None
    return {
        "full_name": full, "prev_name": prev, "name": f"{prev} {full}".strip(), "uuid": uuid,
        "rarity": entry.get("entry_tier"),
        "damage_type": _tier_list(entry.get("comb_damg_type")),
        "element": _tier_list(entry.get("comb_damg_elem")),
    }


def entries_of(data, key: str) -> list:
    """Las entradas de un manifiesto como lista. Vale el formato actual ``{"<key>": {"<uuid>": {...}}}`` y el anterior
    (``{"<key>": [...]}`` o directamente ``[...]``)."""
    items = data.get(key) if isinstance(data, dict) else data
    if isinstance(items, dict):
        return list(items.values())
    return items if isinstance(items, list) else []


_characters: Dict[str, tuple] = {}          # ruta -> (mtime, [personaje normalizado])
_characters_lock = threading.Lock()


def load_characters(path: Optional[str] = None) -> List[dict]:
    """Personajes normalizados (``normalize_character``, sin ``icon``) de la copia local del manifiesto.

    El archivo es grande: solo se vuelve a leer si cambio en disco y se guarda el resultado, no el JSON. Todos los
    cogs comparten esa lectura (no la modifiques). Lanza ``OSError``/``ValueError`` si no existe o no es JSON valido."""
    path = path or LOCAL_FILE["character"]
    mtime = os.path.getmtime(path)
    with _characters_lock:
        hit = _characters.get(path)
        if hit and hit[0] == mtime:
            return hit[1]
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        seen, found = set(), []
        for entry in entries_of(data, "characters"):
            char = normalize_character(entry)
            if char and char["uuid"] not in seen:
                seen.add(char["uuid"])
                found.append(char)
        _characters[path] = (mtime, found)
        return found


def normalize_gear(kind: str, entry) -> Optional[dict]:
    """Arma o uniparte -> ``{uuid, name, base, pref/type, tier, kind}``."""
    if not isinstance(entry, dict) or not isinstance(entry.get("entry_uuid"), int):
        return None
    if kind == "weapon":
        return {"kind": kind, "uuid": entry["entry_uuid"], "name": str(entry.get("gear_name_full") or ""),
                "base": str(entry.get("gear_name_base") or ""), "type": str(entry.get("gear_name_type") or ""),
                "tier": entry.get("entry_tier")}
    return {"kind": kind, "uuid": entry["entry_uuid"], "name": str(entry.get("part_name_full") or ""),
            "base": str(entry.get("part_name_base") or ""), "type": str(entry.get("part_name_pref") or ""),
            "tier": entry.get("entry_tier")}


def load_gear(kind: str, path: Optional[str] = None) -> Dict[int, dict]:
    """{uuid: dict} de armas (``weapon``) o uniparts (``unipart``) desde la copia local; {} si no existe."""
    try:
        with open(path or LOCAL_FILE[kind], encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    out = (normalize_gear(kind, e) for e in entries_of(data, "weapons" if kind == "weapon" else "parts"))
    return {g["uuid"]: g for g in out if g}


_etags: Dict[str, str] = {}                  # ruta local -> ETag de la ultima descarga (solo en memoria)


def download(kind: str, timeout: float = 10, dest: Optional[str] = None) -> bool:
    """Baja un manifiesto y lo guarda (atomico). True si el archivo local cambio. Bloquea: usar ``asyncio.to_thread``.

    Si GitHub dice que no cambio (ETag) no se vuelve a bajar: el de personajes pesa ~9 MB."""
    path = dest or LOCAL_FILE[kind]
    headers = {"Cache-Control": "no-cache"}
    if _etags.get(path) and os.path.isfile(path):
        headers["If-None-Match"] = _etags[path]
    reply = requests.get(f"{RAW}/{MANIFEST_PATH[kind]}", timeout=timeout, headers=headers)
    if reply.status_code == 304:
        return False
    reply.raise_for_status()
    text = reply.text
    data = json.loads(text)                        # que sea un JSON valido antes de pisar la copia buena
    if kind == "character" and not entries_of(data, "characters"):
        raise ValueError("el manifiesto de personajes no trae personajes: no se reemplaza la copia local")
    if reply.headers.get("ETag"):
        _etags[path] = reply.headers["ETag"]
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    try:
        with open(path, encoding="utf-8", newline="") as fh:
            if fh.read() == text:
                return False
    except OSError:
        pass
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)
    os.replace(tmp, path)
    return True


def sync(kinds=KINDS, timeout: float = 10) -> List[str]:
    """Descarga los manifiestos indicados; devuelve los que cambiaron. Un fallo de red se ignora (queda la copia local)."""
    changed = []
    for kind in kinds:
        try:
            if download(kind, timeout):
                changed.append(kind)
        except Exception:
            continue
    return changed
