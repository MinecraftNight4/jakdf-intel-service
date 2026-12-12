# cogs/squad/__init__.py
"""/squad [squadcode] [private]

Sin squadcode: un panel con el boton que abre la Activity (el editor). Con squadcode: la imagen de la build."""
import asyncio
import io
import re
import time
from typing import Dict, Optional

import discord
from discord import app_commands, ui
from discord.ext import commands
from logger import log

from cogs.calendar.helpers import PUBLIC_COOLDOWN
from . import codec, image, render

OPEN_ID = "squad_open"            # boton "Edit" de los mensajes antiguos (hoy se usa un boton de enlace)
ACCENT = 0x43D7D7
_CODE_RE = re.compile(r"squadcode=([A-Za-z0-9_-]+)")

# Enlace que abre la Activity con la build ya cargada. Se pone el codigo en ``squadcode`` (lo que lee extract_code y
# la Activity) y, si es corto, tambien en ``custom_id``: es el unico parametro que Discord documenta para pasar datos
# a una Activity (la Activity lo lee con sdk.customId). No se documenta un largo maximo, asi que los codigos largos
# (con nota) solo usan ``squadcode``.
# La Activity es SIEMPRE esta aplicacion (https://discord.com/activities/1412586378168111135), aunque el enlace lo
# genere otro bot (p. ej. el experimental): por eso no se usa ``bot.application_id``.
ACTIVITY_APP_ID = 1412586378168111135
CUSTOM_ID_MAX = 100


ACTIVITY_URL = f"https://discord.com/activities/{ACTIVITY_APP_ID}"


def activity_url(code: str) -> str:
    url = f"https://discord.com/activities/{ACTIVITY_APP_ID}?squadcode={code}"
    return f"{url}&custom_id={code}" if len(code) <= CUSTOM_ID_MAX else url


def _texts(components):
    """Todos los textos de un mensaje de Components V2 (recorre contenedores y secciones)."""
    for comp in components or ():
        content = getattr(comp, "content", None)
        if isinstance(content, str):
            yield content
        yield from _texts(getattr(comp, "children", None))
        accessory = getattr(comp, "accessory", None)
        if accessory is not None:
            yield from _texts([accessory])
        url = getattr(comp, "url", None)          # botones de enlace
        if isinstance(url, str):
            yield url


def extract_code(message) -> Optional[str]:
    """``squadcode`` del enlace (``...?squadcode=...``) de un mensaje, o None. Vale el formato actual y el antiguo."""
    if message is None:
        return None
    for text in (*_texts(getattr(message, "components", None)), getattr(message, "content", "") or ""):
        found = _CODE_RE.search(text)
        if found:
            return found.group(1)
    return None


def _text_view(text: str) -> ui.LayoutView:
    view = ui.LayoutView(timeout=None)
    box = ui.Container(accent_colour=ACCENT)
    box.add_item(ui.TextDisplay(text))
    view.add_item(box)
    return view


def _launcher_view() -> ui.LayoutView:
    """Panel de /squad sin squadcode: invita a abrir el editor (la Activity)."""
    box = ui.Container(accent_colour=ACCENT)
    box.add_item(ui.TextDisplay(
        "## SQUAD BUILDER\nShare your builds and leave a comment about your strategy using the editor"))
    row = ui.ActionRow()
    row.add_item(ui.Button(label="Launch Activity", emoji="🚀", style=discord.ButtonStyle.link, url=ACTIVITY_URL))
    box.add_item(row)
    view = ui.LayoutView(timeout=None)
    view.add_item(box)
    return view


