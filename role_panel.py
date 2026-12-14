"""Self-serve gaming-role panel built on Discord Components v2.

Design, and why it is shaped this way:

* One persistent message in PANEL_CHANNEL_ID holds the role grid. A message is
  shared, so per-user state cannot live on it; its buttons render neutral.
* Every button custom_id is ``rolm:game:<role_id>`` regardless of where the
  panel is rendered. The handler never trusts what the message looked like, it
  re-reads the member's roles at click time. That one detail is what makes the
  ephemeral per-user panels work: a click resolves to the single registered
  view by custom_id, so no per-user view registration is needed (and two users
  can never collide).
* Clicking on the shared panel toggles the role and replies with the clicker's
  own ephemeral panel showing real state (green = held). Clicking in that
  ephemeral panel edits it in place.
* roles.json is owned by the dashboard, which rewrites it from another process,
  so the panel follows the file (content digest) instead of only reading it at
  startup. That is what makes a role added in the web UI appear in Discord with
  no restart.

Pronouns are NOT part of this panel. They keep using the reaction message.
"""

import asyncio
import datetime
import math
import hashlib
import json
import os
from collections import namedtuple
from typing import cast

import discord
from discord import ui

from roles_store import (
    game_roles,
    load_roles,
    parse_emoji_key,
    short_label,
    DEFAULT_GUILD_ID,
)
from utils.logger import log

PANEL_GUILD_ID = int(os.getenv("PANEL_GUILD_ID", DEFAULT_GUILD_ID))
PANEL_CHANNEL_ID = int(os.getenv("PANEL_CHANNEL_ID", "796511958189735966"))
PANEL_STATE_PATH = os.getenv("PANEL_STATE_PATH", "panel.json")
ROLES_PATH = os.getenv("ROLES_PATH", "roles.json")

CUSTOM_ID_PREFIX = "rolm:game:"
ACCENT = discord.Colour.from_rgb(28, 169, 197)

# A v2 message holds 40 components total, chrome included. One page of the
# panel spends 6 on chrome, 3 on the page arrows and ceil(n/4) on rows, so 24
# buttons is the most that fits comfortably (39 of 40). Past that, paging.
MAX_PER_ROW = 4
PAGE_SIZE = 24
MAX_COMPONENTS = 40
# roles.json may hold more than one page; this is only a sanity ceiling.
MAX_BUTTONS = 200
SHOW_MINE_ID = "rolm:showmine"
PAGE_ID_PREFIX = "rolm:page:"

WATCH_INTERVAL = 3.0

PanelRole = namedtuple("PanelRole", "role emoji label")


# ---------------------------------------------------------------------------
# State file: which message is the panel
# ---------------------------------------------------------------------------
def load_panel_state(path=None):
    path = path or PANEL_STATE_PATH
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_panel_state(state, path=None):
    """Write atomically: a crash mid-write must not lose the panel pointer."""
    path = path or PANEL_STATE_PATH
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=4)
    os.replace(tmp, path)


