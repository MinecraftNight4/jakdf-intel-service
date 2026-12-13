"""Boletín de noticias para el repo de respaldo (lo lee la Activity).

Dos archivos, en la carpeta ``news/`` del repo:

    news/index.json      lista ligera (id, título, tipo, fecha, logo, ancla)
    news/bulletin.html   todas las noticias en un solo HTML (tablas, imágenes, fechas)

El HTML no copia el CSS de la web oficial (cambia y pesa). Reescribe el cuerpo
a etiquetas simples: h2/h3, p, ul, img, table y <time datetime="...">. El texto
inicial de cada fecha es UTC; un script del propio HTML lo pasa a la zona
horaria del dispositivo (dd/mm/yyyy HH:MM + nombre corto de la zona).

El índice es una ficha por noticia: la categoría va encima y, dentro de un
cuadro del color del tipo, el título y la hora de publicación. Cada ficha y
cada artículo ocupan al menos una pantalla (scroll-snap): hay que seguir
bajando y la vista se engancha al siguiente, en vez de dejarlos pegados.

Las URLs de imagen de kj8 caducan (~24 h) y traen ``?Expires&Signature`` nuevo
en cada lectura. El checksum ignora esa query y también ``logo``, así que un
ciclo de 30 minutos no vuelve a subir el boletín. ``__date`` (dd/mm/yyyy UTC)
y ``template`` sí entran: la puerta se abre una vez al día para refrescar las
firmas, o antes si cambió el texto o esta plantilla.
"""
import hashlib
import html
import json
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

NEWS_LINK = "https://info.kj8-thegame.com/news/{uuid}?language=en&platform=discordbot__JAKDF-INTEL__discord_gg_kaijuno8"
SITE = "https://info.kj8-thegame.com"
# Sube el HTML otra vez cuando cambia la plantilla, aunque el texto de las noticias no.
BULLETIN_TEMPLATE = 3

_BLOCKS = ("h1", "h2", "h3", "h4", "p", "table", "ul", "ol", "li", "img", "picture")
_SKIP_UNDER = ("table", "ul", "ol", "picture")
_QUERY = re.compile(r"(https?://[^\s\"'<>?]+)\?[^\s\"'<>]*")
_DISCORD_TS = re.compile(r"<t:(\d+)>")
_MD_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^\s)]+)\)")


def day_stamp(now: int) -> str:
    """Fecha del día en UTC, ``dd/mm/yyyy``. Es la puerta diaria de subida."""
    return datetime.fromtimestamp(int(now), timezone.utc).strftime("%d/%m/%Y")


def strip_signed_query(text: str) -> str:
    """Quita ``?Expires=...`` (y cualquier query) para que la firma no cambie el checksum."""
    return _QUERY.sub(r"\1", text or "")


def _as_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _http_url(url: Any) -> Optional[str]:
    if not url or not str(url).startswith(("http://", "https://")):
        return None
    return str(url)


def _abs_url(url: str) -> str:
    url = (url or "").strip()
    if url.startswith(("http://", "https://")):
        return url
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("/"):
        return SITE + url
    return ""


def _esc(text: str) -> str:
    return html.escape(text or "", quote=True)


def _time_from_datetime(dt: datetime) -> str:
    utc = dt.astimezone(timezone.utc)
    iso = utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    label = utc.strftime("%d/%m/%Y %H:%M UTC")
    return f'<time datetime="{iso}">{label}</time>'


def _time_from_iso(iso: str) -> str:
    iso = (iso or "").strip()
    try:
        return _time_from_datetime(datetime.fromisoformat(iso.replace("Z", "+00:00")))
    except ValueError:
        return _esc(iso)


def _time_from_unix(ts: int) -> str:
    try:
        return _time_from_datetime(datetime.fromtimestamp(int(ts), timezone.utc))
    except (OSError, OverflowError, ValueError):
        return ""


