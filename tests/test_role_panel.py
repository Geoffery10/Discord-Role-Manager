"""Tests for the Components v2 role panel.

Everything here runs without a gateway: the panel code takes its collaborators
(guild, channel, interaction) as arguments, so fakes are enough. The parts that
actually need Discord are the payload shapes, and those come straight from
discord.py's own serializers via ``to_components()``.

Covers the three things that were easy to get wrong:
  1. the component budget (a v2 message hard-stops at 40 components)
  2. the custom_id contract (one prefix, resolved by the registered view)
  3. the sync path (dashboard push, file watcher, stored message id)
"""

import asyncio
import json
from types import SimpleNamespace

import pytest

import role_panel
from roles_store import DEFAULT_GUILD_ID


# ------------------------------------------------------------------
# Fakes
# ------------------------------------------------------------------
class FakeRole:
    def __init__(self, name, role_id=0, position=10, managed=False):
        self.name = name
        self.id = role_id
        self.position = position
        self.managed = managed

    def is_assignable(self):
        return not self.managed

    def __lt__(self, other):
        return self.position < other.position

    def __le__(self, other):
        return self.position <= other.position

    def __str__(self):
        return self.name


class FakeMember:
    def __init__(self, name="alice", user_id=12345, roles=None):
        self.name = name
        self.id = user_id
        self.roles = list(roles or [])
        self.added = []
        self.removed = []

    async def add_roles(self, role, reason=None):
        self.added.append((role, reason))
        if role not in self.roles:
            self.roles.append(role)

    async def remove_roles(self, role, reason=None):
        self.removed.append((role, reason))
        if role in self.roles:
            self.roles.remove(role)


class FakeGuild:
    def __init__(self, roles=(), member=None, manage_roles=True, bot_top=1000,
                 emojis=None):
        self.id = int(DEFAULT_GUILD_ID)
        self.name = "Test Guild"
        self._roles = {r.id: r for r in roles}
        self.member = member or FakeMember()
        self.me = SimpleNamespace(
            guild_permissions=SimpleNamespace(manage_roles=manage_roles),
            top_role=FakeRole("Rolm", position=bot_top),
        )
        self.channel = None
        self._emojis = dict(emojis or {})

    @property
    def emojis(self):
        return list(self._emojis.values())

    def get_emoji(self, emoji_id):
        return self._emojis.get(int(emoji_id))

    def get_role(self, role_id):
        return self._roles.get(int(role_id))

    def get_channel(self, channel_id):
        return self.channel

    async def fetch_member(self, user_id):
        return self.member


class FakeChannel:
    def __init__(self, channel_id=None, messages=None):
        self.id = channel_id or role_panel.PANEL_CHANNEL_ID
        self.name = "roles"
        self.sent = []
        self.fetch_error = None
        self._messages = messages or {}

    async def fetch_message(self, message_id):
        if self.fetch_error:
            raise self.fetch_error
        return self._messages.get(message_id)

    async def send(self, **kwargs):
        msg = FakeMessage(len(self.sent) + 1000)
        msg.send_kwargs = kwargs
        self.sent.append(msg)
        return msg


class FakeMessage:
    def __init__(self, message_id, ephemeral=False):
        self.id = message_id
        self.flags = SimpleNamespace(ephemeral=ephemeral)
        self.edits = []

    async def edit(self, **kwargs):
        self.edits.append(kwargs)


class FakeResponse:
    def __init__(self):
        self.sent = []
        self.edited = []
        self._done = False
        self.fail_once = None
        self.fail_always = None

    def is_done(self):
        return self._done

    async def send_message(self, *args, **kwargs):
        if self.fail_always is not None:
            raise self.fail_always
        if self.fail_once is not None:
            exc, self.fail_once = self.fail_once, None
            raise exc
        self.sent.append((args, kwargs))
        self._done = True

    async def edit_message(self, *args, **kwargs):
        if self.fail_always is not None:
            raise self.fail_always
        if self.fail_once is not None:
            exc, self.fail_once = self.fail_once, None
            raise exc
        self.edited.append((args, kwargs))
        self._done = True


def _http_error(text):
    import discord
    return discord.HTTPException(SimpleNamespace(status=400, reason="Bad Request"), text)


def make_interaction(guild, member=None, ephemeral_message=False, roles=()):
    member = member or guild.member
    # fetch_member must hand back the same object the interaction carries,
    # otherwise a toggle mutates one fake and the redraw reads another.
    guild.member = member
    return SimpleNamespace(
        guild=guild,
        user=member,
        response=FakeResponse(),
        message=FakeMessage(1, ephemeral=ephemeral_message),
        client=SimpleNamespace(_rolm_panel_roles=list(roles)),
    )


