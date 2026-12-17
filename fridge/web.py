import base64
import csv
import hashlib
import hmac
import io
import json
import logging
import secrets
import time
from datetime import date, timedelta
from datetime import time as dtime
from pathlib import Path
from urllib.parse import urlencode

import aiohttp
from aiohttp import web

from .bot import FridgeBot
from .export import build_lines, to_pdf, to_text
from .storage import MAX_DAYS_BEFORE, MAX_REMINDERS, Event, Reminder

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
SESSION_COOKIE = "fridge_session"
SESSION_MAX_AGE = 30 * 24 * 3600
DISCORD_API = "https://discord.com/api/v10"
MAX_EXPORT_DAYS = 3660

BOT_KEY = web.AppKey("bot", FridgeBot)


# --- Signed session cookie -------------------------------------------------

def _sign(secret: bytes, payload: bytes) -> str:
    return hmac.new(secret, payload, hashlib.sha256).hexdigest()


def make_session(secret: bytes, user_id: int) -> str:
    payload = base64.urlsafe_b64encode(
        json.dumps({"uid": user_id, "exp": int(time.time()) + SESSION_MAX_AGE}).encode()
    )
    return f"{payload.decode()}.{_sign(secret, payload)}"


def read_session(secret: bytes, value: str | None) -> int | None:
    if not value or "." not in value:
        return None
    payload, signature = value.rsplit(".", 1)
    if not hmac.compare_digest(signature, _sign(secret, payload.encode())):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(payload))
    except ValueError:
        return None
    if data.get("exp", 0) < time.time():
        return None
    return int(data["uid"])


def current_user(request: web.Request) -> int | None:
    bot = request.app[BOT_KEY]
    user_id = read_session(bot.config.session_secret, request.cookies.get(SESSION_COOKIE))
    # Role is re-checked on every request so removing the allowed role revokes access immediately.
    if user_id is None or not bot.is_allowed(user_id):
        return None
    return user_id


def redirect(location: str) -> web.Response:
    return web.Response(status=302, headers={"Location": location})


def _cookie_opts(bot: FridgeBot) -> dict:
    return {"httponly": True, "samesite": "Lax", "secure": bot.config.base_url.startswith("https")}


# --- Pages & OAuth2 ----------------------------------------------------------

async def index(request: web.Request) -> web.StreamResponse:
    page = "index.html" if current_user(request) else "login.html"
    response = web.FileResponse(STATIC_DIR / page)
    response.headers["Cache-Control"] = "no-store"  # never cache the login page in place of the app
    return response


async def login(request: web.Request) -> web.StreamResponse:
    bot = request.app[BOT_KEY]
    # The state is signed instead of stored in a cookie: on mobile the Discord app often opens the
    # callback in a different browser than the one that started the login, so a cookie would be lost.
    nonce = f"{secrets.token_urlsafe(16)}.{int(time.time())}"
    state = f"{nonce}.{_sign(bot.config.session_secret, nonce.encode())}"
    query = urlencode({
        "client_id": bot.config.client_id,
        "redirect_uri": bot.config.redirect_uri,
        "response_type": "code",
        "scope": "identify",
        "state": state,
    })
    return redirect(f"https://discord.com/oauth2/authorize?{query}")


def _valid_state(secret: bytes, state: str | None) -> bool:
    try:
        nonce, signature = (state or "").rsplit(".", 1)
        issued = int(nonce.rsplit(".", 1)[1])
    except (ValueError, IndexError):
        return False
    return hmac.compare_digest(signature, _sign(secret, nonce.encode())) and 0 <= time.time() - issued < 900


