"""remote.py: what is sent to the phones, and the pause that keeps CUCM from locking the remote
control account."""

from __future__ import annotations

import asyncio
import logging

import pytest

from voiceprc import remote as remote_module
from voiceprc.cucm.soap import AUTH_RETRY_SECONDS
from voiceprc.phone.client import ItemResult, PhoneFailed, PhoneRefused, PhoneUnreachable
from voiceprc.remote import FailureBook, Remote, RemoteError, not_done
from voiceprc.store import Store
from tests.test_phone_image import bmp

PHONE, IP = "SEP00AA00000001", "192.0.2.50"
SCREEN = bmp(2, 1, 24, [bytes((0, 0, 255, 255, 0, 0))])


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakePhones:
    """A PhoneClient: what was sent, and what each phone answers (an exception, or a value)."""

    user = "voice-prc-remote"

    def __init__(self):
        self.sent: list[tuple] = []
        self.answer: object = None
        self.running = 0
        self.most = 0  # requests at once, at most
        self.gate: asyncio.Event | None = None

    async def _go(self, what, value):
        self.sent.append(what)
        self.running += 1
        self.most = max(self.most, self.running)
        try:
            if self.gate is not None:
                await self.gate.wait()
            else:
                await asyncio.sleep(0)
            if isinstance(self.answer, Exception):
                raise self.answer
            return value
        finally:
            self.running -= 1

    async def screenshot(self, ip):
        return await self._go(("screenshot", ip), (SCREEN, "image/bmp"))

    async def execute(self, ip, uris):
        return await self._go(("execute", ip, tuple(uris)), [ItemResult(u, 0, "Success") for u in uris])

    async def aclose(self):
        pass


def make(store=None, **kwargs):
    clock, phones = Clock(), FakePhones()
    return Remote(phones, clock=clock, book=FailureBook(store, clock=clock), **kwargs), phones, clock


async def settle():
    for _ in range(30):
        await asyncio.sleep(0)


def test_nothing_is_sent_without_an_account_or_a_password():
    remote = Remote(None)
    with pytest.raises(RemoteError, match="not set up") as caught:
        asyncio.run(remote.screenshot(PHONE, IP))
    assert caught.value.status == 503


def test_a_screenshot_becomes_a_png_shared_for_a_moment():
    remote, phones, clock = make()

    async def go():
        first = await remote.screenshot(PHONE, IP)
        again = await remote.screenshot(PHONE.lower(), IP)  # the same phone, within REUSE_SECONDS
        clock.now += remote_module.REUSE_SECONDS
        later = await remote.screenshot(PHONE, IP)
        moved = await remote.screenshot(PHONE, "192.0.2.51")  # a new address: a new screenshot
        return first, again, later, moved

    first, again, later, moved = asyncio.run(go())
    assert first is again and later is not first and moved.ip == "192.0.2.51"
    assert first.picture.png.startswith(b"\x89PNG") and (first.picture.width, first.picture.height) == (2, 1)
    assert phones.sent == [("screenshot", IP), ("screenshot", IP), ("screenshot", "192.0.2.51")]


def test_a_key_is_logged_with_who_pressed_it_and_the_next_screenshot_is_new(caplog):
    remote, phones, _ = make()
    caplog.set_level(logging.INFO, logger="voiceprc.remote")

    async def go():
        await remote.screenshot(PHONE, IP)
        results = await remote.execute(PHONE, IP, ["Key:Soft1"], who="bjones")
        await remote.screenshot(PHONE, IP)
        return results

    results = asyncio.run(go())
    assert not_done(results) is None
    assert phones.sent == [("screenshot", IP), ("execute", IP, ("Key:Soft1",)), ("screenshot", IP)]
    assert any("bjones sent Key:Soft1 to SEP00AA00000001 (192.0.2.50): Key:Soft1 done" in r.getMessage()
               for r in caplog.records)


