# Work on PRC

PRC is a Python application (3.11 or later): Starlette and Jinja2 for the pages, httpx for CUCM and the phones, SQLite
for the data. To create an application of your own:
[Create an application](https://github.com/darkponay/voice-apps/blob/main/docs/developers/README.md).

## Run the tests

From the repository's folder, with a clone of Voice Apps next to it:

```bash
python3 -m venv .venv
.venv/bin/pip install -e ../voice-apps/client   # Voice Apps' library, from its clone
.venv/bin/pip install -e '.[test]'
.venv/bin/pytest
```

On Windows, the same with `.venv\Scripts\` in place of `.venv/bin/`.

- No test needs a network, a CUCM or a phone: the tests play them (`tests/fakecucm.py`, and `voiceapps_client.testing`
  for Voice Apps).
- The tests of the installer run its steps in bash, without changing the computer. Without bash (Git Bash on Windows),
  they are skipped.
- `tests/test_fresh_install.py` follows a whole installation, from the first start to a key pressed on a phone. Read it
  first to see how the parts work together.
- `tests/test_docs_layout.py` checks the sections and the links of these documents. It is the same file in every
  application.

## The code

Voice Apps' library, `voiceapps_client`, draws the pages and does the login, the logout and the end of a session. PRC
gives it its fields, columns, buttons and messages. Only the page of a phone has a template, a style sheet and a script
of its own: the screen and the keys. How to make a page:
[Voice Apps' rules for pages](https://github.com/darkponay/voice-apps/blob/main/docs/developers/pages.md). The
installation follows [its contract](https://github.com/darkponay/voice-apps/blob/main/docs/developers/contract.md).

The installer is nearly the same code in PDM, UMB, PRC, CLM and STM: a correction made in one belongs in the others too.

| File in `src/voiceprc/` | What it does |
|---|---|
| `cli.py` | the commands |
| `config.py` | reads and checks `config.toml`, and the settings of the pages |
| `server.py` | the service: when it asks for the phones again, `/health`, Voice Apps' settings when they change |
| `remote.py` | what may be sent to a phone: the turns, the refusals of the remote control account, the pauses |
| `phone/client.py` | the web server of a phone: its screen and its keys |
| `phone/keys.py` | the keys and the numbers that may be sent |
| `phone/image.py` | the picture of a screen, as a PNG |
| `cucm/common.py` | the phones, who controls them and where they are registered, as Voice Apps reads them in CUCM (`voiceapps_client.phones`) |
| `cucm/phones.py` | the phones as PRC sees them, and what it asks CUCM about the remote control account |
| `cucm/axl.py`, `cucm/soap.py`, `cucm/clients.py` | PRC's own requests to CUCM |
| `cucm/authurl.py` | the test of the remote control account, as the phones make it |
| `cucm/explain.py` | what a failed request to CUCM means, for the pages and `voice-prc check` |
| `store.py` | the database |
| `inuse.py` | replaces a client without cutting the requests that use it |
| `web/views.py` | the application's name, menus and table of contents of the online help, and the About page |
| `web/phones.py` | the list of the phones, and the page of each one |
| `web/templates/phone.html`, `web/static/voice-prc.css` | the only part of a page that [Voice Apps' kit](https://github.com/darkponay/voice-apps/blob/main/docs/developers/pages.md#the-kit) cannot draw: a phone's screen beside its keys, and where they are |
| `web/settings.py` | **System > Remote Control Settings**, with the test of the account |
| `web/templates/help/` | the online help, one template per topic |
| `web/static/remote.js` | the live view, and the keys without loading the page again. The page works without it |

`deploy/` has the installer, the systemd service, the two Apache files and the product file. `config.example.toml` is
the `config.toml` of a new installation.

Rules to keep:

- **Never send a refused password again.** Everything that sends the password of the remote control account goes
  through `remote.py`, which counts the refusals.
- **The browser gives the name of a phone, never an address.** The address comes from CUCM, by Voice Apps.
- **What allowed a request is checked again when it goes** (`State.may_send`): it may have waited for its turn. Await
  nothing between this check and the request, nor between a change of the account and the one of its client
  (`State.apply_settings`, `take_settings`).
- **No address of another CUCM.** The phones that Voice Apps gives count only while they are about the publisher of the
  settings (`CommonPhones.about`), compared each time.
- **What CUCM has just said of the account counts more than an older list** (`State.told`): else a phone that refused
  the account would get its password again.
- **Ask Voice Apps for the phones, never CUCM.** It reads them once for every application.
- **No password in a page, a log or a message.** The tests look for them.
- **The database**: add a step at the end of `MIGRATIONS`, in `store.py`. Never change a step that exists.
- **A new page** needs its topic in the online help, and a sentence in [Use](use.md).
- **A new setting** is one entry in `PAGE_SETTINGS` (`config.py`), one `Field` in `web/settings.py`, and one line in
  [Reference](reference.md#settings). What it is for is written once, in the `help` of its `Field`: the online help
  shows it.

## Install by hand

To try a version that is not published, on a server with Voice Apps, as root, from a copy of the repository:

- `voice-apps-install --folder /root/voice-prc`: the same as from a link, with the copy of the previous version and the
  way back.
- `bash deploy/install.sh`: the installer alone, without them.

| Option of `deploy/install.sh` | What it does |
|---|---|
| `--dry-run` | says what each step would do, and changes nothing. Any user may run it |
| `--host NAME` | another name for the server than Voice Apps', at the first installation only |
| `--repo URL` | where to take the code when the script runs alone, outside a copy of the repository |

In a terminal, it asks before it replaces an Apache file or a product file that differs. Voice Apps runs it without one:
it then takes the default answers.

## Not tested

PRC was written from Cisco's documents, and tested with a CUCM and phones played by the tests. On a real Cisco 7975, the
screen shows and the keys work. To check with real ones:

- **The screen of each other model**: which picture it sends (the depth of a BMP, or a PNG).
- **The keys of each other model**: their names (`Key:FixedFeature1` to `3`, `Key:Hold`, `Key:NavBack`, `Key:Release`,
  `Key:VolDwn`, `Key:Headset`), and what the phone says of a key that it lacks.
- **What a phone answers** when it refuses the account (HTTP 401, or an error 4 in XML), and when its Web Access is
  off.
- **`Dial:` with a leading `+`**: Cisco's document names only the digits, `*` and `#`.
- **CUCM's authentication service**: its answers (`AUTHORIZED`, `UN-AUTHORIZED`, `ERROR`), its parameters (`UserID`,
  `Password`, `devicename`), and that it answers on port 8443 as on port 8080.
- **An end user as remote control account**: how its Controlled Devices are read
  (`enduserdevicemap.tkuserassociation = 1`).
- **The lock of an account by CUCM** after wrong passwords from the phones.
- **The phones as Voice Apps gives them**, with a real CUCM: how long a page waits, and with thousands of phones.
- **A change of Voice Apps' settings** while PRC runs, on a real server.
- **The look of the phone's page** next to the pages of CUCM.
