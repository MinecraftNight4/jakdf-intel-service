import os
import json
import time
import requests
from dotenv import load_dotenv
from google import genai
from google.genai import types
from logger import log

load_dotenv()

# ============================================================
# CONFIGURACIÓN
# ============================================================
XCOM_FILE = "sys_save/http/xcom.json"
RMAP_FILE = "sys_save/http/rmap.json"

MODELS = [
    "gemini-3.6-flash",
    "gemini-3.8-flash",
    "gemini-3.5-flash",
    "gemini-3.7-flash",
]

MAX_RETRIES = 3
RETRY_DELAY = 4

client = genai.Client(api_key=os.getenv("GEMINITOKEN"))


# ============================================================
# PROMPT
# ============================================================
SYSTEM_PROMPT = """
You are an expert at reading game content schedule / roadmap images from Kaiju No. 8 THE GAME.

Analyze the provided image carefully and extract EVERY event/schedule item visible.

Return ONLY a valid JSON array. No markdown, no explanations, no extra text.

Each object must have exactly these fields:
- "event_name": string (full clean name of the event)
- "type": string (one of: GACHA, STORY EVENT, EVENT, CAMPAIGN, LOGIN BONUS (RENAME THEM AS CAMPAIGN), MAINTENANCE, CHARACTER, WEAPON, or similar short uppercase category)
- "date_jst": string in format "YYYY-MM-DD HH:MM JST" (if only date is shown, use 12:00)
- "timestamp": integer (Generate the unix timestamp by the displayed date and hour at [date_jst] which has the format of time as "YYYY-MM-DD HH:MM JST")

Rules:
- Convert all times correctly from JST (UTC+9) to Unix timestamp.
- If a time is not specified, assume 12:00 JST.
- Events like "Login Bonus" and "2x Training" starts at 04:00 JST.
- Be as accurate as possible with names.
- Ignore decorative text, hashtags, and non-event information.
- Sort the events by timestamp ascending.
"""


# ============================================================
# UTILITIES
# ============================================================
def load_json(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_json(path: str, data: dict):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def download_image_bytes(url: str) -> bytes:
    r = requests.get(url, timeout=30)
    r.raise_for_status()
    return r.content


def build_format(listed: list) -> dict:
    grouped = {}
    for item in listed:
        ts = str(item["timestamp"])
        line = f"  - `{item['type']}` {item['event_name']}"
        if ts not in grouped:
            grouped[ts] = line
        else:
            grouped[ts] += f"\n{line}"
    return grouped


# ============================================================
# ends_at = ÚLTIMO unix listado en ese calendario
# ============================================================
def last_listed_unix(listed) -> int:
    """Mayor ``timestamp`` de los eventos transcritos (0 si no hay ninguno)."""
    best = 0
    for item in listed or []:
        try:
            best = max(best, int(item.get("timestamp") or 0))
        except (TypeError, ValueError, AttributeError):
            continue
    return best


def sync_roadmap_ends(xcom: dict, rmap: dict) -> int:
    """
    ``ends_at`` = último unix listado, guardado en rmap.json (fuente de lectura)
    y en xcom.json (marca de "ya transcrito"). También corrige los datos
    erróneos de la versión anterior (se guardaba la hora de lectura).
    Devuelve cuántas entradas se corrigieron.
    """
    fixed = 0
    for rmap_entry in rmap.values():
        end = last_listed_unix(rmap_entry.get("listed"))
        if end > 0 and rmap_entry.get("ends_at") != end:
            rmap_entry["ends_at"] = end
            fixed += 1
    for account_data in xcom.values():
        if not isinstance(account_data, dict):  # claves setup_*
            continue
        for post_id, entry in (account_data.get("roadmap") or {}).items():
            end = (rmap.get(str(post_id)) or {}).get("ends_at")
            if end and entry.get("ends_at") != end:
                entry["ends_at"] = end
                fixed += 1
    return fixed


# ============================================================
# EXPIRED ROADMAPS CLEAN-UP
# ============================================================
def cleanup_expired_roadmaps(xcom: dict, rmap: dict) -> tuple[dict, dict]:
    now = int(time.time())
    removed = 0

    log(f"ROADMAP CLEANER:", "rmap", level="WARN", show=False)

    for account, account_data in list(xcom.items()):
        if not isinstance(account_data, dict):  # claves setup_*
            continue
        log(f"[@{account.upper()}]", "rmap", show=False)
        roadmap = account_data.get("roadmap", {})
        status = account_data.get("status", {})   # ← los posts actuales

        for post_id in list(roadmap.keys()):
            post_id = str(post_id)

            if "ends_at" not in roadmap[post_id]:
                continue

            rmap_entry = rmap.get(post_id)
            if not rmap_entry:
                continue

            listed = rmap_entry.get("listed", [])
            if not listed:
                continue

            max_ts = rmap_entry.get("ends_at") or last_listed_unix(listed)
            still_listed = post_id in status

            if max_ts < now:
                if still_listed:
                    # Expiró pero el tweet sigue apareciendo → NO borrar
                    log(f"  - [KEEP (still listed): {post_id}] [EXPIRED AT: {max_ts}]", "rmap", show=False)
                else:
                    # Expiró Y ya no está en la lista → borrar
                    del xcom[account]["roadmap"][post_id]
                    if post_id in rmap:
                        del rmap[post_id]
                    removed += 1
                    log(f"  - [DELETED: {post_id}] [EXPIRED AT: {max_ts}]", "rmap", level="WARN", show=False)
            else:
                # Todavía tiene eventos futuros → siempre mantener
                log(f"  - [SKIPPED (future): {post_id}] [EXPIRES AT: {max_ts}]", "rmap", show=False)

    if removed > 0:
        log(f"[DELETED: {removed}]", "rmap", show=False)
        log(f" ", "rmap", show=False)

    return xcom, rmap

# ============================================================
# GEMINI SERVICE REQUEST
# ============================================================
def ask_gemini(image_bytes: bytes, handshake: str) -> list | None:
    log(f"ROADMAP SCAN FOR: {handshake}", "gemini-api", show=False)
    last_error = None

    for model in MODELS:
        log(f"[MODEL: {model}]: ", "gemini-api", show=False)
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                response = client.models.generate_content(
                    model=model,
                    contents=[
                        types.Part.from_bytes(
                            data=image_bytes,
                            mime_type="image/jpeg"
                        ),
                        SYSTEM_PROMPT
                    ],
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.1,
                    )
                )

                data = json.loads(response.text)

                if isinstance(data, list) and len(data) > 0:
                    log(f"  - [STATUS: SUCCESS] [ATTEMPT: {attempt}/{MAX_RETRIES}] [JSON: TRUE]", "gemini-api", show=False)
                    return data

                log(f"  - [STATUS: SUCCESS] [ATTEMPT: {attempt}/{MAX_RETRIES}] [JSON: FALSE]", "gemini-api", show=False)
                return []

            except Exception as e:
                last_error = str(e)
                error_str = last_error.lower()

                if "503" in error_str or "unavailable" in error_str or "high demand" in error_str:
                    wait = RETRY_DELAY * attempt
                    log(f"  - [STATUS: FAILURE] [ATTEMPT: {attempt}/{MAX_RETRIES}] [REPORT: OVERLOAD! - Waiting {wait}s...]", "gemini-api", level="WARN", show=False)
                    time.sleep(wait)
                    continue
                
                log(f"  - [STATUS: FAILURE] [ATTEMPT: {attempt}/{MAX_RETRIES}] [REPORT: {e}]", "gemini-api", level="WARN", show=False)
                break

    log(f"  - [STATUS: FAILURE] [ATTEMPTS: FALSE] [REPORT: {last_error}]", "gemini-api", level="CRIT", CRITlevel="CRIT")
    return None