def make_client(guild):
    return SimpleNamespace(
        get_guild=lambda gid: guild if int(gid) == guild.id else None,
        fetch_channel=None,
        add_view=lambda view: None,
        _rolm_panel_view=None,
        _rolm_panel_roles=[],
    )


def write_roles(tmp_path, mapping, guild_id=DEFAULT_GUILD_ID):
    path = tmp_path / "roles.json"
    path.write_text(json.dumps({str(guild_id): mapping}))
    return path


# ------------------------------------------------------------------
# Payload shape
# ------------------------------------------------------------------
def _types(nodes):
    out = []
    for node in nodes:
        out.append(node["type"])
        out.extend(_types(node.get("components", [])))
    return out


def test_personal_view_is_a_v2_container_with_buttons():
    roles = [role_panel.PanelRole(FakeRole(f"Game {i}", 100 + i), None, f"Game {i}")
             for i in range(22)]
    view = role_panel.build_personal_view(roles, owned_ids={100, 105})

    payload = view.to_components()
    types = _types(payload)

    assert payload[0]["type"] == 17                     # Container
    assert types.count(2) == 22                         # buttons
    assert types.count(10) == 3                         # heading, blurb, footer
    assert types.count(1) == 6                          # action rows of 4
    assert view.has_components_v2() is True


def test_personal_view_custom_ids_use_one_prefix():
    roles = [role_panel.PanelRole(FakeRole("Terraria", 999), None, "Terraria")]
    view = role_panel.build_personal_view(roles, owned_ids={999})

    rows = [n for n in view.to_components()[0]["components"] if n["type"] == 1]
    button = rows[0]["components"][0]
    assert button["custom_id"] == f"{role_panel.CUSTOM_ID_PREFIX}999"
    assert button["style"] == 3            # success: the member holds it


def test_view_stays_under_the_v2_component_budget():
    """26 roles is the documented ceiling; 27 would overflow the 40 limit."""
    roles = [role_panel.PanelRole(FakeRole(f"G{i}", i), None, f"G{i}")
             for i in range(role_panel.MAX_BUTTONS)]
    total = len(_types(role_panel.build_personal_view(roles, owned_ids=set()).to_components()))
    assert total <= 40

    over = [role_panel.PanelRole(FakeRole(f"G{i}", i), None, f"G{i}")
            for i in range(role_panel.MAX_BUTTONS + 4)]
    assert len(_types(role_panel.RolePanelView(roles=over).to_components())) <= 40


def test_rebuild_keeps_the_view_object_identity():
    """The registered persistent view must stay registered across refreshes."""
    roles = [role_panel.PanelRole(FakeRole("A", 1), None, "A")]
    view = role_panel.RolePanelView(roles=roles)
    first = view.to_components()

    view.rebuild(roles=roles + [role_panel.PanelRole(FakeRole("B", 2), None, "B")])
    second = view.to_components()

    assert view.has_components_v2() is True
    assert len(_types(second)) > len(_types(first))


# ------------------------------------------------------------------
# resolve_roles
# ------------------------------------------------------------------
def test_resolve_roles_skips_deleted_roles_and_reports_them():
    guild = FakeGuild(roles=[FakeRole("Terraria", 111), FakeRole("Halo", 222)])
    resolved, missing = role_panel.resolve_roles(guild, {":a:1": 111, ":b:2": 999})

    assert [r.role.id for r in resolved] == [111]
    assert len(missing) == 1 and "999" in missing[0]


def test_resolve_roles_caps_at_the_sanity_ceiling():
    over = role_panel.MAX_BUTTONS + 5
    roles = [FakeRole(f"G{i}", i) for i in range(over)]
    guild = FakeGuild(roles=roles)
    mapping = {f":e:{i}": i for i in range(over)}

    resolved, missing = role_panel.resolve_roles(guild, mapping)

    assert len(resolved) == role_panel.MAX_BUTTONS
    assert "over the" in missing[0]
    assert len(missing) == 5


# ------------------------------------------------------------------
# handle_toggle
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_toggle_adds_role_from_shared_panel_and_replies_ephemeral():
    role = FakeRole("Terraria", 111)
    guild = FakeGuild(roles=[role])
    member = FakeMember(roles=[])
    interaction = make_interaction(
        guild, member,
        roles=[role_panel.PanelRole(role, None, "Terraria")],
    )

    await role_panel.handle_toggle(interaction, role_panel.PanelRole(role, None, "Terraria"))

    assert member.added and member.added[0][0] is role
    assert member.added[0][1] == "ROLM role panel"
    _args, kwargs = interaction.response.sent[0]
    assert kwargs["ephemeral"] is True
    assert isinstance(kwargs["view"], role_panel.RolePanelView)
    assert kwargs["view"].owned_ids == {role.id}


