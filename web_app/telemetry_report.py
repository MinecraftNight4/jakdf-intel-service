# web_app/telemetry_report.py
"""Informe semanal de telemetria (ultima semana ISO completa, lunes-domingo, UTC): JSON + grafica PNG.

Lee ``history.json`` (lo escribe ``telemetry.Telemetry.process_pending``). No usa dependencias nuevas: la grafica se
dibuja con Pillow (supermuestreo x2 y reduccion) con la fuente del repo. Los textos de la imagen van en ingles.
"""
from __future__ import annotations

import statistics
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

from PIL import Image, ImageDraw, ImageFont

from web_app.telemetry import (ACTIVITY_TOOLS, BOT_METRICS, TELEMETRY_DIR, _atomic_write, _load_json)

FONT_PATH = Path(__file__).resolve().parent / "roboto-mono-variable.ttf"

# Paleta validada (dataviz): bot = azul, activity = naranja. El naranja tiene poco contraste -> leyenda y valores visibles.
SURFACE, INK, INK2, GRID, BASE = "#ffffff", "#191919", "#666666", "#e7e7e7", "#c2c2c2"
C_BOT, C_ACT = "#257de0", "#f47230"


# ------------------------------------------------------------------ construccion del informe
def last_completed_week(today: date):
    """(lunes, domingo) de la ultima semana ISO ya terminada."""
    monday = today - timedelta(days=today.weekday())
    start = monday - timedelta(days=7)
    return start, start + timedelta(days=6)


def week_label(start: date) -> str:
    iso = start.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def build_week(history: dict, start: date) -> dict:
    days_data = history.get("days", {})
    daily: List[dict] = []
    bot_types: Dict[str, int] = {name: 0 for name in BOT_METRICS}
    act_types: Dict[str, int] = {name: 0 for name in ACTIVITY_TOOLS}
    activity_known = False
    for offset in range(7):
        day = (start + timedelta(days=offset)).isoformat()
        entry = days_data.get(day)
        if not entry:
            daily.append({"date": day, "missing": True, "total": 0, "bot": 0, "activity": None, "unique_guilds": 0})
            continue
        for name, value in entry["bot"]["interactions"].items():
            if name in bot_types:
                bot_types[name] += value
        act = entry.get("activity")
        if act:
            activity_known = True
            for name, value in act["interactions"].items():
                if name in act_types:
                    act_types[name] += value
        daily.append({
            "date": day, "missing": False, "total": entry["total"], "bot": entry["bot"]["total"],
            "activity": act["total"] if act else None, "unique_guilds": entry["bot"]["unique_guilds"],
        })
    present = [d for d in daily if not d["missing"]]
    guilds = [d["unique_guilds"] for d in present]
    bot_total = sum(d["bot"] for d in present)
    act_total = sum(d["activity"] or 0 for d in present)
    end = start + timedelta(days=6)
    return {
        "week": week_label(start), "from": start.isoformat(), "to": end.isoformat(),
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "days_with_data": len(present),
        "totals": {"all": bot_total + act_total, "bot": bot_total, "activity": act_total if activity_known else None},
        "by_type": {"bot": bot_types, "activity": act_types if activity_known else None},
        "daily": daily,
        # Las guilds unicas NO se pueden sumar entre dias (la misma guild cuenta cada dia): solo se da por dia.
        "unique_guilds": {
            "per_day": [d["unique_guilds"] for d in daily], "max": max(guilds) if guilds else 0,
            "mean": round(statistics.mean(guilds), 1) if guilds else 0,
            "note": "per-day counts; cannot be summed across days",
        },
    }


# ------------------------------------------------------------------ grafica
def _font(size: int):
    try:
        font = ImageFont.truetype(str(FONT_PATH), size)
        try:
            font.set_variation_by_axes([400])
        except Exception:
            pass
        return font
    except OSError:
        return ImageFont.load_default()


def _nice_max(value: int) -> int:
    if value <= 0:
        return 10
    step = 10 ** (len(str(value)) - 1)
    for mult in (1, 2, 2.5, 5, 10):
        if value <= step * mult:
            return int(step * mult)
    return value


def _rounded_top(draw, box, fill, radius):
    """Segmento con las dos esquinas superiores redondeadas y la base cuadrada."""
    x0, y0, x1, y1 = box
    if y1 <= y0:
        return
    draw.rounded_rectangle(box, radius=min(radius, (y1 - y0) / 2), fill=fill, corners=(True, True, False, False))