def test_what_a_phone_did_not_do_is_said():
    assert not_done([ItemResult("Key:Soft1", 0), ItemResult("Key:NavBack", 6, "URI not found")]) == \
        "Key:NavBack: URI not found"
    assert not_done([ItemResult("", -1)]) == "the request: status -1"


def test_errors_become_the_pages_text():
    remote, phones, _ = make()
    phones.answer = PhoneUnreachable("the phone does not answer on port 80 (refused)", sent=False)
    with pytest.raises(RemoteError, match=f"^{PHONE}: the phone does not answer on port 80") as caught:
        asyncio.run(remote.screenshot(PHONE, IP))
    assert caught.value.status == 502 and remote.refused is None
    phones.answer = None
    remote_bad = Remote(phones)

    async def text_screen():
        phones_answer = phones.screenshot

        async def html(ip):
            await phones_answer(ip)
            return b"<html>", "text/html"

        phones.screenshot = html
        return await remote_bad.screenshot(PHONE, IP)

    with pytest.raises(RemoteError, match="with text"):
        asyncio.run(text_screen())


def test_a_refused_account_pauses_every_phone_then_one_request_tries_again(caplog):
    remote, phones, clock = make()
    phones.answer = PhoneRefused("the phone refused the remote control account (HTTP 401)")
    with pytest.raises(RemoteError, match="refused the remote control account voice-prc-remote") as caught:
        asyncio.run(remote.screenshot(PHONE, IP))
    assert caught.value.status == 503 and len(phones.sent) == 1
    assert any("nothing is sent to the phones for 35 minutes" in r.getMessage() for r in caplog.records)
    # Paused: nothing is sent, to this phone or another one, keys included.
    for call in (lambda: remote.screenshot("SEP00AA00000002", "192.0.2.52"),
                 lambda: remote.execute(PHONE, IP, ["Key:Soft1"], who="bjones")):
        with pytest.raises(RemoteError, match=r"for 35 more minute\(s\)"):
            asyncio.run(call())
    assert len(phones.sent) == 1 and remote.retry_in() == AUTH_RETRY_SECONDS
    clock.now += AUTH_RETRY_SECONDS - 60
    with pytest.raises(RemoteError, match=r"for 1 more minute\(s\)"):
        asyncio.run(remote.screenshot(PHONE, IP))
    # Then one request tries again: refused again, another pause.
    clock.now += 60
    with pytest.raises(RemoteError):
        asyncio.run(remote.screenshot(PHONE, IP))
    assert len(phones.sent) == 2 and remote.retry_in() == AUTH_RETRY_SECONDS
    # Accepted (a new password in CUCM, the lock over): everything goes again.
    clock.now += AUTH_RETRY_SECONDS
    phones.answer = None
    asyncio.run(remote.screenshot(PHONE, IP))
    assert remote.refused is None and remote.retry_in() is None and remote.accepted


def test_a_phone_error_is_not_a_refusal():
    remote, phones, _ = make()
    phones.answer = PhoneFailed("the phone refuses screenshots (HTTP 403): check that Web Access is enabled on it in CUCM")
    for _ in range(3):
        with pytest.raises(RemoteError, match="Web Access"):
            asyncio.run(remote.screenshot(PHONE, IP))
    assert remote.refused is None and len(phones.sent) == 3


def test_requests_go_one_at_a_time_until_the_account_is_accepted_then_two_at_most():
    """A password changed in CUCM can be refused by at most 2 requests at once: fewer than the
    failed logons that lock a CUCM account (5 by default, 3 with the Enhanced Security policy)."""
    remote, phones, _ = make()

    async def many(count, first):
        phones.gate = asyncio.Event()
        tasks = [asyncio.create_task(remote.screenshot(f"SEP00AA000000{n:02}", f"192.0.2.{n}"))
                 for n in range(first, first + count)]
        for _ in range(20):
            await asyncio.sleep(0)
        at_once = phones.running
        phones.gate.set()
        await asyncio.gather(*tasks)
        return at_once

    assert asyncio.run(many(4, 10)) == 1 and phones.most == 1  # not yet accepted: one at a time
    assert remote.accepted
    phones.most = 0
    assert asyncio.run(many(5, 20)) == remote_module.MAX_PARALLEL == 2 and phones.most == 2


