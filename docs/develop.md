# Work on Cisco PRC

Cisco PRC is a Python application (3.11 or later): Starlette and Jinja2 for the pages, httpx for CUCM and the phones,
SQLite for the data. To create an application of your own:
[Create an application](https://github.com/darkponay/cisco-apps/blob/main/docs/developers/README.md).

## Run the tests

From the repository's folder, with a clone of Cisco Apps next to it:

```bash
python3 -m venv .venv
.venv/bin/pip install -e ../cisco-apps/client   # Cisco Apps' library, from its clone
.venv/bin/pip install -e '.[test]'
.venv/bin/pytest
```

On Windows, the same with `.venv\Scripts\` in place of `.venv/bin/`.

- No test needs a network, a CUCM or a phone: the tests play them (`tests/fakecucm.py`, and `ciscoapps_client.testing`
  for Cisco Apps).
- The tests of the installer run its steps in bash, without changing the computer. Without bash (Git Bash on Windows),
  they are skipped.
- `tests/test_fresh_install.py` follows a whole installation, from the first start to a key pressed on a phone. Read it
  first to see how the parts work together.
- `tests/test_docs_layout.py` checks the sections and the links of these documents. It is the same file in every
  application.

## The code

The pages follow
[Cisco Apps' rules for pages](https://github.com/darkponay/cisco-apps/blob/main/docs/developers/pages.md), and the
installation [its contract](https://github.com/darkponay/cisco-apps/blob/main/docs/developers/contract.md). The login,
the header, the logout and the end of a session are Cisco Apps' library, `ciscoapps_client`.

The settings pages and the installer are nearly the same code in Cisco PDM, Cisco UMB, Cisco PRC, Cisco CLM and Cisco
STM: a correction made in one belongs in the others too.

| File in `src/ciscoprc/` | What it does |
|---|---|
| `cli.py` | the commands |
| `config.py` | reads and checks `config.toml`, and the settings of the pages |
| `server.py` | the service: its jobs that read CUCM, `/health`, Cisco Apps' settings when they change |
| `remote.py` | what may be sent to a phone: the turns, the refusals of the remote control account, the pauses |
| `phone/client.py` | the web server of a phone: its screen and its keys |
| `phone/keys.py` | the keys and the numbers that may be sent |
| `phone/image.py` | the picture of a screen, as a PNG |
| `cucm/axl.py`, `cucm/risport.py`, `cucm/soap.py` | the requests to CUCM |
| `cucm/phones.py` | the phones and the remote control account, as read from CUCM |
| `cucm/authurl.py` | the test of the remote control account, as the phones make it |
| `cucm/explain.py` | what a failed request to CUCM means, for the pages and `cisco-prc check` |
| `store.py` | the database |
| `inuse.py` | replaces a client without cutting the requests that use it |
| `web/views.py` | the site: login, sessions, headers, errors |
| `web/phones.py`, `web/findlist.py` | the list of the phones, and the page of each one |
| `web/settings.py`, `web/fields.py` | the settings page, and its fields |
| `web/onlinehelp.py`, `web/templates/help/` | the About page and the online help, one template per topic |
| `web/static/remote.js` | the live view, and the keys without loading the page again |
| `web/theme.py` | the list of CUCM's images that the pages use |

`deploy/` has the installer, the systemd service, the two Apache files and the product file. `config.example.toml` is
the `config.toml` of a new installation.

Rules to keep:

- **Never send a refused password again.** Everything that sends the password of the remote control account goes
  through `remote.py`, which counts the refusals.
- **The browser gives the name of a phone, never an address.** The address comes from RisPort70.
- **No password in a page, a log or a message.** The tests look for them.
- **The database**: add a step at the end of `MIGRATIONS`, in `store.py`. Never change a step that exists.
- **A new page** needs its topic in the online help, and a sentence in [Use](use.md). A new setting needs its line in
  [Reference](reference.md#settings).

## Install by hand

To try a version that is not published, on a server with Cisco Apps, as root, from a copy of the repository:

- `cisco-apps-install --folder /root/cisco-prc`: the same as from a link, with the copy of the previous version and the
  way back.
- `bash deploy/install.sh`: the installer alone, without them.

| Option of `deploy/install.sh` | What it does |
|---|---|
| `--dry-run` | says what each step would do, and changes nothing. Any user may run it |
| `--host NAME` | another name for the server than Cisco Apps', at the first installation only |
| `--repo URL` | where to take the code when the script runs alone, outside a copy of the repository |

In a terminal, it asks before it replaces an Apache file or a product file that differs. Cisco Apps runs it without one:
it then takes the default answers.

## Not tested

Cisco PRC was written from Cisco's documents, and tested with a CUCM and phones played by the tests. To check with
real ones:

- **The screen of each model**: which picture it sends (the depth of a BMP, or a PNG).
- **The keys of each model**: their names (`Key:FixedFeature1` to `3`, `Key:Hold`, `Key:NavBack`, `Key:Release`,
  `Key:VolDwn`, `Key:Headset`), and what the phone says of a key that it lacks.
- **What a phone answers** when it refuses the account (HTTP 401, or an error 4 in XML), and when its Web Access is
  off.
- **`Dial:` with a leading `+`**: Cisco's document names only the digits, `*` and `#`.
- **CUCM's authentication service**: its answers (`AUTHORIZED`, `UN-AUTHORIZED`, `ERROR`), its parameters (`UserID`,
  `Password`, `devicename`), and that it answers on port 8443 as on port 8080.
- **An end user as remote control account**: how its Controlled Devices are read
  (`enduserdevicemap.tkuserassociation = 1`).
- **The lock of an account by CUCM** after wrong passwords from the phones.
- **A change of Cisco Apps' settings** while Cisco PRC runs, on a real server.
- **The look of the phone's page** next to the pages of CUCM.
