# cogs/profile/codec.py
"""Datos del perfil como textos cortos (base64url). Mismo formato que ``shared/profileCodec.js`` (Activity).

Cada texto empieza por un byte de version (1); ``""`` = sin datos. Los enteros son LEB128 (7 bits por byte, bit alto = sigue).

  data_unit   personajes obtenidos, ordenados por uuid:  varint(uuid - uuid_anterior)  varint(dupes | potential << 3)
                dupes 0-6 (el slider "Ascension"), potential 0-5
  data_gear   armas obtenidas, ordenadas por uuid:        varint(delta)  varint(level | stage << 7 | amp << 10 | dupes << 17)
                level 0-100, stage 0-4, amp 0-100, dupes 0-6
  data_save   builds guardadas, ordenadas por personaje:  varint(delta)  varint(arma)  y 3 grupos de uniparts:
                varint(serie) + 3 piezas varint(0 = vacia | 1 + (def | (estrellas - 3) << 9 | indice_de_valor << 11))

El bot solo EDITA data_unit (``pack_units``); data_gear y data_save los escribe la Activity y el bot los deja intactos.
"""
import base64
from typing import Dict, List, Optional, Tuple

VERSION = 1
MAX_DUPES = 6
MAX_POTENTIAL = 5
MAX_LEVEL = 100
MAX_UUID = 2 ** 31 - 1
MAX_ENTRIES = 2000
GROUPS = 3


def _clamp(value, lo, hi) -> int:
    try:
        value = int(value)
    except (TypeError, ValueError):
        value = 0
    return max(lo, min(hi, value))


def _write(out: bytearray, value: int) -> None:
    while value >= 0x80:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)


def _b64(out: bytearray) -> str:
    return base64.urlsafe_b64encode(bytes(out)).decode("ascii").rstrip("=")


def _read_all(text: str, what: str) -> List[int]:
    try:
        raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except Exception as err:
        raise ValueError(f"{what} ilegible") from err
    if not raw or raw[0] != VERSION:
        raise ValueError(f"version de {what} desconocida")
    values, value, shift = [], 0, 0
    for byte in raw[1:]:
        value |= (byte & 0x7F) << shift
        if byte & 0x80:
            shift += 7
            if shift > 42:
                raise ValueError(f"{what} ilegible")
            continue
        values.append(value)
        value = shift = 0
    if shift:
        raise ValueError(f"{what} ilegible")
    return values


def _check_uuid(uuid) -> int:
    if not isinstance(uuid, int) or isinstance(uuid, bool) or uuid < 1 or uuid > MAX_UUID:
        raise ValueError(f"uuid invalido: {uuid}")
    return uuid


def _pack_map(entries: Dict[int, int]) -> str:
    if not entries:
        return ""
    if len(entries) > MAX_ENTRIES:
        raise ValueError("perfil demasiado grande")
    out, last = bytearray([VERSION]), 0
    for uuid in sorted(entries):
        _check_uuid(uuid)
        _write(out, uuid - last)
        _write(out, entries[uuid])
        last = uuid
    return _b64(out)


def _unpack_map(text: str, what: str) -> Dict[int, int]:
    if not text:
        return {}
    values = _read_all(text, what)
    if len(values) % 2 or len(values) // 2 > MAX_ENTRIES:
        raise ValueError(f"{what} ilegible")
    out, uuid = {}, 0
    for i in range(0, len(values), 2):
        if values[i] < 1:
            raise ValueError(f"{what} ilegible")
        uuid += values[i]
        if uuid > MAX_UUID:
            raise ValueError(f"{what} ilegible")
        out[uuid] = values[i + 1]
    return out


# ---- data_unit: {uuid: (dupes, potential)}
def pack_units(units: Dict[int, Tuple[int, int, int]]) -> str:
    """{uuid: (dupes 0-6, potential 0-5, level 0-100)}. Level 0 = sin dato (la Activity lo calcula como nivel 1)."""
    return _pack_map({u: _clamp(d, 0, MAX_DUPES) + _clamp(p, 0, MAX_POTENTIAL) * 8 + _clamp(lv, 0, MAX_LEVEL) * 64 for u, (d, p, lv) in units.items()})


def unpack_units(text: str) -> Dict[int, Tuple[int, int, int]]:
    return {u: (min(MAX_DUPES, v & 7), min(MAX_POTENTIAL, (v >> 3) & 7), min(MAX_LEVEL, v // 64)) for u, v in _unpack_map(text, "data_unit").items()}


# ---- data_gear: {uuid: (level, stage, amp, dupes)}
def pack_gear(gear: Dict[int, Tuple[int, int, int, int]]) -> str:
    return _pack_map({u: _clamp(l, 0, 100) + _clamp(s, 0, 4) * 128 + _clamp(a, 0, 100) * 1024 + _clamp(d, 0, MAX_DUPES) * 131072
                      for u, (l, s, a, d) in gear.items()})


def unpack_gear(text: str) -> Dict[int, Tuple[int, int, int, int]]:
    return {u: (min(100, v % 128), min(4, (v // 128) % 8), min(100, (v // 1024) % 128), min(MAX_DUPES, (v // 131072) % 8))
            for u, v in _unpack_map(text, "data_gear").items()}


def count_save(text: str) -> int:
    """Cuantas builds guarda un data_save (valida el texto)."""
    if not text:
        return 0
    values = _read_all(text, "data_save")
    per = 2 + GROUPS * 4
    if len(values) % per or len(values) // per > MAX_ENTRIES:
        raise ValueError("data_save ilegible")
    return len(values) // per


def validate_all(unit: str, gear: str, save: str) -> Optional[str]:
    """None si los tres textos son validos; si no, el motivo."""
    try:
        unpack_units(unit)
        unpack_gear(gear)
        count_save(save)
    except ValueError as err:
        return str(err)
    return None


# ---- texto compuesto "unit.gear.save" (solo en la copia local del bot; base64url no usa '.')
def join_data(unit: str, gear: str, save: str) -> str:
    return f"{unit}.{gear}.{save}" if (unit or gear or save) else ""


def split_data(text: str) -> Tuple[str, str, str]:
    if not text:
        return "", "", ""
    parts = text.split(".")
    if len(parts) != 3:
        raise ValueError("perfil local en formato viejo: ejecuta migrate_profiles.py --apply")
    return parts[0], parts[1], parts[2]