def roles_digest(mapping):
    """Stable digest of a guild's role map, so callers can detect real changes."""
    payload = json.dumps({str(k): int(v) for k, v in mapping.items()}, sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()


def _digest_from_disk(path=None):
    path = path or ROLES_PATH
    return roles_digest(game_roles(load_roles(path), PANEL_GUILD_ID))


# ---------------------------------------------------------------------------
# Resolving roles.json entries into real guild roles
# ---------------------------------------------------------------------------
# Application emoji belong to the bot itself, not to a guild, so they cost no
# guild emoji slot. discord.py 2.7 has no client.application_emojis, so the ids
# are cached here purely so validation accepts them.
_APP_EMOJI_IDS = set()


async def load_application_emoji(client):
    """Refresh the cache of the bot's own emoji ids."""
    global _APP_EMOJI_IDS
    app_id = getattr(client, "application_id", None)
    http = getattr(client, "http", None)
    if not app_id or http is None:
        return _APP_EMOJI_IDS
    try:
        data = await http.request(
            discord.http.Route("GET", "/applications/{app_id}/emojis", app_id=app_id))
    except Exception as e:
        await log(type="warning", message=f"Panel: cannot list application emoji: {e}")
        return _APP_EMOJI_IDS
    items = data.get("items", []) if isinstance(data, dict) else (data or [])
    _APP_EMOJI_IDS = {int(e["id"]) for e in items if e.get("id")}
    return _APP_EMOJI_IDS


def _emoji_lookup(client, guild):
    """id -> emoji, or None when this app cannot use it.

    Returns None, meaning "cannot verify, keep every icon", when no emoji cache
    exists at all. discord.py only populates guild.emojis when the client asks
    for the emojis intent, and validating against an empty cache would strip
    every icon from the panel.
    """
    guild_emojis = getattr(guild, "emojis", None)
    client_emojis = getattr(client, "emojis", None) if client is not None else None
    if not guild_emojis and not client_emojis and not _APP_EMOJI_IDS:
        return None

    def lookup(emoji_id):
        if emoji_id in _APP_EMOJI_IDS:
            return True                 # known-good; no object needed
        found = None
        getter = getattr(guild, "get_emoji", None)
        if callable(getter):
            found = getter(emoji_id)
        if found is None and client is not None:
            client_getter = getattr(client, "get_emoji", None)
            if callable(client_getter):
                found = client_getter(emoji_id)
        return found
    return lookup


def resolve_roles(guild, mapping, emoji_lookup=None):
    """Turn ``{emoji_key: role_id}`` into PanelRole rows, skipping dead ids.

    ``emoji_lookup`` is an optional ``id -> emoji or None`` callable. Discord
    rejects a whole message with 50035 "Invalid emoji" when one component emoji
    no longer exists, so stale emoji are dropped here and the button keeps its
    label. Losing an icon beats losing the panel.
    """
    resolved, problems = [], []
    for key, role_id in mapping.items():
        if len(resolved) >= MAX_BUTTONS:
            problems.append(f"{key} (over the {MAX_BUTTONS} button limit)")
            continue
        role = guild.get_role(int(role_id))
        if role is None:
            problems.append(f"{key} -> {role_id} (role not in guild)")
            continue

        emoji = parse_emoji_key(key)
        if isinstance(emoji, discord.PartialEmoji) and emoji_lookup is not None:
            if emoji_lookup(emoji.id) is None:
                problems.append(f"{key} (emoji gone, button kept without icon)")
                emoji = None

        resolved.append(PanelRole(role=role, emoji=emoji, label=short_label(role.name)))
    return resolved, problems


# ---------------------------------------------------------------------------
# Views
#
# Two different things live here, and mixing them up is the trap:
#
#   * What gets RENDERED. The channel card is a tiny LayoutView; the per-user
#     panel is a grid LayoutView sent ephemerally.
#   * What gets REGISTERED. discord.py resolves a component click by looking up
#     (component_type, custom_id) in the view store, and only views added with
#     client.add_view() are in there. Ephemeral messages are never registered,
#     so the grid a member clicks lives in a *dispatch table* view that is never
#     sent to Discord. That is handle_component below, driven by on_interaction.
# ---------------------------------------------------------------------------
class ShowMineButton(ui.Button):
    """Opens the clicker's own panel with their roles highlighted."""

    def __init__(self):
        super().__init__(style=discord.ButtonStyle.primary,
                         label="Add/Remove",
                         emoji="\U0001F3AE",
                         custom_id=SHOW_MINE_ID)

    async def callback(self, interaction: discord.Interaction):
        try:
            await show_personal_panel_for(interaction)
        except Exception as e:
            # Never let an exception turn into a timeout on the member's screen.
            await log(type="error", message=f"Panel: open failed: {e!r}")
            await _safe_reply(interaction, "Couldn't open the role panel. Try /roles.")


class ToggleButton(ui.Button):
    """One game role. The role rides on the button; state is read live."""

    def __init__(self, panel_role, prefix=CUSTOM_ID_PREFIX, owned=False):
        super().__init__(
            style=discord.ButtonStyle.success if owned else discord.ButtonStyle.secondary,
            label=panel_role.label,
            emoji=panel_role.emoji,
            custom_id=f"{prefix}{panel_role.role.id}",
        )
        self.panel_role = panel_role

    async def callback(self, interaction: discord.Interaction):
        try:
            await handle_toggle(interaction, self.panel_role)
        except Exception as e:
            await log(type="error", message=f"Panel: toggle failed: {e!r}")
            await _safe_reply(interaction, "Something went wrong with that role change.")


class PageButton(ui.Button):
    """Moves the ephemeral panel to another page."""

    def __init__(self, page, label, disabled=False, emoji=None):
        super().__init__(style=discord.ButtonStyle.secondary, label=label,
                         emoji=emoji, custom_id=f"{PAGE_ID_PREFIX}{page}",
                         disabled=disabled)
        self.page = page

    async def callback(self, interaction: discord.Interaction):
        try:
            await show_personal_panel_for(interaction, page=self.page)
        except Exception as e:
            await log(type="error", message=f"Panel: page failed: {e!r}")
            await _safe_reply(interaction, "Couldn't turn the page. Try /roles.")


async def handle_component(interaction):
    """Route a panel component click by custom_id. True when handled.

    discord.py dispatches registered views first and fires on_interaction for
    whatever is left, so this is the single routing point for the panel. A view
    cannot hold the dispatch table: discord.ui.View caps at 25 children, and the
    panel can carry more roles than that now that it pages.
    """
    cid = (interaction.data or {}).get("custom_id") or ""
    if not cid.startswith("rolm:"):
        return False

    try:
        if cid == SHOW_MINE_ID:
            await show_personal_panel_for(interaction)
            return True

        if cid.startswith(PAGE_ID_PREFIX):
            try:
                page = int(cid[len(PAGE_ID_PREFIX):])
            except ValueError:
                page = 0
            await show_personal_panel_for(interaction, page=page)
            return True

        if cid.startswith(CUSTOM_ID_PREFIX):
            role_id = int(cid[len(CUSTOM_ID_PREFIX):])
            panel_role = _find_panel_role(interaction.client, interaction.guild, role_id)
            if panel_role is None:
                await _safe_reply(interaction, "That role is no longer on the panel.")
                return True
            await handle_toggle(interaction, panel_role)
            return True
    except Exception as e:
        await log(type="error", message=f"Panel: routing {cid} failed: {e!r}")
        await _safe_reply(interaction, "Something went wrong with that click.")
        return True
    return False


def _find_panel_role(client, guild, role_id):
    """Locate the PanelRole for a clicked custom_id."""
    for panel_role in getattr(client, "_rolm_panel_roles", []) or []:
        if panel_role.role.id == role_id:
            return panel_role
    # Cache is cold (startup order, or a restart mid-panel): read roles.json.
    if guild is None:
        return None
    try:
        mapping = game_roles(load_roles(ROLES_PATH), guild.id)
        roles, _problems = resolve_roles(guild, mapping, _emoji_lookup(client, guild))
    except (OSError, ValueError):
        return None
    for panel_role in roles:
        if panel_role.role.id == role_id:
            return panel_role
    return None


def build_shared_card(role_count=0):
    """The permanent channel message: a heading and one button."""
    view = ui.LayoutView(timeout=None)
    container = ui.Container(accent_colour=ACCENT)
    container.add_item(ui.TextDisplay("# Add or Remove Game Roles"))
    container.add_item(ui.TextDisplay(
        "Pick the games you play and drop the ones you don't.\n"
        "-# Opens a private panel, only you can see it."
    ))
    container.add_item(ui.Separator())

    row = ui.ActionRow()
    row.add_item(ShowMineButton())
    container.add_item(row)

    if role_count:
        container.add_item(ui.TextDisplay(f"-# {role_count} roles available"))
    view.add_item(container)
    return view


def page_count(total):
    """How many pages of PAGE_SIZE the given number of roles needs."""
    return max(1, math.ceil(total / PAGE_SIZE))


class RolePanelView(ui.LayoutView):
    """The per-user grid, sent ephemerally with the member's roles highlighted."""

    def __init__(self, *, roles=(), owned_ids=frozenset(), notice=None,
                 page=0, timeout=None):
        super().__init__(timeout=timeout)
        self.roles = list(roles)
        self.owned_ids = frozenset(owned_ids)
        self.notice = notice
        self.page = page
        self._build()

    def rebuild(self, roles=None, owned_ids=None, page=None):
        if roles is not None:
            self.roles = list(roles)
        if owned_ids is not None:
            self.owned_ids = frozenset(owned_ids)
        if page is not None:
            self.page = page
        self._build()

    def _build(self):
        """Render one page with as many roles as the 40-component budget allows.

        discord.py raises while adding children once a component limit is hit,
        so the count has to be worked out up front, not measured afterwards.
        """
        pages = page_count(len(self.roles))
        self.page = min(max(0, self.page), pages - 1)
        start = self.page * PAGE_SIZE
        window = self.roles[start:start + PAGE_SIZE]
        self._render(self._fit(window), pages)

    def _fit(self, roles):
        """Trim this page until chrome + arrows + buttons + rows fits."""
        chrome = 6                      # container, 2 text, 2 separators, footer
        if self.notice:
            chrome += 1
        if page_count(len(self.roles)) > 1:
            chrome += 3                 # nav row: row itself plus two buttons
        count = len(roles)
        while count and chrome + count + math.ceil(count / MAX_PER_ROW) > MAX_COMPONENTS:
            count -= 1
        return list(roles)[:count]

    def _component_count(self):
        def walk(nodes):
            return sum(1 + walk(n.get("components", [])) for n in nodes)
        return walk(self.to_components())

    def _render(self, roles, pages=1):
        self.clear_items()
        container = ui.Container(accent_colour=ACCENT)
        container.add_item(ui.TextDisplay("## Your Game Roles"))
        container.add_item(ui.TextDisplay(
            "Tap a role to add it, tap again to remove it.\n"
            "-# Green means you have it. Only you can see this panel."
        ))
        container.add_item(ui.Separator())

        row = ui.ActionRow()
        container.add_item(row)
        for panel_role in roles:
            if len(row.children) == MAX_PER_ROW:
                row = ui.ActionRow()
                container.add_item(row)
            row.add_item(ToggleButton(panel_role,
                                      owned=panel_role.role.id in self.owned_ids))

        if pages > 1:
            nav = ui.ActionRow()
            nav.add_item(PageButton(self.page - 1, "Back", disabled=self.page == 0))
            nav.add_item(PageButton(self.page + 1, "Next", disabled=self.page >= pages - 1))
            container.add_item(nav)

        container.add_item(ui.Separator())
        if self.notice:
            container.add_item(ui.TextDisplay(self.notice))
        held = len(self.owned_ids & {p.role.id for p in self.roles})
        footer = f"-# {held} of {len(self.roles)} gaming roles"
        if pages > 1:
            footer += f"  |  page {self.page + 1} of {pages}"
        container.add_item(ui.TextDisplay(footer))
        self.add_item(container)


def build_personal_view(roles, owned_ids, notice=None, page=0):
    return RolePanelView(roles=roles, owned_ids=owned_ids, notice=notice,
                         page=page, timeout=None)


# ---------------------------------------------------------------------------
# Toggling
# ---------------------------------------------------------------------------
def _is_guild_member(obj):
    """Guild members have roles; DM users don't. Duck-typed so it stays testable."""
    return getattr(obj, "roles", None) is not None


async def handle_toggle(interaction: discord.Interaction, panel_role):
    guild = interaction.guild
    member = interaction.user
    role = guild.get_role(panel_role.role.id) if guild else None

    async def reply(text):
        # No content alongside components: v2 messages reject content entirely,
        # so errors go out as a plain ephemeral message with no view.
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)

    if guild is None or not _is_guild_member(member):
        return await reply("Roles can only be changed inside the server.")
    member = cast("discord.Member", member)
    if role is None:
        return await reply("That role no longer exists. Ask an admin to refresh the panel.")

    me = guild.me
    if not me.guild_permissions.manage_roles:
        return await reply("I need the **Manage Roles** permission to do that.")
    if not role.is_assignable():
        return await reply(f"**{role.name}** is managed by an integration, so I can't hand it out.")
    if me.top_role <= role:
        return await reply(
            f"I can't touch **{role.name}**: move my role above it in the role list."
        )

    had_it = role in member.roles
    try:
        if had_it:
            await member.remove_roles(role, reason="ROLM role panel")
        else:
            await member.add_roles(role, reason="ROLM role panel")
    except discord.Forbidden:
        return await reply(f"Discord refused that change on **{role.name}**.")
    except discord.HTTPException as e:
        return await reply(f"Discord error while updating **{role.name}**: {e.text or e}")

    await log(type="info",
              message=f"Panel: {'removed' if had_it else 'added'} role {role.name} "
                      f"({role.id}) {'from' if had_it else 'to'} {member.name}")

    # Rebuild from live state, never from what the button looked like.
    try:
        fresh = await guild.fetch_member(member.id)
    except discord.HTTPException:
        fresh = member
    notice = (f"-# \u2705 Removed **{role.name}**" if had_it
              else f"-# \u2705 Added **{role.name}**")
    await show_personal_panel_for(interaction, notice=notice, member=fresh)


