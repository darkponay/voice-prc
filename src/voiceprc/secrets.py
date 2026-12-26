"""The error of a server that refuses a password. The remote control account's is set on the config page
and kept in the database (store.secret), the CUCM account's comes from voice-apps: never in a file, nor
in the environment.
"""

from __future__ import annotations


class SecretRefused(Exception):
    """A server refused a password. Every refused attempt counts toward the
    account's lockout, so it is not sent again before soap.AuthGuard's pause has
    passed (see `retry_in` on soap.CucmAuthError)."""
