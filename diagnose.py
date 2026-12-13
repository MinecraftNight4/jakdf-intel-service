#!/usr/bin/env python3
"""
Reporte de diagnóstico del bot. Lee auditory/ y sys_save/ y resume en una página lo que hay que ver
cuando algo falla. Funciona con el bot caído y no importa nada del bot.

    python diagnose.py                    # últimas 24 h
    python diagnose.py --hours 6
    python diagnose.py --out reporte.txt  # además lo guarda en un archivo (para adjuntarlo)

Pega el resultado completo al pedir ayuda: trae arranques, estado de los ciclos, problemas agrupados,
tracebacks y la frescura de los datos.
"""
import argparse
import glob
import json
import os
import re
import sys
from collections import OrderedDict
from datetime import datetime, timedelta

LOG_DIR = "auditory"
DATA_GLOB = os.path.join("sys_save", "http", "*.json")
CYCLE_EVERY_MIN = 30          # el scheduler corre en :00 y :30
GAP_ALERT_MIN = 45            # sin ciclo durante más de esto => alerta
STALE_DATA_MIN = 120          # dato sin actualizarse durante más de esto => alerta

LINE_RE = re.compile(
    r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] \[(INFO|WARN|CRIT)\]"
    r"(?: \[(c\d{4}-\d{6})\])?(?: (.*))?$"
)
PREFIXED_RE = re.compile(r"^\[([\w-]+)\] (.*)$", re.S)     # issues.log: "[prefijo] mensaje"
CYCLE_RE = re.compile(r"^CYCLE (c\d{4}-\d{6}) (OK|DEGRADED|ABORTED) (\d+)s \| (.*)$")


# ------------------------------------------------------------------ lectura
def day_dirs(since: datetime, until: datetime):
    day = since.date()
    while day <= until.date():
        path = os.path.join(LOG_DIR, day.isoformat())
        if os.path.isdir(path):
            yield path
        day += timedelta(days=1)


def parse_file(path: str, prefixed: bool, default_prefix: str):
    """Devuelve entradas [{ts, level, cycle, prefix, msg, trace[]}]; las líneas con 4 espacios son el traceback."""
    entries = []
    current = None
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                raw = raw.rstrip("\n")
                m = LINE_RE.match(raw)
                if m:
                    ts, level, cycle, rest = m.group(1), m.group(2), m.group(3) or "", m.group(4) or ""
                    prefix = default_prefix
                    if prefixed:
                        pm = PREFIXED_RE.match(rest)
                        if pm:
                            prefix, rest = pm.group(1), pm.group(2)
                    current = {"ts": datetime.strptime(ts, "%Y-%m-%d %H:%M:%S"), "level": level,
                               "cycle": cycle, "prefix": prefix, "msg": rest, "trace": []}
                    entries.append(current)
                elif current is not None and raw.startswith("    "):
                    current["trace"].append(raw[4:])
    except OSError:
        pass
    return entries


def load_entries(since: datetime, until: datetime):
    """Prefiere issues.log (formato nuevo). Si no existe, cae a los .log de cada módulo (formato anterior)."""
    issues, legacy = [], []
    for folder in day_dirs(since, until):
        issues_path = os.path.join(folder, "issues.log")
        if os.path.exists(issues_path):
            issues += parse_file(issues_path, True, "?")
        else:
            for path in glob.glob(os.path.join(folder, "*.log")):
                stem = os.path.splitext(os.path.basename(path))[0]
                legacy += [e for e in parse_file(path, False, stem) if e["level"] != "INFO"]
    in_window = lambda e: since <= e["ts"] <= until
    issues, legacy = [e for e in issues if in_window(e)], [e for e in legacy if in_window(e)]
    return (issues, False) if issues else (legacy, True)