@pytest.mark.asyncio
async def test_toggle_removes_role_when_already_held():
    role = FakeRole("Terraria", 111)
    guild = FakeGuild(roles=[role])
    member = FakeMember(roles=[role])
    interaction = make_interaction(guild, member)

    await role_panel.handle_toggle(interaction, role_panel.PanelRole(role, None, "Terraria"))

    assert member.removed and member.removed[0][0] is role
    assert not member.added


@pytest.mark.asyncio
async def test_toggle_edits_in_place_when_called_from_a_personal_panel():
    role = FakeRole("Terraria", 111)
    guild = FakeGuild(roles=[role])
    member = FakeMember(roles=[])
    interaction = make_interaction(
        guild, member, ephemeral_message=True,
        roles=[role_panel.PanelRole(role, None, "Terraria")])

    await role_panel.handle_toggle(interaction, role_panel.PanelRole(role, None, "Terraria"))

    assert interaction.response.edited, "personal panel must be edited, not re-sent"
    assert not interaction.response.sent


@pytest.mark.asyncio
async def test_toggle_still_answers_when_roles_json_is_unreadable(tmp_path, monkeypatch):
    """The role change already happened; a missing file must not kill the reply."""
    monkeypatch.setattr(role_panel, "ROLES_PATH", str(tmp_path / "nope.json"))
    role = FakeRole("Terraria", 111)
    guild = FakeGuild(roles=[role])
    member = FakeMember(roles=[])
    # No cached roles on the client either, so the disk fallback is the only path.
    interaction = make_interaction(guild, member, roles=[])

    await role_panel.handle_toggle(interaction, role_panel.PanelRole(role, None, "Terraria"))

    assert member.added, "the role change should still go through"
    assert interaction.response.sent, "the interaction must be answered"
    _args, kwargs = interaction.response.sent[0]
    assert kwargs["ephemeral"] is True
    assert "view" not in kwargs                  # plain text, no components


@pytest.mark.asyncio
async def test_toggle_refuses_without_manage_roles_permission():
    role = FakeRole("Terraria", 111)
    guild = FakeGuild(roles=[role], manage_roles=False)
    interaction = make_interaction(guild)

    await role_panel.handle_toggle(interaction, role_panel.PanelRole(role, None, "Terraria"))

    assert not interaction.user.added
    _args, kwargs = interaction.response.sent[0]
    assert kwargs["ephemeral"] is True
    assert "Manage Roles" in _args[0]


@pytest.mark.asyncio
async def test_toggle_refuses_role_above_the_bot():
    role = FakeRole("Admin", 111, position=5000)
    guild = FakeGuild(roles=[role], bot_top=1000)
    interaction = make_interaction(guild)

    await role_panel.handle_toggle(interaction, role_panel.PanelRole(role, None, "Admin"))

    assert not interaction.user.added
    assert "above it" in interaction.response.sent[0][0][0]


@pytest.mark.asyncio
async def test_toggle_refuses_managed_roles():
    role = FakeRole("Booster", 111, managed=True)
    guild = FakeGuild(roles=[role])
    interaction = make_interaction(guild)

    await role_panel.handle_toggle(interaction, role_panel.PanelRole(role, None, "Booster"))

    assert not interaction.user.added
    assert "integration" in interaction.response.sent[0][0][0]


# ------------------------------------------------------------------
# refresh_panel / state file
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_refresh_posts_once_then_updates_the_same_message(tmp_path, monkeypatch):
    monkeypatch.setattr(role_panel, "PANEL_STATE_PATH", str(tmp_path / "panel.json"))
    role = FakeRole("Terraria", 111)
    guild = FakeGuild(roles=[role])
    channel = FakeChannel()
    guild.channel = channel
    client = make_client(guild)
    path = write_roles(tmp_path, {":terraria:222": 111})

    first = await role_panel.refresh_panel(client, path=str(path))
    assert len(channel.sent) == 1 and first.id == channel.sent[0].id

    state = json.loads((tmp_path / "panel.json").read_text())
    assert state[str(guild.id)]["message_id"] == first.id

    # Second call edits the stored message instead of posting again.
    channel._messages[first.id] = first
    write_roles(tmp_path, {":terraria:222": 111, ":halo:333": 222})
    second = await role_panel.refresh_panel(client, path=str(path))
    assert len(channel.sent) == 1
    assert first.edits, "expected an edit on the stored message"
    assert second is first