async def callback(request: web.Request) -> web.StreamResponse:
    bot = request.app[BOT_KEY]
    code = request.query.get("code")
    state = request.query.get("state")
    if not code or not _valid_state(bot.config.session_secret, state):
        return web.Response(status=400, text="Invalid or expired login, please try again from the home page.")

    async with aiohttp.ClientSession() as http:
        token_resp = await http.post(f"{DISCORD_API}/oauth2/token", data={
            "client_id": bot.config.client_id,
            "client_secret": bot.config.client_secret,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": bot.config.redirect_uri,
        })
        if token_resp.status != 200:
            log.warning("OAuth2 failure: %s %s", token_resp.status, await token_resp.text())
            return web.Response(status=502, text="Discord rejected the login.")
        access_token = (await token_resp.json())["access_token"]
        user_resp = await http.get(
            f"{DISCORD_API}/users/@me", headers={"Authorization": f"Bearer {access_token}"}
        )
        user_id = int((await user_resp.json())["id"])

    if not bot.is_allowed(user_id):
        guild = bot.guild
        member = guild.get_member(user_id) if guild else None
        log.warning(
            "Access denied for user %s: %s", user_id,
            "bot is not in GUILD_ID" if guild is None
            else "not a member of the server (or members not cached)" if member is None
            else f"missing role ALLOWED_ROLE_ID, has roles {[(r.name, r.id) for r in member.roles]}",
        )
        return web.FileResponse(STATIC_DIR / "forbidden.html", status=403)

    # Answer with a 200 page that redirects, rather than a 302: some mobile in-app browsers drop
    # the cookie set on a redirect response, which sent users back to the login page in a loop.
    response = web.Response(
        text='<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="0;url=/">'
             '<script>location.replace("/")</script><a href="/">Continue</a>',
        content_type="text/html", headers={"Cache-Control": "no-store"},
    )
    response.set_cookie(
        SESSION_COOKIE, make_session(bot.config.session_secret, user_id),
        max_age=SESSION_MAX_AGE, **_cookie_opts(bot),
    )
    return response


async def logout(request: web.Request) -> web.StreamResponse:
    response = redirect("/")
    response.del_cookie(SESSION_COOKIE)
    return response


# --- JSON API ----------------------------------------------------------------

@web.middleware
async def api_auth(request: web.Request, handler):
    if not request.path.startswith("/api/"):
        return await handler(request)
    if request.app[BOT_KEY].guild is None:
        return web.json_response({"error": "Bot is not connected to Discord yet"}, status=503)
    user_id = current_user(request)
    if user_id is None:
        return web.json_response({"error": "Not logged in"}, status=401)
    if request.method != "GET":
        # CSRF protection: only accept JSON writes coming from our own origin.
        origin = request.headers.get("Origin")
        if request.content_type != "application/json" or (
            origin and origin != request.app[BOT_KEY].config.base_url
        ):
            return web.json_response({"error": "Request rejected"}, status=403)
    request["user_id"] = user_id
    return await handler(request)


def _member_json(member) -> dict:
    return {"id": str(member.id), "name": member.display_name, "avatar": member.display_avatar.url}


async def api_me(request: web.Request) -> web.Response:
    member = request.app[BOT_KEY].guild.get_member(request["user_id"])
    return web.json_response(_member_json(member))


async def api_members(request: web.Request) -> web.Response:
    members = [m for m in request.app[BOT_KEY].guild.members if not m.bot]
    members.sort(key=lambda m: m.display_name.lower())
    return web.json_response([_member_json(m) for m in members])


def _parse_date(value: str | None) -> date:
    try:
        return date.fromisoformat(value or "")
    except ValueError:
        raise web.HTTPBadRequest(text="Invalid date (expected format: YYYY-MM-DD)")


def _get_event(request: web.Request, raw_id: str) -> Event:
    try:
        event = request.app[BOT_KEY].store.get_event(int(raw_id))
    except ValueError:
        event = None
    if event is None:
        raise web.HTTPNotFound(text="Unknown event")
    return event


async def api_list_events(request: web.Request) -> web.Response:
    return web.json_response([e.to_json() for e in request.app[BOT_KEY].store.list_events()])


