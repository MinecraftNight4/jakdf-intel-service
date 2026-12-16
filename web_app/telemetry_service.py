# web_app/telemetry_service.py
"""Cog de telemetria anonima: cuenta comandos y botones (sin guardar quien, donde ni sobre que) y cierra el dia.

- on_app_command_completion: suma el comando (por nombre raiz, lista blanca) y la guild como token HMAC del dia.
- on_interaction (componentes): suma el boton segun el prefijo del custom_id; el custom_id nunca se guarda.
- 00:01 UTC (y reintento cada hora / al arrancar): lee los contadores de la Activity en Upstash, los une a los del bot
  en history.json, escribe el log de telemetria y genera el informe semanal cuando toca.
"""
from __future__ import annotations

import asyncio
import datetime

import discord
from discord.ext import commands, tasks

from logger import log
from web_app.telemetry import (ActivityUnavailable, UpstashReader, classify_component, format_daily_report,
                               get_telemetry, metric_for_command)
from web_app.telemetry_report import ensure_last_week

PREFIX = "telemetry"


class TelemetryService(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.tele = get_telemetry()
        self.reader = UpstashReader()
        self._lock = asyncio.Lock()

    async def cog_load(self):
        self.flush_loop.start()
        self.daily_loop.start()
        self.retry_loop.start()

    async def cog_unload(self):
        for loop in (self.flush_loop, self.daily_loop, self.retry_loop):
            loop.cancel()
        await asyncio.to_thread(self.tele.save, True)

    # ---------------------------------------------------------------- registro
    @commands.Cog.listener()
    async def on_app_command_completion(self, interaction: discord.Interaction, command):
        try:
            self.tele.record(metric_for_command(command.qualified_name), interaction.guild_id)
        except Exception as err:        # la telemetria nunca debe romper un comando
            log(f"record command failed: {type(err).__name__}", PREFIX, "WARN", show=False)

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        if interaction.type != discord.InteractionType.component:
            return
        try:
            metric = classify_component((interaction.data or {}).get("custom_id"))
            if metric:
                self.tele.record(metric, interaction.guild_id)
        except Exception as err:
            log(f"record component failed: {type(err).__name__}", PREFIX, "WARN", show=False)

    # ---------------------------------------------------------------- cierre del dia
    def _fetch_activity(self, day: str):
        if not self.reader.configured:
            return None
        return self.reader.day(day)

    async def _run_daily(self):
        async with self._lock:
            results = await asyncio.to_thread(self.tele.process_pending, self._fetch_activity)
            for item in results:
                if item["activity"] == "retry":
                    log(f"{item['date']}: Upstash unavailable, will retry", PREFIX, "WARN", show=False)
                    continue
                for line in format_daily_report(item["date"], item["entry"]):
                    log(line.replace("[TELEMETRY]: ", ""), PREFIX, show=False)
            try:
                week = await asyncio.to_thread(ensure_last_week)
                if week:
                    log(f"weekly report {week['week']} written (total {week['totals']['all']})", PREFIX, show=False)
            except Exception as err:
                log(f"weekly report failed: {type(err).__name__}: {err}", PREFIX, "ERROR", show=False)

    @tasks.loop(seconds=60)
    async def flush_loop(self):
        try:
            await asyncio.to_thread(self.tele.save)
        except OSError as err:
            log(f"save failed: {err}", PREFIX, "ERROR", show=False)

    @tasks.loop(time=datetime.time(0, 1, tzinfo=datetime.timezone.utc))
    async def daily_loop(self):
        await self._run_daily()

    @tasks.loop(hours=1)
    async def retry_loop(self):
        # la primera vuelta (al arrancar) concilia lo pendiente tras un reinicio del proveedor
        if self.tele.needs_processing():
            await self._run_daily()

    @flush_loop.before_loop
    @daily_loop.before_loop
    @retry_loop.before_loop
    async def _wait(self):
        await self.bot.wait_until_ready()

    @flush_loop.error
    @daily_loop.error
    @retry_loop.error
    async def _loop_error(self, err):
        log(f"loop error: {type(err).__name__}: {err}", PREFIX, "ERROR", show=False)


async def setup(bot: commands.Bot):
    await bot.add_cog(TelemetryService(bot))
    log("Telemetry service loaded", PREFIX)