def _emphasis_classes(container) -> tuple:
    """Clases del <style> de la noticia que son negrita o subrayado (el resto se tira)."""
    bold, under = set(), set()
    style = container.find("style") if container is not None else None
    if style is None:
        return bold, under
    for match in re.finditer(r"\.([A-Za-z0-9_-]+)\{([^}]*)\}", style.get_text() or ""):
        body = re.sub(r"\s+", "", match.group(2)).lower()
        if "font-weight:700" in body or "font-weight:bold" in body:
            bold.add(match.group(1))
        if "text-decoration:underline" in body:
            under.add(match.group(1))
    return bold, under


def _img_src(el) -> str:
    node = el if getattr(el, "name", None) == "img" else el.find("img")
    if node is None:
        return ""
    return _abs_url(node.get("src") or "")


def _inline_html(el, bold: set, under: set) -> str:
    parts: List[str] = []
    for child in getattr(el, "children", ()):
        name = getattr(child, "name", None)
        if name is None:
            text = re.sub(r"\s+", " ", str(child).replace("\xa0", " "))
            if text:
                parts.append(_esc(text))
            continue
        if name in ("script", "style"):
            continue
        if name == "br":
            parts.append("<br>")
            continue
        classes = set(child.get("class") or [])
        if "js-datetime" in classes:
            parts.append(_time_from_iso(child.get_text(strip=True)))
            continue
        if name in ("img", "picture"):
            src = _img_src(child)
            if src:
                parts.append(f'<img src="{_esc(src)}" alt="">')
            continue
        if name == "a":
            href = _abs_url(child.get("href") or "")
            inner = _inline_html(child, bold, under).strip()
            if href and inner:
                parts.append(f'<a href="{_esc(href)}">{inner}</a>')
            elif inner:
                parts.append(inner)
            continue
        inner = _inline_html(child, bold, under)
        if not inner.strip():
            continue
        if classes & under:
            inner = f"<u>{inner}</u>"
        if classes & bold or name in ("strong", "b"):
            inner = f"<strong>{inner}</strong>"
        elif name in ("em", "i"):
            inner = f"<em>{inner}</em>"
        parts.append(inner)
    return "".join(parts)


def _under_skipped(el, root) -> bool:
    """No repetir lo que ya pinta un padre (tabla, lista, picture, o la imagen de un <p>)."""
    parent = el.parent
    while parent is not None and parent is not root:
        name = getattr(parent, "name", None)
        if name in _SKIP_UNDER:
            return True
        if name == "p" and el.name in ("img", "picture"):
            return True
        parent = parent.parent
    return False


def _iter_blocks(root):
    for el in root.descendants:
        name = getattr(el, "name", None)
        if name not in _BLOCKS or _under_skipped(el, root):
            continue
        yield el


def _cell_html(cell, bold: set, under: set) -> str:
    paragraphs = cell.find_all("p", recursive=False)
    targets = paragraphs or [cell]
    bits = []
    for node in targets:
        inner = _inline_html(node, bold, under).strip()
        if inner:
            bits.append(inner)
    return "<br>".join(bits)


def _table_html(table, bold: set, under: set) -> str:
    rows = []
    for tr in table.find_all("tr"):
        cells = []
        for cell in tr.find_all(("th", "td"), recursive=False):
            tag = "th" if cell.name == "th" else "td"
            attrs = ""
            for key in ("colspan", "rowspan"):
                raw = cell.get(key)
                if raw and str(raw).isdigit() and int(raw) > 1:
                    attrs += f' {key}="{int(raw)}"'
            cells.append(f"<{tag}{attrs}>{_cell_html(cell, bold, under)}</{tag}>")
        if cells:
            rows.append("<tr>" + "".join(cells) + "</tr>")
    if not rows:
        return ""
    return "<table>" + "".join(rows) + "</table>"


