"""Device > Phone: the desk phones, and each one's Remote Control page (a part of AdminViews).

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
import dataclasses
import hashlib
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import resources
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from ciscoapps_client import texts
from ciscoapps_client.forms import Cell, Fact, Group
from ciscoapps_client.lists import Column, ListRow, listing
from ciscoapps_client.pages import VIOLATION, Button
from ciscoapps_client.web import CSRF_HEADER, SMALL_BODY
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from ciscoprc.cucm.phones import Phone
from ciscoprc.phone import keys as phone_keys
from ciscoprc.remote import SETTLE_SECONDS, RemoteError, Screen, not_done
from ciscoprc.server import account_off

if TYPE_CHECKING:
    from ciscoapps_client import Session

    from ciscoprc.cucm.risport import Registration

log = logging.getLogger(__name__)

REMOTE_SCRIPT = "/static/remote.js"
PHONES_PATH = "/phones"
PHONES_NOT_READ = ("Reading the phones in CUCM fails ({tries}). {text} Cisco PRC tries again every 30 seconds; its log "
                   "says more (journalctl -u cisco-prc).")
REGISTRATIONS_NOT_READ = ("Reading in CUCM where the phones are registered fails ({tries}). {text} Cisco PRC tries again "
                          "every 30 seconds; its log says more (journalctl -u cisco-prc).")
SCREEN_WAIT_SECONDS = 15  # the page waits this long for the phone's screen (an older phone takes a few seconds)
RELOAD_WAIT_SECONDS = 8  # and this long for CUCM, when it reads the phones again
JSON_ACCEPT = "application/json"  # remote.js's requests ask for JSON; a plain form gets a redirect
NUMBER_MAX = 64

COLUMNS = (
    Column("name", "Device Name(Line)"),
    Column("description", "Description"),
    Column("model", "Device Type"),
    Column("pool", "Device Pool"),
    Column("numbers", "Directory Numbers"),
    Column("status", "Status"),
    Column("ip", "IPv4 Address"),
    Column("control", "Remote Control"),
)
SEARCH = ("name", "description", "number", "model", "pool", "owner", "ip")
SEARCH_WORDS = {"name": "Device Name", "number": "Directory Number", "owner": "Owner User ID", "ip": "IP Address"}

# What the pages say.
NOT_READ = "The phones have not been read in CUCM yet: try again in a moment."
NOT_READ_YET = "The phones have not been read in CUCM yet: refresh the page in a moment."  # on the list itself
READ_ON = "Phones read in CUCM on {when}"
NOT_REGISTERED_YET = "Where the phones are registered has not been read yet: refresh the page in a moment."
NO_PHONE = "No desk phone in CUCM."
NO_PHONE_YET = "No phone read yet."
NOT_IN_CUCM = "This phone is not in CUCM (or no longer is)."
GONE = "This phone is not in CUCM (or no longer is), as Cisco PRC last read it."
NOT_CONTROLLED = ("The remote control account {user} does not control {name}: in Cisco Unified CM Administration, add "
                  "{name} to its Controlled Devices (see the documentation, “CUCM setup”). Cisco PRC reads them "
                  "again every 5 minutes.")
NOT_REGISTERED = "{name} is not registered with CUCM (RisPort70: {status}): Cisco PRC cannot reach it."
NO_REGISTRATION = ("Cisco PRC does not know where {name} is registered yet (RisPort70 not read for a while): try "
                   "again in a moment.")
REGISTRATIONS_STOPPED = ("Cisco PRC cannot read CUCM now, and no longer knows where {name} is registered: nothing is "
                         "sent to it.")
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
    controlled: bool = True  # by the remote control account


def _registration_text(reg: Registration | None) -> str:
    if reg is None:
        return "Unknown"
    return reg.status + (f" with {reg.node}" if reg.node and reg.registered else "")


def _lines(cells: list[Cell]) -> Any:
    """Several texts of one cell, one under the other."""
    return dataclasses.replace(cells[0], more=tuple(cells[1:])) if cells else ""


def _data_uri(png: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


class PhonePages:
    """“Find and List Phones” and “Phone Remote Control” (a part of AdminViews)."""

    def _load_remote_js(self) -> None:
        self._remote_js = resources.files("ciscoprc.web").joinpath("static/remote.js").read_bytes()
        self._remote_js_version = hashlib.sha256(self._remote_js).hexdigest()[:12]

    def phone_routes(self) -> list[Route]:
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

    def _phone_values(self) -> tuple[dict, dict]:
        """What the list searches and sorts by: the texts of a phone, and the sort keys that are no text."""
        state, inventory = self.state, self.state.inventory

        def ips(phone: Phone) -> tuple[str, ...]:
            reg = state.registration(phone.name)
            return tuple(reg.ips) if reg is not None else ()

        def numbers(phone: Phone) -> list[str]:
            return [line.dn for line in phone.lines]

        def status(phone: Phone) -> tuple[int, str]:
            reg = state.registration(phone.name)
            return (0 if reg is not None and reg.registered else 1, _registration_text(reg).casefold())

        return {
            "name": lambda p: p.name,
            "description": lambda p: p.description,
            "number": numbers,
            "numbers": numbers,
            "model": lambda p: p.model,
            "pool": lambda p: p.pool,
            "owner": lambda p: p.owner,
            "ip": ips,
        }, {
            "status": status,
            "control": lambda p: 0 if inventory is not None and inventory.controls(p.name) else 1,
        }

    def _phone_row(self, phone: Phone) -> ListRow:
        reg = self.state.registration(phone.name)
        return ListRow([
            Cell(phone.name, to=f"{PHONES_PATH}/{quote(phone.name, safe='')}"),
            phone.description,
            phone.model,
            phone.pool,
            _lines([Cell(line.dn, icon="line") for line in phone.lines]),
            _registration_text(reg),
            ", ".join(reg.ips) if reg is not None else "",
            "Controlled" if self.state.inventory.controls(phone.name) else "Not controlled",
        ])

    async def phones(self, request: Request) -> Response:
        """“Find and List Phones”: the desk phones as Cisco PRC last read them (CUCM, RisPort70)."""
        session, refused = await self._guard(request, post=False)
        if refused is not None:
            return refused
        state = self.state
        inventory = state.inventory
        listed = sorted(inventory.phones.values(), key=lambda p: p.key) if inventory is not None else []
        found = listing(request.query_params, session.lists, "phones", path=PHONES_PATH, columns=COLUMNS, search=SEARCH,
                        words=SEARCH_WORDS)
        shown = found.show(listed, *self._phone_values())
        read_at = self._read_at(state.phones_age())
        messages = [*found.result]
        if read_at is not None:
            messages.append(("info", READ_ON.format(when=self.when(read_at))))
            if listed and state.registrations_at is None and not (state.jobs.get("registrations") or {}).get("error"):
                messages.append(("warning", NOT_REGISTERED_YET))
        elif self._reading():
            messages.append(("warning", NOT_READ_YET))
        # Why the phones are not read, or no longer: said, not "in a moment" forever.
        messages += [*self._failing("phones", PHONES_NOT_READ), *self._failing("registrations", REGISTRATIONS_NOT_READ)]
        if inventory is not None:
            problem = self._account_off()
            if problem:
                messages.append(("warning", problem))
        paused = state.remote.retry_in()
        if paused:
            messages.append(("error", state.remote.paused_text(paused)))
        return self.page(
            "ciscoapps/findlist.html", session, title="Find and List Phones", topic="phones", messages=messages,
            listing=found, rows=[self._phone_row(phone) for phone in shown], name="Phone",
            empty=NO_PHONE_YET if inventory is None else NO_PHONE)

    def _failing(self, job: str, text: str) -> list[tuple[str, str]]:
        """What to say of a job (server.State.jobs) whose last read of CUCM failed. A refused password is said on
        every page already (_cucm_notice)."""
        status = self.state.jobs.get(job) or {}
        if not status.get("error") or status.get("paused"):
            return []
        tries = status.get("failures") or 1
        return [("error", text.format(text=status["text"], tries=f"{tries} {texts.plural('try', 'tries', tries)}"))]

    def _reading(self) -> bool:
        """The phones are not read yet, and will be in a moment: nothing keeps Cisco PRC from it."""
        state = self.state
        return state.inventory is None and state.cucm is not None and not (state.jobs.get("phones") or {}).get("error")

    def _account_off(self) -> str | None:
        """Why no phone at all can be controlled, None when nothing is wrong with the remote control account."""
        remote = self.state.remote
        return account_off(remote.why if remote.client is None else "", self.state.inventory)

    @staticmethod
    def _read_at(age: float | None) -> str | None:
        return None if age is None else datetime.fromtimestamp(time.time() - age, UTC).isoformat()

    # ----- one phone -----------------------------------------------------------------------

    async def _target(self, session: Session, name: str) -> Target | None:
        """The phone named in the address, and whether requests may go to it; None: not a desk
        phone of CUCM. A phone not found, or not controlled yet, makes Cisco PRC read the phones
        again (at most every 30 seconds): it may have been added a moment ago."""
        state = self.state
        inventory = state.inventory
        if inventory is None:
            return None
        phone = inventory.get(name)
        if phone is None or not inventory.controls(phone.name):
            await self.bounded(session, state.reload_phones(), seconds=RELOAD_WAIT_SECONDS)
            inventory = state.inventory
            phone = None if inventory is None else inventory.get(name)  # None: another CUCM was set meanwhile
            if phone is None:
                return None
        reg = state.registration(phone.name)
        if not inventory.controls(phone.name):
            problem = self._account_off() or NOT_CONTROLLED.format(user=inventory.account, name=phone.name)
            return Target(phone, reg, None, problem, 409, controlled=False)
        if reg is None:
            text = REGISTRATIONS_STOPPED if self._cucm_notice() else NO_REGISTRATION  # the notice is on every page
            return Target(phone, reg, None, text.format(name=phone.name), 503)
        if not reg.registered:
            return Target(phone, reg, None, NOT_REGISTERED.format(name=phone.name, status=reg.status), 409)
        if not reg.ips:
            return Target(phone, reg, None, NO_IP.format(name=phone.name), 409)
        if state.remote.client is None:
            return Target(phone, reg, None, state.remote.why, 503)
        return Target(phone, reg, reg.ips[0], None, 200)

    async def _screen(self, session: Session, target: Target) -> tuple[Screen | None, str]:
        """The phone's screen now, or (None, why not)."""
        if target.ip is None:
            return None, target.problem

        async def take() -> tuple[Screen | None, str]:
            try:
                return await self.state.remote.screenshot(target.phone.name, target.ip), ""
            except RemoteError as exc:
                return None, str(exc)

        found = await self.bounded(session, take(), seconds=SCREEN_WAIT_SECONDS)
        return found or (None, SCREEN_SLOW.format(name=target.phone.name))

    def _time(self, iso: str) -> str:
        """"10:32:05 CET": the time of a screen, to the second, in the pages' time zone."""
        moment = datetime.fromisoformat(iso).astimezone(self._zone())
        return f"{moment:%H:%M:%S} {self.when(iso).rsplit(' ', 1)[-1]}"

    def _no_phone(self, session: Session, *, wants_json: bool = False) -> Response:
        """_target found none: 404, unless the phones were not read yet (after a start, or with another CUCM)."""
        unread = self.state.inventory is None
        if wants_json:
            text = self._cucm_notice() or NOT_READ if unread else NOT_IN_CUCM
            return JSONResponse({"ok": False, "error": text, "text": text}, status_code=503 if unread else 404,
                                headers=self._headers)
        if unread:
            return self._redirect(PHONES_PATH)  # the list says why
        return self.missing(session, title="Phone Remote Control", key="", related=[("phones", "Back To Find/List")],
                            topic="phones", text=GONE)

    async def phone_page(self, request: Request) -> Response:
        """“Phone Remote Control”: the phone's facts, its screen as it is now and its keys."""
        session, refused = await self._guard(request, post=False)
        if refused is not None:
            return refused
        target = await self._target(session, request.path_params["name"])
        if target is None:
            return self._no_phone(session)
        screen, problem = await self._screen(session, target)
        phone, path = target.phone, f"{PHONES_PATH}/{target.phone.name}"
        line_keys = [(line, phone_keys.KEYS.get(f"Line{line.index}")) for line in phone.lines]
        return self.page(
            "phone.html", session, title="Phone Remote Control", topic="remote-control",
            related=[("phones", "Back To Find/List"), ("settings_remote", "Remote Control Settings")],
            buttons=[Button("Refresh", "refresh", to=path, bottom=False)],
            messages=[("error", problem)] if problem else [],
            groups=[self._phone_facts(target)],
            phone=phone,
            path=path,
            controllable=target.ip is not None,
            picture=screen.picture if screen is not None else None,
            image=_data_uri(screen.picture.png) if screen is not None else "",
            taken_at=self._time(screen.taken_at) if screen is not None else "",
            softkeys=phone_keys.SOFTKEYS,
            navigation_keys=phone_keys.NAVIGATION,
            keypad=phone_keys.KEYPAD,
            features=phone_keys.FEATURES,
            call_keys=phone_keys.call_keys(phone.model),
            audio=phone_keys.AUDIO,
            line_keys=[(line, key) for line, key in line_keys if key is not None],
            live_seconds=self.state.cfg.phones.live_view_seconds,
            remote_js=f"{self.base}{REMOTE_SCRIPT}?v={self._remote_js_version}",
        )

    def _phone_facts(self, target: Target) -> Group:
        phone, reg, account = target.phone, target.registration, self.state.cfg.phones.control_user
        lines = _lines([Cell(f"{line.index}: {line.shown}{f' ({line.partition})' if line.partition else ''}", icon="line")
                        for line in phone.lines])
        controls = "controls" if target.controlled else "does not control"
        return Group("Phone Information", [
            Fact("Device Name", phone.name),
            Fact("Description", phone.description),
            Fact("Device Type", phone.model),
            Fact("Device Pool", phone.pool),
            Fact("Owner User ID", phone.owner or "none"),
            Fact("Lines", lines.text, icon=lines.icon, more=lines.more) if lines else Fact("Lines", "none"),
            Fact("Status", _registration_text(reg)),
            Fact("IP Address", ", ".join(reg.ips) if reg is not None and reg.ips else "none"),
            Fact("Remote Control Account", f"{account} ({controls} {phone.name})" if account else "none"),
        ])

    async def phone_screen(self, request: Request) -> Response:
        """The live view: the screen as a data: URI, in JSON. The session is checked but not
        refreshed: watching a phone is not a use of the session (its inactivity box still opens)."""
        if not self._https(request):
            return self._refuse(403, "HTTPS only.")
        site = request.headers.get("sec-fetch-site")
        if site is not None and site != "same-origin":
            return self._refuse(403, "Refused (another site).")
        session, refused = await self._guard(request, post=False, refresh=False)
        if refused is not None:
            return self._refused_json(request, refused)
        if not session.check_csrf(request.headers.get(CSRF_HEADER)):
            return JSONResponse({"stale": True}, status_code=409, headers=self._headers)
        target = await self._target(session, request.path_params["name"])
        if target is None:
            return self._no_phone(session, wants_json=True)
        if target.ip is None:
            return JSONResponse({"error": target.problem}, status_code=target.status, headers=self._headers)
        screen, problem = await self._screen(session, target)
        if screen is None:
            return JSONResponse({"error": problem}, status_code=502, headers=self._headers)
        picture = screen.picture
        return JSONResponse({"image": _data_uri(picture.png), "width": picture.width, "height": picture.height,
                             "taken_at": self._time(screen.taken_at)}, headers=self._headers)

    def _refused_json(self, request: Request, refused: Response) -> Response:
        """_guard's refusal, as remote.js reads it: 401 with where the page goes once the session ended, 503 with
        what to say while cisco-apps does not answer."""
        if refused.status_code == 303:
            return self._session_over(request, refused.headers["location"].removeprefix(self.site))
        if refused.status_code == 503:
            text = bytes(refused.body).decode()
            return JSONResponse({"ok": False, "error": text, "text": text}, status_code=503, headers=self._headers)
        return refused

    @staticmethod
    def _wants_json(request: Request) -> bool:
        return JSON_ACCEPT in (request.headers.get("accept") or "")

    async def _send(self, request: Request, session: Session, uris: list[str], what: str) -> Response:
        """A key or a number for the phone, from a form already checked (_key_form): the phone's checks,
        then remote.py. JSON for remote.js, else back to the page with what happened."""
        name = request.path_params["name"]
        wants_json = self._wants_json(request)
        target = await self._target(session, name)
        if target is None:
            return self._no_phone(session, wants_json=wants_json)
        back = f"{PHONES_PATH}/{target.phone.name}"

        def answer(status: int, text: str, kind: str) -> Response:
            if wants_json:
                return JSONResponse({"ok": kind == "info", "text": text}, status_code=status, headers=self._headers)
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
        return answer(200, SENT.format(what=what, name=target.phone.name), "info")

    async def _key_form(self, request: Request) -> tuple[Session | None, dict[str, str], Response | None]:
        """The key or dial form, once checked as every form (the session, the Origin, its size, its CSRF token; not
        single-use: a key may be pressed twice): (the session, its fields, None), or the response to send."""
        session, refused = await self._guard(request, post=True)
        if refused is not None:
            return None, {}, self._refused_json(request, refused) if self._wants_json(request) else refused
        length = request.headers.get("content-length")
        if length is None or not length.isdigit() or int(length) > 4096:
            return None, {}, self.refusal(request, 413)
        form = await request.form(max_files=0, max_fields=4, max_part_size=256)
        if not session.check_csrf(str(form.get("csrf") or "")):
            if self._wants_json(request):  # as the live view
                return None, {}, JSONResponse({"stale": True}, status_code=409, headers=self._headers)
            return None, {}, self.refusal(request, 403, VIOLATION)
        return session, {k: str(v) for k, v in form.items()}, None

    async def phone_key(self, request: Request) -> Response:
        """Press one key (KEYS) of the phone."""
        session, form, refused = await self._key_form(request)
        if refused is not None:
            return refused
        key = phone_keys.KEYS.get(form.get("key", ""))
        if key is None:
            return self.refusal(request, 400, UNKNOWN_KEY)
        return await self._send(request, session, [key.uri], f"“{key.title or key.label}”")

    async def phone_dial(self, request: Request) -> Response:
        """Dial a number on the phone (Dial:<number>: the phone goes off-hook on its first line)."""
        session, form, refused = await self._key_form(request)
        if refused is not None:
            return refused
        uri = phone_keys.dial_uri(form.get("number", "")[:NUMBER_MAX])
        if uri is None:
            if self._wants_json(request):
                return JSONResponse({"ok": False, "text": BAD_NUMBER}, status_code=400, headers=self._headers)
            session.flash.append(("error", BAD_NUMBER))
            return self._redirect(f"{PHONES_PATH}/{request.path_params['name']}")
        return await self._send(request, session, [uri], f"Dial {uri.removeprefix('Dial:')}")
