# web_app/service.py
"""Servicio de datos de perfiles (SIN comandos: el comando /profile se elimino). Se carga como extension
(``web_app.service`` en ``main.EXTENSIONS``) y mantiene vivas las tareas de fondo de ``web_app.store``:

  - ``manifest_loop`` baja cada hora el manifiesto de personajes (el roster que usa /squad).
  - ``flush_loop`` envia a la nube lo que quede pendiente en la copia local.
  - ``prune_loop`` borra de la base compartida con la Activity los perfiles inactivos (``INACTIVE_DAYS``).

El almacen es UNO solo por proceso (``store.get_store()``): /squad usa el mismo, no hace falta buscarlo en el bot.
"""
import asyncio

from discord.ext import commands, tasks
from logger import log

from .remote import RemoteError
from .store import get_store


class ProfileService(commands.Cog, name="ProfileService"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.store = get_store()

    async def cog_load(self):
        asyncio.create_task(asyncio.to_thread(self.store.warm))
        self.manifest_loop.start()
        self.prune_loop.start()
        self.flush_loop.start()

    async def cog_unload(self):
        self.manifest_loop.cancel()
        self.prune_loop.cancel()
        self.flush_loop.cancel()
        try:                                   # lo pendiente se envia antes de apagar
            await asyncio.to_thread(self.store.flush, True)
        except RemoteError as err:
            log(f"[PROFILE]: final flush failed, {self.store.pending()} profile(s) stay pending locally: {err}",
                "profile", level="CRIT", show=False)

    @tasks.loop(hours=1)
    async def manifest_loop(self):
        """Baja el manifiesto de personajes del repo de datos (al arrancar y cada hora); sin red queda la copia local."""
        try:
            if await asyncio.to_thread(self.store.roster.sync_remote):
                log(f"[PROFILE]: character manifest updated ({len(self.store.roster.items)} characters)", "profile", show=False)
        except Exception as err:
            log(f"[PROFILE]: manifest download failed: {err}", "profile", level="WARN", show=False)

    @tasks.loop(seconds=30)
    async def flush_loop(self):
        """Envia a la nube los perfiles que ya llevan un rato sin cambios (ver ProfileStore)."""
        try:
            written = await asyncio.to_thread(self.store.flush)
        except RemoteError as err:
            log(f"[PROFILE]: cloud unavailable, {self.store.pending()} profile(s) pending: {err}",
                "profile", level="WARN", show=False)
            return
        if written:
            log(f"[PROFILE]: {written} profile(s) saved to the cloud", "profile", show=False)

    @flush_loop.before_loop
    async def _before_flush(self):
        await self.bot.wait_until_ready()

    @tasks.loop(hours=24)
    async def prune_loop(self):
        try:
            removed = await asyncio.to_thread(self.store.prune)
        except RemoteError as err:
            log(f"[PROFILE]: prune skipped, cloud unavailable: {err}", "profile", level="WARN", show=False)
            return
        if removed:
            log(f"[PROFILE]: {removed} inactive profile(s) deleted", "profile", show=False)


async def setup(bot: commands.Bot):
    await bot.add_cog(ProfileService(bot))
    log("[SERVICE]: profile (sin comandos)", "main", show=False)