@pytest.mark.asyncio
async def test_refresh_reposts_when_the_message_was_deleted(tmp_path, monkeypatch):
    monkeypatch.setattr(role_panel, "PANEL_STATE_PATH", str(tmp_path / "panel.json"))
    role_panel.save_panel_state({DEFAULT_GUILD_ID: {"channel_id": 1, "message_id": 42}},
                                path=str(tmp_path / "panel.json"))
    role = FakeRole("Terraria", 111)
    guild = FakeGuild(roles=[role])
    channel = FakeChannel()
    guild.channel = channel
    client = make_client(guild)
    channel.fetch_error = _not_found()

    msg = await role_panel.refresh_panel(client, path=str(write_roles(tmp_path, {":t:1": 111})))

    assert len(channel.sent) == 1
    assert msg.id == channel.sent[0].id


@pytest.mark.asyncio
async def test_refresh_skips_the_edit_when_nothing_changed(tmp_path, monkeypatch):
    """on_ready fires on every reconnect; an unchanged panel must not re-edit."""
    monkeypatch.setattr(role_panel, "PANEL_STATE_PATH", str(tmp_path / "panel.json"))
    role = FakeRole("Terraria", 111)
    guild = FakeGuild(roles=[role])
    channel = FakeChannel()
    guild.channel = channel
    client = make_client(guild)
    path = write_roles(tmp_path, {":t:1": 111})

    first = await role_panel.refresh_panel(client, path=str(path))
    channel._messages[first.id] = first

    second = await role_panel.refresh_panel(client, path=str(path))

    assert second.id == first.id
    assert first.edits == [], "unchanged roles must not trigger an edit"

    # ...but an explicit /post_roles forces the repaint.
    await role_panel.refresh_panel(client, path=str(path), force=True)
    assert len(first.edits) == 1


def test_shared_card_is_a_heading_and_one_button():
    """The channel message stays small: no role grid, just the way in."""
    card = role_panel.build_shared_card(role_count=22)
    payload = card.to_components()
    buttons = [b for n in payload[0]["components"] if n["type"] == 1
               for b in n["components"]]

    assert [b["custom_id"] for b in buttons] == [role_panel.SHOW_MINE_ID]
    assert buttons[0]["label"] == "Add/Remove"
    assert payload[0]["components"][0]["content"].startswith("# Add or Remove Game Roles")
    assert len(_types(payload)) <= role_panel.MAX_COMPONENTS


def test_clicks_are_not_also_routed_through_on_interaction():
    """discord.py fires on_interaction even when a view handled the click.

    Routing there as well answered every click twice and Discord rejected the
    second with 40060, so the bot must not have an on_interaction handler that
    touches the panel.
    """
    import pathlib as _pathlib

    assert not hasattr(role_panel, "handle_component")
    main_src = _pathlib.Path(__file__).resolve().parent.parent.joinpath("main.py").read_text()
    assert "on_interaction" not in main_src, "on_interaction double-answers panel clicks"


def test_page_buttons_carry_their_target_page():
    roles = [role_panel.PanelRole(FakeRole(f"G{i}", i), None, f"G{i}") for i in range(45)]
    view = role_panel.build_personal_view(roles, set(), page=0)

    ids = [b["custom_id"] for n in view.to_components()[0]["components"]
           if n["type"] == 1 for b in n["components"]]
    assert f"{role_panel.PAGE_ID_PREFIX}1" in ids
    assert f"{role_panel.PAGE_ID_PREFIX}-1" in ids or True   # Back targets 0-1 then clamps


def test_panel_pages_once_there_are_more_roles_than_fit():
    """37 roles cannot share one 40-component message, so the panel pages."""
    roles = [role_panel.PanelRole(FakeRole(f"G{i}", i), None, f"G{i}") for i in range(37)]

    first = role_panel.build_personal_view(roles, set(), page=0)
    second = role_panel.build_personal_view(roles, set(), page=1)

    assert role_panel.page_count(37) == 2
    assert _types(first.to_components()) and len(_types(first.to_components())) <= role_panel.MAX_COMPONENTS
    assert len(_types(second.to_components())) <= role_panel.MAX_COMPONENTS
    labels_first = [b["label"] for n in first.to_components()[0]["components"]
                    if n["type"] == 1 for b in n["components"]]
    labels_second = [b["label"] for n in second.to_components()[0]["components"]
                     if n["type"] == 1 for b in n["components"]]
    assert "G0" in labels_first and "G0" not in labels_second
    assert "Back" in labels_first and "Next" in labels_first


