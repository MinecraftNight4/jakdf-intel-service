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
        self.setup_data: dict = {}
        self.setup_tracker: list[dict] = []

        self.headers = {
            "User-Agent": "https://github.com/MinecraftNight4/jakdf-intel-service"
        }
        self.request_timeout = 30
        self.retry_backoff = 3
        self.results: dict[str, str] = {}   # usuario -> "OK" | "STALE"
        self.accounts_ok = 0

        self.load_setup()

    # --------------------------------------------------
    # Configuracion de cuentas y User-Agent
    # --------------------------------------------------
    def load_setup(self) -> dict:
        """Carga xcom.json y crea la configuracion inicial si aun no existe."""
        default_setup = {
            "setup_tracker": [{"user": "", "uuid": ""}],
            "setup_user-agent": "https://github.com/MinecraftNight4/jakdf-intel-service",
        }
        os.makedirs(os.path.dirname(self.storage_file) or ".", exist_ok=True)

        if not os.path.exists(self.storage_file):
            self.setup_data = default_setup
            with open(self.storage_file, "w", encoding="utf-8") as f:
                json.dump(default_setup, f, ensure_ascii=False, indent=4)
            self.setup_tracker = default_setup["setup_tracker"]
            self.headers["User-Agent"] = default_setup["setup_user-agent"]
            return self.setup_data

        try:
            with open(self.storage_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                data = {}
        except (OSError, json.JSONDecodeError):
            data = {}

        # Añadir la configuracion faltante sin borrar los datos ya almacenados.
        if not isinstance(data.get("setup_tracker"), list):
            data["setup_tracker"] = default_setup["setup_tracker"]
        if not isinstance(data.get("setup_user-agent"), str) or not data.get("setup_user-agent"):
            data["setup_user-agent"] = default_setup["setup_user-agent"]

        self.setup_data = {
            "setup_tracker": data["setup_tracker"],
            "setup_user-agent": data["setup_user-agent"],
        }
        self.setup_tracker = self.setup_data["setup_tracker"]
        self.headers["User-Agent"] = self.setup_data["setup_user-agent"]
        # El resto del JSON es la base de datos de publicaciones por usuario.
        self.xcom_storage = {
            key: value for key, value in data.items()
            if key not in ("setup_tracker", "setup_user-agent") and isinstance(value, dict)
        }
        return data

    # --------------------------------------------------
    # Guardar
    # --------------------------------------------------
    def storage_data_xcom(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.storage_file) or ".", exist_ok=True)
            data = {
                "setup_tracker": self.setup_tracker,
                "setup_user-agent": self.headers.get("User-Agent", ""),
                **self.xcom_storage,
            }
            with open(self.storage_file, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=4)

            total = sum(len(acc.get("status", {})) for acc in self.xcom_storage.values())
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
    # Helpers de fetch
    # --------------------------------------------------
    @staticmethod
    def _is_foreign_reply(post: dict, account: str) -> bool:
        """True si el post responde a OTRA cuenta (las self-replies/hilos se conservan)."""
        rt = post.get("replying_to")
        if not isinstance(rt, dict) or not rt.get("status"):
            return False
        return (rt.get("screen_name") or "").lower() != account.lower()

    def _request_once(self, identifier: str, by_uuid: bool = False):
        """Consulta una timeline por nombre o por UUID. None indica error."""
        target = f"id:{identifier}" if by_uuid else identifier
        url = f"https://api.fxtwitter.com/2/profile/{target}/statuses?count=20"
        mode = "UUID" if by_uuid else "USER"
        tag = f"[ACCOUNT @{identifier.upper()}] [{mode}]"
        log(f"{tag}: [REQUEST] {url}", "xcom", show=False)

        try:
            response = requests.get(url, timeout=self.request_timeout, headers=self.headers)
        except requests.RequestException as e:
            log(f"{tag}: [NETWORK] {e!r}", "xcom", level="WARN", show=False)
            return None, f"network:{type(e).__name__}"

        log(f"{tag}: [STATUS {response.status_code}] [TIME {response.elapsed}]", "xcom", show=False)
        if response.status_code == 204:
            return [], "empty"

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
            log(f"{tag}: API code != 200", "xcom", level="WARN", show=False)
            return None, "api_code"

        return data.get("results") or [], "ok"

    # --------------------------------------------------
    # Fetch de usuario: primero @user y luego id:uuid como respaldo
    # --------------------------------------------------
    def fetch_account(self, tracker: dict) -> bool:
        user = str(tracker.get("user") or "").strip().lstrip("@")
        uuid = str(tracker.get("uuid") or "").strip()

        if not user and not uuid:
            log("[XCOM]: Entrada ignorada: user y uuid estan vacios.", "xcom", level="WARN", show=False)
            return False

        # La clave de almacenamiento siempre es el nombre de usuario.
        account = user.lower()
        scans = []
        if user:
            scans.append((user, False))
        if uuid:
            scans.append((uuid, True))

        # Ejecutar ambos escaneos en orden (USER y despues UUID) y combinar
        # resultados; los IDs repetidos quedan deduplicados al procesar el post.
        collected = []
        successful_scans = 0
        last_reason = "n/a"
        used_modes = []
        for index, (identifier, by_uuid) in enumerate(scans):
            mode = "UUID" if by_uuid else "USER"
            results, last_reason = self._request_once(identifier, by_uuid=by_uuid)
            if results is not None:
                successful_scans += 1
                used_modes.append(mode)
                collected.extend(results)
            if index < len(scans) - 1:
                time.sleep(self.retry_backoff)

        if successful_scans == 0:
            age = self._age_label(account)
            log(f"[ACCOUNT @{account.upper()}]: [FAILURE] USER/UUID agotados "
                f"(ultimo motivo: {last_reason}). Se conservan datos previos. Ultimo OK: {age}",
                "xcom", level="CRIT", show=False)
            self.results[account] = "STALE"
            return False

        if not user:
            log(f"[XCOM]: Se completó el escaneo UUID {uuid}, pero no se almacenó: falta user.",
                "xcom", level="WARN", show=False)
            return False

        # Si una fuente respondió correctamente pero vacía y la otra falló,
        # la respuesta válida vacía también representa un scan correcto.
        results = collected
        acc = self.xcom_storage.setdefault(account, {"status": {}, "roadmap": {}})
        acc.setdefault("status", {})
        acc.setdefault("roadmap", {})
        acc["status"] = {}

        for post in results:
            if post.get("type") == "status":
                try:
                    self.process_post(account, post)
                except Exception as e:
                    log(f"[ACCOUNT @{account.upper()}]: [POST {post.get('id')}] {e!r}",
                        "xcom", level="WARN", show=False)

        acc["last_ok"] = int(time.time())
        self.results[account] = "OK"
        log(f"[ACCOUNT @{account.upper()}]: [SUCCESS] {len(results)} posts [SOURCES {','.join(used_modes)}]",
            "xcom", show=False)
        return True

    def _age_label(self, account: str) -> str:
        ts = (self.xcom_storage.get(account) or {}).get("last_ok")
        if not ts:
            return "desconocido"
        mins = int((time.time() - ts) / 60)
        return f"hace {mins // 60}h {mins % 60}m"

    # --------------------------------------------------
    # Main
    # --------------------------------------------------
    def run(self, progress=None, progress_key: str = "xcom") -> bool:
        log("XCOM: Starting fetch...", "xcom", show=False)

        # Recargar config y publicaciones desde el mismo JSON.
        self.load_setup()
        self.results = {}
        trackers = [item for item in self.setup_tracker if isinstance(item, dict)]
        total = len(trackers)
        if progress and progress_key:
            progress.update_progress(progress_key, 0, total)

        for i, tracker in enumerate(trackers):
            user = str(tracker.get("user") or "").strip().lstrip("@")
            account = user.lower()
            old_roadmap = (self.xcom_storage.get(account) or {}).get("roadmap") or {} if account else {}

            self.fetch_account(tracker)

            if account:
                if account not in self.xcom_storage:
                    self.xcom_storage[account] = {"status": {}, "roadmap": {}}
                current_roadmap = self.xcom_storage[account].get("roadmap") or {}
                self.xcom_storage[account]["roadmap"] = {**old_roadmap, **current_roadmap}

            if progress and progress_key:
                progress.update_progress(progress_key, i + 1, total)
            if i < total - 1:
                time.sleep(10)

        self.storage_data_xcom()
        ok = sum(1 for value in self.results.values() if value == "OK")
        self.accounts_ok = ok
        summary = ", ".join(f"@{account}={value}" for account, value in self.results.items())
        level = "INFO" if ok == total and total else ("WARN" if ok else "CRIT")
        log(f"XCOM: Finished. [{ok}/{total} usuarios OK] {summary}", "xcom", level=level, show=False)
        return ok > 0
