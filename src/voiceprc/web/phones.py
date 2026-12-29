"""Device > Phone: the desk phones, and each one's Remote Control page (a part of AdminViews).

    GET  /ui/phones                    “Find and List Phones”: every desk phone of CUCM, its registration
                                       and whether the remote control account controls it
    GET  /ui/phones/<name>             “Remote Control”: its screen (taken when the page loads) and
                                       its keys
    GET  /ui/phones/<name>/screen      the live view (static/remote.js): {"image": a PNG as a data: URI,
                                       "status": the lines of the Status box...}; not a use of the session
    POST /ui/phones/<name>/key         press one key (phone/keys.py: KEYS)
    POST /ui/phones/<name>/dial        dial a number
    GET  /ui/static/remote.js          the live view's script

Voice Apps' kit draws the pages from what is described here; templates/phone.html adds the only part that it cannot know,
the phone's screen beside its keys.

Every page works without the script: the screen is in the page (a data: URI, which the CSP's
img-src allows), each key is a form button, and a key sent goes back to the page, which shows the
screen as the phone redrew it. The script only saves the page load: it sends the same forms with
fetch() and reads the screen again (at once after a key, every phones.live_view_seconds while
“Start Live View” is on and the tab is visible). What happened is said in the Status box, with or without the script.

A request reaches a phone only if: the phone is a desk phone of CUCM, the remote control account controls it, and CUCM
said, 15 minutes ago at most, that it is registered, with an IP address (the address is never taken from the request).
Voice Apps reads all this in CUCM; PRC asks for what a page needs, just before (server.State.look_up). See remote.py for
the remote control account's password and what happens when a phone refuses it.

The key and dial forms are checked as every form (PageKit.read_form), but a key does not use up the page's token: pressing
the same key twice is two presses. The live view's GET checks the session's token in its header. Each key and number sent
is logged with the admin's user ID (remote.py).
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import hashlib
import logging
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import resources
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from voiceapps_client import forms, texts
from voiceapps_client.forms import Cell, Fact, Field, Group, Row
from voiceapps_client.lists import Column, ListRow, listing
from voiceapps_client.pages import Button
from voiceapps_client.web import CSRF_HEADER, SMALL_BODY
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from voiceprc.cucm.phones import Phone, Registration
from voiceprc.phone import keys as phone_keys
from voiceprc.remote import SETTLE_SECONDS, RemoteError, Screen, not_done
from voiceprc.server import account_off

if TYPE_CHECKING:
    from voiceapps_client import Session

log = logging.getLogger(__name__)

REMOTE_SCRIPT = "/static/remote.js"
PHONES_PATH = "/phones"
PHONES_NOT_READ = ("The phones and who controls them cannot be read in CUCM now. {why} Voice Apps, which reads them, tries "
                   "again.")
ADDRESSES_NOT_READ = ("CUCM does not say now where all the phones are registered. {why} Voice Apps, which asks it, tries "
                      "again.")
SCREEN_WAIT_SECONDS = 15  # the page waits this long for the phone's screen (an older phone takes a few seconds)
LOOK_UP_SECONDS = 8  # and this long for CUCM's phones, when what is known of them is not young enough
JSON_ACCEPT = "application/json"  # remote.js's requests ask for JSON; a plain form gets a redirect
BACK = ("phones", "Back To Find/List")

NUMBER = Field("number", "Number", required=True, longest=64, error="1 to 32 digits: 0 to 9, * and #, a + in front.",
               help="The number that the phone dials on its primary line, as if typed on its keypad: 1 to 32 digits, * and #, "
                    "a + in front (Cisco's notes do not list the + for Dial:, so a model may refuse it). Spaces, dots, dashes, "
                    "slashes and brackets are dropped.")

TITLE, REMOTE_TOPIC = "Remote Control", "remote-control"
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
NOT_CONTROLLED = ("The remote control account {user} does not control {name}: in Cisco Unified CM Administration, add "
                  "{name} to its Controlled Devices (see the documentation, “CUCM setup”), then refresh this page: a change "
                  "shows after a minute at most.")
# The same while CUCM cannot be read: no change shows, and the reason follows (PHONES_NOT_READ).
NOT_CONTROLLED_THEN = "The remote control account {user} did not control {name} when the phones were last read."
NOT_REGISTERED = "{name} is not registered with CUCM ({status}): PRC cannot reach it."
NOWHERE = "no registration known"  # its status then
NO_REGISTRATION = ("PRC does not know where {name} is registered: nothing is sent to it. Try again in a minute. If it stays, "
                   "the phone may not have been connected since CUCM started, or its CUCM server does not answer.")
REGISTRATIONS_STOPPED = "PRC does not know where {name} is registered: nothing is sent to it. {why}"
NO_IP = "{name} is registered, but CUCM gives no IP address for it."
SCREEN_SLOW = "{name} has not sent its screen yet: refresh the page in a moment."
UNKNOWN_KEY = "This key does not exist."
SENT = "{what} sent to {name}."
REAL_CALL = "A call answered, made or ended here is a real call."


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
    if reg is None or not reg.status:
        return "Unknown"
    return reg.status + (f" with {reg.node}" if reg.node and reg.registered else "")


def _lines(cells: list[Cell]) -> Any:
    """Several texts of one cell, one under the other."""
    return dataclasses.replace(cells[0], more=tuple(cells[1:])) if cells else ""


def _sentence(text: str) -> str:
    """A reason of Voice Apps ("reading the phones in CUCM: HTTP 403"), as a sentence."""
    return text[:1].upper() + text[1:] + ("" if text.endswith((".", "!", "?")) else ".")


def _why_not(f: Field, value: str) -> str | None:
    """Why this number cannot be dialed, or None."""
    return None if phone_keys.dial_uri(value) else f.error


def _data_uri(png: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


class PhonePages:
    """“Find and List Phones” and “Remote Control” (a part of AdminViews)."""

    def _load_remote_js(self) -> None:
        self._remote_js = resources.files("voiceprc.web").joinpath("static/remote.js").read_bytes()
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
        """“Find and List Phones”: the desk phones, as Voice Apps read them in CUCM a few minutes ago at most."""
        session, refused = await self._guard(request, post=False)
        if refused is not None:
            return refused
        state = self.state
        await self.bounded(session, state.look_up_all(), seconds=LOOK_UP_SECONDS)
        inventory = state.inventory
        listed = sorted(inventory.phones.values(), key=lambda p: p.key) if inventory is not None else []
        found = listing(request.query_params, session.lists, "phones", path=PHONES_PATH, columns=COLUMNS, search=SEARCH,
                        words=SEARCH_WORDS)
        shown = found.show(listed, *self._phone_values())
        read_at = self._read_at(state.phones_age())
        messages = [*found.result]
        if read_at is not None:
            messages.append(("info", READ_ON.format(when=self.when(read_at))))
            if (listed and not state.trouble.get("addresses")
                    and all(state.registration(phone.name) is None for phone in listed)):
                messages.append(("warning", NOT_REGISTERED_YET))
        elif state.cucm_known and not state.trouble.get("phones"):
            messages.append(("warning", NOT_READ_YET))
        # Why the phones are not read, or no longer: said, not "in a moment" forever.
        messages += [("error", text.format(why=_sentence(state.trouble[what])))
                     for what, text in (("phones", PHONES_NOT_READ), ("addresses", ADDRESSES_NOT_READ))
                     if state.trouble.get(what)]
        if inventory is not None:
            problem = self._account_off()
            if problem:
                messages.append(("warning", problem))
        paused = state.remote.retry_in()
        if paused:
            messages.append(("error", state.remote.paused_text(paused)))
        return self.page(
            "voiceapps/findlist.html", session, title="Find and List Phones", topic="phones", messages=messages,
            listing=found, rows=[self._phone_row(phone) for phone in shown], name="Phone",
            empty=NO_PHONE_YET if inventory is None else NO_PHONE)

    def _account_off(self) -> str | None:
        """Why no phone at all can be controlled, None when nothing is wrong with the remote control account."""
        remote = self.state.remote
        return account_off(remote.why if remote.client is None else "", self.state.inventory)

    @staticmethod
    def _read_at(age: float | None) -> str | None:
        return None if age is None else datetime.fromtimestamp(time.time() - age, UTC).isoformat()

    # ----- one phone -----------------------------------------------------------------------

    async def _target(self, session: Session, name: str) -> Target | None:
        """The phone named in the address, and whether requests may go to it; None: not a desk phone of CUCM. A phone not
        found, or not controlled yet, makes PRC ask for the phones again (state.look_up)."""
        state = self.state
        await self.bounded(session, state.look_up(name), seconds=LOOK_UP_SECONDS)
        inventory = state.inventory
        phone = None if inventory is None else inventory.get(name)
        if phone is None:
            return None
        reg = state.registration(phone.name)
        if not inventory.controls(phone.name):
            text = NOT_CONTROLLED_THEN if state.trouble.get("phones") else NOT_CONTROLLED
            problem = self._account_off() or self._and_why(text.format(user=inventory.account, name=phone.name))
            return Target(phone, reg, None, problem, 409, controlled=False)
        if state.cucm is None:  # after a refusal, CUCM could not be asked whether the account controls the phone
            return Target(phone, reg, None, state.cucm_missing, 503)
        if reg is None:
            why = state.trouble.get("addresses") or state.trouble.get("phones")
            text = REGISTRATIONS_STOPPED.format(name=phone.name, why=_sentence(why)) if why else \
                NO_REGISTRATION.format(name=phone.name)
            return Target(phone, reg, None, text, 503)
        if not reg.registered:
            return Target(phone, reg, None, NOT_REGISTERED.format(name=phone.name, status=reg.status or NOWHERE), 409)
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

    def _and_why(self, text: str) -> str:
        """This text about the phones as last read and, when they cannot be read in CUCM now, why."""
        why = self.state.trouble.get("phones")
        return f"{text} {PHONES_NOT_READ.format(why=_sentence(why))}" if why else text

    def _json(self, session: Session | None, lines: list[tuple[str, str]], status: int = 200, **more: Any) -> Response:
        """An answer to remote.js. `lines`: what a key or a number did, or why there is no screen; it writes them in the
        Status box, with what every page says while it lasts."""
        if session is not None:
            more["notices"] = self.notices(session)
        return JSONResponse({"status": lines, **more}, status_code=status, headers=self._headers)

    def _no_phone(self, session: Session, name: str, *, wants_json: bool = False) -> Response:
        """_target found none: 404, unless the phones were not read yet (after a start, or with another CUCM)."""
        why = self.state.trouble.get("phones")
        if self.state.inventory is None:
            if wants_json:
                return self._json(session, [("error", self._cucm_notice() or _sentence(why or NOT_READ))], 503)
            return self._redirect(PHONES_PATH)  # the list says why
        lines = [("error", texts.gone(texts.clean_text(name)))]
        if why:  # a new phone, perhaps
            lines.append(("error", PHONES_NOT_READ.format(why=_sentence(why))))
        if wants_json:
            return self._json(session, lines, 404)
        return self.page("voiceapps/form.html", session, 404, title=TITLE, topic=REMOTE_TOPIC, related=[BACK],
                         messages=lines)

    async def phone_page(self, request: Request) -> Response:
        """“Remote Control”: the phone's facts, its screen as it is now and its keys."""
        session, refused = await self._guard(request, post=False)
        if refused is not None:
            return refused
        name = request.path_params["name"]
        target = await self._target(session, name)
        if target is None:
            return self._no_phone(session, name)
        return await self._remote_control(session, target)

    async def _remote_control(self, session: Session, target: Target, typed: forms.Typed | None = None) -> Response:
        """The page. `typed`: a number that cannot be dialed: it is shown again, with what is wrong."""
        screen, problem = await self._screen(session, target)
        phone, path = target.phone, f"{PHONES_PATH}/{target.phone.name}"
        controllable = target.ip is not None
        wrong = typed.errors.get(NUMBER.key, "") if typed is not None else ""
        trouble = [("error", problem)] if problem else []  # why there is no screen
        buttons, groups = [Button("Refresh", "refresh", to=path)], [self._phone_facts(target)]
        if controllable:
            buttons.append(Button("Start Live View", "start", to=path, do="live-view"))  # remote.js; without it: hidden
            number = typed.texts.get(NUMBER.key, "") if typed is not None else ""
            groups.append(Group("Dial", [Row(NUMBER, number, wrong, button=Button("Dial", action="dial"))]))
        return self.page(
            "phone.html", session, 400 if wrong else 200, title=TITLE, topic=REMOTE_TOPIC,
            related=[BACK, ("settings_remote", "Remote Control Settings")], buttons=buttons, groups=groups,
            messages=[*([("error", wrong)] if wrong else []), *trouble],
            notes=[REAL_CALL] if controllable else [],
            save=f"{path}/dial" if controllable else "",
            phone=phone,
            path=path,
            controllable=controllable,
            trouble=trouble,
            key_rows=self._key_rows(phone) if controllable else [],
            picture=screen.picture if screen is not None else None,
            image=_data_uri(screen.picture.png) if screen is not None else "",
            taken_at=self._time(screen.taken_at) if screen is not None else "",
            live_seconds=self.state.cfg.phones.live_view_seconds,
            remote_js=f"{self.base}{REMOTE_SCRIPT}?v={self._remote_js_version}",
        )

    @staticmethod
    def _key_rows(phone: Phone) -> list[tuple[str, str, list[Button]]]:
        """The keys: (their name, how voice-prc.css places them, the buttons of the form "keyform")."""
        def buttons(keys: Iterable[phone_keys.Key]) -> list[Button]:
            return [Button(key.label, action=key.name, form="keyform") for key in keys]

        lines = [Button(f"{line.index}: {line.shown}", action=key.name, form="keyform")
                 for line in phone.lines if (key := phone_keys.KEYS.get(f"Line{line.index}")) is not None]
        rows = [("Softkeys", "keyrow", buttons(phone_keys.SOFTKEYS)),
                ("Navigation", "navigation", buttons(phone_keys.NAVIGATION)),
                ("Keypad", "keypad", buttons(phone_keys.KEYPAD)),
                ("Lines", "keyrow", lines),
                ("Features", "keyrow", buttons(phone_keys.FEATURES)),
                ("Call", "keyrow", buttons(phone_keys.call_keys(phone.model))),
                ("Audio", "keyrow", buttons(phone_keys.AUDIO))]
        return [row for row in rows if row[2]]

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
            Fact("Owner User ID", phone.owner or "None"),
            Fact("Lines", lines.text, icon=lines.icon, more=lines.more) if lines else Fact("Lines", "None"),
            Fact("Status", _registration_text(reg)),
            Fact("IP Address", ", ".join(reg.ips) if reg is not None and reg.ips else "None"),
            Fact("Remote Control Account", f"{account} ({controls} {phone.name})" if account else "None"),
        ])

    async def phone_screen(self, request: Request) -> Response:
        """The live view: the screen as a data: URI, in JSON. The session is checked but not
        refreshed: watching a phone is not a use of the session (its inactivity box still opens)."""
        site = request.headers.get("sec-fetch-site")
        if site is not None and site != "same-origin":
            return self._refuse(403, "Refused (another site).")
        session, refused = await self._guard(request, post=False, refresh=False)
        if refused is not None:
            return self._refused_json(request, refused)
        if not session.check_csrf(request.headers.get(CSRF_HEADER)):
            return self._stale()
        name = request.path_params["name"]
        target = await self._target(session, name)
        if target is None:
            return self._no_phone(session, name, wants_json=True)
        screen, problem = await self._screen(session, target)
        if screen is None:
            return self._json(session, [("error", problem)], 502 if target.ip is not None else target.status)
        picture = screen.picture
        return self._json(session, [], image=_data_uri(picture.png), width=picture.width, height=picture.height,
                          taken_at=self._time(screen.taken_at))

    def _stale(self) -> Response:
        """For remote.js: its page is an earlier session's, or too old. It loads the page again."""
        return JSONResponse({"stale": True}, status_code=409, headers=self._headers)

    def _refused_json(self, request: Request, refused: Response) -> Response:
        """_guard's refusal, as remote.js reads it: 401 with where the page goes once the session ended, 503 with
        what to say while voice-apps does not answer."""
        if refused.status_code == 303:
            return self._session_over(request, refused.headers["location"].removeprefix(self.site))
        if refused.status_code == 503:
            return self._json(None, [("error", bytes(refused.body).decode())], 503)
        return refused

    @staticmethod
    def _wants_json(request: Request) -> bool:
        return JSON_ACCEPT in (request.headers.get("accept") or "")

    async def _send(self, request: Request, session: Session, target: Target, uri: str, what: str) -> Response:
        """A key or a number for the phone, from a form already checked: remote.py sends it. The lines of the Status box for
        remote.js, else back to the page with what happened."""
        def answer(status: int, text: str, kind: str) -> Response:
            if self._wants_json(request):
                return self._json(session, [(kind, text)], status, ok=kind == "info")
            session.flash.append((kind, text))
            return self._redirect(f"{PHONES_PATH}/{target.phone.name}")

        if target.ip is None:
            return answer(target.status, target.problem, "error")
        try:
            results = await self.state.remote.execute(target.phone.name, target.ip, [uri], who=session.userid)
        except RemoteError as exc:
            return answer(exc.status, str(exc), "error")
        failed = not_done(results)
        if failed:
            return answer(200, f"{target.phone.name} did not do it: {failed}.", "warning")
        await asyncio.sleep(SETTLE_SECONDS)  # the phone redraws its screen: the next screenshot shows it
        return answer(200, SENT.format(what=what, name=target.phone.name), "info")

    async def _phone_form(self, request: Request, *, keep_token: bool) -> tuple[Session | None, Any, Response | None]:
        """The key or dial form, once checked as every form: (the session, the form, None), or the response to send."""
        session, refused = await self._guard(request, post=True)
        if refused is not None:
            return None, None, self._refused_json(request, refused) if self._wants_json(request) else refused
        back = f"{PHONES_PATH}/{quote(request.path_params['name'], safe='')}"
        form, refused = await self.read_form(request, session, back=back, max_fields=4, max_size=4096,
                                             max_part_size=12 * NUMBER.longest,  # as sent: "€" is %E2%82%AC
                                             keep_token=keep_token)
        if refused is not None and self._wants_json(request) and refused.status_code in (303, 403):
            if refused.status_code == 403:  # the page of an earlier session; else read_form said it
                session.flash.append(("warning", texts.FORM_USED))
            refused = self._stale()
        return session, form, refused

    async def phone_key(self, request: Request) -> Response:
        """Press one key (KEYS) of the phone."""
        session, form, refused = await self._phone_form(request, keep_token=True)  # twice the same key: two presses
        if refused is not None:
            return refused
        key = phone_keys.KEYS.get(str(form.get("action") or ""))
        if key is None:
            return self.refusal(request, 400, UNKNOWN_KEY)
        name = request.path_params["name"]
        target = await self._target(session, name)
        if target is None:
            return self._no_phone(session, name, wants_json=self._wants_json(request))
        return await self._send(request, session, target, key.uri, f"“{key.label}”")

    async def phone_dial(self, request: Request) -> Response:
        """Dial a number on the phone (Dial:<number>: the phone goes off-hook on its first line)."""
        wants_json = self._wants_json(request)
        session, form, refused = await self._phone_form(request, keep_token=wants_json)  # remote.js's page stays
        if refused is not None:
            return refused
        name = request.path_params["name"]
        target = await self._target(session, name)
        if target is None:
            return self._no_phone(session, name, wants_json=wants_json)
        typed = forms.read([NUMBER], form, check=_why_not)
        if typed.absent:
            return self.refusal(request, 400)
        if typed.errors:
            if wants_json:
                return self._json(session, [("error", typed.errors[NUMBER.key])], 400, ok=False, refused=True)
            return await self._remote_control(session, target, typed)
        uri = phone_keys.dial_uri(typed.values[NUMBER.key])
        return await self._send(request, session, target, uri, f"Dial {uri.removeprefix('Dial:')}")