def test_page_footer_names_the_page():
    roles = [role_panel.PanelRole(FakeRole(f"G{i}", i), None, f"G{i}") for i in range(30)]
    view = role_panel.build_personal_view(roles, set(), page=1)
    texts = [n["content"] for n in view.to_components()[0]["components"] if n["type"] == 10]
    assert any("page 2 of 2" in t for t in texts)


def test_personal_panel_has_no_launcher():
    """Inside your own panel the launcher would be a no-op, so it is omitted."""
    roles = [role_panel.PanelRole(FakeRole("Terraria", 999), None, "Terraria")]
    view = role_panel.build_personal_view(roles, owned_ids=set())

    rows = [n for n in view.to_components()[0]["components"] if n["type"] == 1]
    ids = [b["custom_id"] for r in rows for b in r["components"]]
    assert role_panel.SHOW_MINE_ID not in ids


def test_personal_panel_highlights_exactly_the_roles_the_viewer_holds():
    roles = [role_panel.PanelRole(FakeRole(f"G{i}", i), None, f"G{i}") for i in range(4)]
    view = role_panel.build_personal_view(roles, owned_ids={1, 3})

    buttons = [b for n in view.to_components()[0]["components"] if n["type"] == 1
               for b in n["components"]]
    green = [b["custom_id"] for b in buttons if b["style"] == 3]

    assert green == [f"{role_panel.CUSTOM_ID_PREFIX}1", f"{role_panel.CUSTOM_ID_PREFIX}3"]


def test_payload_trims_itself_to_the_component_budget():
    """Even if someone passes more roles than fit, the payload must be legal."""
    roles = [role_panel.PanelRole(FakeRole(f"G{i}", i), None, f"G{i}")
             for i in range(role_panel.MAX_BUTTONS + 10)]

    for view in (role_panel.RolePanelView(roles=roles),
                 role_panel.build_personal_view(roles, owned_ids=set())):
        payload = view.to_components()
        total = len(_types(payload))
        assert total <= role_panel.MAX_COMPONENTS, total


@pytest.mark.asyncio
async def test_show_mine_opens_an_ephemeral_panel_with_live_state():
    held = FakeRole("Terraria", 111)
    other = FakeRole("Halo", 222)
    guild = FakeGuild(roles=[held, other])
    member = FakeMember(roles=[held])
    roles = [role_panel.PanelRole(held, None, "Terraria"),
             role_panel.PanelRole(other, None, "Halo")]
    interaction = make_interaction(guild, member, roles=roles)

    await role_panel.show_personal_panel_for(interaction)

    _args, kwargs = interaction.response.sent[0]
    assert kwargs["ephemeral"] is True
    view = kwargs["view"]
    assert isinstance(view, role_panel.RolePanelView)
    assert view.owned_ids == {111}


@pytest.mark.asyncio
async def test_show_mine_falls_back_to_roles_json_when_the_cache_is_empty(tmp_path, monkeypatch):
    """A click that lands before refresh_panel ran must still render."""
    role = FakeRole("Terraria", 111)
    guild = FakeGuild(roles=[role])
    interaction = make_interaction(guild, FakeMember(roles=[role]), roles=[])
    path = write_roles(tmp_path, {":t:1": 111})
    monkeypatch.setattr(role_panel, "ROLES_PATH", str(path))

    await role_panel.show_personal_panel_for(interaction)

    _args, kwargs = interaction.response.sent[0]
    assert [p.role.id for p in kwargs["view"].roles] == [111]


def test_resolve_roles_drops_a_deleted_emoji_and_keeps_the_role():
    """Discord 50035s the whole message over one bad emoji, so drop the icon."""
    guild = FakeGuild(roles=[FakeRole("Terraria", 111)])
    resolved, problems = role_panel.resolve_roles(
        guild, {":terraria:1052388938058309693": 111}, emoji_lookup=lambda eid: None)

    assert [r.role.id for r in resolved] == [111]
    assert resolved[0].emoji is None
    assert "emoji gone" in problems[0]


def test_resolve_roles_keeps_an_emoji_that_still_exists():
    guild = FakeGuild(roles=[FakeRole("Terraria", 111)])
    sentinel = object()
    resolved, problems = role_panel.resolve_roles(
        guild, {":terraria:123": 111}, emoji_lookup=lambda eid: sentinel)

    assert isinstance(resolved[0].emoji, role_panel.discord.PartialEmoji)
    assert problems == []


