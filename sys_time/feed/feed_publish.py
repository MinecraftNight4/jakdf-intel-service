"""
Publica un resumen de lo último del juego en un repo de GitHub.

Se ejecuta al final de cada ciclo de feeds (ver __base.run_all_feeds) y hace:

    1. Lee las noticias ya escaneadas (sys_save/http/news.json y xcom.json).
    2. Extrae las fechas de cada noticia (schedule_*).
    3. Arma las 6 entradas de "lo último" y las guarda en sys_save/2git/last.json:
         tweet_latest       "[X - @KJ8_THEGAME_EN] <texto hasta el primer \\n\\n>"
         event_latest       "[NEW EVENT] <título>"      (solo eventos que no hayan expirado)
         event_next_leave   "[LEAVES SOON] <título>"    (el próximo evento en irse)
         banner_latest      "[NEW GACHA] <título>"      (solo gachas que no hayan expirado)
         banner_next_leave  "[LEAVES SOON] <título>"    (el próximo gacha en irse)
         article_latest     "[NEW ARTICLE] <título>"    (cualquier categoría; nunca una noticia ya usada arriba)
       Cada una con: entry (id), text, http (fuente), icon (URL de la imagen),
       article_logo (la misma URL), item_posted y item_expire (unix; 0 = no caduca).
       Es el formato que lee /api/news de la Activity. Las imágenes NO se
       convierten a base64: la Activity las pide ella.
    4. Sube el archivo al repo SOLO si cambió el checksum. El checksum lee
       news_list, calendar y __date (dd/mm/yyyy UTC) y ignora icon / article_logo.
       Así una firma nueva de la CDN (cambia cada lectura, caduca ~24 h) no
       dispara una subida cada 30 minutos. __date abre esa puerta una vez al día
       para refrescar las URLs, o antes si cambió el texto o el calendario.

5. Además respalda el calendario: sys_save/2git/date.json → date.json del mismo repo
   ({"last_checksum_sent", "__date", "calendar": {"gacha": [...], "event": [...]}}).
   Misma puerta: checksum de calendar (sin logos) + __date.

6. Y el boletín completo para la Activity, en la carpeta news/ del mismo repo:
       news/index.json       lista (id, título, tipo, fecha, logo, ancla)
       news/bulletin.html    todas las noticias en un HTML (tablas, imágenes, fechas)
   Checksum del texto (sin la query de las imágenes) + __date. Ver web_get/news/bulletin.py.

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
import json
import os
import time
from typing import Any, Dict, List, Optional

import requests
from logger import log

from web_get.news.bulletin import (
    bulletin_document,
    content_checksum,
    day_stamp,
    index_document,
    public_articles,
)
from web_get.news.calendar import clean_gacha_name

from .__feed import as_int, load_json, save_json
from .feed_outage import read_game_offline

# -------------------------------------------------
# CONFIGURACIÓN
# -------------------------------------------------
NEWS_FILE = "sys_save/http/news.json"
XCOM_FILE = "sys_save/http/xcom.json"
LAST_FILE = "sys_save/2git/last.json"
REMOTE_NAME = "last.json"
DATE_FILE = "sys_save/http/date.json"          # lo escribe web_get/news/calendar.py
DATE_2GIT_FILE = "sys_save/2git/date.json"
REMOTE_DATE_NAME = "date.json"
LOCAL_NEWS_INDEX = "sys_save/2git/news/index.json"
LOCAL_NEWS_HTML = "sys_save/2git/news/bulletin.html"
REMOTE_NEWS_INDEX = "news/index.json"
REMOTE_NEWS_HTML = "news/bulletin.html"

TWEET_ACCOUNT = "kj8_thegame_en"
NEWS_LINK = "https://info.kj8-thegame.com/news/{uuid}?language=en"

IMAGE_KEYS = ("icon", "article_logo")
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
    (la hora única de un "DATA UPDATE"). Los dos salen de web_get/news/service.py; si la noticia no los trae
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
        url = item.get("url") if kind in ("photo", "image", "video") else (item.get("thumbnail_url") or None)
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
# IMÁGENES: solo la URL (la Activity la descarga; no se convierte a base64)
# -------------------------------------------------
def http_url(url: Optional[str]) -> Optional[str]:
    if not url or not str(url).startswith(("http://", "https://")):
        return None
    return str(url)


def strip_images(value: Any) -> Any:
    """Quita ``icon`` y ``article_logo`` en cualquier nivel. Esos campos no entran al checksum."""
    if isinstance(value, dict):
        return {k: strip_images(v) for k, v in value.items() if k not in IMAGE_KEYS}
    if isinstance(value, list):
        return [strip_images(v) for v in value]
    return value


def assign_entry_urls(entries: Dict[str, Optional[dict]]) -> None:
    """Pone la URL de origen en ``icon`` y en ``article_logo``. Sin descarga."""
    for entry in entries.values():
        if not isinstance(entry, dict):
            continue
        url = http_url(entry.pop("image_src", None))
        if url:
            entry["icon"] = url
            entry["article_logo"] = url


def _put_logo(item: dict, src: Optional[str]) -> None:
    url = http_url(src)
    if url:
        item["article_logo"] = url


# -------------------------------------------------
# ROADMAP ACTIVOS (last.json -> calendar.future)
# -------------------------------------------------
def build_future(xcom: dict, rmap: dict, now: int) -> List[dict]:
    """
    Un elemento por roadmap que todavía no terminó:
        {"article_uuid": id del tweet, "article_logo": URL, "display_list": [{"timestamp": unix, "text": "..."}]}
    ``display_list`` es todo lo que hay en ``format`` del roadmap (solo fechas futuras, ordenadas).
    """
    posts: Dict[str, dict] = {}
    for account in (xcom or {}).values():
        if not isinstance(account, dict):      # claves setup_*
            continue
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
        _put_logo(item, entry.get("preview"))
        out.append((as_int(entry.get("ends_at")) or display[-1]["timestamp"], item))
    out.sort(key=lambda t: t[0])
    return [item for _, item in out]


# -------------------------------------------------
# CHECKSUM
# Lee news_list + calendar + __date. Ignora icon y article_logo: su URL firmada
# cambia en cada lectura y, si entrara, se subiría el archivo cada 30 minutos.
# __date (dd/mm/yyyy UTC) es la puerta: con el mismo texto solo se sube al cambiar el día.
# -------------------------------------------------
def checksum(news_list: Dict[str, Optional[dict]], calendar: Optional[dict], stamp: str, game_offline: int = 0) -> str:
    stable = {
        "__date": stamp,
        "news_list": strip_images(news_list),
        "calendar": strip_images(calendar or {}),
    }
    if game_offline:                        # solo si existe: sin caida el checksum es el de siempre
        stable["game_offline"] = int(game_offline)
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
    assign_entry_urls(entries)
    calendar = {"future": build_future(xcom, load_json(RMAP_FILE, {}), now)}
    stamp = day_stamp(now)
    # game_offline: unix de cuando se detecto la caida (system_data.json, se escribe una sola vez y se borra al
    # restaurarse). Aqui solo se copia; entra en el checksum, asi que aparecer/desaparecer fuerza la subida.
    offline = read_game_offline()
    new_sum = checksum(entries, calendar, stamp, offline)
    sent_sum = previous.get("last_checksum_sent")
    if new_sum == sent_sum:
        return "unchanged"

    payload = {"last_checksum_sent": new_sum, "__date": stamp, "news_list": entries, "calendar": calendar}
    if offline:
        payload["game_offline"] = offline
    ok = upload(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))

    # Si la subida falla (o no hay token) se guarda lo nuevo pero con el checksum
    # anterior: en el próximo ciclo se vuelve a intentar.
    local = {**payload, "last_checksum_sent": new_sum if ok else sent_sum}
    if local != previous:
        save_json(LAST_FILE, local)
    return "uploaded" if ok else ("saved" if _target() is None else "failed")


# -------------------------------------------------
# RESPALDO DEL CALENDARIO (sys_save/2git/date.json)
# -------------------------------------------------
def build_date_backup(news: dict, date: dict, now: int) -> Dict[str, Any]:
    """{"gacha": [...gachas vigentes], "event": [...copia de date.json → calendar]}"""
    gacha: List[dict] = []
    for art in news.values():
        if not isinstance(art, dict) or (art.get("article_type") or "").lower() != "gacha":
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
    src_of = {
        str(a.get("article_uuid")): a.get("article_logo")
        for a in news.values()
        if isinstance(a, dict) and a.get("article_uuid")
    }
    for item, key in [(g, "read_uuid") for g in gacha] + [(e, "article_uuid") for e in events]:
        _put_logo(item, src_of.get(str(item.get(key) or "")))
    return {"gacha": gacha, "event": events}


def calendar_checksum(calendar: Dict[str, Any], stamp: str) -> str:
    """Calendario sin logos + __date. La URL firmada no debe reabrir la puerta."""
    stable = {"__date": stamp, "calendar": strip_images(calendar)}
    raw = json.dumps(stable, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def publish_date_sync(now: Optional[int] = None) -> str:
    """Igual que publish_sync, pero para el calendario. 'unchanged', 'uploaded', 'saved' o 'failed'."""
    now = int(now if now is not None else time.time())
    news = load_json(NEWS_FILE, {})
    date = load_json(DATE_FILE, {})
    if not news or not date:
        return "unchanged"

    previous = load_json(DATE_2GIT_FILE, {})
    calendar = build_date_backup(news, date, now)
    stamp = day_stamp(now)
    new_sum = calendar_checksum(calendar, stamp)
    sent_sum = previous.get("last_checksum_sent")
    if new_sum == sent_sum:
        return "unchanged"

    payload = {"last_checksum_sent": new_sum, "__date": stamp, "calendar": calendar}
    ok = upload(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), REMOTE_DATE_NAME, "Update calendar")
    # Sin subida (o sin token) queda lo nuevo pero con el checksum anterior: se reintenta en el próximo ciclo.
    local = {"last_checksum_sent": new_sum if ok else sent_sum, "__date": stamp, "calendar": calendar}
    if local != previous:
        save_json(DATE_2GIT_FILE, local)
    return "uploaded" if ok else ("saved" if _target(REMOTE_DATE_NAME) is None else "failed")


# -------------------------------------------------
# BOLETÍN (news/index.json + news/bulletin.html)
# -------------------------------------------------
def _save_text(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    os.replace(tmp, path)


def publish_bulletin_sync(now: Optional[int] = None) -> str:
    """Sube el índice y el HTML de todas las noticias. Misma puerta que last.json."""
    now = int(now if now is not None else time.time())
    news = load_json(NEWS_FILE, {})
    if not news:
        return "unchanged"

    articles = public_articles(news)
    stamp = day_stamp(now)
    new_sum = content_checksum(articles, stamp)
    previous = load_json(LOCAL_NEWS_INDEX, {})
    sent_sum = previous.get("last_checksum_sent") if isinstance(previous, dict) else None
    if new_sum == sent_sum:
        return "unchanged"

    html_text = bulletin_document(articles, stamp)
    ok_index = upload(
        json.dumps(index_document(articles, stamp, new_sum), ensure_ascii=False, separators=(",", ":")),
        REMOTE_NEWS_INDEX,
        "Update news index",
    )
    ok_html = upload(html_text, REMOTE_NEWS_HTML, "Update news bulletin")
    ok = ok_index and ok_html
    local = index_document(articles, stamp, new_sum if ok else sent_sum)
    save_json(LOCAL_NEWS_INDEX, local)
    _save_text(LOCAL_NEWS_HTML, html_text)
    return "uploaded" if ok else ("saved" if _target(REMOTE_NEWS_INDEX) is None else "failed")


async def publish_latest() -> str:
    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(None, publish_sync)
    log(f"[PUBLISH]: {result}", "feed", show=False)
    try:
        date_result = await loop.run_in_executor(None, publish_date_sync)
        log(f"[PUBLISH - DATE]: {date_result}", "feed", show=False)
    except Exception as e:
        log(f"[PUBLISH - DATE]: {type(e).__name__}: {e}", "feed", level="CRIT", show=False)
    try:
        news_result = await loop.run_in_executor(None, publish_bulletin_sync)
        log(f"[PUBLISH - NEWS]: {news_result}", "feed", show=False)
    except Exception as e:
        log(f"[PUBLISH - NEWS]: {type(e).__name__}: {e}", "feed", level="CRIT", show=False)
    return result
