import os
import sys
import json
import sqlite3
import socket
import subprocess
import hashlib
import asyncio
from pathlib import Path
from datetime import datetime, date
from dotenv import load_dotenv

load_dotenv()

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request as StarletteRequest
import httpx
from dotenv import load_dotenv

# Ensure project root is on path for importing shared modules
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from dashboard.discord_api import refresh_role_cache, get_role_name, get_cached_guild_roles
from users import parse_month_day

# --- Env Config ---
load_dotenv(PROJECT_ROOT / ".env")

OAUTH2_ENABLED = os.getenv("OAUTH2", "false").lower() == "true"
AUTH_CLIENT_ID = os.getenv("AUTHENTIK_CLIENT_ID")
AUTH_CLIENT_SECRET = os.getenv("AUTHENTIK_CLIENT_SECRET")
AUTH_ISSUER = os.getenv("AUTHENTIK_ISSUER", "").rstrip("/")
AUTH_REDIRECT_URI = os.getenv("AUTHENTIK_REDIRECT_URI")
AUTH_USERINFO_URL = os.getenv("AUTHENTIK_USER_INFO_ENDPOINT")

app = FastAPI(title="Rolm Dashboard")

# Session middleware for auth
app.add_middleware(SessionMiddleware, secret_key=os.getenv("TOKEN", "fallback-secret-key"))

# Static + templates
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")

DB_PATH = PROJECT_ROOT / "discord.db"
ROLES_PATH = PROJECT_ROOT / "roles.json"
BIRTHDAY_PATH = PROJECT_ROOT / "birthday.json"
LOG_PATH = PROJECT_ROOT / "rolm.log"
PANEL_STATE_PATH = PROJECT_ROOT / "panel.json"

# The bot listens on localhost for "roles.json changed, rebuild the panel".
PANEL_PUSH_URL = os.getenv("PANEL_PUSH_URL", "http://127.0.0.1:8099/panel/refresh")
PANEL_PUSH_TOKEN = os.getenv("PANEL_PUSH_TOKEN", "")


async def notify_panel_refresh() -> bool:
    """Ask the bot to rebuild its role panel right now.

    Best effort by design: if the bot is down, its roles.json watcher picks the
    change up on the next tick, so a failed push is a delayed update, not a
    lost one.
    """
    if os.getenv("PANEL_PUSH_DISABLED", "").lower() == "true":
        return False
    headers = {"X-Rolm-Token": PANEL_PUSH_TOKEN} if PANEL_PUSH_TOKEN else {}
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.post(PANEL_PUSH_URL, headers=headers)
        if resp.status_code == 200:
            return True
        sys.stderr.write(f"[panel] push rejected: {resp.status_code} {resp.text[:200]}\n")
    except Exception as e:
        sys.stderr.write(f"[panel] push failed ({type(e).__name__}): {e}\n")
    return False

# ------------------------------------------------------------------
# Schema migration (idempotent)
# ------------------------------------------------------------------
def _ensure_schema():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA busy_timeout = 5000")
    # WAL mode is set once by whichever process gets here first.
    # If another process already holds the DB, this may fail with
    # "locking protocol".  Swallow benign failures — the DB already
    # has WAL (or will get it when the lock holder sets it).
    try:
        conn.execute("PRAGMA journal_mode = WAL")
    except sqlite3.OperationalError:
        pass
    c = conn.cursor()
    # If the users table doesn't exist yet (fresh checkout), nothing to migrate
    c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='users'")
    if not c.fetchone():
        conn.close()
        return
    c.execute("PRAGMA table_info(users)")
    cols = {row[1] for row in c.fetchall()}
    if "avatar" not in cols:
        c.execute("ALTER TABLE users ADD COLUMN avatar TEXT DEFAULT NULL")
        conn.commit()
    # Ensure guilds.id is a PRIMARY KEY so INSERT OR REPLACE deduplicates properly
    c.execute("PRAGMA table_info(guilds)")
    pk_cols = [row[1] for row in c.fetchall() if row[5]]
    if not pk_cols:
        c.execute("CREATE TABLE guilds_new (id TEXT PRIMARY KEY, name TEXT)")
        c.execute("INSERT INTO guilds_new (id, name) SELECT id, MIN(name) FROM guilds GROUP BY id")
        c.execute("DROP TABLE guilds")
        c.execute("ALTER TABLE guilds_new RENAME TO guilds")
        conn.commit()
    conn.close()