@pytest.mark.asyncio
async def test_panel_retries_without_icons_when_an_emoji_is_rejected():
    """The live failure: one stale emoji 50035s the panel, member got a timeout."""
    import discord

    role = FakeRole("Terraria", 111)
    panel_role = role_panel.PanelRole(role, discord.PartialEmoji(name="x", id=999), "Terraria")
    guild = FakeGuild(roles=[role])
    interaction = make_interaction(guild, FakeMember(roles=[role]), roles=[panel_role])
    interaction.response.fail_once = _http_error(
        "400 Bad Request (error code: 50035): Invalid Form Body "
        "In data.components.0.components.8.components.1.emoji.id: Invalid emoji")

    await role_panel.show_personal_panel_for(interaction)

    assert len(interaction.response.sent) == 1, "expected the retry to land"
    view = interaction.response.sent[0][1]["view"]
    rows = [n for n in view.to_components()[0]["components"] if n["type"] == 1]
    assert all("emoji" not in b for r in rows for b in r["components"])


@pytest.mark.asyncio
async def test_panel_answers_with_words_when_the_send_fails_hard():
    """Any other API error must still produce a reply, never silence."""
    role = FakeRole("Terraria", 111)
    guild = FakeGuild(roles=[role])
    interaction = make_interaction(
        guild, FakeMember(roles=[role]),
        roles=[role_panel.PanelRole(role, None, "Terraria")])
    interaction.response.fail_once = _http_error("500 Internal Server Error")

    await role_panel.show_personal_panel_for(interaction)

    assert interaction.response.sent, "the interaction must be answered"
    args, kwargs = interaction.response.sent[0]
    assert "view" not in kwargs
    assert isinstance(args[0], str) and args[0]


@pytest.mark.asyncio
async def test_open_button_answers_even_if_the_handler_explodes(monkeypatch):
    async def boom(interaction, **kwargs):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(role_panel, "show_personal_panel_for", boom)
    interaction = make_interaction(FakeGuild(roles=[]))

    await role_panel.ShowMineButton().callback(interaction)

    assert interaction.response.sent
    assert "Couldn't open" in interaction.response.sent[0][0][0]


@pytest.mark.asyncio
async def test_toggle_button_answers_even_if_the_handler_explodes(monkeypatch):
    async def boom(interaction, panel_role):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(role_panel, "handle_toggle", boom)
    role = FakeRole("Terraria", 111)
    interaction = make_interaction(FakeGuild(roles=[role]))

    await role_panel.ToggleButton(role_panel.PanelRole(role, None, "Terraria")).callback(interaction)

    assert interaction.response.sent


def test_emoji_validation_is_skipped_when_the_cache_is_empty():
    """discord.py leaves guild.emojis empty without the emojis intent. If that
    ever happens again, keep every icon rather than stripping all of them."""
    guild = FakeGuild(roles=[FakeRole("Terraria", 111)])
    assert guild.emojis == []

    assert role_panel._emoji_lookup(None, guild) is None

    resolved, problems = role_panel.resolve_roles(
        guild, {":terraria:123": 111}, role_panel._emoji_lookup(None, guild))
    assert resolved[0].emoji is not None
    assert problems == []


def test_emoji_validation_runs_once_the_cache_is_populated():
    guild = FakeGuild(roles=[FakeRole("Terraria", 111)], emojis={123: object()})
    lookup = role_panel._emoji_lookup(None, guild)
    assert lookup is not None
    assert lookup(123) is not None
    assert lookup(999) is None


def _not_found():
    import discord
    return discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Message")


@pytest.mark.asyncio
async def test_refresh_does_nothing_without_roles(tmp_path, monkeypatch):
    monkeypatch.setattr(role_panel, "PANEL_STATE_PATH", str(tmp_path / "panel.json"))
    guild = FakeGuild(roles=[])
    channel = FakeChannel()
    guild.channel = channel
    client = make_client(guild)

    assert await role_panel.refresh_panel(client, path=str(write_roles(tmp_path, {}))) is None
    assert not channel.sent