def test_after_a_refusal_requests_go_one_at_a_time_again():
    remote, phones, clock = make()
    asyncio.run(remote.screenshot(PHONE, IP))
    assert remote.accepted
    phones.answer = PhoneRefused("refused")

    async def together():
        phones.gate = asyncio.Event()
        tasks = [asyncio.create_task(remote.screenshot(f"SEP00AA0000002{n}", f"192.0.2.{20 + n}")) for n in range(4)]
        for _ in range(20):
            await asyncio.sleep(0)
        phones.gate.set()
        return await asyncio.gather(*tasks, return_exceptions=True)

    results = asyncio.run(together())
    assert all(isinstance(r, RemoteError) for r in results)
    assert remote.book.count(phones.user) == remote_module.LIMIT  # both counted (CUCM counts them): no more
    refused_together = len(phones.sent) - 1
    assert refused_together == 2  # the two already sent; the others wait, then are paused
    assert not remote.accepted


def test_refusals_are_kept_in_the_database_and_two_in_a_row_stop_everything(tmp_path):
    """The count survives a restart (a new Remote on the same database): after 2 refusals in a
    row, nothing is sent with the account, by the phones or by a test, until 30 minutes pass."""
    store = Store(tmp_path / "db")
    remote, phones, clock = make(store)
    phones.answer = PhoneRefused("refused")
    with pytest.raises(RemoteError):
        asyncio.run(remote.screenshot(PHONE, IP))
    assert remote.book.count(phones.user) == 1
    # Restarted: the pause is gone, the count is not. One request goes, refused: 2 in a row.
    restarted, phones, _ = make(store)
    restarted._clock = restarted.book._clock = clock
    phones.answer = PhoneRefused("refused")
    with pytest.raises(RemoteError):
        asyncio.run(restarted.screenshot(PHONE, IP))
    assert restarted.book.count(phones.user) == 2 and len(phones.sent) == 1
    # Restarted again, after the 35-minute pause would be over: still nothing, until the streak ends.
    clock.now += remote_module.AUTH_RETRY_SECONDS
    again, phones, _ = make(store)
    again._clock = again.book._clock = clock
    clock.now -= remote_module.AUTH_RETRY_SECONDS - remote_module.QUIET_SECONDS + 60  # 29 minutes after the last
    with pytest.raises(RemoteError, match="2 times in a row") as caught:
        asyncio.run(again.screenshot(PHONE, IP))

    async def test():
        async with again.test_turn(phones.user.upper()):
            raise AssertionError("a test must not be sent either")

    with pytest.raises(RemoteError, match="2 times in a row"):
        asyncio.run(test())
    assert caught.value.status == 503 and phones.sent == []
    clock.now += 60  # 30 minutes without a refusal: CUCM has forgotten them too
    asyncio.run(again.screenshot(PHONE, IP))
    assert len(phones.sent) == 1 and again.accepted and store.refusals(0) == []


def test_another_process_refusals_count_too(tmp_path):
    """The command line's refusals reach the service through the database (and back)."""
    store = Store(tmp_path / "db")
    service, phones, clock = make(store)
    asyncio.run(service.screenshot(PHONE, IP))
    command_line = FailureBook(store, clock=clock)
    asyncio.run(command_line.refused(phones.user))
    asyncio.run(command_line.refused(phones.user))
    clock.now += remote_module.SYNC_SECONDS
    with pytest.raises(RemoteError, match="2 times in a row"):
        asyncio.run(service.screenshot("SEP00AA00000002", "192.0.2.52"))
    assert len(phones.sent) == 1


