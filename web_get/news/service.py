import re
from typing import Any, Dict

UNAVAILABLE_PHRASE = "the game will be unavailable during this time."
_RANGE = re.compile(r"<t:(\d+)>\s*(?:-|〜|~|–|—)\s*<t:(\d+)>")


def _maintenance_window(full_text: str) -> tuple[int, int] | None:
    """(inicio, fin) del mantenimiento, o None si el artículo no es uno."""
    flat = re.sub(r"\s+", " ", full_text).lower()
    if UNAVAILABLE_PHRASE not in flat:
        return None

    # El rango válido más cercano ANTES de la frase (así se ignoran otros
    # rangos del artículo); si no hay ninguno antes, el primero válido.
    phrase_at = re.sub(r"\s+", " ", full_text).lower().index(UNAVAILABLE_PHRASE)
    before, after = [], []
    for m in _RANGE.finditer(re.sub(r"\s+", " ", full_text)):
        t1, t2 = int(m.group(1)), int(m.group(2))
        if t2 <= t1:
            continue
        (before if m.start() < phrase_at else after).append((t1, t2))
    if before:
        return before[-1]
    return after[0] if after else None


def build_service_metadata(article: dict) -> Dict[str, Any]:
    """
    Construye:
    {"metadata": {"time_down": UNIX|None, "time_back": UNIX|None, "time_post": UNIX|None}}
    """
    items = article.get("article_item") or []
    full_text = "\n".join(str(x) for x in items)
    lower_text = full_text.lower()
    art_type = (article.get("article_type") or "").lower()
    title_upper = (article.get("article_name") or "").upper()

    time_down: int | None = None
    time_back: int | None = None
    time_post: int | None = None

    # 1. MANTENIMIENTO: solo si el artículo lo confirma con la frase
    #    "the game will be unavailable during this time." Y trae una ventana
    #    de tiempo válida (<t:A> - <t:B>, con B > A). Cualquier otro rango de
    #    fechas (campañas, eventos...) NO es un mantenimiento.
    window = _maintenance_window(full_text)
    if window:
        time_down, time_back = window

    # 2. DATA UPDATE: solo si no es un mantenimiento (nunca se rellenan las 3).
    if not window:
        data_update_match = re.search(
            r"data update is scheduled for the following time:\s*<t:(\d+)>",
            lower_text,
        )
        if data_update_match:
            time_post = int(data_update_match.group(1))
        elif art_type == "update" and "DATA UPDATE" in title_upper:
            unix_list = article.get("article_unix") or []
            if unix_list:
                time_post = int(unix_list[0])

    # 3. Si el anuncio ya indica explícitamente que finalizó, limpiar ventana activa
    completed_hints = (
        "the data update has been successfully completed",
        "maintenance has been completed.",
        "update is now available.",
    )
    if any(hint in lower_text for hint in completed_hints):
        time_down = None
        time_back = None
        time_post = None

    return {
        "metadata": {
            "time_down": time_down,
            "time_back": time_back,
            "time_post": time_post,
        }
    }