"""
Publica un resumen de lo último del juego en un repo de GitHub.

Se ejecuta al final de cada ciclo de feeds (ver __base.run_all_feeds) y hace:

    1. Lee las noticias ya escaneadas (sys_save/http/news.json y xcom.json).
    2. Extrae las fechas de cada noticia (schedule_*).
    3. Arma las 6 entradas de "lo último" y las guarda en sys_save/last.json:
         tweet_latest       "[X - @KJ8_THEGAME_EN] <texto hasta el primer \\n\\n>"
         event_latest       "[NEW EVENT] <título>"      (solo eventos que no hayan expirado)
         event_next_leave   "[LEAVES SOON] <título>"    (el próximo evento en irse)
         banner_latest      "[NEW GACHA] <título>"      (solo gachas que no hayan expirado)
         banner_next_leave  "[LEAVES SOON] <título>"    (el próximo gacha en irse)
         article_latest     "[NEW ARTICLE] <título>"    (cualquier categoría; nunca una noticia ya usada arriba)
       Cada una con: entry (id), text, http (fuente), icon (miniatura en base64),
       item_posted y item_expire (unix; 0 = no caduca). Es el formato que lee /api/news de la Activity.
    4. Sube el archivo al repo SOLO si cambió algo real (checksum sin imagen).

5. Además respalda el calendario: sys_save/2git/date.json → date.json del mismo repo
   ({"last_checksum_sent", "calendar": {"gacha": [...], "event": [...]}}); también solo si cambió.

Nada de esto debe romper los feeds: cualquier error se registra y se sigue.

.env:
    git_news_folder = usuario/repo            (archivo en la raíz del repo)
                    = usuario/repo/carpeta    (archivo dentro de esa carpeta)
    git_news_token  = token fine-grained con permiso "Contents: Read and write"
    git_news_branch = (opcional) rama; por defecto la rama principal
"""
import asyncio
import base64
import hashlib
import io
import json
import os
import time
from typing import Any, Dict, List, Optional

import requests
from logger import log

from web_get.request_news.calendar import clean_gacha_name

from .__feed import as_int, load_json, save_json

# -------------------------------------------------
# CONFIGURACIÓN
# -------------------------------------------------
NEWS_FILE = "sys_save/http/news.json"
XCOM_FILE = "sys_save/http/xcom.json"
LAST_FILE = "sys_save/2git/last.json"
REMOTE_NAME = "last.json"
DATE_FILE = "sys_save/http/date.json"          # lo escribe web_get/request_news/calendar.py
DATE_2GIT_FILE = "sys_save/2git/date.json"
REMOTE_DATE_NAME = "date.json"

TWEET_ACCOUNT = "kj8_thegame_en"
NEWS_LINK = "https://info.kj8-thegame.com/news/{uuid}?language=en"

THUMB_W, THUMB_H = 480, 270  # miniaturas siempre 16:9
THUMB_QUALITY = 70
IMAGE_TIMEOUT = 15
LOGO_BOX = (640, 360)         # article_logo: cabe en este recuadro, conserva la proporción
LOGO_QUALITY = 60
RMAP_FILE = "sys_save/http/rmap.json"
GITHUB_TIMEOUT = 20
GITHUB_API = "https://api.github.com"
HEADERS = {"User-Agent": "kaijuno8_feed_testing | Discord: @mnight4"}

ROLES = (
    "tweet_latest",
    "event_latest",
    "event_next_leave",
    "banner_latest",
    "banner_next_leave",
    "article_latest",
)
TWEET_LABEL = "[X - @KJ8_THEGAME_EN]"
LABELS = {
    "event_latest": "[NEW EVENT]",
    "event_next_leave": "[LEAVES SOON]",
    "banner_latest": "[NEW GACHA]",
    "banner_next_leave": "[LEAVES SOON]",
    "article_latest": "[NEW ARTICLE]",
}


def _env(name: str) -> str:
    return (os.getenv(name.upper()) or os.getenv(name.lower()) or "").strip()


