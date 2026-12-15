"""Device > Phone: the desk phones, and each one's Remote Control page (a mixin of AdminViews).

    GET  /ui/phones                    “Find and List Phones”: every desk phone of CUCM, its registration
                                       and whether the remote control account controls it
    GET  /ui/phones/<name>             “Phone Remote Control”: its screen (taken when the page loads) and
                                       its keys
    GET  /ui/phones/<name>/screen      the live view (static/remote.js): {"image": a PNG as a data: URI,
                                       ...}; not a use of the session
    POST /ui/phones/<name>/key         press one key (phone/keys.py: KEYS)
    POST /ui/phones/<name>/dial        dial a number
    GET  /ui/static/remote.js          the live view's script

Every page works without the script: the screen is in the page (a data: URI, which the CSP's
img-src allows), each key is a form button, and a key sent goes back to the page, which shows the
screen as the phone redrew it. The script only saves the page load: it sends the same forms with
fetch() and reads the screen again (at once after a key, every phones.live_view_seconds while
“Start Live View” is on and the tab is visible).

A request reaches a phone only if: the phone is a desk phone of CUCM, the remote control
account controls it (as Cisco PRC last read its Controlled Devices), and RisPort70 last saw it
registered, with an IP address (the address is never taken from the request). See remote.py
for the remote control account's password and what happens when a phone refuses it.

The key and dial forms check the session's CSRF token and the Origin, as every form, but not a
single-use form token: pressing the same key twice is two presses. The live view's GET checks the
token in its header. Each key and number sent is logged with the admin's user ID (remote.py).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import resources
from typing import TYPE_CHECKING

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from ciscoprc.cucm.phones import Phone, account_problem
from ciscoprc.phone import keys as phone_keys
from ciscoprc.remote import SETTLE_SECONDS, RemoteError, Screen, not_done
from ciscoprc.web import findlist
from ciscoprc.web.findlist import SEARCH_OPS, matches, text_key

if TYPE_CHECKING:
    from ciscoprc.cucm.risport import Registration
    from ciscoprc.web.sessions import Session

log = logging.getLogger(__name__)

REMOTE_SCRIPT = "/static/remote.js"
PHONES_PATH = "/phones"
PHONES_NOT_READ = ("Reading the phones in CUCM fails: {error} ({tries} tries). Cisco PRC tries again every 30 "
                   "seconds; its log says more (journalctl -u cisco-prc).")
SCREEN_WAIT_SECONDS = 15  # the page waits this long for the phone's screen (an older phone takes a few seconds)
JSON_ACCEPT = "application/json"  # remote.js's requests ask for JSON; a plain form gets a redirect
NUMBER_MAX = 64

# “Find and List Phones”: its search fields and its columns' sorts.
PHONE_FIELDS = {
    "name": "Device Name",
    "description": "Description",
    "number": "Directory Number",
    "model": "Device Type",
    "pool": "Device Pool",
    "owner": "Owner User ID",
    "ip": "IP Address",
}

# What the pages say.
NOT_READ = "The phones have not been read in CUCM yet: try again in a moment."
NOT_CONTROLLED = ("The remote control account {user} does not control {name}: in Cisco Unified CM Administration, add "
                  "{name} to its Controlled Devices (see the README, “CUCM setup”). Cisco PRC reads them again every "
                  "5 minutes.")
NOT_REGISTERED = "{name} is not registered with CUCM (RisPort70: {status}): Cisco PRC cannot reach it."
NO_REGISTRATION = ("Cisco PRC does not know where {name} is registered yet (RisPort70 not read for a while): try "
                   "again in a moment.")
NO_IP = "{name} is registered, but RisPort70 gives no IP address for it."
SCREEN_SLOW = "{name} has not sent its screen yet: refresh the page in a moment."
UNKNOWN_KEY = "This key does not exist."
BAD_NUMBER = "Type a number of 1 to 32 digits (0-9, * and #, a + in front)."
SENT = "{what} sent to {name}."


@dataclass(frozen=True)
class Target:
    """A phone as the Remote Control page shows it, and whether a request may go to it."""

    phone: Phone
    registration: Registration | None
    ip: str | None  # where requests go; None: none may (problem says why)
    problem: str | None
    status: int  # the HTTP status of a refused request


def _registration_text(reg: Registration | None) -> str:
    if reg is None:
        return "Unknown"
    return reg.status + (f" with {reg.node}" if reg.node and reg.registered else "")


def _data_uri(png: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


class PhonePages:
    """“Find and List Phones” and “Phone Remote Control” (a mixin of AdminViews)."""

    def _load_remote_js(self) -> None:
        self._remote_js = resources.files("ciscoprc.web").joinpath("static/remote.js").read_bytes()
        self._remote_js_version = hashlib.sha256(self._remote_js).hexdigest()[:12]

    def phone_routes(self) -> list:
        from starlette.routing import Route  # noqa: PLC0415

        from ciscoprc.web.views import SMALL_BODY  # noqa: PLC0415 - views imports this module

        return [
            Route(f"/ui{PHONES_PATH}", self.phones),
            Route(f"/ui{PHONES_PATH}/{{name}}", self.phone_page),
            Route(f"/ui{PHONES_PATH}/{{name}}/screen", self.phone_screen),
            Route(f"/ui{PHONES_PATH}/{{name}}/key", self.phone_key, methods=["POST"], max_body_size=SMALL_BODY),
            Route(f"/ui{PHONES_PATH}/{{name}}/dial", self.phone_dial, methods=["POST"], max_body_size=SMALL_BODY),
            Route(f"/ui{REMOTE_SCRIPT}", self.remote_script),
        ]

    async def remote_script(self, request: Request) -> Response:
        """static/remote.js, the live view: allowed by the CSP at this exact address."""
        return Response(self._remote_js, media_type="text/javascript",
                        headers={"Cache-Control": "max-age=3600", "X-Content-Type-Options": "nosniff"})

    # ----- the list ------------------------------------------------------------------------

    def _phone_values(self, phone: Phone, field: str) -> list[str]:
        if field == "description":
            return [phone.description]
        if field == "number":
            return [line.dn for line in phone.lines]
        if field == "model":
            return [phone.model]
        if field == "pool":
            return [phone.pool]
        if field == "owner":
            return [phone.owner]
        if field == "ip":
            reg = self.state.registration(phone.name)
            return list(reg.ips) if reg is not None else []
        return [phone.name]

    def _phone_sorts(self) -> dict:
        state = self.state
        inventory = state.inventory

        def status(phone: Phone):
            reg = state.registration(phone.name)
            return (0 if reg is not None and reg.registered else 1, _registration_text(reg).casefold())

        def ip(phone: Phone):
            reg = state.registration(phone.name)
            return text_key(reg.ips[0] if reg is not None and reg.ips else "")

        return {
            "name": lambda p: p.key,
            "description": lambda p: text_key(p.description),
            "model": lambda p: text_key(p.model),
            "pool": lambda p: text_key(p.pool),
            "numbers": lambda p: text_key(p.numbers),
            "status": status,
            "ip": ip,
            "control": lambda p: 0 if inventory is not None and inventory.controls(p.name) else 1,
        }

    async def phones(self, request: Request) -> Response:
        """“Find and List Phones”: the desk phones as Cisco PRC last read them (CUCM, RisPort70)."""
        session, refused = await self._guard(request, post=False)
        if refused is not None:
            return refused
        state = self.state
        inventory = state.inventory
        listed = sorted(inventory.phones.values(), key=lambda p: p.key) if inventory is not None else []
        sorts = self._phone_sorts()
        found = findlist.listing(request.query_params, session.lists, "phones", path=PHONES_PATH, fields=PHONE_FIELDS,
                                 default_field="name", sorts=sorts, default_sort="name")
        shown = found.show(listed, lambda p: matches(self._phone_values(p, found.field), found.op, found.query), sorts)
        notes = []
        if inventory is not None:
            problem = account_problem(inventory)
            if problem:
                notes.append(("warning", problem))
        else:
            job = state.jobs.get("phones") or {}
            if job.get("error"):  # why they were never read: said, not "in a moment" forever
                notes.append(("error", PHONES_NOT_READ.format(error=str(job["error"])[:300],
                                                              tries=job.get("failures") or 1)))
        paused = state.remote.retry_in()
        if paused:
            notes.append(("error", state.remote.paused_text(paused)))
        elif state.remote.client is None and inventory is not None and not account_problem(inventory):
            notes.append(("warning", "The remote control account's password is not set (System > Remote Control "
                                     "Settings): the screens and keys cannot be used."))
        return self._render(
            "phones.html",
            session,
            title="Find and List Phones",
            phones=[(p, state.registration(p.name), inventory.controls(p.name)) for p in shown],
            listed=len(listed),
            listing=found,
            fields=PHONE_FIELDS,
            ops=SEARCH_OPS,
            notes=notes,
            read_at=self._read_at(state.phones_age()),
            registrations_at=self._read_at(state.registrations_age()),
            account=state.cfg.phones.control_user,
            controlled=inventory.controlled_phones if inventory is not None else 0,
        )

    @staticmethod
    def _read_at(age: float | None) -> str | None:
        return None if age is None else datetime.fromtimestamp(time.time() - age, UTC).isoformat()

    # ----- one phone -----------------------------------------------------------------------

    async def _target(self, name: str) -> Target | None:
        """The phone named in the address, and whether requests may go to it; None: not a desk
        phone of CUCM. A phone not found, or not controlled yet, makes Cisco PRC read the phones
        again (at most every 30 seconds): it may have been added a moment ago."""
        state = self.state
        inventory = state.inventory
        if inventory is None:
            return None
        phone = inventory.get(name)
        if phone is None or not inventory.controls(phone.name):
            await self._bounded_quiet(state.reload_phones(), 8)
            inventory = state.inventory
            phone = inventory.get(name)
            if phone is None:
                return None
        reg = state.registration(phone.name)
        if not inventory.controls(phone.name):
            problem = account_problem(inventory) or NOT_CONTROLLED.format(user=inventory.account, name=phone.name)
            return Target(phone, reg, None, problem, 409)
        if reg is None:
            return Target(phone, reg, None, NO_REGISTRATION.format(name=phone.name), 503)
        if not reg.registered:
            return Target(phone, reg, None, NOT_REGISTERED.format(name=phone.name, status=reg.status), 409)
        if not reg.ips:
            return Target(phone, reg, None, NO_IP.format(name=phone.name), 409)
        if state.remote.client is None:
            return Target(phone, reg, None, "The remote control account's password is not set (System > Remote "
                                            "Control Settings).", 503)
        return Target(phone, reg, reg.ips[0], None, 200)

    async def _bounded_quiet(self, work, wait: float) -> None:
        """Wait for a background read at most `wait` seconds; it goes on after that."""
        task = asyncio.ensure_future(work)
        self._cucm_tasks.add(task)
        task.add_done_callback(self._cucm_tasks.discard)
        try:
            await asyncio.wait_for(asyncio.shield(task), wait)
        except TimeoutError:
            pass

    async def _screen(self, target: Target, wait: float) -> tuple[Screen | None, str | None]:
        """The phone's screen now, or (None, why not)."""
        if target.ip is None:
            return None, target.problem

        async def take():
            try:
                return await self.state.remote.screenshot(target.phone.name, target.ip)
            except RemoteError as exc:
                return exc

        task = asyncio.ensure_future(take())
        self._cucm_tasks.add(task)
        task.add_done_callback(self._cucm_tasks.discard)
        try:
            found = await asyncio.wait_for(asyncio.shield(task), wait)
        except TimeoutError:
            return None, SCREEN_SLOW.format(name=target.phone.name)
        if isinstance(found, RemoteError):
            return None, str(found)
        return found, None

    def _time(self, iso: str) -> str:
        local = self._local(iso)
        return str(iso) if local is None else f"{local[0]:%H:%M:%S} {local[1]}"

    async def phone_page(self, request: Request) -> Response:
        """“Phone Remote Control”: the phone's facts, its screen as it is now and its keys."""
        session, refused = await self._guard(request, post=False)
        if refused is not None:
            return refused
        if self.state.inventory is None:
            session.flash.append(("warning", NOT_READ))
            return self._redirect(PHONES_PATH)
        target = await self._target(request.path_params["name"])
        if target is None:
            return await self._not_found(session, request)
        screen, problem = await self._screen(target, SCREEN_WAIT_SECONDS)
        phone = target.phone
        line_keys = [(line, phone_keys.KEYS.get(f"Line{line.index}")) for line in phone.lines]
        return self._render(
            "phone.html",
            session,
            title="Phone Remote Control",
            phone=phone,
            reg=target.registration,
            registration=_registration_text(target.registration),
            target=target,
            problem=problem if target.problem is None else target.problem,
            controllable=target.ip is not None,
            screen=screen,
            image=_data_uri(screen.picture.png) if screen is not None else None,
            taken_at=self._time(screen.taken_at) if screen is not None else None,
            softkeys=phone_keys.SOFTKEYS,
            navigation=phone_keys.NAVIGATION,
            keypad=phone_keys.KEYPAD,
            features=phone_keys.FEATURES,
            call_keys=phone_keys.call_keys(phone.model),
            audio=phone_keys.AUDIO,
            line_keys=[(line, key) for line, key in line_keys if key is not None],
            account=self.state.cfg.phones.control_user,
            controls=self.state.inventory.controls(phone.name),
            live_seconds=self.state.cfg.phones.live_view_seconds,
            remote_js=f"{self.base}{REMOTE_SCRIPT}?v={self._remote_js_version}",
            path=f"{PHONES_PATH}/{phone.name}",
        )

    async def phone_screen(self, request: Request) -> Response:
        """The live view: the screen as a data: URI, in JSON. The session is checked but not
        refreshed: watching a phone is not a use of the session (its inactivity box still opens)."""
        if not self._https(request):
            return self._refuse(403, "HTTPS only.")
        site = request.headers.get("sec-fetch-site")
        if site is not None and site != "same-origin":
            return self._refuse(403, "Refused (another site).")
        from ciscoprc.web.views import CSRF_HEADER  # noqa: PLC0415 - views imports this module

        quiet = self._session(request, refresh=False)
        if quiet is not None and not quiet.check_csrf(request.headers.get(CSRF_HEADER) or ""):
            return JSONResponse({"stale": True}, status_code=409, headers=self._headers)
        session, refused = await self._guard(request, post=False, refresh=False)
        if refused is not None:
            return self._session_over(refused) if refused.status_code == 303 else refused
        target = await self._target(request.path_params["name"])
        if target is None:
            return JSONResponse({"error": "This phone is not in CUCM (or no longer is)."}, status_code=404,
                                headers=self._headers)
        if target.ip is None:
            return JSONResponse({"error": target.problem}, status_code=target.status, headers=self._headers)
        screen, problem = await self._screen(target, SCREEN_WAIT_SECONDS)
        if screen is None:
            return JSONResponse({"error": problem}, status_code=502, headers=self._headers)
        picture = screen.picture
        return JSONResponse({"image": _data_uri(picture.png), "width": picture.width, "height": picture.height,
                             "taken_at": self._time(screen.taken_at)}, headers=self._headers)

    async def _send(self, request: Request, uris: list[str], what: str) -> Response:
        """A key or a number for the phone: the checks of a form (CSRF, Origin), the phone's,
        then remote.py. JSON for remote.js, else back to the page with what happened."""
        name = request.path_params["name"]
        wants_json = JSON_ACCEPT in (request.headers.get("accept") or "")
        session, refused = await self._guard(request, post=True)
        if refused is not None:
            if wants_json and refused.status_code == 303:
                return self._session_over(refused)
            return refused
        target = await self._target(name)
        if target is None:
            return await self._not_found(session, request) if not wants_json else JSONResponse(
                {"error": "This phone is not in CUCM (or no longer is)."}, status_code=404, headers=self._headers)
        back = f"{PHONES_PATH}/{target.phone.name}"

        def answer(status: int, text: str, kind: str) -> Response:
            if wants_json:
                return JSONResponse({"ok": kind == "ok", "text": text}, status_code=status, headers=self._headers)
            session.flash.append((kind, text))
            return self._redirect(back)

        if target.ip is None:
            return answer(target.status, target.problem, "error")
        try:
            results = await self.state.remote.execute(target.phone.name, target.ip, uris, who=session.userid)
        except RemoteError as exc:
            return answer(exc.status, str(exc), "error")
        failed = not_done(results)
        if failed:
            return answer(200, f"{target.phone.name} did not do it: {failed}.", "warning")
        await asyncio.sleep(SETTLE_SECONDS)  # the phone redraws its screen: the next screenshot shows it
        return answer(200, SENT.format(what=what, name=target.phone.name), "ok")

    async def _post_form(self, request: Request) -> tuple[dict | None, Response | None]:
        """The key or dial form: its size and CSRF token (not single-use: a key may be pressed twice)."""
        length = request.headers.get("content-length")
        if length is None or not length.isdigit() or int(length) > 4096:
            return None, self._refuse(413, "Request too large.")
        form = await request.form(max_files=0, max_fields=4, max_part_size=256)
        session = self._session(request, refresh=False)
        if session is not None and not session.check_csrf(str(form.get("csrf") or "")):
            return None, self._refuse(403, "Form refused (expired page): reload the page and try again.")
        return {k: str(v) for k, v in form.items()}, None

    async def phone_key(self, request: Request) -> Response:
        """Press one key (KEYS) of the phone."""
        if not self._https(request):
            return self._refuse(403, "HTTPS only.")
        form, refused = await self._post_form(request)
        if refused is not None:
            return refused
        key = phone_keys.KEYS.get(form.get("key", ""))
        if key is None:
            return self._refuse(400, UNKNOWN_KEY)
        return await self._send(request, [key.uri], f"“{key.title or key.label}”")

    async def phone_dial(self, request: Request) -> Response:
        """Dial a number on the phone (Dial:<number>: the phone goes off-hook on its first line)."""
        if not self._https(request):
            return self._refuse(403, "HTTPS only.")
        form, refused = await self._post_form(request)
        if refused is not None:
            return refused
        typed = form.get("number", "")[:NUMBER_MAX]
        uri = phone_keys.dial_uri(typed)
        if uri is None:
            wants_json = JSON_ACCEPT in (request.headers.get("accept") or "")
            if wants_json:
                return JSONResponse({"ok": False, "text": BAD_NUMBER}, status_code=400, headers=self._headers)
            session = self._session(request, refresh=False)
            if session is None:
                return self._login_again(request)
            session.flash.append(("error", BAD_NUMBER))
            return self._redirect(f"{PHONES_PATH}/{request.path_params['name']}")
        return await self._send(request, [uri], f"Dial {uri.removeprefix('Dial:')}")