def test_a_test_of_the_account_takes_a_turn_and_never_goes_past_the_count():
    """A request in flight and one refusal already: a test of the account would make a third
    refusal possible, so it waits for its turn."""
    remote, phones, clock = make()

    async def go():
        await remote.book.refused(phones.user)
        phones.gate = asyncio.Event()
        shot = asyncio.create_task(remote.screenshot(PHONE, IP))
        await settle()
        entered = []

        async def test():
            async with remote.test_turn(phones.user):
                entered.append(phones.running)

        tested = asyncio.create_task(test())
        await settle()
        assert entered == []  # waits: 1 refusal + 1 request in flight = the limit
        phones.gate.set()
        await asyncio.gather(shot, tested)
        return entered

    assert asyncio.run(go()) == [0]
    # Another account has no turn to wait for.

    async def other():
        async with remote.test_turn("someone-else"):
            return True

    assert asyncio.run(other())


def test_a_phone_no_longer_controlled_does_not_pause_the_others():
    """CUCM, read again, says the account no longer controls the phone: that phone is refused,
    the others still go (one at a time: the refusal is counted all the same)."""
    asked = []

    async def still_controls(phone):
        asked.append(phone)
        return phone != PHONE

    remote, phones, _ = make(still_controls=still_controls)
    asyncio.run(remote.screenshot("SEP00AA00000002", "192.0.2.52"))
    phones.answer = PhoneRefused("refused")
    with pytest.raises(RemoteError, match="no longer controls") as caught:
        asyncio.run(remote.screenshot(PHONE, IP))
    assert caught.value.status == 409 and asked == [PHONE]
    assert remote.retry_in() is None and remote.book.count(phones.user) == 1 and not remote.accepted
    phones.answer = None
    asyncio.run(remote.screenshot("SEP00AA00000002", "192.0.2.53"))
    assert remote.accepted and remote.book.count(phones.user) == 0


def test_an_answer_to_a_request_sent_before_a_refusal_does_not_lift_the_pause():
    remote, phones, _ = make()
    asyncio.run(remote.screenshot(PHONE, IP))  # accepted: two at once
    gates = {"192.0.2.60": asyncio.Event, "192.0.2.61": asyncio.Event}

    async def go():
        events = {ip: make_event() for ip, make_event in gates.items()}

        async def screenshot(ip):
            phones.sent.append(("screenshot", ip))
            await events[ip].wait()
            if ip == "192.0.2.61":
                raise PhoneRefused("refused")
            return SCREEN, "image/bmp"

        phones.screenshot = screenshot
        early = asyncio.create_task(remote.screenshot("SEP00AA00000060", "192.0.2.60"))
        refused = asyncio.create_task(remote.screenshot("SEP00AA00000061", "192.0.2.61"))
        await settle()
        events["192.0.2.61"].set()
        await asyncio.gather(refused, return_exceptions=True)
        events["192.0.2.60"].set()
        await early  # accepted, but it was sent before the refusal
        return remote.retry_in()

    assert asyncio.run(go()) == AUTH_RETRY_SECONDS and remote.refused is not None and not remote.accepted


def test_a_screenshot_overlapping_a_key_is_not_reused():
    remote, phones, _ = make()

    async def go():
        phones.gate = asyncio.Event()
        before = asyncio.create_task(remote.screenshot(PHONE, IP))
        await settle()
        key = asyncio.create_task(remote.execute(PHONE, IP, ["Key:Soft1"], who="bjones"))
        await settle()
        phones.gate.set()
        old = await before
        await key
        phones.gate = None
        after = await remote.screenshot(PHONE, IP)
        return old, after

    remote.accepted = True  # two at once: the key goes while the screenshot is in flight
    old, after = asyncio.run(go())
    assert after is not old
    assert phones.sent == [("screenshot", IP), ("execute", IP, ("Key:Soft1",)), ("screenshot", IP)]