# -------------------------------------------------
# FECHAS (schedule_*) A PARTIR DE article_unix
# -------------------------------------------------
def schedule_for(article: dict) -> Dict[str, Optional[int]]:
    """
    maintenance / update : schedule_start
    event                : schedule_start, schedule_leave
    gacha                : schedule_start, schedule_pull_end, schedule_sell_end

    Las reglas del gacha son las mismas que usa feed_news.build_gacha_info_text.
    Lo que no se pueda deducir queda en None (mejor vacío que inventado).
    """
    kind = (article.get("article_type") or "").lower()
    unix: List[int] = sorted({as_int(u) for u in (article.get("article_unix") or []) if as_int(u) > 0})
    first = unix[0] if unix else None

    if kind in ("maintenance", "update"):
        return {"schedule_start": first}

    if kind == "event":
        return {"schedule_start": first, "schedule_leave": unix[-1] if len(unix) >= 2 else None}

    if kind == "gacha":
        text = "\n".join(str(i) for i in (article.get("article_item") or [])).lower()
        pull = "__availability period__" in text
        shop = "exchange period" in text
        out = {"schedule_start": first, "schedule_pull_end": None, "schedule_sell_end": None}
        if pull and shop and len(unix) == 3:        # release, gacha leave, store leave
            out["schedule_pull_end"], out["schedule_sell_end"] = unix[1], unix[2]
        elif pull and not shop and len(unix) == 3:  # release, event leave, gacha leave
            out["schedule_pull_end"] = unix[2]
        elif pull and not shop and len(unix) == 2:  # release, gacha leave
            out["schedule_pull_end"] = unix[1]
        return out

    return {}


# -------------------------------------------------
# ENTRADAS
# -------------------------------------------------
def _status_expire(article: dict) -> Optional[int]:
    """
    Cuándo caduca un MANTENIMIENTO / ACTUALIZACIÓN: ``time_back`` (vuelve el servicio) y, si no existe, ``time_post``
    (la hora única de un "DATA UPDATE"). Los dos salen de web_get/request_news/service.py; si la noticia no los trae
    (p. ej. ya terminó) no caduca por texto: antes se releían rangos de fechas cualquiera y salían datos erróneos.
    """
    for key in ("time_back", "time_post"):
        ts = as_int(article.get(key))
        if ts > 0:
            return ts
    return None


def _news_entry(article: dict) -> dict:
    """Noticia con sus fechas (schedule_*) para decidir; ``_finalize`` la deja en el formato publicado."""
    uuid = str(article.get("article_uuid") or "")
    entry = {
        "id": uuid,
        "type": (article.get("article_type") or "").lower(),
        "title": " ".join(str(article.get("article_name") or "").split()),
        "http": NEWS_LINK.format(uuid=uuid),
        "posted": as_int(article.get("article_time")),
        "image_src": article.get("article_logo"),     # solo para descargar; no se publica
    }
    entry.update(schedule_for(article))
    if entry["type"] in ("maintenance", "update"):
        entry["schedule_status_end"] = _status_expire(article)
    return entry


def _tweet_image(post: dict) -> Optional[str]:
    """Imagen del tweet desde su ``media.all`` (en xcom.json es un dict; por si acaso también se acepta una lista)."""
    media = (post.get("media") or {}).get("all")
    items = [media] if isinstance(media, dict) else [m for m in (media or []) if isinstance(m, dict)]
    best, best_area = None, -1
    for item in items:
        kind = str(item.get("type") or "").lower()
        url = item.get("url") if kind in ("photo", "image") else (item.get("thumbnail_url") or None)
        if not url:
            continue
        area = (item.get("width") or 0) * (item.get("height") or 0)
        if area > best_area:
            best, best_area = url, area
    # pbs.twimg.com: "name=orig" es enorme y la miniatura se reduce de todos modos
    return best.replace("name=orig", "name=medium") if best else None


def _tweet_entry(xcom: dict) -> Optional[dict]:
    account = next((v for k, v in xcom.items() if k.lower() == TWEET_ACCOUNT), None)
    posts = (account or {}).get("status") or {}
    if not posts:
        return None
    post = max(posts.values(), key=lambda p: as_int(p.get("uuid")))
    uuid = str(post.get("uuid") or "")
    # Título: lo primero que sale antes del primer doble salto de línea.
    text = (post.get("text") or "").replace("\r\n", "\n").strip()
    head = text.split("\n\n", 1)[0].strip()
    return {
        "entry": uuid,
        "text": f"{TWEET_LABEL} {head}".strip(),
        "http": post.get("link") or f"https://x.com/i/status/{uuid}",
        "item_posted": as_int(post.get("time") or post.get("created") or 0),
        "item_expire": 0,
        "image_src": _tweet_image(post),
    }


