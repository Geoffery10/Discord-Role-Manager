"""Canonical helpers for reading roles.json.

roles.json maps a guild id to ``{emoji_key: role_id}``. The emoji key is the
same string Discord uses for a reaction:

    ":name:id"      a custom static emoji
    "a:name:id"     a custom animated emoji
    ":name:"        a unicode emoji, no id

That is why the role panel can reuse the key directly for button emoji.

The dashboard is the primary writer of this file (dashboard/main.py), from a
different process, so nothing here caches it: every call re-reads from disk and
the caller decides whether the content actually changed.
"""

import json

# The three pronoun reactions on the pronouns message. They are deliberately
# excluded from the gaming panel: pronouns keep using reactions, and Discord's
# own onboarding takes over for them eventually.
PRONOUN_KEYS = frozenset({
    ":trap:763101905244389376",
    ":confused_anime:557426389180088340",
    ":drink_anime:557426135001202708",
})

# Unicode reactions are stored by Discord's shortname with no id, so the glyph
# has to be recovered by hand. Only what roles.json actually uses today.
UNICODE_ALIASES = {
    "video_game": "\U0001F3AE",
    # Roles whose icon is not available as an emoji fall back to a unicode
    # stand-in, stored as the shortname the dashboard would write.
    "ninja": "\U0001F977",
    "water_wave": "\U0001F30A",
    "regional_indicator_o": "\U0001F1F4",
}

DEFAULT_GUILD_ID = "254779349352448001"


def load_roles(path="roles.json"):
    """Load roles.json, upgrading the old flat ``{emoji: role_id}`` format."""
    with open(path, "r") as f:
        data = json.load(f)
    # Support old flat format {emoji: role_id} and new guild-scoped {guild_id: {emoji: role_id}}
    if data and not any(isinstance(v, dict) for v in data.values()):
        return {DEFAULT_GUILD_ID: data}
    return data


def flatten_roles(roles_dict):
    """Collapse every guild's mapping into one ``{emoji_key: role_id}`` dict."""
    flat = {}
    for guild_id, mapping in roles_dict.items():
        for emoji, role_id in mapping.items():
            flat[emoji] = int(role_id) if isinstance(role_id, str) else role_id
    return flat


def guild_roles(roles_dict, guild_id):
    """Return one guild's ``{emoji_key: role_id}`` map, ids as ints."""
    mapping = roles_dict.get(str(guild_id), {})
    return {k: int(v) if isinstance(v, str) else v for k, v in mapping.items()}


def game_roles(roles_dict, guild_id):
    """Gaming/other role map for a guild, pronouns removed, file order kept."""
    return {
        k: v for k, v in guild_roles(roles_dict, guild_id).items()
        if k not in PRONOUN_KEYS
    }


def parse_emoji_key(key):
    """Turn a roles.json emoji key into something a button accepts.

    Returns a PartialEmoji for custom emoji, a unicode character for unicode
    ones, or None when the key cannot be resolved (the button still works,
    it just has no icon).
    """
    import discord

    animated = key.startswith("a:")
    parts = key.split(":")
    if len(parts) == 3 and parts[-1].isdigit():
        return discord.PartialEmoji(
            name=parts[-2], id=int(parts[-1]), animated=animated
        )
    name = parts[-2] if len(parts) == 3 else key.strip(":")
    return UNICODE_ALIASES.get(name)


def short_label(name, limit=40):
    """Button label: Discord rejects >80 chars, and the client elides anyway."""
    name = str(name).strip() or "Role"
    if len(name) <= limit:
        return name
    return name[: limit - 1] + "\u2026"