def test_a_key_that_cannot_have_its_turn_in_time_is_not_sent():
    remote, phones, _ = make(wait_seconds=0.05)

    async def go():
        phones.gate = asyncio.Event()
        busy = asyncio.create_task(remote.screenshot("SEP00AA00000002", "192.0.2.52"))  # one at a time: not accepted
        await settle()
        with pytest.raises(RemoteError, match="nothing was sent") as caught:
            await remote.execute(PHONE, IP, ["Key:Soft1"], who="bjones")
        phones.gate.set()
        await busy
        return caught.value.status

    assert asyncio.run(go()) == 503
    assert phones.sent == [("screenshot", "192.0.2.52")]


# ----- another account or password, saved while the service runs ----------------------------------------


class Closing(FakePhones):
    """A client that says when it was closed, and refuses to be used after."""

    def __init__(self, user="voice-prc-remote"):
        super().__init__()
        self.user = user
        self.closed = False

    async def _go(self, what, value):
        assert not self.closed
        return await super()._go(what, value)

    async def aclose(self):
        assert not self.closed and not self.running
        self.closed = True


def test_another_password_is_used_at_once_and_the_request_in_progress_ends_with_the_old_one():
    async def go():
        old, new = Closing(), Closing()
        remote = Remote(old)
        old.gate = asyncio.Event()
        shot = asyncio.create_task(remote.screenshot(PHONE, IP))
        await settle()
        await remote.use(new)
        assert old.running == 1 and not old.closed  # not cut
        old.gate.set()
        assert (await shot).picture.width == 2
        assert old.closed and not remote.accepted  # what the old password's answer said is not taken for the new one's
        await remote.execute(PHONE, IP, ["Key:Soft1"], who="bjones")
        assert len(old.sent) == 1 and len(new.sent) == 1 and remote.accepted
        await remote.use(None, "no account")
        assert new.closed and remote.user == ""
        with pytest.raises(RemoteError, match="no account"):
            await remote.screenshot(PHONE, IP)

    asyncio.run(go())


def test_what_allowed_a_request_is_looked_at_again_when_its_turn_has_come():
    """The phone was taken out of the Controlled Devices, or has moved, while the request waited."""
    async def go():
        asked, allowed = [], [True]

        def may_send(*request):
            asked.append(request)
            return allowed[0]

        remote, phones, _ = make(may_send=may_send)
        phones.gate = asyncio.Event()
        first = asyncio.create_task(remote.screenshot(PHONE, IP))
        await settle()
        shot = asyncio.create_task(remote.screenshot(PHONE, IP))
        key = asyncio.create_task(remote.execute("SEP00AA00000002", "192.0.2.51", ["Key:Soft1"], who="bjones"))
        await settle()
        assert asked == [(PHONE, IP, "voice-prc-remote")]  # not before their turn
        allowed[0] = False
        remote._clock.now += 60  # the first screen is no longer one to share
        phones.gate.set()
        with pytest.raises(RemoteError, match="nothing was sent to it") as refused:
            await key
        await first
        assert refused.value.status == 409 and asked[-1] == ("SEP00AA00000002", "192.0.2.51", "voice-prc-remote")
        await asyncio.wait([shot])
        assert len(phones.sent) == 1 and remote._sending == 0 and remote.retry_in() is None

    asyncio.run(go())