_ensure_schema()

# ------------------------------------------------------------------
# Meta helpers
# ------------------------------------------------------------------
def _get_git_commit():
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=PROJECT_ROOT,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        return out.strip()
    except Exception:
        return "unknown"


def _get_server_ip():
    try:
        hostname = socket.gethostname()
        addrs = socket.getaddrinfo(hostname, None)
        ips = set()
        for a in addrs:
            sockaddr = a[4]
            ip = sockaddr[0]
            if isinstance(ip, str) and not ip.startswith("127.") and ":" not in ip:
                ips.add(ip)
        if ips:
            return ", ".join(sorted(ips))
        # fallback to primary interface
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0)
        try:
            s.connect(("10.254.254.254", 1))
            ip = s.getsockname()[0]
        except Exception:
            ip = "127.0.0.1"
        finally:
            s.close()
        return ip
    except Exception:
        return "unknown"


GIT_COMMIT = _get_git_commit()
SERVER_IP = _get_server_ip()

# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------
def db_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn

def read_json(path: Path):
    if not path.exists():
        return {}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)

def write_json(path: Path, data):
    """Write JSON atomically.

    roles.json is read by the bot (panel watcher) and by this dashboard at the
    same time; a plain open("w") exposes a half-written file to that reader.
    """
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4)
    os.replace(tmp, path)

# ------------------------------------------------------------------
# Auth
# ------------------------------------------------------------------
_oidc_endpoints: dict = {}

async def _load_oidc_config() -> dict:
    """Fetch OIDC discovery document to get real Authentik endpoints."""
    if not OAUTH2_ENABLED or not AUTH_ISSUER:
        return {}
    discovery_url = AUTH_ISSUER.rstrip("/") + "/.well-known/openid-configuration"
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(discovery_url, timeout=10.0)
            resp.raise_for_status()
            data = resp.json()
            if data.get("issuer") != AUTH_ISSUER:
                print(f"[WARN] OIDC issuer mismatch: expected {AUTH_ISSUER}, got {data.get('issuer')}")
            return {
                "authorize": data.get("authorization_endpoint", ""),
                "token": data.get("token_endpoint", ""),
                "userinfo": data.get("userinfo_endpoint", ""),
            }
    except Exception as e:
        print(f"[WARN] Failed to load OIDC discovery from {discovery_url}: {e}")
        # Fallback: global /application/o/ paths (strip provider slug)
        base = AUTH_ISSUER.rstrip("/").rsplit("/", 1)[0]
        return {
            "authorize": base + "/authorize/",
            "token": base + "/token/",
            "userinfo": base + "/userinfo/",
        }

async def get_current_user(request: Request):
    if not OAUTH2_ENABLED:
        return {"username": "Guest", "avatar": ""}
    return request.session.get("user")

@app.on_event("startup")
async def _startup_load_oidc():
    global _oidc_endpoints
    _oidc_endpoints = await _load_oidc_config()
    if _oidc_endpoints:
        print("[OIDC] Loaded endpoints:", _oidc_endpoints)

# ------------------------------------------------------------------
# Models
# ------------------------------------------------------------------
class RoleMap(BaseModel):
    roles: dict

# ------------------------------------------------------------------
# Pages
# ------------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    user = await get_current_user(request)
    if OAUTH2_ENABLED and not user:
        auth_url = _oidc_endpoints.get("authorize", "")
        if not auth_url:
            return JSONResponse(status_code=500, content={"error": "OIDC not configured"})
        return RedirectResponse(
            auth_url + "?client_id=" + AUTH_CLIENT_ID
            + "&redirect_uri=" + AUTH_REDIRECT_URI
            + "&response_type=code&scope=openid+profile+email"
        )
    return templates.TemplateResponse(request, "index.html", {"user": user})