def _render_block(el, bold: set, under: set) -> str:
    name = el.name
    if name in ("h1", "h2", "h3", "h4"):
        inner = _inline_html(el, bold, under).strip()
        return f"<{name}>{inner}</{name}>" if inner else ""
    if name == "p":
        inner = _inline_html(el, bold, under).strip()
        if not inner:
            return ""
        # Un párrafo que solo es la imagen del banner no necesita <p>.
        if inner.startswith("<img ") and inner.endswith(">") and inner.count("<img ") == 1:
            return inner
        return f"<p>{inner}</p>"
    if name in ("img", "picture"):
        src = _img_src(el)
        return f'<img src="{_esc(src)}" alt="">' if src else ""
    if name == "table":
        return _table_html(el, bold, under)
    if name in ("ul", "ol"):
        items = []
        for li in el.find_all("li", recursive=False):
            inner = _inline_html(li, bold, under).strip()
            if inner:
                items.append(f"<li>{inner}</li>")
        return f"<{name}>{''.join(items)}</{name}>" if items else ""
    if name == "li":
        inner = _inline_html(el, bold, under).strip()
        return f"<ul><li>{inner}</li></ul>" if inner else ""
    return ""


def render_article_body(container) -> str:
    """Cuerpo de una noticia (HTML simple) a partir del div oficial. '' si no hay cuerpo."""
    if container is None:
        return ""
    bold, under = _emphasis_classes(container)
    chunks: List[str] = []
    pending: List[str] = []

    def flush_list() -> None:
        if pending:
            chunks.append("<ul>" + "".join(pending) + "</ul>")
            pending.clear()

    for el in _iter_blocks(container):
        if el.name == "li" and (el.parent is None or el.parent.name not in ("ul", "ol")):
            inner = _inline_html(el, bold, under).strip()
            if inner:
                pending.append(f"<li>{inner}</li>")
            continue
        flush_list()
        chunk = _render_block(el, bold, under)
        if chunk:
            chunks.append(chunk)
    flush_list()
    return "\n".join(chunks)


def nodes_to_html(article: dict) -> str:
    """Respaldo si la noticia se guardó antes de existir ``article_html`` (texto de Discord)."""
    parts: List[str] = []
    nodes = article.get("article_node") or []
    items = article.get("article_item") or []
    for node, content in zip(nodes, items):
        content = str(content or "")
        if node == "img":
            src = _http_url(content)
            if src:
                parts.append(f'<img src="{_esc(src)}" alt="">')
            continue
        if node != "txt" or not content.strip():
            continue
        parts.append(f"<p>{_discord_text_html(content)}</p>")
    return "\n".join(parts)


def _discord_text_html(text: str) -> str:
    pieces: List[str] = []
    cursor = 0
    spans = []
    for match in _DISCORD_TS.finditer(text):
        spans.append((match.start(), match.end(), "time", match.group(1)))
    for match in _MD_LINK.finditer(text):
        spans.append((match.start(), match.end(), "link", match))
    spans.sort(key=lambda item: item[0])
    for start, end, kind, payload in spans:
        if start < cursor:
            continue
        pieces.append(_esc(text[cursor:start]).replace("\n", "<br>\n"))
        if kind == "time":
            pieces.append(_time_from_unix(int(payload)) or _esc(text[start:end]))
        else:
            label, href = payload.group(1), payload.group(2)
            pieces.append(f'<a href="{_esc(href)}">{_esc(label)}</a>')
        cursor = end
    pieces.append(_esc(text[cursor:]).replace("\n", "<br>\n"))
    return "".join(pieces)


def article_body(article: dict) -> str:
    html_body = article.get("article_html")
    if isinstance(html_body, str) and html_body.strip():
        return html_body
    return nodes_to_html(article)


def _color(value: Any) -> str:
    text = str(value or "").strip().lstrip("#")
    return text.lower() if re.fullmatch(r"[0-9a-fA-F]{6}", text) else "ffffff"


def public_articles(news: Dict[str, Any]) -> List[dict]:
    """Noticias en el orden del índice oficial (el de news.json)."""
    found = []
    if not isinstance(news, dict):
        return found
    for article in news.values():
        if not isinstance(article, dict) or not article.get("article_uuid"):
            continue
        uid = str(article.get("article_uuid"))
        found.append({
            "id": uid,
            "title": " ".join(str(article.get("article_name") or "").split()),
            "type": str(article.get("article_type") or "").strip().lower(),
            "color": _color(article.get("article_rgbs")),
            "posted": _as_int(article.get("article_time")),
            "logo": _http_url(article.get("article_logo")),
            "source": NEWS_LINK.format(uuid=uid),
            "anchor": f"n-{uid}",
            "body": article_body(article),
        })
    return found


