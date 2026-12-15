"""The keys an admin may press on a phone, and the numbers it may dial: what CiscoIPPhoneExecute sends.

A phone's /CGI/Execute takes Internal URIs (Cisco Unified IP Phone Services Application
Development Notes, "Internal URI Features"): "Key:<name>" presses a key as a finger would,
"Dial:<number>" dials. Cisco PRC sends only the keys of KEYS, by their name, and numbers checked
by dial_uri(): never a URI taken as it came from a request.

Not every model has every key. A key name the phone's firmware does not know is refused (its
CiscoIPPhoneResponse says "URI not found"), and the page shows that answer; but Cisco's notes say
a known key that this model lacks, or a softkey not shown at that moment, is dropped without a
word: the screen read right after the key is the only proof. The fixed Transfer, Conference and
Hold keys are "Key:FixedFeature1" to "3" on the 8800, 8900, 9900 and 9800 phones (call_keys()
picks them by the phone's model). The groups follow the phones' own layout (the Remote Control
page, web/templates/phone.html).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

MAX_LINES = 16  # line keys offered: as many as the phone has lines in CUCM (at least 1), up to this
MAX_DIGITS = 32


@dataclass(frozen=True)
class Key:
    name: str  # as the URI names it: "Soft1" -> "Key:Soft1"
    label: str  # as the page shows it
    title: str = ""  # the button's tooltip, when the label is a symbol

    @property
    def uri(self) -> str:
        return f"Key:{self.name}"


def _keys(*keys: Key) -> tuple[Key, ...]:
    return keys


SOFTKEYS = _keys(*(Key(f"Soft{n}", f"Softkey {n}") for n in range(1, 6)))
NAVIGATION = _keys(
    Key("NavUp", "▲", "Navigation Up"),
    Key("NavLeft", "◀", "Navigation Left"),
    Key("NavSelect", "Select", "Navigation Select"),
    Key("NavRight", "▶", "Navigation Right"),
    Key("NavDwn", "▼", "Navigation Down"),
    Key("NavBack", "Back", "Back (not on every model)"),
)
KEYPAD = _keys(
    *(Key(f"KeyPad{n}", str(n)) for n in (1, 2, 3, 4, 5, 6, 7, 8, 9)),
    Key("KeyPadStar", "*"),
    Key("KeyPad0", "0"),
    Key("KeyPadPound", "#"),
)
FEATURES = _keys(
    Key("Messages", "Messages"),
    Key("Directories", "Directories"),
    Key("Services", "Services"),
    Key("Settings", "Settings"),
    Key("Info", "Info", "Help (i or ?)"),
    Key("Applications", "Applications", "Applications (not on every model)"),
    Key("Contacts", "Contacts", "Contacts (not on every model)"),
)
# The fixed call keys: Key:FixedFeature1 to 3 on the 8800, 8900, 9900 and 9800 phones (Transfer,
# Conference, Hold); Key:Hold elsewhere (Transfer and Conference are then softkeys).
FIXED_CALL = _keys(
    Key("FixedFeature1", "Transfer", "Transfer, the fixed key (Key:FixedFeature1)"),
    Key("FixedFeature2", "Conference", "Conference, the fixed key (Key:FixedFeature2)"),
    Key("FixedFeature3", "Hold", "Hold, the fixed key (Key:FixedFeature3)"),
    Key("Release", "Release", "Release, the red key that ends a call (not on every model)"),
)
OTHER_CALL = _keys(
    Key("Hold", "Hold", "Hold (Key:Hold; Transfer and Conference are softkeys on this model)"),
    Key("Release", "Release", "Release, the red key that ends a call (not on every model)"),
)
CALL = FIXED_CALL + OTHER_CALL[:1]  # every call key a page may offer (KEYS)
FIXED_MODELS = re.compile(r"\b(?:88|89|98|99)\d\d\b")  # "Cisco 8845", "Cisco 9971", "Cisco 9861"
AUDIO = _keys(
    Key("Headset", "Headset"),
    Key("Speaker", "Speaker"),
    Key("Mute", "Mute"),
    Key("VolDwn", "Volume −", "Volume Down"),
    Key("VolUp", "Volume +", "Volume Up"),
)
LINES = _keys(*(Key(f"Line{n}", f"Line {n}") for n in range(1, MAX_LINES + 1)))

KEYS: dict[str, Key] = {key.name: key for group in (SOFTKEYS, NAVIGATION, KEYPAD, FEATURES, CALL, AUDIO, LINES)
                        for key in group}

# What a number to dial may hold: digits, * and #, and a leading + (CUCM routes +E.164; Cisco's
# notes list only 0-9, *, #, A-D and "," for Dial:, so a model may refuse the +: not checked yet).
DIAL_RE = re.compile(r"\+?[0-9*#]{1,%d}" % MAX_DIGITS)


def call_keys(model: str) -> tuple[Key, ...]:
    """The call keys of a phone of this model (CUCM's model name, e.g. "Cisco 8845")."""
    return FIXED_CALL if FIXED_MODELS.search(model or "") else OTHER_CALL


def key_uri(name: str) -> str | None:
    """The URI of a key of KEYS, by its name; None for any other name."""
    key = KEYS.get(name)
    return key.uri if key is not None else None


def dial_uri(number: str) -> str | None:
    """The URI that dials `number` (spaces, dots, dashes and brackets dropped, as typed from a
    directory); None if it is not a number a phone can dial."""
    digits = re.sub(r"[\s.\-()/]", "", number or "")
    if not DIAL_RE.fullmatch(digits):
        return None
    return f"Dial:{digits}"