# ============================================================
# DEFINE MAIN THREAD
# ============================================================
def process_roadmaps():
    xcom = load_json(XCOM_FILE)
    rmap = load_json(RMAP_FILE)

    if not xcom:
        log(f"DATABASE: THE DATABASE IS EMPTY!", "rmap", level="WARN", show=False)
        return

    # 0. ends_at = último unix listado (también repara lo que escribía la versión anterior)
    fixed = sync_roadmap_ends(xcom, rmap)
    if fixed:
        log(f"ROADMAP ends_at: [FIXED: {fixed}]", "rmap", level="WARN", show=False)

    # 1. Primero limpiamos los que ya expiraron
    xcom, rmap = cleanup_expired_roadmaps(xcom, rmap)

    processed = 0
    failed = 0

    for account, account_data in xcom.items():
        if not isinstance(account_data, dict):  # claves setup_*
            continue
        log(f"- ACCOUNT: @{account.upper()}:", "rmap", show=False)
        roadmap = account_data.get("roadmap", {})
        for post_id, entry in list(roadmap.items()):
            post_id = str(post_id)
            log(f"  - {post_id}", "rmap", show=False)

            # Solo procesar los que NO tengan ends_at
            if "ends_at" in entry:
                log(f"    - SKIPPED", "rmap", show=False)
                continue

            preview = entry.get("preview")
            source = entry.get("source", "")

            if not preview:
                log(f"    - FAILURE! | This roadmap doesn't contains an attachment!?", "rmap", level="WARN", show=False)
                continue
            
            log(f"    - READING...", "rmap", level="WARN", show=False)
            try:
                image_bytes = download_image_bytes(preview)
                handshake = source
                events = ask_gemini(image_bytes, handshake)

                if events is None:
                    failed += 1
                    continue

                if not events:
                    log(f"    - STATUS: No event entries available to index!", "rmap", level="WARN", show=False)
                    continue

                # Éxito real
                rmap[post_id] = {
                    "listed": events,
                    "format": build_format(events),
                    "display": preview,
                    "source": source,
                    "account": account,
                    "processed_at": int(time.time()),
                    "ends_at": last_listed_unix(events),     # último unix listado
                }

                entry["ends_at"] = rmap[post_id]["ends_at"]
                processed += 1
                log(f"    - [EVENTS: {len(events)}]", "rmap", show=False)

                time.sleep(4.0)

            except Exception as e:
                log(f"    - FAILURE | {e}", "rmap", level="CRIT", show=False)
                failed += 1
        log(f" ~~~ ", "rmap", show=False)

    # Guardar cambios
    save_json(RMAP_FILE, rmap)
    save_json(XCOM_FILE, xcom)
    log(f"[SCHEDULES READED: {processed}] | [FAILURES: {failed}]", "rmap", show=False)
    log(f" ", "rmap", show=False)


def run_rmap_scan() -> bool:
    try:
        process_roadmaps()
        return True
    except Exception as e:
        log(f"FAILURE | {type(e).__name__}: {e}", "rmap", level="CRIT", show=False)
        return False