def _finalize(role: str, e: Optional[dict], expire_key: Optional[str]) -> Optional[dict]:
    if not e:
        return None
    return {
        "entry": e["id"],
        "text": f"{LABELS[role]} {e['title']}".strip(),
        "http": e["http"],
        "item_posted": e["posted"],
        "item_expire": (e.get(expire_key) or 0) if expire_key else 0,
        "image_src": e.get("image_src"),
    }


def select_entries(news: Dict[str, dict], xcom: Dict[str, Any], now: int) -> Dict[str, Optional[dict]]:
    """Elige las 6 entradas. Función pura (sin red ni disco) para poder probarla."""
    entries = [_news_entry(a) for a in news.values() if a.get("article_uuid")]

    def of(*types: str) -> List[dict]:
        return [e for e in entries if e["type"] in types]

    def latest(items: List[dict]) -> Optional[dict]:
        return max(items, key=lambda e: e["posted"], default=None)

    def next_leaving(items: List[dict], key: str) -> Optional[dict]:
        pending = [e for e in items if (e.get(key) or 0) > now]
        return min(pending, key=lambda e: e[key], default=None)

    def not_expired(items: List[dict], key: str) -> List[dict]:
        # Sin fecha de salida conocida no se puede decir que expiró: se conserva.
        return [e for e in items if not e.get(key) or e[key] > now]

    events = not_expired(of("event"), "schedule_leave")
    banners = not_expired(of("gacha"), "schedule_pull_end")
    chosen = {
        "event_latest": latest(events),
        "event_next_leave": next_leaving(events, "schedule_leave"),
        "banner_latest": latest(banners),
        "banner_next_leave": next_leaving(banners, "schedule_pull_end"),
    }
    used = {e["id"] for e in chosen.values() if e}
    article = latest([e for e in entries if e["id"] not in used])      # cualquier categoría, sin repetir ids

    return {
        "tweet_latest": _tweet_entry(xcom),
        "event_latest": _finalize("event_latest", chosen["event_latest"], "schedule_leave"),
        "event_next_leave": _finalize("event_next_leave", chosen["event_next_leave"], "schedule_leave"),
        "banner_latest": _finalize("banner_latest", chosen["banner_latest"], "schedule_pull_end"),
        "banner_next_leave": _finalize("banner_next_leave", chosen["banner_next_leave"], "schedule_pull_end"),
        "article_latest": _finalize("article_latest", article, "schedule_status_end"),
    }


