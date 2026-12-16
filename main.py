import os
import sys
import asyncio
import discord
from dotenv import load_dotenv
from discord.ext import commands

from sys_time.scheduler import (
    start_all_timers,
    register_refresher,
    set_feed_callback, run_full_cycle)
from discord import app_commands
from logger import log, new_error_id, setup_auditing
from cmd_app.squad import ACTIVITY_APP_ID

load_dotenv()

# ============================================================
# CONFIGURACIÓN
# ============================================================
OWNER_ID = 219152885458534401

EXTENSIONS = [
    "cmd_app.news",
    "cmd_app.sale",
    "cmd_app.feeds",
    "cmd_app.squad",
    "cmd_app.follow",
    "web_app.service",       # servicio de datos de perfiles (sin comandos); lo usa /squad
    "cmd_app.calendar",
    "web_app.telemetry_service",   # telemetria anonima (contadores de uso; ver web_app/telemetry.py)
]


# ============================================================
# BOT
# ============================================================
class KaijuBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="!", intents=discord.Intents.all())
        self._timers_started = False

    # --------------------------------------------------------
    # setup_hook: corre UNA sola vez, antes de conectar al gateway.
    # (on_ready puede dispararse de nuevo en cada reconexión.)
    # --------------------------------------------------------
    async def setup_hook(self):
        await self._load_extensions()
        await self._sync_commands()
        self._register_refreshers()
        self._register_feed_callback()

    async def _load_extensions(self):
        log("Cargando cogs...", "main")
        for ext in EXTENSIONS:
            try:
                await self.load_extension(ext)
                log(f"  ✓ {ext}", "main")
            except Exception as e:
                log(f"  ✗ {ext} → {e}", "main", level="CRIT")

    async def _ensure_entry_point(self):
        """
        El boton para lanzar la Activity es un comando "Entry Point" (tipo 4). ``tree.sync()`` reemplaza TODOS los
        comandos de la app y, como ese no esta en el codigo, Discord lo borra: el boton desaparece. Aqui se vuelve a
        crear si falta. Solo en la aplicacion que tiene la Activity (el bot experimental no la tiene).
        """
        if self.application_id != ACTIVITY_APP_ID:
            return
        try:
            from discord.http import Route
            route = Route("GET", "/applications/{app_id}/commands", app_id=self.application_id)
            existing = await self.http.request(route)
            if any(cmd.get("type") == 4 for cmd in existing):
                return
            route = Route("POST", "/applications/{app_id}/commands", app_id=self.application_id)
            await self.http.request(route, json={
                "name": "launch", "description": "Launch JAKDF INTEL", "type": 4, "handler": 2,   # 2 = Discord lanza la Activity
            })
            log("Comando de entrada de la Activity recreado (boton Launch)", "main")
        except Exception as e:
            log(f"No se pudo comprobar/crear el comando de entrada de la Activity: {e}", "main", level="CRIT")

    async def _sync_commands(self):
        await self._remove_entry_point()
        try:
            await self.tree.sync()
            log("Slash commands (global) sincronizados", "main")
        except Exception as e:
            log(f"Error sync global: {e}", "main", level="CRIT")

        try:
            from cmd_app.feeds import load_feeds
            data = load_feeds()
            for guild_id in data.get("allow_feed_commands", []):
                try:
                    await self.tree.sync(guild=discord.Object(id=int(guild_id)))
                    log(f"  ✓ Sync guild {guild_id}", "main")
                except Exception as e:
                    log(f"  ✗ Sync guild {guild_id}: {e}", "main", level="CRIT")
        except Exception as e:
            log(f"Error cargando allow_feed_commands: {e}", "main", level="CRIT")

        await self._ensure_entry_point()
        log("Cogs desplegados", "main")

    async def _remove_entry_point(self):
        """Borra el Entry Point (tipo 4) para poder hacer tree.sync() sin el error 50240."""
        if self.application_id != ACTIVITY_APP_ID:
            return
        try:
            from discord.http import Route
            route = Route("GET", "/applications/{app_id}/commands", app_id=self.application_id)
            existing = await self.http.request(route)
            for cmd in existing:
                if cmd.get("type") == 4:
                    del_route = Route(
                        "DELETE",
                        "/applications/{app_id}/commands/{cmd_id}",
                        app_id=self.application_id,
                        cmd_id=cmd["id"],
                    )
                    await self.http.request(del_route)
                    log(f"Entry Point temporalmente eliminado (id={cmd['id']})", "main")
        except Exception as e:
            log(f"No se pudo eliminar Entry Point previo: {e}", "main", level="CRIT")

    # --------------------------------------------------------
    # Scheduler: todo cog con `refresh_cache()` se registra solo.
    # Atributos opcionales del cog: REFRESH_KEY, REFRESH_LABEL, REFRESH_ETA
    # --------------------------------------------------------
    def _register_refreshers(self):
        log("Registrando timers...", "main")
        for name, cog in self.cogs.items():
            func = getattr(cog, "refresh_cache", None)
            if not callable(func):
                continue
            register_refresher(
                name,
                func,
                key=getattr(cog, "REFRESH_KEY", f"embed_{name.lower()}"),
                label=getattr(cog, "REFRESH_LABEL", f"Building {name}"),
                eta=getattr(cog, "REFRESH_ETA", 10),
            )
            log(f"  ✓ {name} cache callback", "main")

    def _register_feed_callback(self):
        # Se importa ya (no recién en el primer ciclo): si algún módulo de feeds
        # está roto, el error se ve al arrancar y no como "Waiting..." eterno.
        try:
            from sys_time.feed.__base import progress_tasks, run_all_feeds
        except Exception as e:
            log(f"  ✗ Feeds NO disponibles (import falló): {type(e).__name__}: {e}", "main", level="CRIT")
            return

        def feed_callback(progress):
            # El scheduler corre en otro hilo: los feeds se ejecutan en el loop del bot.
            future = asyncio.run_coroutine_threadsafe(run_all_feeds(self, progress), self.loop)
            future.result()

        set_feed_callback(feed_callback, progress_tasks())
        log("  ✓ Feeds callback", "main")

    # --------------------------------------------------------
    # on_ready: solo logs + arranque (único) del timer.
    # El timer arranca acá y no antes, para que un ciclo no caiga
    # sobre un bot que todavía no está conectado.
    # --------------------------------------------------------
    async def on_ready(self):
        log("", "main")
        log(f"BOT ONLINE | {self.user} (ID: {self.user.id})", "main")
        log("=" * 50, "main")

        if not self._timers_started:
            self._timers_started = True
            start_all_timers()
            log("Timers listos", "main")

        log("=" * 50, "main")
        log(f"Bot listo | Latencia: {round(self.latency * 1000)}ms", "main")


