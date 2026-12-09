# cogs/profile/store.py
"""Datos de /profile. Sin dependencias de discord, para poder probarlo solo.

- Roster (lista de personajes): ``manifest_character.json`` del repo de datos, descargado a ``sys_save/profile/``.
  El ``uuid`` es lo que se guarda por usuario: se puede renombrar un personaje o cambiar su
  icono sin perder datos. Los cambios al archivo se detectan solos (sin reiniciar el bot).
- Perfiles de usuarios: UNA fila por usuario. Localmente ``data`` = "unit.gear.save" (``codec.join_data``); en la nube
  van en tres columnas (data_unit/data_gear/data_save). El bot solo edita ``unit`` y deja gear/save intactos.
    * Copia local (SQLite, ``sys_save/profile/profile.db``): de ahi lee el bot siempre.
    * Base remota (Turso, opcional): la comparte la Activity. Se escribe en diferido, ver ``ProfileStore``.
  Los perfiles sin cambios durante ``INACTIVE_DAYS`` se borran (``prune``).
"""
import asyncio
import json
import os
import sqlite3
import threading
import time
from contextlib import closing
from typing import Dict, List, Optional, Tuple

from . import codec
from .. import manifest
from ..icons import UNIT_ICON
from .codec import MAX_DUPES
from .remote import RemoteError, TursoRemote, normalize_username

ROSTER_FILE = "sys_save/profile/manifest_character.json"       # copia local de manifest/manifest_character.json
DB_FILE = "sys_save/profile/profile.db"

LOCKED = -1                 # "estado" para quitar el personaje (bloqueado)
INACTIVE_DAYS = 365

# --- ahorro de lecturas/escrituras en la base remota ---
QUIET_SECONDS = 60          # un perfil se envia cuando lleva este tiempo sin cambios...
MAX_WAIT_SECONDS = 600      # ...o, aunque lo sigan tocando, a mas tardar a los 10 min
CACHE_TTL = 900             # tras 15 min se vuelve a leer de la nube (por si la Activity lo cambio)
CACHE_KEEP_DAYS = 14        # copias locales sin uso (y ya enviadas) se descartan tras 2 semanas

_SCHEMA = """
CREATE TABLE IF NOT EXISTS profiles (
    user_id     INTEGER PRIMARY KEY,
    data        TEXT    NOT NULL,              -- "unit.gear.save" (codec.join_data); "" = sin datos
    updated_at  INTEGER NOT NULL DEFAULT 0,    -- ultimo cambio REAL = calendar_edit (0 = nunca)
    joined_at   INTEGER NOT NULL DEFAULT 0,    -- primera vez que guardo datos = calendar_join
    synced      TEXT,                          -- ``data`` tal como esta en la nube (NULL = no esta alli)
    fetched_at  INTEGER NOT NULL DEFAULT 0,    -- ultima vez que se confirmo con la nube
    dirty_since INTEGER NOT NULL DEFAULT 0,    -- 0 = al dia; si no, desde cuando espera envio
    touched     INTEGER NOT NULL DEFAULT 0,    -- ultimo cambio local pendiente de enviar
    username    TEXT                           -- username tal como esta en la nube (NULL = aun no enviado)
);
CREATE INDEX IF NOT EXISTS idx_profiles_dirty ON profiles(dirty_since) WHERE dirty_since > 0;
"""


class ProfileUnavailable(Exception):
    """No hay copia local del perfil y la base remota no responde: no se puede leer ni editar sin riesgo."""


PER_PAGE = 4        # personajes por pestana del panel /profile edit


