"""
Fase 1 del scheduler: los scrapers.

Antes eran cuatro archivos casi idénticos (news/xcom/sale/rmap _schedule.py);
ahora comparten un único envoltorio que registra el resultado en el log de
cada fuente y devuelve True/False.

Todos aceptan (progress, key) aunque no lo usen, para que el scheduler los
llame igual.
"""
from typing import Callable, Dict, Optional, Tuple

from logger import log
from web_get import outage
from web_get.news import KaijuReadNews
from web_get.rmap import run_rmap_scan as _rmap_job
from web_get.sale import run_sale_scan as _sale_job
from web_get.xcom import KaijuReadXCom


# Los scrapers dejan aquí una nota para el resumen del ciclo: {clave: (estado, texto)}.
# Estados: "OK" | "DEGRADED" | "FAIL". El scheduler la lee (y borra) al terminar cada fetch.
_OUTAGE_SOURCE = {"news": "news", "sale": "store"}   # tag del scraper -> fuente de web_get/outage.py
DETAIL: Dict[str, Tuple[str, str]] = {}


def _scan(tag: str, name: str, job: Callable[[], Optional[bool]]) -> bool:
    """Ejecuta `job` registrando inicio/fin en sys_save/logs/<día>/<tag>.log."""
    log("", tag, show=False)
    try:
        log(f"OUTSIDE PROTOCOL: Reading {name}...", tag, show=False)
        result = job()
        log("OUTSIDE PROTOCOL: CLOSED!", tag, show=False)
        return True if result is None else bool(result)
    except Exception as e:
        log(f"OUTSIDE PROTOCOL: FAILURE | {e}", tag, level="CRIT", show=False)
        if tag in _OUTAGE_SOURCE:       # un fallo inesperado ni confirma ni descarta una caida
            outage.report(_OUTAGE_SOURCE[tag], outage.UNKNOWN)
        return False


def run_news_scan(progress=None, key=None) -> bool:
    def job():
        processor = KaijuReadNews()
        # scan_index devuelve False si no pudo ni leer el índice (antes devolvía None y se contaba como OK).
        ok = processor.scan_index(batch_size=3)
        # Si no se pudo leer nada NO se guarda: antes se escribia un news.json vacio encima del bueno
        # (y write_calendar con datos vacios) con cada fallo puntual del sitio.
        if ok is False or not processor.news_storage:
            log("NEWS: sin datos nuevos, se conservan news.json y el calendario anteriores",
                "news", level="WARN", show=False, exc=False)
            DETAIL["news"] = ("FAIL", "sin datos, se conserva lo anterior")
            return False
        log("OUTSIDE PROTOCOL: Saving...", "news", show=False)
        processor.storage_data_news()
        return True

    return _scan("news", "News", job)


def run_xcom_scan(progress=None, key: str = "xcom") -> bool:
    def job():
        scanner = KaijuReadXCom()
        ok = scanner.run(progress=progress, progress_key=key)
        ok_n, total = scanner.accounts_ok, len(scanner.accounts)
        state = "OK" if ok_n == total else ("DEGRADED" if ok_n else "FAIL")
        DETAIL[key] = (state, f"{ok_n}/{total} cuentas")
        return ok

    return _scan("xcom", "XCom", job)


def run_sale_scan(progress=None, key=None) -> bool:
    return _scan("sale", "Store", _sale_job)


def run_rmap_scan(progress=None, key=None) -> bool:
    # Lee lo que guarda XCom: debe correr DESPUÉS de run_xcom_scan.
    return _scan("rmap", "Roadmaps", _rmap_job)