@app.get("/auth/callback")
@app.get("/callback")
async def auth_callback(request: Request, code: str):
    if not OAUTH2_ENABLED:
        return RedirectResponse("/")

    token_url = _oidc_endpoints.get("token", "")
    userinfo_url = _oidc_endpoints.get("userinfo", "")
    if not token_url or not userinfo_url:
        raise HTTPException(status_code=500, detail="OIDC not configured")

    async with httpx.AsyncClient() as client:
        token_res = await client.post(
            token_url,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": AUTH_CLIENT_ID,
                "client_secret": AUTH_CLIENT_SECRET,
                "redirect_uri": AUTH_REDIRECT_URI,
            }
        )
        token_data = token_res.json()
        access_token = token_data.get("access_token")

        if not access_token:
            raise HTTPException(status_code=400, detail="Auth failed")

        user_res = await client.get(
            userinfo_url,
            headers={"Authorization": "Bearer " + access_token}
        )
        user_info = user_res.json()

        email = user_info.get("email", "").strip().lower()
        gravatar_hash = hashlib.md5(email.encode()).hexdigest() if email else ""
        avatar = user_info.get("avatar") or (f"https://www.gravatar.com/avatar/{gravatar_hash}?d=identicon" if gravatar_hash else "")

        request.session["user"] = {
            "username": user_info.get("preferred_username", user_info.get("name", "Unknown")),
            "avatar": avatar,
        }

    return RedirectResponse("/")

@app.get("/auth/logout")
async def logout(request: Request):
    request.session.pop("user", None)
    return RedirectResponse("/")

@app.get("/api/me")
async def me(request: Request):
    user = await get_current_user(request)
    if OAUTH2_ENABLED and not user:
        return JSONResponse(status_code=401, content={"error": "Unauthorized"})
    return {"user": user}

# ------------------------------------------------------------------
# API: Meta
# ------------------------------------------------------------------
@app.get("/api/meta")
async def meta(request: Request):
    user = await get_current_user(request)
    if OAUTH2_ENABLED and not user:
        return JSONResponse(status_code=401, content={"error": "Unauthorized"})
    return {
        "commit": GIT_COMMIT,
        "ip": SERVER_IP,
    }

# ------------------------------------------------------------------
# API: Stats
# ------------------------------------------------------------------
@app.get("/api/stats")
async def stats(request: Request):
    user = await get_current_user(request)
    if OAUTH2_ENABLED and not user:
        return JSONResponse(status_code=401, content={"error": "Unauthorized"})

    conn = db_conn()
    c = conn.cursor()

    c.execute("SELECT COUNT(*) FROM users")
    user_count = c.fetchone()[0]

    c.execute("SELECT COUNT(DISTINCT guild_id) FROM user_guilds")
    guild_count = c.fetchone()[0]

    c.execute("SELECT COUNT(*) FROM user_guilds")
    member_count = c.fetchone()[0]

    c.execute("SELECT COUNT(*) FROM users WHERE birthday != '00-00'")
    birthday_count = c.fetchone()[0]

    conn.close()

    roles = read_json(ROLES_PATH)
    birthday_cfg = read_json(BIRTHDAY_PATH)
    role_count = 0
    if roles:
        if any(isinstance(v, dict) for v in roles.values()):
            role_count = sum(len(v) for v in roles.values())
        else:
            role_count = len(roles)

    return {
        "users": user_count,
        "guilds": guild_count,
        "members": member_count,
        "reaction_roles": role_count,
        "birthday_guilds": len(birthday_cfg.get("guilds", [])),
        "birthdays": birthday_count,
    }

# ------------------------------------------------------------------
# API: Users
# ------------------------------------------------------------------
DISCORD_API = "https://discord.com/api/v10"
TOKEN = os.getenv("TOKEN", "")

@app.post("/api/users/clean-up")
async def clean_up_users(request: Request):
    user = await get_current_user(request)
    if OAUTH2_ENABLED and not user:
        return JSONResponse(status_code=401, content={"error": "Unauthorized"})

    conn = db_conn()
    c = conn.cursor()

    # Find users with no birthday (NULL or '00-00') and no guilds
    c.execute("""
        SELECT u.user_id FROM users u
        LEFT JOIN user_guilds ug ON u.user_id = ug.user_id
        WHERE (u.birthday IS NULL OR u.birthday = '00-00')
          AND ug.user_id IS NULL
    """)
    stale_ids = [r[0] for r in c.fetchall()]

    removed = 0
    for uid in stale_ids:
        c.execute("DELETE FROM users WHERE user_id = ?", (uid,))
        removed += c.rowcount

    conn.commit()
    conn.close()

    return {"ok": True, "removed": removed}

