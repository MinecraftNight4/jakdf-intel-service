from logger import info, warn, crit, log
import requests
import json
import os
import time
import hashlib
import re


class KaijuReadXCom:
    def __init__(self, storage_file: str = "sys_save/http/xcom.json"):
        self.storage_file = storage_file
        self.xcom_storage: dict = {}

        self.accounts: list[str] = [
            "Kj8_TheGame_en",
            "kaijuno8_o_en",
            "Kj8_TheGame",
            "kaijuno8_o"
        ]

        self.headers = {
            "User-Agent": "Mozilla/5.0 (JAKDF DISCORD BOT - SCANNING X UPDATES - @mnight4)"
        }

        # FxEmbed /2/profile/<h>/statuses esta intermitente (404/500) desde 2026-12-10.
        self.max_attempts = 4          # intentos por cuenta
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

    # --------------------------------------------------
    # Guardar
    # --------------------------------------------------
    def storage_data_xcom(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.storage_file), exist_ok=True)
            with open(self.storage_file, "w", encoding="utf-8") as f:
                json.dump(self.xcom_storage, f, ensure_ascii=False, indent=4)

            # Solo cuentan las entradas con forma de cuenta (dict). Una clave rara (lista, etc.)
            # ya no rompe el conteo: antes lanzaba "'list' object has no attribute 'get'".
            total = 0
            for key, acc in self.xcom_storage.items():
                if not isinstance(acc, dict):
                    log(f"DATABASE: la clave {key!r} no es una cuenta ({type(acc).__name__}); se ignora en el conteo",
                        "xcom", level="WARN", show=False)
                    continue
                status = acc.get("status")
                total += len(status) if isinstance(status, (dict, list)) else 0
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
    # Primer recurso estático (video -> thumbnail_url, photo -> url)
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
                    return {"type": "video", "thumbnail_url": thumb}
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
    # Una peticion (siempre el link limpio, sin with_replies)
    # --------------------------------------------------
    def _request_once(self, account: str, attempt: int):
        """
        Devuelve (results | None, motivo).
        results=None => fallo (el motivo queda auditado con el body de la API).
        """
        url = f"https://api.fxtwitter.com/2/profile/{account}/statuses?count=20"
        tag = f"[ACCOUNT @{account.upper()}] [TRY {attempt}/{self.max_attempts}]"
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

        return data.get("results") or [], "ok"

    # --------------------------------------------------
    # Fetch de una cuenta (con reintentos)
    # --------------------------------------------------
    def fetch_account(self, account: str) -> bool:
        account = account.lower()
        results = None
        reason = "n/a"

        for attempt in range(1, self.max_attempts + 1):
            results, reason = self._request_once(account, attempt)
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

        acc["last_ok"] = int(time.time())
        self.results[account] = "OK"
        log(f"[ACCOUNT @{account.upper()}]: [SUCCESS] {len(results)} posts", "xcom", show=False)
        return True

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

        # Cargar datos existentes para preservar roadmap
        existing = self.load_existing()
        self.xcom_storage = existing
        self.results = {}

        total = len(self.accounts)
        if progress and progress_key:
            progress.update_progress(progress_key, 0, total)

        for i, account in enumerate(self.accounts):
            key = account.lower()

            # Preservar roadmap anterior de esta cuenta
            old_roadmap = {}
            prev = self.xcom_storage.get(key)
            if isinstance(prev, dict) and isinstance(prev.get("roadmap"), dict):
                old_roadmap = prev["roadmap"]

            self.fetch_account(key)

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

            if i < len(self.accounts) - 1:
                time.sleep(10)

        self.storage_data_xcom()

        ok = sum(1 for v in self.results.values() if v == "OK")
        self.accounts_ok = ok
        summary = ", ".join(f"@{a}={v}" for a, v in self.results.items())
        level = "INFO" if ok == total else ("WARN" if ok else "CRIT")
        log(f"XCOM: Finished. [{ok}/{total} cuentas OK] {summary}", "xcom", level=level, show=False)
        # False => el scheduler lo ve como fallo
        return ok > 0