class Squad(commands.Cog, name="squad"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._public_cooldowns: Dict[int, float] = {}
        self._own_store = None

    @property
    def store(self):
        """Base de datos del cog Profile (roster y nombre de usuario); si ese cog no esta cargado, una propia."""
        profile = self.bot.get_cog("Profile")
        if profile is not None:
            return profile.store
        if self._own_store is None:
            from cogs.profile.store import ProfileStore
            self._own_store = ProfileStore()
        return self._own_store

    @app_commands.command(name="squad", description="Open the Squad Builder, or show a build from its squad code.")
    @app_commands.describe(squadcode="The code of a build to show as an image (leave empty to open the editor)",
                           private="Reply privately (default: True)")
    async def squad(self, interaction: discord.Interaction, squadcode: Optional[str] = None, private: bool = True):
        self.store.note_username(interaction.user.id, interaction.user.name)   # para que la Activity pueda buscarte
        if not squadcode or not squadcode.strip():
            await interaction.response.send_message(view=_launcher_view(), ephemeral=private)
            return
        await self._share(interaction, squadcode, private)

    async def _share(self, interaction: discord.Interaction, squadcode: str, private: bool):
        try:
            build = codec.decode(squadcode)
        except codec.CodeError as err:
            await interaction.response.send_message(f"❌ {err}.", ephemeral=True)
            return
        if not private:
            now, channel = time.time(), interaction.channel_id
            if self._public_cooldowns.get(channel, 0) > now:
                await interaction.response.send_message(
                    "# OOPS!\nGlobal features have a cooldown system to avoid spam...", ephemeral=True)
                return
            self._public_cooldowns[channel] = now + PUBLIC_COOLDOWN

        await interaction.response.defer(ephemeral=private)      # bajar los iconos y dibujar puede tardar
        self.store.roster.reload_if_changed()
        by_uuid = self.store.roster.by_uuid
        code = codec.encode(build.creator_id, build.slots, build.account_id, build.description)
        none = discord.AllowedMentions.none()

        file = None
        try:
            creator = await self._username(build.creator_id)
            account = await self._username(build.account_id) if build.account_id else None
            png = await asyncio.to_thread(image.render_build, build, by_uuid, creator or str(build.creator_id), account)
            file = discord.File(io.BytesIO(png), filename="squad.png")
        except Exception as err:                                  # sin imagen: se comparte en texto
            log(f"[SQUAD]: share image failed: {type(err).__name__}: {err}", "squad", level="CRIT", show=False)

        view = self._share_view(build, by_uuid, code, bool(file))
        kwargs = {"file": file} if file else {}
        await interaction.followup.send(view=view, ephemeral=private, allowed_mentions=none, **kwargs)

    def _share_view(self, build: codec.Build, by_uuid: Dict[int, dict], code: str, has_image: bool) -> ui.LayoutView:
        box = ui.Container(accent_colour=ACCENT)
        if has_image:
            gallery = ui.MediaGallery()
            gallery.add_item(media="attachment://squad.png")
            box.add_item(gallery)
        else:
            head = f"## Build made by <@{build.creator_id}>"
            if build.account_id:
                head += f"\n### <@{build.account_id}>'s character list"
            box.add_item(ui.TextDisplay(head + ("\n" + build.description if build.description else "")))
            box.add_item(ui.Separator())
            box.add_item(ui.TextDisplay(render.icons(build.slots, by_uuid, big=True)))
            box.add_item(ui.TextDisplay(render.slot_list(build.slots, by_uuid)))
        # boton de enlace: abre la Activity con la build cargada (el codigo tambien queda en el enlace del mensaje)
        button = ui.Button(label="Edit", emoji="✏️", style=discord.ButtonStyle.link, url=activity_url(code))
        box.add_item(ui.Section(ui.TextDisplay("-# Open this build in the editor"), accessory=button))
        view = ui.LayoutView(timeout=None)
        view.add_item(box)
        return view

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        """Boton "Edit" de mensajes ANTIGUOS (eran un boton normal): responde con el enlace a la Activity."""
        if interaction.type != discord.InteractionType.component:
            return
        if (interaction.data or {}).get("custom_id") != OPEN_ID:
            return
        code = extract_code(interaction.message)
        text = f"[Open this build in the editor](<{activity_url(code)}>)" if code else \
            "❌ I couldn't read the build from this message."
        await interaction.response.send_message(text, ephemeral=True)

    async def _username(self, user_id: int) -> Optional[str]:
        user = self.bot.get_user(user_id)
        if user is None:
            try:
                user = await self.bot.fetch_user(user_id)
            except Exception:
                return None
        return user.name


async def setup(bot: commands.Bot):
    await bot.add_cog(Squad(bot))
    log("[COMMAND BUILDER]: /squad", "slash", show=False)