class Roster:
    """Personajes de ``manifest_character.json`` (se recargan si el archivo cambia).

    Cada personaje: ``full_name`` (nombre base), ``prev_name`` (``[Titulo]``), ``name`` (``[Titulo] Nombre``),
    ``icon`` (emoji del bot; ver ``icons.UNIT_ICON``), ``uuid`` (``entry_uuid``), ``rarity``, ``damage_type`` y ``element``.

    Listas derivadas (solo en memoria; el archivo es del repo de datos y NO se reescribe):
      ``pages``        uuid de los personajes de cada pestana del panel, ``PER_PAGE`` por pestana
      ``names``        nombres base (sin prefijo ni repetir) de cada pestana, en el mismo orden que ``pages``
      ``squad_names``  {uuid: nombre base} de CADA personaje
    """

    def __init__(self, path: str = ROSTER_FILE):
        self.path = path
        self._mtime = None
        self._synced = 0.0
        self.raw: List[dict] = []                # en el orden del archivo
        self.items: List[dict] = []              # ordenados por personaje y luego por alias
        self.by_uuid: Dict[int, dict] = {}
        self.names: List[List[str]] = []
        self.pages: List[List[int]] = []
        self.squad_names: Dict[int, str] = {}
        self.reload_if_changed()

    def sync_remote(self, timeout: float = 10) -> bool:
        """Descarga el manifiesto del repo de datos y recarga. Bloquea: usar ``asyncio.to_thread``. True si cambio."""
        self._synced = time.time()
        try:
            changed = manifest.download("character", timeout, dest=self.path)
        except Exception:
            return False                   # sin red: se queda la copia local
        self.reload_if_changed()
        return changed

    def sync_due(self, every: float = manifest.REFRESH_SECONDS) -> bool:
        return time.time() - self._synced >= every

    def reload_if_changed(self) -> None:
        try:
            mtime = os.path.getmtime(self.path)
        except OSError:
            return
        if mtime == self._mtime:
            return
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            return                      # archivo a medio editar: se conserva la lista anterior
        raw, seen = [], set()
        for entry in manifest.entries_of(data, "characters"):
            char = self._normalize(entry)
            if char and char["uuid"] not in seen:
                seen.add(char["uuid"])
                raw.append(char)
        self._mtime = mtime
        self.raw = raw
        self.items = sorted(raw, key=lambda c: (c["full_name"].lower(), c["name"].lower()))
        self.by_uuid = {c["uuid"]: c for c in self.items}
        self.pages = [[c["uuid"] for c in self.items[i:i + PER_PAGE]] for i in range(0, len(self.items), PER_PAGE)]
        self.names = [list(dict.fromkeys(self.by_uuid[u]["full_name"] for u in page)) for page in self.pages]
        self.squad_names = {c["uuid"]: c["full_name"] for c in self.items}

    @staticmethod
    def _normalize(entry) -> Optional[dict]:
        char = manifest.normalize_character(entry)
        if not char:
            return None
        char["icon"] = UNIT_ICON.get(char["uuid"]) or "🔹"
        order = ["full_name", "prev_name", "name", "icon", "uuid"]
        return {**{k: char[k] for k in order}, **{k: v for k, v in char.items() if k not in order}}

    def rewrite(self) -> bool:
        """Antes escribia el archivo con listas derivadas. Ahora el manifiesto es del repo de datos: no se toca."""
        return False


_COLS = "data, updated_at, synced, fetched_at, dirty_since, touched, joined_at"
_UPSERT_LOCAL = (
    "INSERT INTO profiles(user_id, data, updated_at, synced, fetched_at, dirty_since, touched, joined_at) "
    "VALUES(?, ?, ?, NULL, ?, ?, ?, ?) "
    "ON CONFLICT(user_id) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at, "
    "touched=excluded.touched, joined_at=CASE WHEN profiles.joined_at > 0 THEN profiles.joined_at ELSE excluded.joined_at END, "
    "dirty_since=CASE WHEN profiles.dirty_since=0 THEN excluded.dirty_since ELSE profiles.dirty_since END"
)