async def _safe_reply(interaction, text):
    """Answer an interaction no matter what. Silence means a visible timeout."""
    try:
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)
    except discord.HTTPException:
        pass


async def show_personal_panel_for(interaction, notice=None, member=None, page=0):
    """Open (or redraw) the clicker's own panel with their roles highlighted.

    This is the only place per-viewer state can exist: a shared message looks
    the same to everyone, an ephemeral one is rendered for one person.
    """
    guild = interaction.guild
    if guild is None:
        return await _safe_reply(interaction, "Run this inside the server.")
    member = member or interaction.user
    if not _is_guild_member(member):
        return await _safe_reply(interaction, "Run this inside the server.")

    all_roles = getattr(interaction.client, "_rolm_panel_roles", None)
    if not all_roles:
        # Cache empty (click landed before the first refresh, or the panel was
        # rebuilt by a different path): fall back to disk.
        try:
            mapping = game_roles(load_roles(ROLES_PATH), guild.id)
            all_roles, _problems = resolve_roles(guild, mapping, _emoji_lookup(interaction.client, guild))
        except (OSError, ValueError) as e:
            all_roles = []
            await log(type="warning",
                      message=f"Panel: cannot read {ROLES_PATH} for the personal view: {e}")

    if not all_roles:
        # Nothing to draw. Still answer: an unanswered interaction shows the
        # member "The application didn't respond in time".
        text = notice.replace("-# ", "") if notice else "Your roles were updated."
        return await _safe_reply(interaction, text)

    owned = {r.id for r in getattr(member, "roles", [])}

    async def dispatch(view):
        if interaction.message is not None and interaction.message.flags.ephemeral:
            await interaction.response.edit_message(view=view)
        else:
            await interaction.response.send_message(view=view, ephemeral=True)

    error = None
    try:
        await dispatch(build_personal_view(all_roles, owned, notice=notice, page=page))
        return
    except discord.HTTPException as exc:
        error = exc
        await log(type="error", message=f"Panel: could not open personal view: {exc}")

    # A single unusable emoji must not cost the member their panel. Retry once
    # with the icons dropped, then give up with words instead of silence.
    if error is not None and "emoji" in str(error).lower():
        bare = [PanelRole(p.role, None, p.label) for p in all_roles]
        try:
            await dispatch(build_personal_view(bare, owned, notice=notice, page=page))
            return
        except discord.HTTPException as e2:
            await log(type="error", message=f"Panel: retry without emoji failed: {e2}")

    text = notice.replace("-# ", "") if notice else "Couldn't draw the panel. Try /roles."
    await _safe_reply(interaction, text)