async def _fetch_user_avatar(client: httpx.AsyncClient, user_id: str) -> str | None:
    headers = {"Authorization": f"Bot {TOKEN}"}
    url = f"{DISCORD_API}/users/{user_id}"
    try:
        resp = await client.get(url, headers=headers, timeout=10.0)
        if resp.status_code == 200:
            return resp.json().get("avatar")
        return None
    except Exception as e:
        print(f"[Avatar refresh] Error for user {user_id}: {e}")
        return None

@app.post("/api/users/refresh-avatars")
async def refresh_avatars(request: Request):
    user = await get_current_user(request)
    if OAUTH2_ENABLED and not user:
        return JSONResponse(status_code=401, content={"error": "Unauthorized"})

    conn = db_conn()
    c = conn.cursor()
    c.execute("SELECT user_id FROM users")
    user_ids = [row[0] for row in c.fetchall()]
    conn.close()

    updated = 0
    skipped = 0
    async with httpx.AsyncClient() as client:
        for i, uid in enumerate(user_ids):
            avatar = await _fetch_user_avatar(client, uid)
            if avatar:
                conn = db_conn()
                c = conn.cursor()
                c.execute("UPDATE users SET avatar = ? WHERE user_id = ?", (avatar, uid))
                conn.commit()
                conn.close()
                updated += 1
                if updated % 50 == 0:
                    print(f"[Avatar refresh] Updated {updated} so far")
            else:
                skipped += 1
            if (i + 1) % 50 == 0:
                await asyncio.sleep(1)

    return {"ok": True, "updated": updated, "skipped": skipped}

# ------------------------------------------------------------------
# Avatar refresh progress via SSE
# ------------------------------------------------------------------
import queue
from collections import defaultdict
_avatar_progress: dict[str, dict] = defaultdict(lambda: {"total": 0, "done": 0, "current": ""})

@app.get("/api/users/refresh-avatars/stream")
async def refresh_avatars_stream(request: Request, sid: str = "default"):
    user = await get_current_user(request)
    if OAUTH2_ENABLED and not user:
        return JSONResponse(status_code=401, content={"error": "Unauthorized"})

    async def event_generator():
        last = None
        while True:
            if await request.is_disconnected():
                break
            state = _avatar_progress[sid]
            payload = json.dumps(state)
            if payload != last:
                yield f"data: {payload}\n\n"
                last = payload
            if state["done"] >= state["total"] and state["total"] > 0:
                # final tick, then close
                await asyncio.sleep(0.5)
                break
            await asyncio.sleep(0.3)

    return StreamingResponse(event_generator(), media_type="text/event-stream")

@app.post("/api/users/refresh-avatars/start")
async def refresh_avatars_start(request: Request, sid: str = "default"):
    user = await get_current_user(request)
    if OAUTH2_ENABLED and not user:
        return JSONResponse(status_code=401, content={"error": "Unauthorized"})

    conn = db_conn()
    c = conn.cursor()
    c.execute("SELECT user_id FROM users")
    user_ids = [row[0] for row in c.fetchall()]
    conn.close()

    _avatar_progress[sid] = {"total": len(user_ids), "done": 0, "current": ""}

    async def worker():
        updated = 0
        skipped = 0
        async with httpx.AsyncClient() as client:
            for i, uid in enumerate(user_ids):
                _avatar_progress[sid]["current"] = uid
                avatar = await _fetch_user_avatar(client, uid)
                if avatar:
                    conn = db_conn()
                    c = conn.cursor()
                    c.execute("UPDATE users SET avatar = ? WHERE user_id = ?", (avatar, uid))
                    conn.commit()
                    conn.close()
                    updated += 1
                    if updated % 50 == 0:
                        print(f"[Avatar refresh] Updated {updated} so far")
                else:
                    skipped += 1
                _avatar_progress[sid]["done"] = i + 1
                if (i + 1) % 50 == 0:
                    await asyncio.sleep(1)

        _avatar_progress[sid]["current"] = ""
        print(f"[Avatar refresh] Done — updated {updated}, skipped {skipped}")

    asyncio.create_task(worker())
    return {"ok": True, "total": len(user_ids)}