class ProfileStore:
    """Perfiles de usuarios con copia local y base remota opcional (Turso).

    Como se ahorran lecturas y escrituras en la nube:
      * UNA fila por usuario (``codec.join_data``), no una por personaje: guardar el perfil entero = 1 fila.
      * El bot lee siempre de la copia local. A la nube solo va a buscar un perfil que no tiene
        (1 lectura) o cuya copia tiene mas de ``CACHE_TTL`` segundos (se refresca sin bloquear).
      * Las ediciones se guardan al instante en local y se envian en diferido (``flush``): un perfil
        sale cuando lleva ``QUIET_SECONDS`` sin cambios (o ``MAX_WAIT_SECONDS`` como tope). Cien clics
        en el panel de edicion = una sola escritura.
      * Si al enviar el perfil queda igual que en la nube (el usuario deshizo sus cambios), no se escribe.
      * Todos los perfiles pendientes de un ``flush`` viajan en una sola transaccion.
      * Si la nube falla, nada se pierde: queda pendiente en local y se reintenta en el siguiente ``flush``.

    Sin base remota (``remote=None``) todo funciona igual pero solo en local.
    """

    def __init__(self, roster_file: str = ROSTER_FILE, db_file: str = DB_FILE, remote="env", clock=time.time):
        self.roster = Roster(roster_file)
        self.db_file = db_file
        self.clock = clock
        self.remote = TursoRemote.from_env() if remote == "env" else remote
        self._refreshing = set()
        self._names: Dict[int, str] = {}      # username pendiente de enviar a la nube {user_id: nombre}
        self._lock = threading.Lock()
        os.makedirs(os.path.dirname(db_file) or ".", exist_ok=True)
        with closing(self._connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            with db:
                db.executescript(_SCHEMA)
                cols = [r[1] for r in db.execute("PRAGMA table_info(profiles)")]
                if "username" not in cols:
                    db.execute("ALTER TABLE profiles ADD COLUMN username TEXT")      # bases creadas antes de la busqueda
                if "joined_at" not in cols:
                    db.execute("ALTER TABLE profiles ADD COLUMN joined_at INTEGER NOT NULL DEFAULT 0")
                for (text,) in db.execute("SELECT data FROM profiles WHERE data != ''"):
                    try:
                        codec.split_data(text)
                    except ValueError as err:
                        raise RuntimeError(f"{self.db_file}: {err}") from err
                if self.remote:
                    # perfiles creados antes de tener nube: se envian una vez
                    db.execute("UPDATE profiles SET dirty_since=1, touched=1 "
                               "WHERE synced IS NULL AND data != '' AND dirty_since=0")

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_file, timeout=10)

    # ---------------- copia local y nube ----------------
    @staticmethod
    def _local_row(db: sqlite3.Connection, user_id: int):
        return db.execute(f"SELECT {_COLS} FROM profiles WHERE user_id=?", (user_id,)).fetchone()

    def _fetch(self, user_id: int) -> None:
        """Lee el perfil de la nube (1 fila) y lo guarda en local, salvo que haya cambios sin enviar."""
        found = self.remote.get(user_id)
        data, updated_at, joined_at = found if found else ("", 0, 0)
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT INTO profiles(user_id, data, updated_at, joined_at, synced, fetched_at) VALUES(?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at, joined_at=excluded.joined_at, "
                "synced=excluded.synced, fetched_at=excluded.fetched_at WHERE profiles.dirty_since=0",
                (user_id, data, updated_at, joined_at, data if found else None, int(self.clock())))

    def _backoff(self, user_id: int) -> None:
        """La nube fallo: no volver a intentarlo en cada lectura, sino en un minuto."""
        with closing(self._connect()) as db, db:
            db.execute("UPDATE profiles SET fetched_at=? WHERE user_id=? AND dirty_since=0",
                       (int(self.clock()) - CACHE_TTL + 60, user_id))

    def _refresh_later(self, user_id: int) -> None:
        with self._lock:
            if user_id in self._refreshing:
                return
            self._refreshing.add(user_id)

        def work():
            try:
                self._fetch(user_id)
            except Exception:
                self._backoff(user_id)
            finally:
                with self._lock:
                    self._refreshing.discard(user_id)

        threading.Thread(target=work, daemon=True).start()

    def _row(self, user_id: int, wait: bool):
        """Fila local del usuario (o None). Consulta la nube solo si no hay copia o esta caducada.

        ``wait=False`` (lecturas desde los paneles): una copia caducada se devuelve tal cual y se
        refresca en segundo plano. Sin copia no hay mas remedio que esperar a la nube.
        """
        with closing(self._connect()) as db:
            row = self._local_row(db, user_id)
        if self.remote is None:
            return row
        missing = row is None
        stale = not missing and row[4] == 0 and int(self.clock()) - row[3] > CACHE_TTL
        if not (missing or stale):
            return row
        if not (missing or wait):
            self._refresh_later(user_id)
            return row
        try:
            self._fetch(user_id)
        except RemoteError as err:
            if missing:
                raise ProfileUnavailable(str(err)) from err
            self._backoff(user_id)
            return row
        with closing(self._connect()) as db:
            return self._local_row(db, user_id)

    def cached(self, user_id: int) -> bool:
        """True si leer este perfil NO necesita esperar a la nube (hay copia local, o no hay nube)."""
        if self.remote is None:
            return True
        with closing(self._connect()) as db:
            return self._local_row(db, user_id) is not None

    def warm(self) -> None:
        """Abre la conexion remota y prepara la tabla, para que el primer comando no pague ese tiempo."""
        if self.remote is None:
            return
        try:
            self.remote._open().close()
        except RemoteError:
            pass

    async def load(self, user_id: int) -> None:
        """Trae el perfil a la copia local sin bloquear el bot. Llamarlo antes de leerlo en un comando.

        Lanza ``ProfileUnavailable`` si no hay copia local y la nube no responde.
        """
        await asyncio.to_thread(self._row, user_id, True)

    # ---------------- escritura ----------------
    def note_username(self, user_id: int, username: Optional[str]) -> None:
        """Anota el @username de quien usa el bot, para que la Activity pueda buscarlo.

        No toca la base por si solo: solo deja el nombre pendiente si cambio respecto a lo ya enviado, y viaja en
        el siguiente ``flush`` junto con lo demas (una sola transaccion). Sin perfil guardado no hay nada que buscar.
        """
        name = normalize_username(username)
        if not name or self.remote is None:
            return
        if self._names.get(user_id) == name:
            return
        with closing(self._connect()) as db:
            row = db.execute("SELECT username FROM profiles WHERE user_id=? AND data != ''", (user_id,)).fetchone()
        if row is not None and row[0] != name:
            self._names[user_id] = name

    def set_status(self, user_id: int, character_uuid: int, dupes: int, username: Optional[str] = None) -> None:
        """``dupes`` 0..6 para guardar, o LOCKED para quitarlo. Solo un cambio real renueva la fecha."""
        if username and self.remote is not None and normalize_username(username):
            self._names[user_id] = normalize_username(username)       # viaja con el perfil
        row = self._row(user_id, wait=False)
        unit, gear, save = codec.split_data(row[0]) if row else ("", "", "")
        units = codec.unpack_units(unit)
        before = dict(units)
        if dupes == LOCKED:
            units.pop(character_uuid, None)
        else:
            _, potential, level = units.get(character_uuid, (0, 0, 0))   # Potential y Level los edita la Activity: se conservan
            units[character_uuid] = (max(0, min(MAX_DUPES, int(dupes))), potential, level)
        if units == before:
            return
        now = int(self.clock())
        queued = now if self.remote else 0
        with closing(self._connect()) as db, db:
            db.execute(_UPSERT_LOCAL, (user_id, codec.join_data(codec.pack_units(units), gear, save), now, now, queued, queued, now))

    def flush(self, force: bool = False) -> int:
        """Envia a la nube los perfiles pendientes que ya llevan su tiempo sin cambios (o todos con ``force``).

        Devuelve cuantas filas se escribieron. Lanza ``RemoteError`` si la nube falla (todo queda pendiente).
        """
        if self.remote is None:
            return 0
        now = int(self.clock())
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT user_id, data, updated_at, synced, touched, username, joined_at FROM profiles "
                "WHERE dirty_since > 0 AND (? OR touched <= ? OR dirty_since <= ?)",
                (1 if force else 0, now - QUIET_SECONDS, now - MAX_WAIT_SECONDS)).fetchall()
        upserts, deletes, same = [], [], []
        local_names, joined = {}, {}
        for user_id, data, updated_at, synced, touched, username, joined_at in rows:
            local_names[user_id] = username
            joined[user_id] = joined_at
            if data == (synced or ""):
                same.append((user_id, data, touched))
            elif data == "":
                deletes.append((user_id, touched))
            else:
                upserts.append((user_id, data, updated_at, touched))
        names = dict(self._names)
        if not rows and not names:
            return 0
        upsert_ids = {u for u, *_ in upserts}
        send = [(u, d, t, names.get(u) or local_names.get(u), joined.get(u) or t) for u, d, t, _ in upserts]
        only_names = {u: n for u, n in names.items() if u not in upsert_ids}
        self.remote.apply(send, [u for u, _ in deletes], only_names)
        with closing(self._connect()) as db, db:
            for user_id, data, _, touched in upserts:
                db.execute("UPDATE profiles SET synced=?, fetched_at=?, dirty_since=0 "
                           "WHERE user_id=? AND data=? AND touched=?", (data, now, user_id, data, touched))
            for user_id, touched in deletes:
                db.execute("UPDATE profiles SET synced=NULL, fetched_at=?, dirty_since=0 "
                           "WHERE user_id=? AND data='' AND touched=?", (now, user_id, touched))
            for user_id, data, touched in same:
                db.execute("UPDATE profiles SET dirty_since=0 WHERE user_id=? AND data=? AND touched=?",
                           (user_id, data, touched))
            for user_id, name in names.items():
                db.execute("UPDATE profiles SET username=? WHERE user_id=?", (name, user_id))
                if self._names.get(user_id) == name:
                    del self._names[user_id]
        return len(upserts) + len(deletes)

    def pending(self) -> int:
        """Cuantos perfiles esperan ser enviados a la nube."""
        with closing(self._connect()) as db:
            return db.execute("SELECT COUNT(*) FROM profiles WHERE dirty_since > 0").fetchone()[0]

    def prune(self, now: Optional[int] = None) -> int:
        """Borra los perfiles sin cambios en ``INACTIVE_DAYS`` (nube y copia local). Devuelve cuantos.

        Es una sola sentencia en la nube. La copia local tambien descarta lo que lleva
        ``CACHE_KEEP_DAYS`` sin usarse (si hay nube: ahi sigue el original).
        """
        now = int(now or self.clock())
        limit = now - INACTIVE_DAYS * 86400
        remote_removed = self.remote.delete_older(limit) if self.remote else 0
        with closing(self._connect()) as db:
            with db:
                local = db.execute("DELETE FROM profiles WHERE dirty_since=0 AND updated_at > 0 AND updated_at < ?",
                                   (limit,)).rowcount
                if self.remote:
                    db.execute("DELETE FROM profiles WHERE dirty_since=0 AND fetched_at < ?",
                               (now - CACHE_KEEP_DAYS * 86400,))
            if local:
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                db.execute("VACUUM")
        return remote_removed or local

    # ---------------- lectura ----------------
    def owned(self, user_id: int) -> Dict[int, int]:
        """{uuid: dupes} de un usuario, tal cual esta guardado."""
        row = self._row(user_id, wait=False)
        return self.owned_from(row)

    def get(self, user_id: int) -> Tuple[List[Tuple[dict, int]], Optional[int]]:
        """([(personaje, dupes)] de mas a menos dupes, fecha del ultimo cambio o None)."""
        self.roster.reload_if_changed()
        row = self._row(user_id, wait=False)
        owned = self.owned_from(row)
        pairs = [(self.roster.by_uuid[c], d) for c, d in owned.items() if c in self.roster.by_uuid]
        pairs.sort(key=lambda p: (-p[1], p[0]["name"].lower()))
        return pairs, (row[1] if row and row[0] and row[1] else None)

    @staticmethod
    def owned_from(row) -> Dict[int, int]:
        return {u: v[0] for u, v in codec.unpack_units(codec.split_data(row[0])[0]).items()} if row else {}

    def updated_at(self, user_id: int) -> Optional[int]:
        """Fecha (timestamp) del último cambio del perfil, o None si no tiene datos."""
        row = self._row(user_id, wait=False)
        return row[1] if row and row[0] and row[1] else None