# ---------------------------------------------------------------------------
# Publishing / refreshing the shared panel
# ---------------------------------------------------------------------------
async def refresh_panel(client, guild=None, channel=None, path=None, force=False):
    """(Re)build the grid and push it to the stored message, or post a new one."""
    guild = guild or client.get_guild(PANEL_GUILD_ID)
    if guild is None:
        await log(type="error", message="Panel: bot is not in the panel guild")
        return None

    channel = channel or guild.get_channel(PANEL_CHANNEL_ID)
    if channel is None:
        try:
            channel = await client.fetch_channel(PANEL_CHANNEL_ID)
        except discord.HTTPException as e:
            await log(type="error", message=f"Panel: cannot reach channel {PANEL_CHANNEL_ID}: {e}")
            return None

    mapping = game_roles(load_roles(path or ROLES_PATH), guild.id)
    roles, missing = resolve_roles(guild, mapping, _emoji_lookup(client, guild))
    if missing:
        await log(type="warning",
                  message=f"Panel skipped {len(missing)} entr(ies): " + "; ".join(missing))
    if not roles:
        await log(type="error", message="Panel: no usable roles configured, not posting")
        return None

    # The router holds every custom_id and is registered once; the card is what
    # actually renders in the channel.
    # Clicks are routed by on_interaction (handle_component), so there is no
    # view to register; this cache just saves a roles.json read per click.
    setattr(client, "_rolm_panel_roles", roles)
    card = build_shared_card(len(roles))

    state = load_panel_state()
    entry = state.get(str(guild.id), {})
    message = None
    if entry.get("message_id"):
        try:
            message = await channel.fetch_message(int(entry["message_id"]))
        except discord.NotFound:
            message = None              # deleted by hand: repost
        except discord.HTTPException as e:
            await log(type="warning", message=f"Panel: cannot fetch stored message: {e}")

    digest = roles_digest(mapping)
    if (message is not None and not force
            and entry.get("roles_hash") == digest):
        # Nothing changed since the last sync: on_ready fires on every
        # reconnect and a no-op edit would be a wasted API call.
        setattr(client, "_rolm_panel_roles", roles)
        return message

    if message is not None:
        await message.edit(view=card)
        action = "updated"
    else:
        message = await channel.send(view=card)
        action = "posted"

    state[str(guild.id)] = {
        "channel_id": channel.id,
        "message_id": message.id,
        "roles_hash": digest,
        "updated_at": datetime.datetime.now().isoformat(timespec="seconds"),
    }
    save_panel_state(state)
    await log(type="info",
              message=f"Panel {action} in #{getattr(channel, 'name', channel.id)} "
                      f"with {len(roles)} role(s) (message {message.id})")
    return message