async def _read_event_body(request: web.Request) -> dict:
    """Validate the JSON body of an event create/update request."""
    try:
        body = await request.json()
        name = str(body["name"]).strip()
        emoji = str(body.get("emoji") or "📅").strip()
        message = str(body.get("message") or "").strip()
        weekday = body.get("weekday")
        weekday = None if weekday in (None, "") else int(weekday)
        reminders = [
            Reminder(int(r["days_before"]), dtime.fromisoformat(str(r["at"])).replace(second=0, microsecond=0))
            for r in body["reminders"]
        ]
    except (ValueError, KeyError, TypeError):
        raise web.HTTPBadRequest(text="Invalid request body")
    if not 1 <= len(name) <= 50:
        raise web.HTTPBadRequest(text="The name must be 1 to 50 characters")
    if len(emoji) > 8 or len(message) > 200:
        raise web.HTTPBadRequest(text="Emoji or message too long")
    if weekday is not None and not 0 <= weekday <= 6:
        raise web.HTTPBadRequest(text="Invalid weekday")
    if len(reminders) > MAX_REMINDERS:
        raise web.HTTPBadRequest(text=f"At most {MAX_REMINDERS} reminders per event")
    if any(not 0 <= r.days_before <= MAX_DAYS_BEFORE for r in reminders):
        raise web.HTTPBadRequest(text=f"Reminders can be sent 0 to {MAX_DAYS_BEFORE} days before")
    return {"name": name, "emoji": emoji, "message": message, "weekday": weekday, "reminders": reminders}


async def api_create_event(request: web.Request) -> web.Response:
    store = request.app[BOT_KEY].store
    event_id = store.save_event(None, **await _read_event_body(request))
    log.info("Event %s created by %s", event_id, request["user_id"])
    return web.json_response(store.get_event(event_id).to_json(), status=201)


async def api_update_event(request: web.Request) -> web.Response:
    store = request.app[BOT_KEY].store
    event = _get_event(request, request.match_info["event"])
    store.save_event(event.id, **await _read_event_body(request))
    log.info("Event %s updated by %s", event.id, request["user_id"])
    return web.json_response(store.get_event(event.id).to_json())


async def api_delete_event(request: web.Request) -> web.Response:
    store = request.app[BOT_KEY].store
    event = _get_event(request, request.match_info["event"])
    if len(store.list_events()) <= 1:
        raise web.HTTPBadRequest(text="You can't delete the last event")
    store.delete_event(event.id)
    log.info("Event %s (%s) deleted by %s", event.id, event.name, request["user_id"])
    return web.json_response({"deleted": event.id})


async def api_get_duties(request: web.Request) -> web.Response:
    event = _get_event(request, request.query.get("event", ""))
    start = _parse_date(request.query.get("from"))
    end = _parse_date(request.query.get("to"))
    if end < start or end - start > timedelta(days=62):
        raise web.HTTPBadRequest(text="Invalid range")
    duties = request.app[BOT_KEY].store.get_range(event.id, start, end)
    return web.json_response(
        {day: [str(uid) for uid in uids] for day, uids in duties.items()}
    )


async def api_set_duty(request: web.Request) -> web.Response:
    bot = request.app[BOT_KEY]
    event = _get_event(request, request.match_info["event"])
    day = _parse_date(request.match_info["day"])
    try:
        body = await request.json()
        user_ids = {int(uid) for uid in body["user_ids"]}
    except (ValueError, KeyError, TypeError):
        raise web.HTTPBadRequest(text="Invalid request body")

    guild = bot.guild
    unknown = [uid for uid in user_ids if guild.get_member(uid) is None]
    if unknown:
        raise web.HTTPBadRequest(text="Some users are not members of the server")

    previous = bot.store.get(event.id, day)
    bot.store.set(event.id, day, user_ids)
    log.info("Duty %s for %s changed by %s: %s", event.name, day, request["user_id"], sorted(user_ids))

    notified = True
    if day == bot.today():
        notified = await bot.notify_same_day_change(event, user_ids - previous, previous - user_ids)

    return web.json_response(
        {"day": day.isoformat(), "user_ids": [str(u) for u in user_ids], "notified": notified}
    )