def render_chart(report: dict, path: Path) -> None:
    S = 2                                   # supermuestreo
    n_types = sum(1 for v in report["by_type"]["bot"].values() if v) + \
        sum(1 for v in (report["by_type"]["activity"] or {}).values() if v)
    W, H = 920, 440 + 22 * max(n_types, 1) + 40
    img = Image.new("RGB", (W * S, H * S), SURFACE)
    d = ImageDraw.Draw(img)
    f_title, f_sub, f_txt, f_small = _font(20 * S), _font(12 * S), _font(12 * S), _font(11 * S)

    def text(xy, s, font, fill=INK, anchor="la"):
        d.text((xy[0] * S, xy[1] * S), s, font=font, fill=fill, anchor=anchor)

    def rect(x0, y0, x1, y1, fill):
        d.rectangle((x0 * S, y0 * S, x1 * S, y1 * S), fill=fill)

    t = report["totals"]
    text((32, 24), f"Telemetry {report['week']}", f_title)
    act = t["activity"]
    text((32, 52), f"{report['from']} to {report['to']} (UTC)  |  total {t['all']:,}  |  bot {t['bot']:,}  |  "
                   f"activity {('%s' % format(act, ',')) if act is not None else 'n/a'}", f_sub, INK2)
    # leyenda
    lx = 32
    for color, name in ((C_BOT, "Bot"), (C_ACT, "Activity")):
        rect(lx, 76, lx + 10, 86, color)
        text((lx + 16, 75), name, f_txt, INK2)
        lx += 16 + 8 * len(name) + 22

    # ---- panel 1: columnas apiladas por dia
    px0, px1, py0, py1 = 70, W - 32, 120, 330
    daily = report["daily"]
    peak = max([d_["bot"] + (d_["activity"] or 0) for d_ in daily] + [0])
    top = _nice_max(peak)
    text((32, 100), "Interactions per day", f_sub, INK2)
    for i in range(5):
        value = top * i / 4
        y = py1 - (py1 - py0) * i / 4
        rect(px0, y - 0.5, px1, y + 0.5, BASE if i == 0 else GRID)
        text((px0 - 8, y), f"{int(value):,}", f_small, INK2, "rm")
    slot = (px1 - px0) / 7
    for idx, day in enumerate(daily):
        cx = px0 + slot * idx + slot / 2
        label = date.fromisoformat(day["date"]).strftime("%a %d")
        text((cx, py1 + 8), label, f_small, INK2, "ma")
        if day["missing"]:
            text((cx, py1 - 14), "no data", f_small, INK2, "ma")
            continue
        scale = (py1 - py0) / top
        bot_h = day["bot"] * scale
        act_h = (day["activity"] or 0) * scale
        x0, x1 = cx - 12, cx + 12
        y_bot = py1 - bot_h
        if bot_h > 0:
            if act_h > 0:
                rect(x0, y_bot + 1, x1, py1, C_BOT)                      # hueco de 2 px entre segmentos
            else:
                _rounded_top(d, (x0 * S, y_bot * S, x1 * S, py1 * S), C_BOT, 4 * S)
        if act_h > 0:
            _rounded_top(d, (x0 * S, (y_bot - act_h) * S, x1 * S, (y_bot - 1) * S), C_ACT, 4 * S)
        total = day["bot"] + (day["activity"] or 0)
        text((cx, py1 - (bot_h + act_h) - 6), f"{total:,}", f_small, INK, "ms")

    # ---- panel 2: tipos de interaccion
    items = [(n, v, C_BOT) for n, v in report["by_type"]["bot"].items() if v]
    if report["by_type"]["activity"]:
        items += [(n, v, C_ACT) for n, v in report["by_type"]["activity"].items() if v]
    items.sort(key=lambda it: -it[1])
    text((32, 372), "Interaction types", f_sub, INK2)
    bx0, bx1, by = 190, W - 90, 396
    peak2 = max([v for _, v, _ in items] + [1])
    row = 22
    for name, value, color in items:
        text((bx0 - 10, by + 8), name, f_small, INK2, "rm")
        width = (bx1 - bx0) * value / peak2
        rect(bx0, by, bx0 + 1, by + 16, BASE)
        _hbar(d, bx0 * S, by * S, (bx0 + max(width, 2)) * S, (by + 16) * S, color, S)
        text((bx0 + width + 8, by + 8), f"{value:,}", f_small, INK, "lm")
        by += row
    if not items:
        text((bx0, by + 8), "no interactions recorded", f_small, INK2, "lm")
    if report["days_with_data"] < 7:
        text((32, H - 22), f"{report['days_with_data']}/7 days with data; unique guilds are per-day and not summable",
             f_small, INK2)
    else:
        text((32, H - 22), "Unique guilds are counted per day and cannot be summed across days.", f_small, INK2)

    path.parent.mkdir(parents=True, exist_ok=True)
    img = img.resize((W, H), Image.LANCZOS)
    tmp = path.with_suffix(".tmp.png")
    img.save(tmp, "PNG", optimize=True)
    tmp.replace(path)


def _hbar(draw, x0, y0, x1, y1, color, S):
    """Barra horizontal: base cuadrada en el eje, extremo redondeado de 4 px."""
    r = 4 * S
    draw.rounded_rectangle((x0, y0, x1, y1), radius=r, fill=color)
    draw.rectangle((x0, y0, min(x0 + r, x1), y1), fill=color)


# ------------------------------------------------------------------ orquestacion
def ensure_last_week(today: Optional[date] = None, directory: Optional[Path] = None) -> Optional[dict]:
    """Genera el informe de la ultima semana completa si aun no existe (idempotente). Devuelve el informe o None."""
    base = Path(directory) if directory else TELEMETRY_DIR
    today = today or datetime.now(timezone.utc).date()
    start, _ = last_completed_week(today)
    out = base / "weekly"
    json_path, png_path = out / f"{week_label(start)}.json", out / f"{week_label(start)}.png"
    if json_path.exists() and png_path.exists():
        return None
    history = _load_json(base / "history.json", {"days": {}})
    if not any((start + timedelta(days=i)).isoformat() in history.get("days", {}) for i in range(7)):
        return None                                   # nada que informar: no se crean archivos vacios
    report = build_week(history, start)
    _atomic_write(json_path, report)
    render_chart(report, png_path)
    return report