async def watch_roles(client, path=None, interval=None):
    """Follow roles.json so dashboard edits land in Discord without a restart."""
    path = path or ROLES_PATH
    interval = interval or WATCH_INTERVAL
    try:
        last = _digest_from_disk(path)
    except (OSError, json.JSONDecodeError):
        last = None

    while True:
        await asyncio.sleep(interval)
        try:
            digest = _digest_from_disk(path)
        except (OSError, json.JSONDecodeError):
            continue                    # torn read mid-write: next tick catches it
        if digest == last:
            continue
        await asyncio.sleep(0.4)        # let a non-atomic writer finish
        try:
            digest = _digest_from_disk(path)
        except (OSError, json.JSONDecodeError):
            continue
        last = digest
        try:
            await refresh_panel(client, path=path)
        except Exception as e:          # never let the watcher die
            await log(type="error", message=f"Panel refresh failed: {e}")


async def ensure_panel(client, path=None):
    """Startup hook: learn the app emoji, then post or update the message."""
    try:
        await load_application_emoji(client)
        return await refresh_panel(client, path=path)
    except Exception as e:
        await log(type="error", message=f"Panel setup failed: {e}")
        return None


# ---------------------------------------------------------------------------
# Push endpoint: the dashboard tells the bot when roles.json changed
# ---------------------------------------------------------------------------
PUSH_HOST = os.getenv("PANEL_PUSH_HOST", "127.0.0.1")
PUSH_PORT = int(os.getenv("PANEL_PUSH_PORT", "8099"))
PUSH_TOKEN = os.getenv("PANEL_PUSH_TOKEN", "")