def test_a_request_waiting_for_its_turn_is_not_sent_with_another_account():
    """The new account may not control these phones: two of them would refuse it, and pause it for the others."""
    async def go():
        old, new = Closing(), Closing("another-remote")
        remote = Remote(old)
        old.gate = asyncio.Event()
        first = asyncio.create_task(remote.screenshot(PHONE, IP))
        await settle()
        second = asyncio.create_task(remote.screenshot("SEP00AA00000002", "192.0.2.51"))
        third = asyncio.create_task(remote.screenshot("SEP00AA00000003", "192.0.2.52"))
        await settle()
        assert len(old.sent) == 1  # one at a time until a phone accepted the account
        await remote.use(new)
        old.gate.set()
        await first
        for waiting in (second, third):
            with pytest.raises(RemoteError, match="account was changed meanwhile: nothing was sent"):
                await waiting
        assert len(old.sent) == 1 and new.sent == [] and old.closed and remote._sending == 0
        await remote.screenshot("SEP00AA00000002", "192.0.2.51")  # asked again: with the new one
        assert len(new.sent) == 1

        renewed = Closing("Another-Remote")  # the same account with a new password: those waiting go on
        new.gate = asyncio.Event()
        first = asyncio.create_task(remote.execute(PHONE, IP, ["Key:Soft1"], who="bjones"))
        await settle()
        waiting = [asyncio.create_task(remote.screenshot(f"SEP00AA0000002{n}", IP)) for n in range(3)]
        await settle()
        await remote.use(renewed)
        new.gate.set()
        await asyncio.gather(first, *waiting)
        assert len(renewed.sent) >= 2 and new.closed

        new = renewed
        new.gate = asyncio.Event()
        new.answer = None
        running = asyncio.create_task(remote.execute(PHONE, IP, ["Key:Soft1"], who="bjones"))
        await settle()
        late = [asyncio.create_task(remote.execute(f"SEP00AA0000001{n}", IP, ["Key:Soft1"], who="bjones")) for n in range(3)]
        await settle()
        await remote.use(None, "no account any more")
        new.gate.set()
        await running
        ended = await asyncio.gather(*late, return_exceptions=True)
        assert sum(isinstance(e, RemoteError) and "no account any more" in str(e) for e in ended) >= 1
        assert new.closed and remote._sending == 0  # every turn was given back

    asyncio.run(go())


def test_a_new_password_ends_the_pause_but_not_the_count():
    """The pause was for the password that a phone refused; the refusals are the account's: CUCM counts them all."""
    remote, phones, clock = make()
    phones.answer = PhoneRefused("HTTP 401")
    with pytest.raises(RemoteError):
        asyncio.run(remote.screenshot(PHONE, IP))
    assert remote.retry_in() == AUTH_RETRY_SECONDS and remote.book.count(phones.user) == 1
    corrected = Closing()
    asyncio.run(remote.use(corrected))
    assert remote.retry_in() is None and remote.refused is None and remote.book.count(phones.user) == 1
    corrected.answer = PhoneRefused("HTTP 401")  # wrong too: the second refusal, and the last one
    with pytest.raises(RemoteError):
        asyncio.run(remote.screenshot(PHONE, IP))
    asyncio.run(remote.use(Closing()))
    with pytest.raises(RemoteError, match="2 times in a row"):
        asyncio.run(remote.screenshot(PHONE, IP))
    assert remote.client.sent == []


def test_a_refusal_of_the_old_password_does_not_pause_the_new_one(caplog):
    async def go():
        old, new = Closing(), Closing()
        remote = Remote(old)
        old.gate, old.answer = asyncio.Event(), PhoneRefused("HTTP 401")
        shot = asyncio.create_task(remote.screenshot(PHONE, IP))
        await settle()
        await remote.use(new)
        old.gate.set()
        with pytest.raises(RemoteError, match="was changed while SEP00AA00000001 answered: try again") as caught:
            await shot
        assert caught.value.status == 503 and old.closed
        assert remote.retry_in() is None and remote.refused is None
        assert remote.book.count(old.user) == 1  # CUCM counted it: so does PRC
        await remote.screenshot(PHONE, IP)
        assert len(new.sent) == 1 and remote.book.count(old.user) == 0

    asyncio.run(go())


def test_a_test_that_cucm_accepts_ends_the_pause():
    """The account was unlocked in CUCM: "Test Account" says so, no need to wait for the end of the pause."""
    remote, phones, clock = make()
    remote.lift_pause()  # no pause: nothing
    phones.answer = PhoneRefused("HTTP 401")
    with pytest.raises(RemoteError):
        asyncio.run(remote.screenshot(PHONE, IP))
    phones.answer = None
    asyncio.run(remote.book.accepted(phones.user))
    remote.lift_pause()
    assert remote.retry_in() is None and not remote.accepted  # one request at a time until a phone accepts it
    asyncio.run(remote.screenshot(PHONE, IP))
    assert remote.accepted
