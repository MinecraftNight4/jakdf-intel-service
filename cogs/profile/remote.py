# cogs/profile/remote.py
"""Base de datos remota (Turso). Una fila por usuario:
``profiles(user_id, username, data_unit, data_gear, data_save, calendar_join, calendar_edit)``.

El bot solo ve un texto compuesto "unit.gear.save" (ver ``codec.join_data``); aqui se reparte en las tres columnas.
La tabla vieja (columnas ``data`` y ``updated_at``) se pasa UNA vez con ``migrate_profiles.py``: aqui no se convierte nada.

``username`` (minusculas, con indice) lo usa la Activity para buscar jugadores por nombre; la columna se crea sola.

Variables de entorno (en el ``.env`` del bot; nunca en el codigo):
    TURSO_DATABASE_URL   ``libsql://nombre-usuario.turso.io``
    TURSO_AUTH_TOKEN     token con permiso de escritura (el de solo lectura es para la web)
    TURSO_DRIVER         opcional: ``libsql`` (por defecto) o ``turso_serverless``

Sin ``TURSO_DATABASE_URL`` el bot funciona solo con la base local.

Cada operacion abre su propia conexion y la cierra: asi no hay conexiones ociosas que caduquen, y
no se comparte nada entre hilos (los drivers no documentan seguridad entre hilos).
"""
import os
from contextlib import closing
from typing import Dict, Iterable, List, Optional, Tuple

from .codec import join_data, split_data

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS profiles ("
    " user_id INTEGER PRIMARY KEY,"
    " username TEXT,"
    " data_unit TEXT NOT NULL DEFAULT '',"
    " data_gear TEXT NOT NULL DEFAULT '',"
    " data_save TEXT NOT NULL DEFAULT '',"
    " calendar_join INTEGER NOT NULL DEFAULT 0,"
    " calendar_edit INTEGER NOT NULL DEFAULT 0)",
    "CREATE INDEX IF NOT EXISTS idx_profiles_edit ON profiles(calendar_edit)",
    "CREATE INDEX IF NOT EXISTS idx_profiles_username ON profiles(username)",
)
_CHANGED = "profiles.data_unit != excluded.data_unit OR profiles.data_gear != excluded.data_gear OR profiles.data_save != excluded.data_save"
# Solo escribe si cambia algo de verdad (el perfil o el nombre). ``calendar_edit`` solo se renueva si cambian los datos;
# ``calendar_join`` se fija la primera vez; un username NULL no pisa el que ya hay.
UPSERT = (
    "INSERT INTO profiles(user_id, username, data_unit, data_gear, data_save, calendar_join, calendar_edit) VALUES(?, ?, ?, ?, ?, ?, ?) "
    "ON CONFLICT(user_id) DO UPDATE SET data_unit=excluded.data_unit, data_gear=excluded.data_gear, data_save=excluded.data_save, "
    "calendar_join=CASE WHEN profiles.calendar_join > 0 THEN profiles.calendar_join ELSE excluded.calendar_join END, "
    f"calendar_edit=CASE WHEN {_CHANGED} THEN excluded.calendar_edit ELSE profiles.calendar_edit END, "
    "username=COALESCE(excluded.username, profiles.username) "
    f"WHERE {_CHANGED} OR profiles.username IS NOT COALESCE(excluded.username, profiles.username)"
)
# Solo filas que ya existen; si el nombre ya es ese, no cambia ninguna fila.
SET_USERNAME = "UPDATE profiles SET username=? WHERE user_id=? AND username IS NOT ?"


def normalize_username(name) -> Optional[str]:
    return (str(name or "").strip().lower()[:64]) or None


class RemoteError(Exception):
    """La base remota no responde o rechazo la consulta (sin internet, cuota agotada, token malo...)."""


def _all(cursor) -> list:
    fetch = getattr(cursor, "fetchall", None)
    return list(fetch() if fetch else cursor)