bot = KaijuBot()


# ============================================================
# AUDITORÍA DE ERRORES
# Sin estos handlers un comando que explotaba solo dejaba un traceback en la consola (nunca en auditory/)
# y el usuario veía "la aplicación no respondió". Ahora cada error queda en slash.log / main.log e
# issues.log con traceback, usuario/servidor/canal, y un ID corto (ref) que también ve el usuario.
# ============================================================
@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    original = getattr(error, "original", error)
    command = interaction.command.qualified_name if interaction.command else "?"
    who = f"user={interaction.user.id} guild={interaction.guild_id} channel={interaction.channel_id}"

    # Esperado (permisos, cooldown...): WARN de una línea, sin traceback ni mensaje genérico.
    if isinstance(error, app_commands.CheckFailure):
        log(f"/{command} rechazado ({type(error).__name__}) | {who}", "slash", level="WARN", exc=False)
        return

    error_id = new_error_id()
    log(f"[E-{error_id}] /{command} falló | {who} | {type(original).__name__}: {original}",
        "slash", level="CRIT", exc=original)

    notice = f"⚠️ Unexpected error · Error inesperado — ref `{error_id}`"
    try:
        if interaction.response.is_done():
            await interaction.followup.send(notice, ephemeral=True)
        else:
            await interaction.response.send_message(notice, ephemeral=True)
    except Exception as e:
        log(f"[E-{error_id}] no se pudo avisar al usuario: {type(e).__name__}: {e}",
            "slash", level="WARN", exc=False)


@bot.event
async def on_command_error(ctx: commands.Context, error: commands.CommandError):
    if isinstance(error, commands.CommandNotFound):
        return  # cualquier "!algo" de otro usuario o bot; no es un error nuestro

    who = f"user={ctx.author.id} guild={ctx.guild.id if ctx.guild else None}"
    if isinstance(error, commands.CheckFailure):
        log(f"!{ctx.invoked_with} rechazado ({type(error).__name__}) | {who}", "main", level="WARN", exc=False)
        return

    original = getattr(error, "original", error)
    error_id = new_error_id()
    log(f"[E-{error_id}] !{ctx.invoked_with} falló | {who} | {type(original).__name__}: {original}",
        "main", level="CRIT", exc=original)


# ============================================================
# COMANDOS DE ADMINISTRACIÓN
# ============================================================
@bot.command(name="redeploy")
@commands.is_owner()
async def redeploy(ctx: commands.Context):
    """Reinicia completamente el bot sin cerrar la consola."""
    if ctx.author.id != OWNER_ID:
        return

    await ctx.send("♻️ **Redeploying...** El bot se reiniciará en unos segundos.")
    log("BOT: Redeploy solicitado por el owner", "main")

    await bot.close()

    try:    # los contadores de telemetria en RAM se guardan antes de reemplazar el proceso
        from web_app.telemetry import get_telemetry
        get_telemetry().save(force=True)
    except Exception as e:
        log(f"BOT: telemetry flush failed: {e}", "main", level="WARN")

    # Reinicia el proceso actual
    os.execv(sys.executable, [sys.executable] + sys.argv)


@bot.command(name="runschedule")
@commands.is_owner()
async def run_schedule(ctx: commands.Context):
    """Fuerza la ejecución completa del scheduler."""
    if ctx.author.id != OWNER_ID:
        return

    await ctx.send("⏳ Ejecutando schedule completo...")
    try:
        # Ejecutamos en un hilo para no bloquear el bot
        loop = asyncio.get_running_loop()
        ran = await loop.run_in_executor(None, run_full_cycle)
        if ran:
            await ctx.send("✅ Schedule terminado.")
        else:
            await ctx.send("⚠️ Ya hay un ciclo en ejecución; no inicié otro para no publicar todo dos veces.")
    except Exception as e:
        await ctx.send(f"❌ Error en schedule: `{e}`")
        log(f"runschedule error: {e}", "main", level="CRIT")


# ============================================================
# ARRANQUE
# ============================================================
if __name__ == "__main__":
    setup_auditing()   # banner de arranque (BOOT), captura de logs de discord.py/asyncio y de excepciones sueltas
    log("Iniciando bot...", "main")
    bot.run(os.getenv("DISCORDTOKEN"))
