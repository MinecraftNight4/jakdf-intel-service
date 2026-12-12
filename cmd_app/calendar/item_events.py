# cogs/calendar/item_events.py
"""Panel /calendar → EVENTS.

Ya no interpreta las noticias: lee sys_save/http/date.json (lo escribe
web_get/request_news/calendar.py justo después de leer las noticias).
"""
from collections import defaultdict
from discord import ui
from web_get.request_news import calendar as cal
from .helpers import (
    fetchjson, now_as_unix, format_time_view, format_text_view,
    generate_as_unix_day
)
from .base import add_navigation_buttons

DATE_FILE = cal.DATE_FILE


def _event_text(ev: dict, relative: bool, now: int, free_permits_reset: int) -> str:
    kind = ev.get("article_type", cal.EVENT_OTHER)
    name = ev.get("article_name") or ""
    expire = ev.get("expire_date", -1)
    extra = [int(x) for x in (ev.get("extra_date") or [])]
    at = "at " if not relative else ""
    on = "on " if not relative else ""

    if kind == cal.EVENT_RAID_DEAD:
        rewards = (extra[0] if extra else expire) + 172800
        return (f"  - 🗡️ `🠟 [DEATH] {name} 🠟` \n"
                f"    - [`🎁` Rank Rewards] should be sent {at}{format_time_view(rewards, relative, 'd')}")

    if kind == cal.EVENT_RAID_ALIVE:
        return (f"  - 🗡️ `🠟 [ALIVE] {name} 🠟` \n"
                f"    - [`🎫` Free Permits] resets {at}{format_time_view(free_permits_reset, relative, 'f')}")

    if kind == cal.EVENT_KAIJU_RUSH:
        unlocks = sorted(extra)
        path = []
        number = 1
        for ts in unlocks:
            if ts == max(unlocks):
                continue
            if ts > now:
                path.append(f"`{number}: ❌` {format_time_view(ts, relative, 'd')}")
            else:
                path.append(f"`{number}: ☑️`")
            number += 1
        return f"  - 🗺️ `🠟 {name} 🠟` \n    - [`🔓` Unlocks: {', '.join(path)}]"

    if kind == cal.EVENT_DEFENSE_FRONTLINE:
        return f"  - 🪖 `{name}`"

    if kind in (cal.EVENT_TOTAL_WAR, cal.EVENT_SPECIAL):
        play_end = extra[0] if extra else expire
        state = format_text_view(
            play_end,
            f"[🎮 The event won't be playable {on}{format_time_view(play_end, relative, 'd')}]",
            "[🚧 Claim your pending rewards!]",
        )
        return f"  - 📖 `🠟 {name} 🠟` \n      - {state}"

    if kind == cal.EVENT_MOP_UP:
        parts = [p.strip() for p in (ev.get("extra_text") or "").split(",") if p.strip()]
        material = ", ".join(f"`{p}`" for p in parts)
        return f"  - 🧟 `🠟 {name} 🠟` \n      - [🧵 Unipart(s): {material}]"

    if kind == cal.EVENT_BATTLE_AREA_LIMITED:
        return f"  - 🛡️ `{name}`"

    if kind in (cal.EVENT_MAIN_STORY, cal.EVENT_LARGE_CONQUEST):
        return f"  - 📖 `{name}`"

    if kind == cal.EVENT_TRAINING:
        return f"  - ⚒️ `{name}`"

    if kind == cal.EVENT_SWARM_DISASTER:
        return f"  - ⛈️ `{name}`"

    return f"  - 📦 `{name}`"


def panelbuilder_events(relative: bool = False) -> ui.LayoutView:
    #===================#
    #   RETRIEVE DATA   #
    #===================#
    data_layout = ui.LayoutView()
    data_buider = ui.Container(accent_colour=0x43a047)
    date = fetchjson(DATE_FILE, {})
    events = date.get("calendar") or []
    order = date.get("sorting") or list(range(len(events)))
    now = now_as_unix()
    free_permits_reset = generate_as_unix_day(16)

    #====================#
    #   CALENDAR BUILDER #
    #====================#
    # Mismo orden que "sorting" (lo que termina antes, primero), agrupado por fecha de salida.
    groups: dict[int, list[str]] = defaultdict(list)
    group_order: list[int] = []
    for index in order:
        if not isinstance(index, int) or not 0 <= index < len(events):
            continue
        ev = events[index]
        expire = ev.get("expire_date", -1)
        if expire not in groups:
            group_order.append(expire)
        groups[expire].append(_event_text(ev, relative, now, free_permits_reset))

    #=================#
    #   EMBED BUIDER  #
    #=================#
    data_buider.add_item(ui.TextDisplay("## __ACTIVE EVENTS IN-GAME:__"))
    data_buider.add_item(ui.Separator())

    if not group_order:
        data_buider.add_item(ui.TextDisplay("## __WELP... THIS IS EMPTY... `≡(▔﹏▔)≡`__"))
    else:
        blocks = []
        for expire in group_order:
            if expire == -1:
                header = "- **__Departure date unknown:__**"
            else:
                header = f"- **__Departing {'on ' if not relative else ''}{format_time_view(expire, relative, 'f')}:__**"
            blocks.append(f"{header}\n" + "\n".join(groups[expire]))
        data_buider.add_item(ui.TextDisplay("\n\n".join(blocks)))

    data_buider.add_item(ui.Separator())
    add_navigation_buttons(data_buider, current="events", relative=relative)
    data_layout.add_item(data_buider)
    return data_layout