# -------------------------------------------------
# IMÁGENES: miniatura en base64, descargada UNA sola vez por noticia
# -------------------------------------------------
def make_thumbnail(data: bytes) -> Optional[str]:
    """Imagen reducida para que quepa en 16:9 (THUMB_W x THUMB_H), centrada sobre fondo negro."""
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as img:
            img.seek(0)
            img = img.convert("RGBA")
            img.thumbnail((THUMB_W, THUMB_H))                      # solo reduce, conserva la proporción
            canvas = Image.new("RGB", (THUMB_W, THUMB_H), (0, 0, 0))
            canvas.paste(img, ((THUMB_W - img.width) // 2, (THUMB_H - img.height) // 2), img)   # alfa sobre negro
            out = io.BytesIO()
            canvas.save(out, "WEBP", quality=THUMB_QUALITY, method=4)
    except Exception as e:
        log(f"[PUBLISH]: Thumbnail failed: {e}", "feed", level="CRIT", show=False)
        return None
    return "data:image/webp;base64," + base64.b64encode(out.getvalue()).decode("ascii")


def is_thumbnail_16_9(data_uri: Optional[str]) -> bool:
    """¿Una miniatura guardada ya tiene el formato actual? (las de versiones anteriores se regeneran)."""
    try:
        from PIL import Image

        raw = base64.b64decode(str(data_uri).split(",", 1)[1])
        with Image.open(io.BytesIO(raw)) as img:
            return img.size == (THUMB_W, THUMB_H)
    except Exception:
        return False


def download_thumbnail(url: Optional[str]) -> Optional[str]:
    if not url or not str(url).startswith(("http://", "https://")):
        return None
    try:
        resp = requests.get(url, headers=HEADERS, timeout=IMAGE_TIMEOUT, allow_redirects=True)
        if resp.status_code != 200 or not resp.content:
            return None
        return make_thumbnail(resp.content)
    except Exception as e:
        log(f"[PUBLISH]: Image download failed [{url}]: {e}", "feed", level="CRIT", show=False)
        return None


def attach_images(entries: Dict[str, Optional[dict]], previous: Dict[str, Optional[dict]], logos: Optional[Dict[str, str]] = None) -> None:
    """
    Reutiliza la miniatura de la ejecución anterior cuando el id no cambió
    (así el hash temporal de la URL original no importa). Solo descarga lo nuevo.
    """
    cache = {
        str(e.get("entry") or e.get("id")): e.get("icon") or e.get("image")
        for e in (previous or {}).values()
        if isinstance(e, dict) and (e.get("entry") or e.get("id")) and is_thumbnail_16_9(e.get("icon") or e.get("image"))
    }
    logos = logos if logos is not None else {}
    fetched: Dict[str, Optional[str]] = {}
    for entry in entries.values():
        if not entry:
            continue
        uid = str(entry["entry"])
        src = entry.get("image_src")
        raw: Optional[bytes] = None
        if uid not in cache and uid not in fetched:
            raw = download_bytes(src)                      # una sola descarga para miniatura y logo
            fetched[uid] = make_thumbnail(raw) if raw else None
        icon = cache.get(uid) or fetched.get(uid)
        attach_logo(entry, uid, src, logos, raw)           # article_logo: solo la primera vez que se ve el UUID
        entry.pop("image_src", None)
        if icon:
            entry["icon"] = icon



# -------------------------------------------------
# LOGOS (article_logo): WebP comprimido en base64 (sin prefijo "data:"), guardado UNA sola vez por UUID
# -------------------------------------------------
def compress_logo(data: bytes) -> Optional[str]:
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as img:
            img.seek(0)
            img = img.convert("RGBA")
            img.thumbnail(LOGO_BOX)
            out = io.BytesIO()
            img.save(out, "WEBP", quality=LOGO_QUALITY, method=6)
    except Exception as e:
        log(f"[PUBLISH]: Logo compress failed: {e}", "feed", level="CRIT", show=False)
        return None
    return base64.b64encode(out.getvalue()).decode("ascii")


def download_bytes(url: Optional[str]) -> Optional[bytes]:
    if not url or not str(url).startswith(("http://", "https://")):
        return None
    try:
        resp = requests.get(url, headers=HEADERS, timeout=IMAGE_TIMEOUT, allow_redirects=True)
        return resp.content if resp.status_code == 200 and resp.content else None
    except Exception as e:
        log(f"[PUBLISH]: Image download failed [{url}]: {e}", "feed", level="CRIT", show=False)
        return None


def logo_cache(*sources: Any) -> Dict[str, str]:
    """{id: article_logo} de lo ya publicado (last.json, date.json): un UUID conocido no se vuelve a descargar."""
    cache: Dict[str, str] = {}

    def visit(item: Any) -> None:
        if isinstance(item, dict):
            uid = item.get("entry") or item.get("article_uuid") or item.get("read_uuid")
            if uid and item.get("article_logo"):
                cache[str(uid)] = item["article_logo"]
            for value in item.values():
                if isinstance(value, (dict, list)):
                    visit(value)
        elif isinstance(item, list):
            for value in item:
                visit(value)

    for source in sources:
        visit(source)
    return cache


def attach_logo(item: dict, uid: str, src: Optional[str], cache: Dict[str, str], bytes_hint: Optional[bytes] = None) -> None:
    """Pone ``article_logo`` en ``item``: del caché si el UUID ya se vio; si no, se descarga y comprime (una vez)."""
    uid = str(uid)
    if uid not in cache:
        data = bytes_hint or download_bytes(src)
        logo = compress_logo(data) if data else None
        if not logo:
            return
        cache[uid] = logo
    item["article_logo"] = cache[uid]


# -------------------------------------------------
# ROADMAP ACTIVOS (last.json -> calendar.future)
# -------------------------------------------------
def build_future(xcom: dict, rmap: dict, now: int, cache: Dict[str, str]) -> List[dict]:
    """
    Un elemento por roadmap que todavía no terminó:
        {"article_uuid": id del tweet, "article_logo": base64, "display_list": [{"timestamp": unix, "text": "..."}]}
    ``display_list`` es todo lo que hay en ``format`` del roadmap (solo fechas futuras, ordenadas).
    """
    posts: Dict[str, dict] = {}
    for account in (xcom or {}).values():
        for rid, entry in ((account or {}).get("roadmap") or {}).items():
            posts[str(rid)] = entry
    out: List[tuple] = []
    for rid, done in (rmap or {}).items():
        entry = posts.get(str(rid)) or {}
        display = []
        for ts_str, text in (done.get("format") or {}).items():
            ts = as_int(ts_str)
            if ts > now:
                display.append({"timestamp": ts, "text": str(text)})
        if not display:
            continue                                     # terminado o sin transcribir
        display.sort(key=lambda d: d["timestamp"])
        item = {"article_uuid": str(rid), "display_list": display}
        attach_logo(item, str(rid), entry.get("preview"), cache)
        item = {"article_uuid": item["article_uuid"], "article_logo": item.get("article_logo", ""), "display_list": display}
        out.append((as_int(entry.get("ends_at")) or display[-1]["timestamp"], item))
    out.sort(key=lambda t: t[0])
    return [item for _, item in out]

# -------------------------------------------------
# CHECKSUM (sin imágenes: sus URLs/bytes no deben provocar subidas)
# -------------------------------------------------
def checksum(news_list: Dict[str, Optional[dict]], future: Optional[List[dict]] = None) -> str:
    stable = {}
    for role in ROLES:
        e = news_list.get(role)
        if e is None:
            stable[role] = None
            continue
        item = {k: v for k, v in e.items() if k not in ("icon", "article_logo")}
        item["has_image"] = bool(e.get("icon"))
        stable[role] = item
    if future:
        stable["_future"] = [{"id": f["article_uuid"], "list": f["display_list"], "has_logo": bool(f.get("article_logo"))} for f in future]
    raw = json.dumps(stable, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# -------------------------------------------------
# GITHUB (API de Contents: no requiere git instalado)
# -------------------------------------------------
def _target(remote_name: str = REMOTE_NAME):
    folder = _env("git_news_folder").strip("/")
    token = _env("git_news_token")
    parts = [p for p in folder.split("/") if p]
    if len(parts) < 2 or not token:
        return None
    repo = "/".join(parts[:2])
    path = "/".join(parts[2:] + [remote_name])
    return repo, path, token, _env("git_news_branch") or None


def upload(text: str, remote_name: str = REMOTE_NAME, message: str = "Update latest game news") -> bool:
    target = _target(remote_name)
    if target is None:
        log("[PUBLISH]: git_news_folder / git_news_token not set; upload skipped.", "feed", show=False)
        return False
    repo, path, token, branch = target
    url = f"{GITHUB_API}/repos/{repo}/contents/{path}"
    headers = {
        **HEADERS,
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    params = {"ref": branch} if branch else None
    content = base64.b64encode(text.encode("utf-8")).decode("ascii")

    for attempt in (1, 2):
        try:
            sha = None
            got = requests.get(url, headers=headers, params=params, timeout=GITHUB_TIMEOUT)
            if got.status_code == 200:
                sha = got.json().get("sha")
            elif got.status_code != 404:
                log(f"[PUBLISH]: GitHub GET failed [{got.status_code}]", "feed", level="CRIT", show=False)
                return False

            body: Dict[str, Any] = {"message": message, "content": content}
            if sha:
                body["sha"] = sha
            if branch:
                body["branch"] = branch
            put = requests.put(url, headers=headers, json=body, timeout=GITHUB_TIMEOUT)
            if put.status_code in (200, 201):
                return True
            if put.status_code in (409, 422) and attempt == 1:
                continue                                  # el sha cambió entre medias: reintento
            log(f"[PUBLISH]: GitHub PUT failed [{put.status_code}] {put.text[:200]}", "feed", level="CRIT", show=False)
            return False
        except Exception as e:
            log(f"[PUBLISH]: GitHub error: {type(e).__name__}", "feed", level="CRIT", show=False)
            return False
    return False


# -------------------------------------------------
# FLUJO PRINCIPAL
# -------------------------------------------------
def publish_sync(now: Optional[int] = None) -> str:
    """Devuelve 'unchanged', 'uploaded', 'saved' (solo local) o 'failed'."""
    now = int(now if now is not None else time.time())
    news = load_json(NEWS_FILE, {})
    xcom = load_json(XCOM_FILE, {})
    if not news and not xcom:
        return "unchanged"

    previous = load_json(LAST_FILE, {})
    entries = select_entries(news, xcom, now)
    logos = logo_cache(previous.get("news_list"), (previous.get("calendar") or {}).get("future"), load_json(DATE_2GIT_FILE, {}))
    attach_images(entries, previous.get("news_list") or {}, logos)
    future = build_future(xcom, load_json(RMAP_FILE, {}), now, logos)

    new_sum = checksum(entries, future)
    sent_sum = previous.get("last_checksum_sent")
    if new_sum == sent_sum:
        return "unchanged"

    payload = {"last_checksum_sent": new_sum, "news_list": entries, "calendar": {"future": future}}
    ok = upload(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))

    # Si la subida falla (o no hay token) se guarda lo nuevo pero con el checksum
    # anterior: en el próximo ciclo se vuelve a intentar.
    local = {"last_checksum_sent": new_sum if ok else sent_sum, "news_list": entries, "calendar": {"future": future}}
    if local != previous:
        save_json(LAST_FILE, local)
    return "uploaded" if ok else ("saved" if _target() is None else "failed")


# -------------------------------------------------
# RESPALDO DEL CALENDARIO (sys_save/2git/date.json)
# -------------------------------------------------
def build_date_backup(news: dict, date: dict, now: int, logos: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """{"gacha": [...gachas vigentes], "event": [...copia de date.json → calendar]}"""
    gacha: List[dict] = []
    for art in news.values():
        if (art.get("article_type") or "").lower() != "gacha":
            continue
        meta = art.get("metadata")
        if not isinstance(meta, dict):
            continue
        banner_end = as_int(meta.get("banner"))
        event_end = as_int(meta.get("event"))
        store_end = as_int(meta.get("store"))
        if max(banner_end, event_end, store_end) <= now:
            continue                                    # ya no está vigente
        gacha.append({
            "read_uuid": str(art.get("article_uuid") or ""),
            "read_name": clean_gacha_name(str(art.get("article_name") or "").upper()),
            "list_unit": [str(u) for u in (meta.get("unit") or [])],
            "list_gear": [str(g) for g in (meta.get("gear") or [])],
            "banner_start": as_int(meta.get("banner_start")),
            "banner_end": banner_end,
            "event_end": event_end,
            "store_end": store_end,
        })
    gacha.sort(key=lambda g: g["read_uuid"])
    events = [dict(e) for e in (date.get("calendar") if isinstance(date.get("calendar"), list) else [])]
    src_of = {str(a.get("article_uuid")): a.get("article_logo") for a in news.values() if a.get("article_uuid")}
    if logos is not None:                                # article_logo: solo se descarga la primera vez que se ve el UUID
        for item, key in [(g, "read_uuid") for g in gacha] + [(e, "article_uuid") for e in events]:
            uid = str(item.get(key) or "")
            if uid:
                attach_logo(item, uid, src_of.get(uid), logos)
    return {"gacha": gacha, "event": events}


def _without_logos(calendar: Dict[str, Any]) -> Dict[str, Any]:
    return {k: [{a: b for a, b in i.items() if a != "article_logo"} for i in v] for k, v in calendar.items()}


def calendar_checksum(calendar: Dict[str, Any]) -> str:
    raw = json.dumps(calendar, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def publish_date_sync(now: Optional[int] = None) -> str:
    """Igual que publish_sync, pero para el calendario. 'unchanged', 'uploaded', 'saved' o 'failed'."""
    now = int(now if now is not None else time.time())
    news = load_json(NEWS_FILE, {})
    date = load_json(DATE_FILE, {})
    if not news or not date:
        return "unchanged"

    previous = load_json(DATE_2GIT_FILE, {})
    logos = logo_cache(previous, load_json(LAST_FILE, {}))
    calendar = build_date_backup(news, date, now, logos)
    new_sum = calendar_checksum(_without_logos(calendar))
    sent_sum = previous.get("last_checksum_sent")
    if new_sum == sent_sum:
        return "unchanged"

    ok = upload(
        json.dumps({"last_checksum_sent": new_sum, "calendar": calendar}, ensure_ascii=False, separators=(",", ":")),
        REMOTE_DATE_NAME,
        "Update calendar",
    )
    # Sin subida (o sin token) queda lo nuevo pero con el checksum anterior: se reintenta en el próximo ciclo.
    local = {"last_checksum_sent": new_sum if ok else sent_sum, "calendar": calendar}
    if local != previous:
        save_json(DATE_2GIT_FILE, local)
    return "uploaded" if ok else ("saved" if _target(REMOTE_DATE_NAME) is None else "failed")


async def publish_latest() -> str:
    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(None, publish_sync)
    log(f"[PUBLISH]: {result}", "feed", show=False)
    try:
        date_result = await loop.run_in_executor(None, publish_date_sync)
        log(f"[PUBLISH - DATE]: {date_result}", "feed", show=False)
    except Exception as e:
        log(f"[PUBLISH - DATE]: {type(e).__name__}: {e}", "feed", level="CRIT", show=False)
    return result