def content_checksum(articles: List[dict], stamp: str) -> str:
    """Texto + ``__date`` + plantilla. No entran ``logo`` ni la query de las imágenes."""
    stable = {
        "__date": stamp,
        "template": BULLETIN_TEMPLATE,
        "articles": [
            {
                "id": item["id"],
                "title": item["title"],
                "type": item["type"],
                "color": item["color"],
                "posted": item["posted"],
                "source": item["source"],
                "anchor": item["anchor"],
                "body": strip_signed_query(item["body"]),
            }
            for item in articles
        ],
    }
    raw = json.dumps(stable, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def index_document(articles: List[dict], stamp: str, checksum: str) -> dict:
    return {
        "last_checksum_sent": checksum,
        "__date": stamp,
        "html": "bulletin.html",
        "articles": [
            {
                "id": item["id"],
                "title": item["title"],
                "type": item["type"],
                "color": item["color"],
                "posted": item["posted"],
                "logo": item["logo"],
                "source": item["source"],
                "anchor": item["anchor"],
            }
            for item in articles
        ],
    }


def bulletin_document(articles: List[dict], stamp: str) -> str:
    """Un solo HTML. El índice es ``#index``; cada noticia es ``<article id="n-{id}">``."""
    nav = []
    blocks = []
    total = len(articles)
    for index, item in enumerate(articles):
        accent = item["color"]
        posted = _time_from_unix(item["posted"]) if item["posted"] > 0 else ""
        cat = _esc(item["type"] or "news")
        title = _esc(item["title"] or item["id"])
        nav.append(
            "<li>"
            f'<p class="cat">{cat}</p>'
            f'<a class="card" href="#{_esc(item["anchor"])}" '
            f'style="border-color:#{accent};background:#{accent}33">'
            f'<span class="title">{title}</span>'
            f"{posted if posted else ''}"
            "</a></li>"
        )
        if index == 0:
            prev_href, prev_label = "#index", "Article index"
        else:
            prev_href, prev_label = f'#{articles[index - 1]["anchor"]}', "Previous article"
        if index + 1 < total:
            next_href, next_label = f'#{articles[index + 1]["anchor"]}', "Next article"
        else:
            next_href, next_label = "#index", "Back to index"
        blocks.append(
            f'<article class="sheet" id="{_esc(item["anchor"])}" data-type="{cat}" '
            f'style="--accent:#{accent}">\n'
            f'<p class="cat">{cat}</p>\n'
            f"<h1>{title}</h1>\n"
            '<div class="actions">'
            f'<a class="btn official" href="{_esc(item["source"])}" target="_blank" rel="noopener">'
            "Open official website</a>"
            '<a class="btn" href="#index">Open article index</a>'
            "</div>\n"
            f'<div class="body">\n{item["body"]}\n</div>\n'
            '<p class="pager">'
            f'<a class="btn" href="{_esc(prev_href)}">{prev_label}</a>'
            f'<a class="btn" href="{_esc(next_href)}">{next_label}</a>'
            "</p>\n"
            "</article>"
        )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>KAIJU NO. 8 — News</title>
<style>
:root {{ color-scheme: dark; }}
html {{ scroll-snap-type: y proximity; scroll-behavior: smooth; }}
body {{ margin: 0; background: #101014; color: #eee; font: 16px/1.5 "Segoe UI", sans-serif; }}
.sheet {{
  box-sizing: border-box;
  max-width: 880px;
  margin: 0 auto;
  padding: 20px 16px 84vh; /* tripled bottom space between articles */
  min-height: 100dvh;
  scroll-snap-align: start;
  scroll-snap-stop: always;
}}
.kicker {{ margin: 0; color: #8d8d96; font-size: 13px; letter-spacing: 0.08em; text-transform: uppercase; }}
nav ol {{ list-style: none; padding: 0; margin: 18px 0 0; }}
nav li {{ margin: 0 0 18px; }}
.cat {{ margin: 0 0 6px; font-size: 12px; letter-spacing: 0.08em; text-transform: uppercase; color: #c8c8d0; }}
a.card {{
  display: block;
  text-decoration: none;
  color: inherit;
  border: 2px solid #fff;
  border-radius: 12px;
  padding: 14px 14px 12px;
}}
a.card .title {{ display: block; font-weight: 700; font-size: 1.05rem; }}
a.card time {{ display: block; margin-top: 8px; font-size: 13px; }}
a {{ color: #9ecbff; }}
article.sheet {{ border-top: 4px solid var(--accent, #fff); }}
h1 {{ font-size: 1.4rem; margin: 0.15em 0 0.35em; }}
h2 {{ font-size: 1.12rem; margin: 1.1em 0 0.4em; }}
h3 {{ font-size: 1rem; margin: 1em 0 0.3em; }}
.actions, .pager {{ display: flex; flex-wrap: wrap; gap: 8px; margin: 12px 0 4px; }}
.btn {{
  display: inline-block;
  padding: 9px 12px;
  border-radius: 8px;
  border: 1px solid #3d3d46;
  background: #1b1b22;
  color: #f2f2f2;
  text-decoration: none;
  font-size: 14px;
}}
.btn.official {{ border-color: var(--accent, #9ecbff); }}
img {{ max-width: 100%; height: auto; display: block; margin: 12px auto; }}
table {{ border-collapse: collapse; width: 100%; margin: 12px 0; }}
td, th {{ border: 1px solid #3a3a3a; padding: 8px; vertical-align: top; }}
tr:first-child {{ background: #242428; font-weight: 700; }}
time {{ color: #ffd27a; white-space: nowrap; }}
</style>
</head>
<body>
<section class="sheet" id="index">
<p class="kicker">KAIJU NO. 8 · updated {_esc(stamp)}</p>
<h1>News</h1>
<nav aria-label="News"><ol>
{chr(10).join(nav)}
</ol></nav>
</section>
{chr(10).join(blocks)}
<script>
(function () {{
  function two(n) {{ return (n < 10 ? "0" : "") + n; }}
  function zoneName(date) {{
    try {{
      var parts = new Intl.DateTimeFormat(undefined, {{ timeZoneName: "short" }}).formatToParts(date);
      for (var i = 0; i < parts.length; i++) {{
        if (parts[i].type === "timeZoneName") return parts[i].value;
      }}
    }} catch (e) {{}}
    return "";
  }}
  function monthName(date) {{
    return date.toLocaleString("en-US", {{ month: "long" }});
  }}
  function relative(date) {{
    var now = new Date();
    var diffMs = date.getTime() - now.getTime();
    var abs = Math.abs(diffMs);
    var mins = Math.round(abs / 60000);
    if (mins < 1) return diffMs >= 0 ? "now" : "just now";
    if (mins < 60) return (diffMs >= 0 ? "in " : "") + mins + "m" + (diffMs >= 0 ? "" : " ago");
    var hours = Math.round(mins / 60);
    if (hours < 48) return (diffMs >= 0 ? "in " : "") + hours + "h" + (diffMs >= 0 ? "" : " ago");
    var days = Math.round(hours / 24);
    return (diffMs >= 0 ? "in " : "") + days + "d" + (diffMs >= 0 ? "" : " ago");
  }}
  var nodes = document.querySelectorAll("time[datetime]");
  for (var i = 0; i < nodes.length; i++) {{
    var node = nodes[i];
    var date = new Date(node.getAttribute("datetime"));
    if (isNaN(date.getTime())) continue;
    var zone = zoneName(date);
    node.textContent = monthName(date) + " " + date.getDate() + ", " + date.getFullYear()
      + " - " + two(date.getHours()) + ":" + two(date.getMinutes())
      + (zone ? " " + zone : "")
      + " (" + relative(date) + ")";
  }}
}})();
</script>
</body>
</html>
"""