# Allowable sort columns to prevent SQL injection
_USERS_SORT_COLS = {"username": "u.username", "user_id": "u.user_id", "birthday": "u.birthday", "tag": "u.tag"}

@app.get("/api/users")
async def users(request: Request, q: str = "", guild_id: str = "", limit: int = 50, offset: int = 0,
                sort_key: str = "username", sort_dir: str = "asc", birthday_filter: str = ""):
    user = await get_current_user(request)
    if OAUTH2_ENABLED and not user:
        return JSONResponse(status_code=401, content={"error": "Unauthorized"})

    # Validate sort
    order_col = _USERS_SORT_COLS.get(sort_key, "u.username")
    order_dir = "DESC" if sort_dir.lower() == "desc" else "ASC"

    conn = db_conn()
    c = conn.cursor()

    where_clauses = []
    params: list = []

    if q:
        where_clauses.append("(u.username LIKE ? OR u.user_id LIKE ?)")
        params.extend([f"%{q}%", f"%{q}%"])
    if guild_id:
        where_clauses.append("u.user_id IN (SELECT user_id FROM user_guilds WHERE guild_id = ?)")
        params.append(guild_id)
    if birthday_filter == "has":
        where_clauses.append("u.birthday IS NOT NULL AND u.birthday != '00-00'")
    elif birthday_filter == "none":
        where_clauses.append("(u.birthday IS NULL OR u.birthday = '00-00')")

    where_sql = ""
    if where_clauses:
        where_sql = " WHERE " + " AND ".join(where_clauses)

    # Count total matching users
    count_sql = f"""
        SELECT COUNT(DISTINCT u.user_id)
        FROM users u
        LEFT JOIN user_guilds ug ON u.user_id = ug.user_id
        {where_sql}
    """
    c.execute(count_sql, params)
    total = c.fetchone()[0]

    # Fetch page
    base_sql = f"""
        SELECT u.user_id, u.username, u.birthday, u.tag, u.avatar,
               GROUP_CONCAT(ug.guild_id) as guild_ids
        FROM users u
        LEFT JOIN user_guilds ug ON u.user_id = ug.user_id
        {where_sql}
        GROUP BY u.user_id
        ORDER BY {order_col} {order_dir}
        LIMIT ? OFFSET ?
    """
    c.execute(base_sql, params + [limit, offset])
    rows = c.fetchall()
    # Build guild id -> name lookup from the maintained guilds table
    c.execute("SELECT id, name FROM guilds")
    guild_map = {str(gid): gname for gid, gname in c.fetchall()}
    conn.close()

    return {
        "total": total,
        "users": [
            {
                "user_id": r[0],
                "username": r[1],
                "birthday": r[2],
                "tag": r[3],
                "avatar": r[4],
                "guilds": r[5].split(",") if r[5] else [],
                "guild_names": [guild_map.get(gid, gid) or gid for gid in (r[5].split(",") if r[5] else [])],
            }
            for r in rows
        ]
    }

# ------------------------------------------------------------------
# API: Roles
# ------------------------------------------------------------------
@app.get("/api/roles")
async def roles(request: Request, guild_id: str = ""):
    user = await get_current_user(request)
    if OAUTH2_ENABLED and not user:
        return JSONResponse(status_code=401, content={"error": "Unauthorized"})

    data = read_json(ROLES_PATH)
    # Support old flat format
    if data and not any(isinstance(v, dict) for v in data.values()):
        data = {"254779349352448001": data}
    # Stringify role IDs so JS doesn't lose precision on 18-digit snowflakes
    for gid, mapping in data.items():
        data[gid] = {k: str(v) for k, v in mapping.items()}
    if guild_id:
        mapping = data.get(guild_id, {})
        enriched = []
        for emoji, role_id in mapping.items():
            name = get_role_name(guild_id, role_id)
            enriched.append({"emoji": emoji, "role_id": role_id, "role_name": name})
        return {"guild_id": guild_id, "roles": enriched}
    return data