async def _handle_panel_refresh(request):
    """POST /panel/refresh - rebuild the message from roles.json right now.

    The dashboard calls this immediately after writing the file, so a role
    added in the web UI appears in Discord in well under a second instead of
    waiting for the watcher's next tick.
    """
    import hmac

    from aiohttp import web

    if PUSH_TOKEN:
        sent = request.headers.get("X-Rolm-Token", "")
        if not hmac.compare_digest(sent, PUSH_TOKEN):
            return web.json_response({"ok": False, "error": "bad token"}, status=403)
    try:
        message = await refresh_panel(request.app["client"])
    except Exception as e:
        await log(type="error", message=f"Panel push failed: {e}")
        return web.json_response({"ok": False, "error": str(e)}, status=500)
    if message is None:
        return web.json_response({"ok": False, "error": "panel not available"}, status=503)
    return web.json_response({"ok": True, "message_id": str(message.id)})


async def _handle_health(request):
    from aiohttp import web
    return web.json_response({"ok": True})


async def start_push_server(client, host=None, port=None):
    """Listen for dashboard pushes. Localhost by default: no public surface."""
    try:
        from aiohttp import web
    except ImportError:
        await log(type="warning",
                  message="aiohttp missing: dashboard pushes disabled, watcher only")
        return None

    host = host or PUSH_HOST
    port = port or PUSH_PORT
    app = web.Application()
    app["client"] = client
    app.router.add_post("/panel/refresh", _handle_panel_refresh)
    app.router.add_get("/health", _handle_health)

    runner = web.AppRunner(app)
    await runner.setup()
    try:
        site = web.TCPSite(runner, host, port)
        await site.start()
    except OSError as e:
        await log(type="error",
                  message=f"Panel push server could not bind {host}:{port}: {e}")
        return None
    await log(type="info", message=f"Panel push server listening on {host}:{port}")
    return runner


async def send_personal_panel(interaction: discord.Interaction, path=None):
    """`/roles`: the caller's own panel with live state."""
    guild = interaction.guild
    if guild is None or not _is_guild_member(interaction.user):
        await interaction.response.send_message(
            "Run this inside the server.", ephemeral=True)
        return
    # Read roles.json fresh: the dashboard may have added a role seconds ago.
    mapping = game_roles(load_roles(path or ROLES_PATH), guild.id)
    roles, _missing = resolve_roles(guild, mapping,
                                    _emoji_lookup(interaction.client, guild))
    if not roles:
        await interaction.response.send_message(
            "No gaming roles are configured yet.", ephemeral=True)
        return
    setattr(interaction.client, "_rolm_panel_roles", roles)
    await show_personal_panel_for(interaction)
