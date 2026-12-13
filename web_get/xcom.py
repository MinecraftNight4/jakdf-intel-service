from logger import info, warn, crit, log
import requests
import json
import os
import time
import hashlib
import re


DEFAULT_UA = "https://github.com/MinecraftNight4/intel-jakdf-service"
SETUP_PREFIX = "setup_"
DEFAULT_SETUP = {
    "setup_tracker": [{"user": "", "uuid": ""}],
    "setup_user-agent": DEFAULT_UA,
}


def only_accounts(xcom: dict) -> dict:
    """Solo las cuentas (dict) del xcom.json: descarta las claves de configuracion ``setup_*``."""
    return {k: v for k, v in (xcom or {}).items() if not str(k).startswith(SETUP_PREFIX) and isinstance(v, dict)}


class KaijuReadXCom:
    def __init__(self, storage_file: str = "sys_save/http/xcom.json"):
        self.storage_file = storage_file
        self.xcom_storage: dict = {}

        # Claves "setup_*" del json: configuracion, NO son cuentas.
        #   setup_tracker    : [{"user": "<@ sin la arroba>", "uuid": "<id numerico de la cuenta>"}, ...]
        #   setup_user-agent : User-Agent de las peticiones
        self.tracker: list[dict] = []
        self.accounts: list[str] = []          # @ configurados (lo usa sys_time/feed/__base.py)
        self.headers = {"User-Agent": DEFAULT_UA}
        self.reload_setup()

        # FxEmbed /2/profile/<h>/statuses esta intermitente (404/500) desde 2026-12-10.
        # Intentos por cuenta, en orden: (por_id, con_respuestas)
        #   por_id=False -> /profile/<@usuario>/...      por_id=True -> /profile/id:<uuid>/...
        #   con_respuestas=True agrega &with_replies=1 (otro camino upstream; las respuestas a OTRAS cuentas se descartan)
        # Para volver a 2 intentos basta con borrar las dos ultimas tuplas.
        self.attempt_plan: list[tuple[bool, bool]] = [
            (False, False),   # 1) @usuario
            (True, False),    # 2) id:<uuid>
            (False, True),    # 3) @usuario + with_replies=1
            (True, True),     # 4) id:<uuid> + with_replies=1
        ]
        self.max_attempts = len(self.attempt_plan)
        self.retry_backoff = 3         # segundos * n de intento
        self.request_timeout = 30
        self.results: dict[str, str] = {}   # cuenta -> "OK" | "STALE" (resumen del scan)
        self.accounts_ok = 0                # cuantas cuentas respondieron en el ultimo run()

    # --------------------------------------------------
    # Cargar datos existentes (para no borrar roadmap)
    # --------------------------------------------------
    def load_existing(self) -> dict:
        if not os.path.exists(self.storage_file):
            return {}
        try:
            with open(self.storage_file, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def reload_setup(self) -> None:
        """Lee setup_tracker / setup_user-agent del json (y los crea con los valores por defecto si faltan)."""
        data = self.load_existing()
        changed = not os.path.exists(self.storage_file)
        for key, default in DEFAULT_SETUP.items():
            if key not in data:
                data[key] = json.loads(json.dumps(default))
                changed = True
        if changed:
            self._write(data)

        tracker = []
        raw = data.get("setup_tracker")
        for item in raw if isinstance(raw, list) else []:
            if not isinstance(item, dict):
                continue
            user = str(item.get("user") or "").strip().lstrip("@")
            uuid = str(item.get("uuid") or "").strip()
            if user:
                tracker.append({"user": user, "uuid": uuid})
        self.tracker = tracker
        self.accounts = [t["user"] for t in tracker]
        ua = data.get("setup_user-agent")
        self.headers = {"User-Agent": ua.strip() if isinstance(ua, str) and ua.strip() else DEFAULT_UA}

    def _write(self, data: dict) -> None:
        os.makedirs(os.path.dirname(self.storage_file) or ".", exist_ok=True)
        with open(self.storage_file, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=4)

    # --------------------------------------------------
    # Guardar
    # --------------------------------------------------
    def storage_data_xcom(self) -> None:
        try:
            # Las claves setup_* viajan intactas en self.xcom_storage (se cargaron con el resto).
            self._write(self.xcom_storage)

            # "'list' object has no attribute 'get'": setup_tracker es una lista -> solo se cuentan cuentas.
            total = sum(len(acc.get("status") or {}) for acc in only_accounts(self.xcom_storage).values())
            log(f"DATABASE: [x{total} status] SUCCESS!", "xcom", show=False)
        except Exception as e:
            log(f"DATABASE: FAILURE! | {e}", "xcom", level="CRIT", show=False)

    # --------------------------------------------------
    # Texto simple (sin markdown complejo)
    # --------------------------------------------------
    def get_text(self, post: dict) -> str:
        # Preferir el texto ya limpio de la API
        text = post.get("text") or ""
        if text.strip():
            return text.strip()

        raw = post.get("raw_text") or {}
        return (raw.get("text") or "").strip()

    # --------------------------------------------------
    # Primer recurso estático (video -> thumbnail_url + url del mp4, photo -> url)
    # --------------------------------------------------
    def get_first_static_media(self, post: dict) -> dict | None:
        media = (post.get("media") or {}).get("all") or []
        for item in media:
            if not isinstance(item, dict):
                continue
            mtype = (item.get("type") or "").lower()
            if mtype == "video":
                thumb = item.get("thumbnail_url")
                if thumb:
                    media = {"type": "video", "thumbnail_url": thumb}
                    # El video en si (el "url" de la API es el mp4 de mayor calidad) + datos utiles.
                    # No se guarda "formats": son 5 variantes y solo inflan el json.
                    for key in ("url", "duration", "width", "height", "format"):
                        if item.get(key):
                            media[key] = item[key]
                    return media
            elif mtype in ("photo", "image"):
                url = item.get("url")
                if url:
                    return {"type": "photo", "url": url}
        return None

    # --------------------------------------------------
    # Mejor imagen del post (la de mayor resolucion) -> para el roadmap
    # --------------------------------------------------
    def get_best_image(self, post: dict) -> str | None:
        media = (post.get("media") or {}).get("all") or []
        best_url = None
        best_area = -1

        for item in media:
            if not isinstance(item, dict):
                continue
            if (item.get("type") or "").lower() not in ("photo", "image"):
                continue
            url = item.get("url")
            if not url:
                continue
            area = (item.get("width") or 0) * (item.get("height") or 0)
            if area >= best_area:
                best_area = area
                best_url = url

        return best_url

    # --------------------------------------------------
    # Procesar un post
    # --------------------------------------------------
    def process_post(self, account: str, post: dict) -> None:
        uuid = str(post.get("id") or "")
        if not uuid:
            return

        url = post.get("url") or f"https://x.com/i/status/{uuid}"
        text = self.get_text(post)

        # Hash simple: UUID + TEXT
        raw_hash = f"{uuid}{text}"
        post_hash = hashlib.sha256(raw_hash.encode("utf-8")).hexdigest()

        # ---- STATUS ----
        if "status" not in self.xcom_storage[account]:
            self.xcom_storage[account]["status"] = {}

        entry: dict = {
            "link": url,
            "uuid": uuid,
            "text": text,
            "hash": f"{uuid}_{post_hash}",
        }
        first_media = self.get_first_static_media(post)
        if first_media:
            entry["media"] = {"all": first_media}
        self.xcom_storage[account]["status"][uuid] = entry

        # ---- roadmap (solo si menciona "content schedule") ----
        if "content schedule" in text.lower():
            preview = self.get_best_image(post)
            if preview:
                if "roadmap" not in self.xcom_storage[account]:
                    self.xcom_storage[account]["roadmap"] = {}

                # Solo añadir si no existe ya
                if uuid not in self.xcom_storage[account]["roadmap"]:
                    self.xcom_storage[account]["roadmap"][uuid] = {
                        "source": url,
                        "preview": preview,
                        "post_at": post.get("created_timestamp") or 0,
                    }
                    log(f"[roadmap] Nuevo item: {uuid}", "xcom", show=False)

    # --------------------------------------------------
    # Una peticion segun attempt_plan
    # --------------------------------------------------
    @staticmethod
    def _is_foreign_reply(post: dict, account: str) -> bool:
        """True si el post responde a OTRA cuenta (las self-replies/hilos se conservan)."""
        rt = post.get("replying_to")
        if not isinstance(rt, dict) or not rt.get("status"):
            return False
        return (rt.get("screen_name") or "").lower() != account.lower()

    def _request_once(self, account: str, uuid: str, attempt: int):
        """
        Devuelve (results | None, motivo).
        results=None => fallo (el motivo queda auditado con el body de la API).
        """
        want_id, with_replies = self.attempt_plan[attempt - 1]
        by_id = want_id and bool(uuid)               # sin uuid el intento por id cae a @usuario
        target = f"id:{uuid}" if by_id else account
        url = f"https://api.fxtwitter.com/2/profile/{target}/statuses?count=20"
        if with_replies:
            url += "&with_replies=1"
        mode = f"{'ID' if by_id else 'USER'}{'+REPLIES' if with_replies else ''}"
        tag = f"[ACCOUNT @{account.upper()}] [TRY {attempt}/{self.max_attempts}] [{mode}]"
        log(f"{tag}: [REQUEST] {url}", "xcom", show=False)

        try:
            response = requests.get(url, timeout=self.request_timeout, headers=self.headers)
        except requests.RequestException as e:
            log(f"{tag}: [NETWORK] {e!r}", "xcom", level="WARN", show=False)
            return None, f"network:{type(e).__name__}"

        log(f"{tag}: [STATUS {response.status_code}] [TIME {response.elapsed}]", "xcom", show=False)

        if response.status_code == 204:
            return [], "empty"

        # Body de la API (FxEmbed responde JSON incluso en 404/500) -> clave para auditar
        try:
            data = response.json()
        except ValueError:
            data = None
            body = (response.text or "")[:200].replace("\n", " ")
            log(f"{tag}: [BODY non-JSON] {body!r}", "xcom", level="WARN", show=False)

        if response.status_code != 200:
            summary = ""
            if isinstance(data, dict):
                summary = f"code={data.get('code')} results={len(data.get('results') or [])} message={data.get('message')!r}"
            log(f"{tag}: [HTTP {response.status_code}] {summary}", "xcom", level="WARN", show=False)
            if response.status_code == 429:
                time.sleep(int(response.headers.get("Retry-After", "10") or 10))
            return None, f"http:{response.status_code}"

        if not isinstance(data, dict) or data.get("code") != 200:
            log(f"{tag}: API code != 200 ({data.get('code') if isinstance(data, dict) else 'n/a'})",
                "xcom", level="WARN", show=False)
            return None, "api_code"

        results = data.get("results") or []
        if with_replies:
            before = len(results)
            results = [p for p in results if not self._is_foreign_reply(p, account)]
            log(f"{tag}: [FILTER] {before} -> {len(results)} (replies a otras cuentas descartadas)",
                "xcom", show=False)
        return results, "ok"

    # --------------------------------------------------
    # Fetch de una cuenta (con reintentos)
    # --------------------------------------------------
    def fetch_account(self, account: str, uuid: str = "") -> bool:
        account = account.lower()
        results = None
        reason = "n/a"

        for attempt in range(1, self.max_attempts + 1):
            results, reason = self._request_once(account, uuid, attempt)
            if results is not None:
                break
            if attempt < self.max_attempts:
                time.sleep(self.retry_backoff * attempt)

        if results is None:
            # CRIT solo cuando se agotan todos los intentos; se conservan los datos viejos.
            age = self._age_label(account)
            log(f"[ACCOUNT @{account.upper()}]: [FAILURE] {self.max_attempts} intentos agotados "
                f"(ultimo motivo: {reason}). Se conservan datos previos. Ultimo OK: {age}",
                "xcom", level="CRIT", show=False)
            self.results[account] = "STALE"
            return False

        # Asegurar estructura de la cuenta (si la clave existia con otra forma, se rehace)
        if not isinstance(self.xcom_storage.get(account), dict):
            self.xcom_storage[account] = {"status": {}, "roadmap": {}}
        acc = self.xcom_storage[account]
        if not isinstance(acc.get("roadmap"), dict):
            acc["roadmap"] = {}

        # STATUS se reemplaza cada scan (solo los posts actuales)
        acc["status"] = {}

        for post in results:
            if post.get("type") == "status":
                try:
                    self.process_post(account, post)
                except Exception as e:
                    # un post raro no debe tirar abajo el resto del scan
                    log(f"[ACCOUNT @{account.upper()}]: [POST {post.get('id')}] {e!r}", "xcom", level="WARN", show=False)

        self._learn_uuid(account, results)
        acc["last_ok"] = int(time.time())
        self.results[account] = "OK"
        log(f"[ACCOUNT @{account.upper()}]: [SUCCESS] {len(results)} posts", "xcom", show=False)
        return True

    def _learn_uuid(self, account: str, results: list) -> None:
        """Si setup_tracker no traia el uuid de esta cuenta, lo toma del autor de sus posts (para el intento 2)."""
        for t in self.tracker:
            if t["user"].lower() != account or t["uuid"]:
                continue
            for post in results:
                author = post.get("author") if isinstance(post, dict) else None
                if isinstance(author, dict) and str(author.get("screen_name") or "").lower() == account and author.get("id"):
                    t["uuid"] = str(author["id"])
                    for raw in self.xcom_storage.get("setup_tracker") or []:
                        if isinstance(raw, dict) and str(raw.get("user") or "").strip().lstrip("@").lower() == account:
                            raw["uuid"] = t["uuid"]
                    log(f"[ACCOUNT @{account.upper()}]: uuid aprendido -> {t['uuid']}", "xcom", show=False)
                    return

    def _age_label(self, account: str) -> str:
        acc = self.xcom_storage.get(account)
        ts = acc.get("last_ok") if isinstance(acc, dict) else None
        if not ts:
            return "desconocido"
        mins = int((time.time() - ts) / 60)
        return f"hace {mins // 60}h {mins % 60}m"

    # --------------------------------------------------
    # Main
    # --------------------------------------------------
    def run(self, progress=None, progress_key: str = "xcom") -> bool:
        log("XCOM: Starting fetch...", "xcom", show=False)

        # Config (setup_*) y datos existentes: se relee cada ciclo, asi editar el json no requiere reiniciar
        self.reload_setup()
        self.xcom_storage = self.load_existing()
        self.results = {}

        total = len(self.tracker)
        if total == 0:
            log("XCOM: setup_tracker no tiene ninguna cuenta con 'user'. Nada que escanear.", "xcom", level="CRIT", show=False)
            return False
        if progress and progress_key:
            progress.update_progress(progress_key, 0, total)

        for i, item in enumerate(list(self.tracker)):
            key = item["user"].lower()

            # Preservar roadmap anterior de esta cuenta
            old_roadmap = {}
            prev = self.xcom_storage.get(key)
            if isinstance(prev, dict) and isinstance(prev.get("roadmap"), dict):
                old_roadmap = prev["roadmap"]

            self.fetch_account(key, item["uuid"])

            # Restaurar / fusionar roadmap (solo anadir, nunca borrar)
            if not isinstance(self.xcom_storage.get(key), dict):
                self.xcom_storage[key] = {"status": {}, "roadmap": {}}

            current_roadmap = self.xcom_storage[key].get("roadmap")
            if not isinstance(current_roadmap, dict):
                current_roadmap = {}
            # old + new (new tiene prioridad si mismo uuid)
            self.xcom_storage[key]["roadmap"] = {**old_roadmap, **current_roadmap}

            if progress and progress_key:
                progress.update_progress(progress_key, i + 1, total)

            if i < total - 1:
                time.sleep(10)

        self.storage_data_xcom()

        ok = sum(1 for v in self.results.values() if v == "OK")
        self.accounts_ok = ok
        summary = ", ".join(f"@{a}={v}" for a, v in self.results.items())
        level = "INFO" if ok == total else ("WARN" if ok else "CRIT")
        log(f"XCOM: Finished. [{ok}/{total} cuentas OK] {summary}", "xcom", level=level, show=False)
        # False => el scheduler lo ve como fallo
        return ok > 0
