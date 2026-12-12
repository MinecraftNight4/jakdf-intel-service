"""
Auditoría del bot.

Compatible hacia atrás: ``log(mensaje, prefijo, nivel, show)`` funciona igual que antes
(los ~200 puntos de llamada no hay que tocarlos). Lo nuevo:

  auditory/<día>/<prefijo>.log   detalle por módulo (como siempre)
  auditory/<día>/issues.log      EMPIEZA AQUÍ: solo WARN/CRIT + arranques + resumen de cada ciclo,
                                 con traceback. Es lo que hay que pegar al pedir ayuda.

  * Traceback automático: un log() de nivel WARN/CRIT dentro de un ``except`` adjunta la excepción
    (resumida en el log del módulo, completa en issues.log). ``exc=False`` lo desactiva.
  * ID de ciclo ``[c1212-033001]``: todas las líneas generadas durante un ciclo del scheduler lo llevan,
    aunque vengan de hilos distintos o de archivos distintos.
  * ``log(..., notable=True)`` fuerza que una línea INFO también aparezca en issues.log.
  * Los logs internos de discord.py / asyncio (rate limits, desconexiones, tareas que explotan) y las
    excepciones no capturadas (también de hilos) se redirigen aquí en vez de perderse en la consola.
  * Retención opcional: define LOG_RETENTION_DAYS=30 para borrar carpetas de días más viejos al arrancar.
    Sin esa variable NO se borra nada.

Diagnóstico rápido:  ``python diagnose.py``
"""
import contextvars
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import traceback
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from threading import Lock

# ============================================================
# CONFIGURACIÓN
# ============================================================
LOG_DIR = "auditory"
ISSUES_PREFIX = "issues"
TRACEBACK_FRAMES = 8              # frames (los últimos) que se guardan en issues.log
LEVELS = ("INFO", "WARN", "CRIT")

# Colores para consola
COLORS = {
    "INFO": "\033[92m",   # Verde
    "WARN": "\033[93m",   # Amarillo
    "CRIT": "\033[91m",   # Rojo
    "RESET": "\033[0m",
}

_lock = Lock()
_ROOT = os.path.dirname(os.path.abspath(__file__))
BOOT_ID = uuid.uuid4().hex[:6]

# ID del ciclo actual. Es un ContextVar: sigue a la tarea/hilo que lo definió.
# (Para hilos nuevos usar bind_context(); asyncio y run_coroutine_threadsafe lo copian solos.)
_cycle_var: contextvars.ContextVar[str] = contextvars.ContextVar("kj_cycle", default="")


# ============================================================
# CONTEXTO (ciclo / ids)
# ============================================================
def new_cycle_id() -> str:
    return datetime.now().strftime("c%m%d-%H%M%S")


def new_error_id() -> str:
    """Referencia corta para cruzar un error mostrado al usuario con su traceback en issues.log."""
    return uuid.uuid4().hex[:6]


def current_cycle() -> str:
    return _cycle_var.get()


@contextmanager
def cycle_scope(cycle_id: str):
    token = _cycle_var.set(cycle_id)
    try:
        yield cycle_id
    finally:
        _cycle_var.reset(token)


def bind_context(fn):
    """Envuelve ``fn`` para que, ejecutada en OTRO hilo (p. ej. un ThreadPoolExecutor), herede el ID de ciclo."""
    ctx = contextvars.copy_context()

    def runner(*args, **kwargs):
        return ctx.run(fn, *args, **kwargs)

    return runner


# ============================================================
# EXCEPCIONES
# ============================================================
def _resolve_exc(exc, level: str):
    """exc=False -> nunca; exc=<excepción> -> esa; exc=None -> la que se esté manejando (solo WARN/CRIT)."""
    if exc is False:
        return None
    if isinstance(exc, BaseException):
        return exc
    if exc is True or (exc is None and level in ("WARN", "CRIT")):
        return sys.exc_info()[1]
    return None


def _where(error: BaseException) -> str:
    """'KeyError @ feed_xcom.py:57 in process_feed_xcom': último frame del PROYECTO (no de requests/discord)."""
    tb = error.__traceback__
    last = mine = None
    while tb is not None:
        last = tb
        path = os.path.abspath(tb.tb_frame.f_code.co_filename)
        if path.startswith(_ROOT) and "site-packages" not in path:
            mine = tb
        tb = tb.tb_next
    pick = mine or last
    if pick is None:
        return type(error).__name__
    code = pick.tb_frame.f_code
    try:
        name = os.path.relpath(code.co_filename, _ROOT)
        if name.startswith(".."):            # fuera del proyecto (stdlib, librerías): basta el nombre
            name = os.path.basename(code.co_filename)
    except ValueError:
        name = os.path.basename(code.co_filename)
    return f"{type(error).__name__} @ {name.replace(os.sep, '/')}:{pick.tb_lineno} in {code.co_name}"


def _trace_block(error: BaseException) -> str:
    try:
        text = "".join(traceback.format_exception(type(error), error, error.__traceback__, limit=-TRACEBACK_FRAMES))
    except Exception:
        text = f"{type(error).__name__}: {error}\n"
    return "\n".join("    " + ln for ln in text.rstrip().splitlines())


# ============================================================
# ESCRITURA
# ============================================================
def _get_log_file(prefix: str = "main") -> str:
    today = datetime.now().strftime("%Y-%m-%d")
    day_dir = os.path.join(LOG_DIR, today)
    os.makedirs(day_dir, exist_ok=True)

    # Sanitizar el prefix
    prefix = "".join(c for c in prefix if c.isalnum() or c in ("_", "-")).strip() or "main"

    return os.path.join(day_dir, f"{prefix}.log")