# ------------------------------------------------------------------ utilidades
def normalize(msg: str) -> str:
    """Quita lo variable (ids, números, tiempos) para agrupar el mismo problema repetido."""
    m = re.sub(r"\[E-[0-9a-f]{6}\]", "[E-x]", msg)
    m = re.sub(r"\d+:\d+:\d+(?:\.\d+)?", "T", m)
    m = re.sub(r"\b[0-9a-f]{12,}\b", "<hex>", m)
    m = re.sub(r"\bx\d+\b", "xN", m)
    # números sueltos y con unidad ("0h 5m", "52s", "3.5%"); no toca nombres como kaijuno8_o
    m = re.sub(r"(?<![\w@])\d+(?:\.\d+)?(?:ms|min|h|m|s|%|KB|MB)?(?![\w])", "N", m)
    return re.sub(r"\s+", " ", m).strip()[:200]


def ago(delta: timedelta) -> str:
    mins = int(delta.total_seconds() // 60)
    return f"{mins // 60}h {mins % 60:02d}m" if mins >= 60 else f"{mins}m"


def short(text: str, n: int = 170) -> str:
    return text if len(text) <= n else text[: n - 3] + "..."


# ------------------------------------------------------------------ secciones
def section_boot(entries, out):
    boots = [e for e in entries if e["msg"].startswith("BOOT ")]
    out.append("## Arranques del bot")
    if not boots:
        out.append("  (sin líneas BOOT en la ventana: el bot no se reinició, o aún no usa el logger nuevo)")
    for e in boots[-3:]:
        out.append(f"  {e['ts']:%m-%d %H:%M:%S}  {short(e['msg'], 200)}")
    if len(boots) > 3:
        out.append(f"  ... {len(boots)} arranques en la ventana (reinicios frecuentes = crash loop)")


def section_cycles(entries, now, out, legacy):
    out.append("## Ciclos del scheduler")
    if legacy:
        out.append("  (no disponible: requiere el logger nuevo; los ciclos viejos no tienen resumen)")
        return
    cycles = []
    for e in entries:
        m = CYCLE_RE.match(e["msg"])
        if m:
            cycles.append((e["ts"], m.group(1), m.group(2), int(m.group(3)), m.group(4)))
    if not cycles:
        out.append("  SIN CICLOS en la ventana. ¿Bot caído o scheduler muerto?")
        return
    counts = OrderedDict((s, sum(1 for c in cycles if c[2] == s)) for s in ("OK", "DEGRADED", "ABORTED"))
    out.append("  " + "  ".join(f"{k}={v}" for k, v in counts.items()) + f"  (total {len(cycles)})")
    for ts, cid, state, secs, detail in cycles[-5:]:
        out.append(f"  {ts:%m-%d %H:%M} {cid} {state:<8} {secs}s | {short(detail, 150)}")
    since_last = now - cycles[-1][0]
    if since_last > timedelta(minutes=GAP_ALERT_MIN):
        out.append(f"  !! El último ciclo terminó hace {ago(since_last)} (debería haber uno cada {CYCLE_EVERY_MIN} min)")
    gaps = [(a[0], b[0]) for a, b in zip(cycles, cycles[1:]) if b[0] - a[0] > timedelta(minutes=GAP_ALERT_MIN)]
    for a, b in gaps[-3:]:
        out.append(f"  !! Hueco sin ciclos: {a:%m-%d %H:%M} -> {b:%m-%d %H:%M} ({ago(b - a)})")


def section_issues(entries, out, legacy):
    out.append("## Problemas (WARN/CRIT) agrupados")
    problems = [e for e in entries if e["level"] in ("WARN", "CRIT") and not CYCLE_RE.match(e["msg"])]
    if not problems:
        out.append("  Ninguno en la ventana.")
        return []
    groups = {}
    for e in problems:
        key = (e["level"], e["prefix"], normalize(e["msg"]))
        g = groups.setdefault(key, {"n": 0, "first": e["ts"], "last": e["ts"], "example": e, "cycles": set()})
        g["n"] += 1
        g["last"] = e["ts"]
        if e["cycle"]:
            g["cycles"].add(e["cycle"])
    order = sorted(groups.items(), key=lambda kv: (kv[0][0] != "CRIT", -kv[1]["n"]))
    for (level, prefix, _), g in order[:12]:
        span = f"{g['first']:%m-%d %H:%M} -> {g['last']:%m-%d %H:%M}"
        cyc = f", {len(g['cycles'])} ciclos" if g["cycles"] else ""
        out.append(f"  [{level}] x{g['n']:<4} {prefix:<10} {span}{cyc}")
        out.append(f"         {short(g['example']['msg'])}")
    if len(order) > 12:
        out.append(f"  ... y {len(order) - 12} grupos más")
    if legacy:
        out.append("  (formato anterior: sin traceback ni ID de ciclo)")
    return [g["example"] for _, g in order]


def section_traces(examples, out):
    seen, shown = set(), 0
    for e in examples:
        if not e["trace"]:
            continue
        sig = e["trace"][-1] if e["trace"] else ""
        if sig in seen:
            continue
        seen.add(sig)
        if shown == 0:
            out.append("## Tracebacks distintos (más graves primero)")
        out.append(f"  --- {e['ts']:%m-%d %H:%M:%S} [{e['prefix']}] {short(e['msg'], 110)}")
        out += ["  " + ln for ln in e["trace"][-10:]]
        shown += 1
        if shown >= 3:
            break


def section_data(now, out):
    out.append("## Frescura de datos (sys_save/http)")
    files = sorted(glob.glob(DATA_GLOB))
    if not files:
        out.append("  (no hay archivos en sys_save/http)")
        return
    for path in files:
        age = now - datetime.fromtimestamp(os.path.getmtime(path))
        flag = "  !! VIEJO" if age > timedelta(minutes=STALE_DATA_MIN) else ""
        out.append(f"  {os.path.basename(path):<16} actualizado hace {ago(age):>8}{flag}")
        if os.path.basename(path) == "xcom.json":
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
                for account, body in data.items():
                    if not isinstance(body, dict):      # claves setup_*
                        continue
                    last_ok = body.get("last_ok")
                    n = len(body.get("status") or {})
                    when = ago(now - datetime.fromtimestamp(last_ok)) if last_ok else "sin dato"
                    stale = last_ok and now - datetime.fromtimestamp(last_ok) > timedelta(minutes=STALE_DATA_MIN)
                    out.append(f"      @{account:<16} {n:>3} posts, último scan OK hace {when}{'  !! VIEJO' if stale else ''}")
            except (OSError, ValueError, AttributeError):
                out.append("      (xcom.json ilegible)")


def section_disk(out):
    out.append("## Espacio de logs")
    if not os.path.isdir(LOG_DIR):
        out.append("  (no existe la carpeta auditory)")
        return
    sizes = []
    for name in sorted(os.listdir(LOG_DIR)):
        folder = os.path.join(LOG_DIR, name)
        if os.path.isdir(folder):
            total = sum(os.path.getsize(os.path.join(folder, f)) for f in os.listdir(folder)
                        if os.path.isfile(os.path.join(folder, f)))
            sizes.append((name, total, len(os.listdir(folder))))
    grand = sum(s[1] for s in sizes)
    out.append(f"  {len(sizes)} días, {grand / 1_048_576:.1f} MB en total")
    for name, total, files in sizes[-3:]:
        out.append(f"  {name}: {total / 1024:.0f} KB en {files} archivos")
    out.append("  (define LOG_RETENTION_DAYS=30 para que el bot borre días viejos al arrancar)")


# ------------------------------------------------------------------ main
def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Reporte de diagnóstico del bot")
    ap.add_argument("--hours", type=float, default=24, help="ventana a analizar (default 24)")
    ap.add_argument("--out", help="guardar también el reporte en este archivo")
    args = ap.parse_args()

    now = datetime.now()
    since = now - timedelta(hours=args.hours)
    entries, legacy = load_entries(since, now)

    out = [f"=== DIAGNÓSTICO JAKDF | {now:%Y-%m-%d %H:%M:%S} UTC{now.astimezone():%z} | ventana {args.hours:g} h ==="]
    if legacy:
        out.append("AVISO: no hay issues.log en la ventana; se leyeron los .log de cada módulo (formato anterior).")
    out.append("")
    section_boot(entries, out); out.append("")
    section_cycles(entries, now, out, legacy); out.append("")
    examples = section_issues(entries, out, legacy); out.append("")
    section_traces(examples, out); out.append("")
    section_data(now, out); out.append("")
    section_disk(out)

    text = "\n".join(out)
    print(text)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
        print(f"\n(guardado en {args.out})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