@app.post("/api/roles/refresh")
async def refresh_roles(request: Request):
    user = await get_current_user(request)
    if OAUTH2_ENABLED and not user:
        return JSONResponse(status_code=401, content={"error": "Unauthorized"})

    data = read_json(ROLES_PATH)
    if data and not any(isinstance(v, dict) for v in data.values()):
        guild_ids = ["254779349352448001"]
    else:
        guild_ids = list(data.keys())
    errors = {}
    for gid in guild_ids:
        try:
            await refresh_role_cache([gid])
        except Exception as e:
            errors[gid] = str(e)
    # Debug: return cache peek
    sample = {}
    for gid in guild_ids:
        cache = get_cached_guild_roles(gid)
        sample[gid] = {"role_count": len(cache), "first_keys": list(cache.keys())[:3]}
    return {"ok": True, "guilds": guild_ids, "errors": errors, "cache_peek": sample}

@app.post("/api/roles")
async def update_roles(request: Request, data: RoleMap):
    user = await get_current_user(request)
    if OAUTH2_ENABLED and not user:
        return JSONResponse(status_code=401, content={"error": "Unauthorized"})

    raw = read_json(ROLES_PATH)
    # Support old flat format migration
    if raw and not any(isinstance(v, dict) for v in raw.values()):
        raw = {"254779349352448001": raw}
    # data.roles shape from frontend: {guild_id: {emoji: role_id, ...}, ...}
    # or flat if no guild selector was used (legacy safety)
    for gid, mapping in data.roles.items():
        raw[gid] = mapping
    write_json(ROLES_PATH, raw)
    # Tell the bot immediately; its watcher is only the fallback.
    pushed = await notify_panel_refresh()
    return {"ok": True, "panel_pushed": pushed}

# ------------------------------------------------------------------
# API: Guilds
# ------------------------------------------------------------------
@app.get("/api/guilds")
async def guilds(request: Request):
    user = await get_current_user(request)
    if OAUTH2_ENABLED and not user:
        return JSONResponse(status_code=401, content={"error": "Unauthorized"})

    conn = db_conn()
    c = conn.cursor()
    c.execute("SELECT id, name FROM guilds ORDER BY name")
    rows = c.fetchall()
    conn.close()

    cfg = read_json(BIRTHDAY_PATH)
    birthday_map = {str(g.get("id", "")): g for g in cfg.get("guilds", [])}

    result = []
    for gid, gname in rows:
        bd = birthday_map.get(gid, {})
        result.append({
            "id": gid,
            "name": gname,
            "birthday_channel": str(bd.get("birthday_channel", "")),
            "birthday_role": str(bd.get("birthday_role", "")),
        })
    return result

@app.post("/api/guilds/sync")
async def sync_guilds(request: Request):
    user = await get_current_user(request)
    if OAUTH2_ENABLED and not user:
        return JSONResponse(status_code=401, content={"error": "Unauthorized"})

    conn = db_conn()
    c = conn.cursor()

    # Every guild_id that appears in user_guilds should have a row in guilds
    c.execute("SELECT DISTINCT guild_id FROM user_guilds")
    ug_ids = [r[0] for r in c.fetchall()]

    # Names from birthday.json as fallback
    cfg = read_json(BIRTHDAY_PATH)
    name_map = {str(g.get("id", "")): g.get("name", "") for g in cfg.get("guilds", [])}

    inserted = 0
    for gid in ug_ids:
        c.execute("SELECT id FROM guilds WHERE id = ?", (gid,))
        if not c.fetchone():
            gname = name_map.get(gid, gid) or gid
            c.execute("INSERT INTO guilds (id, name) VALUES (?, ?)", (gid, gname))
            inserted += 1

    conn.commit()

    # Return refreshed list
    c.execute("SELECT id, name FROM guilds ORDER BY name")
    rows = c.fetchall()
    conn.close()

    birthday_map = {str(g.get("id", "")): g for g in cfg.get("guilds", [])}
    result = []
    for gid, gname in rows:
        bd = birthday_map.get(gid, {})
        result.append({
            "id": gid,
            "name": gname,
            "birthday_channel": str(bd.get("birthday_channel", "")),
            "birthday_role": str(bd.get("birthday_role", "")),
        })

    return {"ok": True, "inserted": inserted, "guilds": result}