def _append(path: str, text: str) -> None:
    with open(path, "a", encoding="utf-8") as f:
        f.write(text + "\n")


def log(message: str, prefix: str = "main", level: str = "INFO", show: bool = True,
        exc=None, notable: bool = False):
    """
    Uso:
        log("mensaje")
        log("mensaje", "nombre_archivo")
        log("mensaje", "nombre_archivo", "WARN")
        log("mensaje", level="CRIT")             # dentro de un except: adjunta el traceback solo
        log("mensaje", level="CRIT", exc=e)      # excepción explícita (p. ej. en un callback)
        log("mensaje", level="WARN", exc=False)  # sin traceback
        log("mensaje", notable=True)             # INFO que también va a issues.log
    """
    level = str(level).upper().strip()
    if level not in LEVELS:
        level = "INFO"

    message = "" if message is None else str(message)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cycle = _cycle_var.get()
    tag = f" [{cycle}]" if cycle else ""

    error = _resolve_exc(exc, level)
    where = f" [{_where(error)}]" if error is not None else ""

    # Mensaje vacío = separador visual (antes quedaba "[INFO] " suelto).
    line = f"[{now}] [{level}]{tag} {message}{where}" if message.strip() else ""

    try:
        with _lock:
            _append(_get_log_file(prefix), line)
            if line and (level != "INFO" or notable):
                entry = f"[{now}] [{level}]{tag} [{prefix}] {message}{where}"
                if error is not None:
                    entry += "\n" + _trace_block(error)
                _append(_get_log_file(ISSUES_PREFIX), entry)
    except Exception as e:
        print(f"[LOGGER ERROR] No se pudo escribir el log: {e}", file=sys.stderr)

    if show and line:
        color = COLORS.get(level, COLORS["RESET"])
        print(f"{color}{line}{COLORS['RESET']}")


# ============================================================
# ATAJOS
# ============================================================
def info(message: str, prefix: str = "main", show: bool = True):
    log(message, prefix=prefix, level="INFO", show=show)

def warn(message: str, prefix: str = "main", show: bool = True):
    log(message, prefix=prefix, level="WARN", show=show)

def crit(message: str, prefix: str = "main", show: bool = True):
    log(message, prefix=prefix, level="CRIT", show=show)


# ============================================================
# ARRANQUE: banner, retención, y captura de lo que antes se perdía
# ============================================================
def _git_sha() -> str:
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=_ROOT, capture_output=True,
                             text=True, timeout=3)
        return out.stdout.strip() or "n/a"
    except Exception:
        return "n/a"


def prune_old(days: int) -> int:
    """Borra auditory/<YYYY-MM-DD> con más de ``days`` días. Devuelve cuántas carpetas borró."""
    removed = 0
    if days <= 0 or not os.path.isdir(LOG_DIR):
        return 0
    limit = datetime.now() - timedelta(days=days)
    for name in os.listdir(LOG_DIR):
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", name):
            continue
        try:
            if datetime.strptime(name, "%Y-%m-%d") < limit:
                shutil.rmtree(os.path.join(LOG_DIR, name), ignore_errors=True)
                removed += 1
        except ValueError:
            continue
    return removed


class _StdlibBridge(logging.Handler):
    """Manda los logs del módulo ``logging`` (discord.py, asyncio) al sistema de auditoría."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            level = "CRIT" if record.levelno >= logging.ERROR else "WARN"
            exc = record.exc_info[1] if record.exc_info else False
            log(f"[{record.name}] {record.getMessage()}", "discord", level=level, show=False, exc=exc)
        except Exception:
            pass


def _install_crash_hooks() -> None:
    previous_hook = sys.excepthook

    def _sys_hook(exc_type, exc, tb):
        if not issubclass(exc_type, KeyboardInterrupt):
            log(f"UNCAUGHT EXCEPTION: {exc_type.__name__}: {exc}", "main", level="CRIT", exc=exc)
        previous_hook(exc_type, exc, tb)

    def _thread_hook(args):
        if args.exc_type is SystemExit:
            return
        name = args.thread.name if args.thread else "?"
        log(f"UNCAUGHT EXCEPTION IN THREAD '{name}': {args.exc_type.__name__}: {args.exc_value}",
            "main", level="CRIT", exc=args.exc_value)

    sys.excepthook = _sys_hook
    threading.excepthook = _thread_hook


def setup_auditing(stdlib_loggers=("discord", "asyncio")) -> None:
    """Llamar UNA vez al arrancar (main.py): banner, retención opcional y captura de errores huérfanos."""
    try:
        import discord
        discord_version = discord.__version__
    except Exception:
        discord_version = "n/a"

    offset = datetime.now().astimezone().strftime("%z")
    log(
        f"BOOT b-{BOOT_ID} | pid={os.getpid()} | python={platform.python_version()} | "
        f"discord.py={discord_version} | commit={_git_sha()} | tz=UTC{offset[:3]}:{offset[3:]}",
        "main", notable=True, show=False,
    )

    raw = os.getenv("LOG_RETENTION_DAYS", "").strip()
    if raw.isdigit() and int(raw) > 0:
        removed = prune_old(int(raw))
        log(f"AUDIT: retención {raw} días, carpetas borradas: {removed}", "main", show=False)

    bridge = _StdlibBridge(level=logging.WARNING)
    for name in stdlib_loggers:
        target = logging.getLogger(name)
        if not any(isinstance(h, _StdlibBridge) for h in target.handlers):
            target.addHandler(bridge)

    _install_crash_hooks()