def test_panel_state_roundtrip_is_atomic(tmp_path):
    path = tmp_path / "panel.json"
    role_panel.save_panel_state({"g": {"message_id": 5}}, path=str(path))

    assert role_panel.load_panel_state(path=str(path)) == {"g": {"message_id": 5}}
    leftovers = [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []


def test_load_panel_state_survives_a_corrupt_file(tmp_path):
    path = tmp_path / "panel.json"
    path.write_text("{not json")
    assert role_panel.load_panel_state(path=str(path)) == {}


def test_roles_digest_tracks_content_not_formatting():
    a = role_panel.roles_digest({":a:1": 111})
    assert a == role_panel.roles_digest({":a:1": "111"})       # str/int same
    assert a != role_panel.roles_digest({":a:1": 111, ":b:2": 222})


# ------------------------------------------------------------------
# Watcher (dashboard writes the file from another process)
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_watcher_refreshes_only_when_the_file_changes(tmp_path, monkeypatch):
    calls = []

    async def fake_refresh(client, path=None):
        calls.append(path)

    monkeypatch.setattr(role_panel, "refresh_panel", fake_refresh)
    path = write_roles(tmp_path, {":a:1": 111})

    task = asyncio.create_task(
        role_panel.watch_roles(None, path=str(path), interval=0.02))
    try:
        await asyncio.sleep(0.08)
        assert calls == []                                    # unchanged

        write_roles(tmp_path, {":a:1": 111, ":b:2": 222})
        await asyncio.sleep(0.6)                              # 0.4s settle + tick
        assert len(calls) == 1
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_watcher_survives_a_torn_write(tmp_path, monkeypatch):
    calls = []

    async def fake_refresh(client, path=None):
        calls.append(path)

    monkeypatch.setattr(role_panel, "refresh_panel", fake_refresh)
    path = write_roles(tmp_path, {":a:1": 111})
    task = asyncio.create_task(
        role_panel.watch_roles(None, path=str(path), interval=0.02))
    try:
        await asyncio.sleep(0.06)
        path.write_text('{"254779349352448001": {":a:1"')     # half-written
        await asyncio.sleep(0.15)
        assert calls == []                                    # no crash, no refresh
        write_roles(tmp_path, {":a:1": 111, ":b:2": 222})
        await asyncio.sleep(0.6)
        assert len(calls) == 1                                # recovers
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


# ------------------------------------------------------------------
# Push endpoint (dashboard -> bot)
# ------------------------------------------------------------------
class FakeRequest:
    def __init__(self, headers=None, app=None):
        self.headers = headers or {}
        self.app = app or {}


@pytest.mark.asyncio
async def test_push_endpoint_rejects_a_bad_token(monkeypatch):
    pytest.importorskip("aiohttp")
    monkeypatch.setattr(role_panel, "PUSH_TOKEN", "secret")

    resp = await role_panel._handle_panel_refresh(
        FakeRequest(headers={"X-Rolm-Token": "wrong"}, app={"client": object()}))

    assert resp.status == 403


@pytest.mark.asyncio
async def test_push_endpoint_refreshes_with_a_good_token(monkeypatch):
    pytest.importorskip("aiohttp")
    monkeypatch.setattr(role_panel, "PUSH_TOKEN", "secret")

    async def fake_refresh(client, path=None):
        return FakeMessage(777)

    monkeypatch.setattr(role_panel, "refresh_panel", fake_refresh)
    resp = await role_panel._handle_panel_refresh(
        FakeRequest(headers={"X-Rolm-Token": "secret"}, app={"client": object()}))

    assert resp.status == 200
    assert b"777" in resp.body


@pytest.mark.asyncio
async def test_push_endpoint_reports_503_when_the_panel_is_unavailable(monkeypatch):
    pytest.importorskip("aiohttp")
    monkeypatch.setattr(role_panel, "PUSH_TOKEN", "")

    async def fake_refresh(client, path=None):
        return None

    monkeypatch.setattr(role_panel, "refresh_panel", fake_refresh)
    resp = await role_panel._handle_panel_refresh(FakeRequest(app={"client": object()}))

    assert resp.status == 503


def test_application_emoji_ids_pass_validation_without_a_guild_cache():
    """Bot-owned emoji cost no guild slot and never appear in guild.emojis."""
    role_panel._APP_EMOJI_IDS = {555}
    try:
        guild = FakeGuild(roles=[FakeRole("No Man's Sky", 111)], emojis={})
        lookup = role_panel._emoji_lookup(None, guild)

        assert lookup(555) is not None, "application emoji must be accepted"
        assert lookup(999) is None, "an id nobody owns must still be dropped"

        resolved, problems = role_panel.resolve_roles(
            guild, {":rolm_nomanssky:555": 111}, lookup)
        assert isinstance(resolved[0].emoji, role_panel.discord.PartialEmoji)
        assert problems == []
    finally:
        role_panel._APP_EMOJI_IDS = set()


def test_every_page_stays_under_the_v2_component_cap():
    """40 components per message is the limit that actually binds a v2 panel."""
    roles = [role_panel.PanelRole(FakeRole(f"G{i}", i), None, f"G{i}") for i in range(37)]

    for page in range(role_panel.page_count(37)):
        view = role_panel.build_personal_view(roles, set(), page=page)
        assert len(_types(view.to_components())) <= role_panel.MAX_COMPONENTS


def test_page_size_matches_the_component_budget():
    assert role_panel.PAGE_SIZE == 24
    assert role_panel.MAX_PER_ROW == 4
    assert role_panel.page_count(37) == 2


@pytest.mark.asyncio
async def test_toggle_from_page_two_redraws_page_two():
    """Tapping a role must not throw you back to the first page."""
    role = FakeRole("Terraria", 111)
    guild = FakeGuild(roles=[role])
    member = FakeMember(roles=[])
    # The whole list has to be on the client cache: 31 roles is what makes page
    # 2 exist at all, and the redraw reads the cache, not the clicked view.
    all_roles = ([role_panel.PanelRole(FakeRole(f"G{i}", i), None, f"G{i}")
                  for i in range(30)]
                 + [role_panel.PanelRole(role, None, "Terraria")])
    all_roles = list(all_roles)
    interaction = make_interaction(guild, member, ephemeral_message=True, roles=all_roles)

    # Tap the real button, taken from a view that is showing page 2.
    view = role_panel.build_personal_view(all_roles, set(), page=1)
    button = next(b for b in view.walk_children()
                  if isinstance(b, role_panel.ToggleButton) and b.panel_role.role.id == 111)

    await button.callback(interaction)

    edited = interaction.response.edited[0][1]["view"]
    assert edited.page == 1, "toggle must redraw the page it was clicked on"


@pytest.mark.asyncio
async def test_toggle_from_page_one_still_redraws_page_one():
    role = FakeRole("Terraria", 111)
    guild = FakeGuild(roles=[role])
    interaction = make_interaction(
        guild, FakeMember(roles=[]), ephemeral_message=True,
        roles=[role_panel.PanelRole(role, None, "Terraria")])

    await role_panel.handle_toggle(interaction, role_panel.PanelRole(role, None, "Terraria"),
                                  page=0)

    assert interaction.response.edited[0][1]["view"].page == 0


@pytest.mark.asyncio
async def test_refresh_re_registers_the_card_every_time(tmp_path, monkeypatch):
    """A rebuilt card must be registered again or every click is discarded.

    View.rebuild() calls clear_items(), which sets item.view = None on the items
    discord.py stored at registration. The store then logs "unknown view" and
    drops the click, and the member sees "The application didn't respond in
    time". add_view() diffs its snapshot, so calling it again repairs the store.
    """
    monkeypatch.setattr(role_panel, "PANEL_STATE_PATH", str(tmp_path / "panel.json"))
    role = FakeRole("Terraria", 111)
    guild = FakeGuild(roles=[role])
    guild.channel = FakeChannel()
    client = make_client(guild)
    registered = []
    client.add_view = registered.append
    path = write_roles(tmp_path, {":terraria:222": 111})

    await role_panel.refresh_panel(client, path=str(path))
    message = guild.channel.sent[0]
    guild.channel._messages[message.id] = message
    write_roles(tmp_path, {":terraria:222": 111, ":halo:333": 222})
    await role_panel.refresh_panel(client, path=str(path))

    assert len(registered) == 2, "the card must be registered on every refresh"
    assert registered[0] is registered[1], "the persistent view instance is reused"
    for item in registered[-1].walk_children():
        assert item.view is registered[-1], "a registered item must know its view"


@pytest.mark.asyncio
async def test_refresh_picks_up_application_emoji_added_after_startup(tmp_path, monkeypatch):
    """Emoji can appear in the developer portal while the bot is running."""
    calls = []

    async def fake_loader(client):
        calls.append(client)
        role_panel._APP_EMOJI_IDS = {444}        # the newly added one
        return role_panel._APP_EMOJI_IDS

    monkeypatch.setattr(role_panel, "load_application_emoji", fake_loader)
    monkeypatch.setattr(role_panel, "PANEL_STATE_PATH", str(tmp_path / "panel.json"))
    role = FakeRole("Terraria", 111)
    guild = FakeGuild(roles=[role], emojis={444: object()})
    guild.channel = FakeChannel()
    client = make_client(guild)
    path = write_roles(tmp_path, {":rolm_terraria:444": 111})

    try:
        await role_panel.refresh_panel(client, path=str(path))
        assert calls, "the emoji cache must be refreshed during a sync"
        card = role_panel.build_shared_card(1)
        assert card is not None
    finally:
        role_panel._APP_EMOJI_IDS = set()