class DbApiRemote:
    """Logica comun sobre cualquier conexion tipo DB-API; las subclases solo implementan ``_connect``."""

    def __init__(self):
        self._ready = False

    def _connect(self):
        raise NotImplementedError

    def _open(self):
        try:
            conn = self._connect()
            if not self._ready:
                columns = [str(row[1]) for row in _all(conn.execute("PRAGMA table_info(profiles)"))]
                if "data" in columns and "data_unit" not in columns:
                    raise RemoteError("la base remota tiene el formato viejo: ejecuta migrate_profiles.py --apply antes de arrancar el bot")
                for sql in SCHEMA:
                    conn.execute(sql)
                conn.commit()
                self._ready = True
            return conn
        except RemoteError:
            raise
        except Exception as err:
            raise RemoteError(f"{type(err).__name__}: {err}") from err

    def get(self, user_id: int) -> Optional[Tuple[str, int, int]]:
        """(texto compuesto, calendar_edit, calendar_join) o None si no hay perfil. Lee UNA fila."""
        try:
            with closing(self._open()) as conn:
                rows = _all(conn.execute(
                    "SELECT data_unit, data_gear, data_save, calendar_edit, calendar_join FROM profiles WHERE user_id=?", (user_id,)))
        except RemoteError:
            raise
        except Exception as err:
            raise RemoteError(f"{type(err).__name__}: {err}") from err
        if not rows:
            return None
        unit, gear, save, edit, join = rows[0]
        return join_data(str(unit or ""), str(gear or ""), str(save or "")), int(edit or 0), int(join or 0)

    def apply(self, upserts: Iterable[tuple], deletes: Iterable[int], usernames: Optional[Dict[int, str]] = None) -> None:
        """Guarda y borra perfiles en una sola transaccion.

        ``upserts``: (user_id, data, updated_at[, username[, joined_at]]). ``usernames``: {user_id: nombre} para filas que ya existen.
        """
        upserts, deletes, usernames = list(upserts), list(deletes), dict(usernames or {})
        if not (upserts or deletes or usernames):
            return
        try:
            with closing(self._open()) as conn:
                for row in upserts:
                    user_id, data, updated_at, *rest = row
                    unit, gear, save = split_data(data)
                    name = normalize_username(rest[0]) if rest else None
                    joined = int(rest[1]) if len(rest) > 1 and rest[1] else updated_at
                    conn.execute(UPSERT, (user_id, name, unit, gear, save, joined, updated_at))
                for user_id in deletes:
                    conn.execute("DELETE FROM profiles WHERE user_id=?", (user_id,))
                for user_id, name in usernames.items():
                    name = normalize_username(name)
                    if name:
                        conn.execute(SET_USERNAME, (name, user_id, name))
                conn.commit()
        except RemoteError:
            raise
        except Exception as err:
            raise RemoteError(f"{type(err).__name__}: {err}") from err

    def delete_older(self, limit: int) -> int:
        """Borra los perfiles cuyo ultimo cambio es anterior a ``limit``. Devuelve cuantos (0 si el driver no lo dice)."""
        try:
            with closing(self._open()) as conn:
                cursor = conn.execute("DELETE FROM profiles WHERE calendar_edit < ?", (limit,))
                conn.commit()
                return max(0, int(getattr(cursor, "rowcount", 0) or 0))
        except RemoteError:
            raise
        except Exception as err:
            raise RemoteError(f"{type(err).__name__}: {err}") from err


class TursoRemote(DbApiRemote):
    def __init__(self, url: str, token: str, driver: Optional[str] = None):
        super().__init__()
        self.url, self.token = url, token
        self.driver = (driver or "libsql").lower()

    @classmethod
    def from_env(cls) -> Optional["TursoRemote"]:
        url = (os.getenv("TURSO_DATABASE_URL") or "").strip()
        if not url:
            return None
        return cls(url, (os.getenv("TURSO_AUTH_TOKEN") or "").strip(), os.getenv("TURSO_DRIVER"))

    def _connect(self):
        if self.driver == "turso_serverless":
            import turso_serverless
            return turso_serverless.connect(self.url, auth_token=self.token)
        import libsql
        return libsql.connect(database=self.url, auth_token=self.token)