async def api_export(request: web.Request) -> web.Response:
    """Who is on duty between two dates (csv, txt or pdf), for all events or the selected ones."""
    bot = request.app[BOT_KEY]
    start = _parse_date(request.query.get("from"))
    end = _parse_date(request.query.get("to"))
    if end < start or end - start > timedelta(days=MAX_EXPORT_DAYS):
        raise web.HTTPBadRequest(text="Invalid range")
    events = {e.id: e for e in bot.store.list_events()}
    raw = request.query.get("events", "")
    try:
        wanted = [int(x) for x in raw.split(",") if x] if raw else list(events)
    except ValueError:
        raise web.HTTPBadRequest(text="Invalid events")
    wanted = [i for i in wanted if i in events]

    fmt = request.query.get("format", "csv")
    if fmt not in ("csv", "txt", "pdf"):
        raise web.HTTPBadRequest(text="Invalid format")
    rows = bot.store.export_range(start, end, wanted)

    def member_name(user_id: int) -> str:
        member = bot.guild.get_member(user_id)
        return member.display_name if member else "Former member"

    filename = f"duties_{start.isoformat()}_{end.isoformat()}.{fmt}"
    headers = {"Content-Disposition": f'attachment; filename="{filename}"'}
    if fmt != "csv":
        schedule: dict[str, dict[str, list[str]]] = {}
        for day, event_id, user_id in rows:
            schedule.setdefault(day, {}).setdefault(events[event_id].name, []).append(member_name(user_id))
        for per_event in schedule.values():
            for names in per_event.values():
                names.sort(key=str.lower)
        lines = build_lines(start, end, schedule)
        if fmt == "txt":
            return web.Response(
                text=to_text(lines), content_type="text/plain", charset="utf-8", headers=headers
            )
        return web.Response(body=to_pdf(lines), content_type="application/pdf", headers=headers)

    out = io.StringIO(newline="")
    writer = csv.writer(out)
    writer.writerow(["Date", "Event", "Discord name", "Discord ID"])
    for day, event_id, user_id in rows:
        writer.writerow([
            _csv_safe(day), _csv_safe(events[event_id].name), _csv_safe(member_name(user_id)), user_id,
        ])
    return web.Response(
        body=("\ufeff" + out.getvalue()).encode(),  # BOM so Excel reads UTF-8 correctly
        content_type="text/csv", charset="utf-8", headers=headers,
    )


def _csv_safe(value: str) -> str:
    """Prevent spreadsheet formula injection from user-controlled names."""
    return "'" + value if value[:1] in ("=", "+", "-", "@", "\t", "\r") else value


# --- Server ------------------------------------------------------------------

async def start_web(bot: FridgeBot) -> None:
    app = web.Application(middlewares=[api_auth])
    app[BOT_KEY] = bot
    app.add_routes([
        web.get("/", index),
        web.get("/login", login),
        web.get("/callback", callback),
        web.get("/logout", logout),
        web.get("/api/me", api_me),
        web.get("/api/members", api_members),
        web.get("/api/events", api_list_events),
        web.post("/api/events", api_create_event),
        web.put("/api/events/{event}", api_update_event),
        web.delete("/api/events/{event}", api_delete_event),
        web.get("/api/duties", api_get_duties),
        web.put("/api/duties/{event}/{day}", api_set_duty),
        web.get("/api/export", api_export),
        web.static("/static", STATIC_DIR),
    ])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, bot.config.web_host, bot.config.web_port).start()
    log.info("Web interface on http://%s:%s", bot.config.web_host, bot.config.web_port)