# ------------------------------------------------------------------
# API: Birthdays
# ------------------------------------------------------------------
@app.get("/api/birthdays")
async def birthdays(request: Request):
    user = await get_current_user(request)
    if OAUTH2_ENABLED and not user:
        return JSONResponse(status_code=401, content={"error": "Unauthorized"})

    conn = db_conn()
    c = conn.cursor()
    c.execute("SELECT user_id, username, birthday, avatar FROM users WHERE birthday != '00-00'")
    rows = c.fetchall()
    conn.close()

    today = date.today()
    bdays = []
    for uid, name, bday, avatar in rows:
        try:
            parsed = parse_month_day(bday)
            next_bday = parsed.replace(year=today.year)
            if next_bday < today:
                next_bday = parsed.replace(year=today.year + 1)
            delta = (next_bday - today).days
            bdays.append({
                "user_id": uid,
                "username": name,
                "birthday": bday,
                "month": parsed.month,
                "day": parsed.day,
                "days_till": delta,
                "avatar": avatar,
            })
        except ValueError:
            continue

    bdays.sort(key=lambda x: (x["month"], x["day"]))
    return {"birthdays": bdays}

_BIRTHDAY_SORT_COLS = {"username", "user_id", "birthday", "days_till"}

@app.get("/api/birthdays/list")
async def birthdays_list(
    request: Request,
    limit: int = 200,
    offset: int = 0,
    sort_key: str = "days_till",
    sort_dir: str = "asc",
    month: str = "",
):
    user = await get_current_user(request)
    if OAUTH2_ENABLED and not user:
        return JSONResponse(status_code=401, content={"error": "Unauthorized"})

    today = date.today()
    conn = db_conn()
    c = conn.cursor()
    c.execute("SELECT user_id, username, birthday, avatar FROM users WHERE birthday != '00-00' AND birthday IS NOT NULL")
    rows = c.fetchall()
    conn.close()

    bdays = []
    for uid, name, bday, avatar in rows:
        try:
            parsed = parse_month_day(bday)
            next_bday = parsed.replace(year=today.year)
            if next_bday < today:
                next_bday = parsed.replace(year=today.year + 1)
            delta = (next_bday - today).days
            bdays.append({
                "user_id": uid,
                "username": name,
                "birthday": bday,
                "month": parsed.month,
                "day": parsed.day,
                "days_till": delta,
                "avatar": avatar,
            })
        except ValueError:
            continue

    if month:
        try:
            m = int(month)
            bdays = [b for b in bdays if b["month"] == m]
        except ValueError:
            pass

    if sort_key in _BIRTHDAY_SORT_COLS:
        reverse = sort_dir == "desc"
        if sort_key in ("days_till", "user_id"):
            bdays.sort(key=lambda x: int(x.get(sort_key, 0)), reverse=reverse)
        else:
            bdays.sort(key=lambda x: (x.get(sort_key) or ""), reverse=reverse)
    else:
        bdays.sort(key=lambda x: (x["month"], x["day"]))

    total = len(bdays)
    paged = bdays[offset : offset + limit]
    return {"total": total, "birthdays": paged}

# ------------------------------------------------------------------
# API: Logs
# ------------------------------------------------------------------
@app.get("/api/logs")
async def logs(request: Request, lines: int = 200):
    user = await get_current_user(request)
    if OAUTH2_ENABLED and not user:
        return JSONResponse(status_code=401, content={"error": "Unauthorized"})

    if not LOG_PATH.exists():
        return {"logs": []}
    with open(LOG_PATH, "r", encoding="utf-8", errors="replace") as f:
        all_lines = f.readlines()
    return {"logs": [ln.rstrip("\n") for ln in all_lines[-lines:]]}

# ------------------------------------------------------------------
# Run
# ------------------------------------------------------------------
if __name__ == "__main__":
    import uvicorn
    host = os.getenv("DASHBOARD_HOST", "0.0.0.0")
    port = int(os.getenv("DASHBOARD_PORT", "8080"))
    uvicorn.run(app, host=host, port=port)
