# Reference of PRC

Where everything is, and how PRC behaves exactly. To do something: [Use](use.md). When something is wrong:
[Troubleshoot](troubleshoot.md).

## Settings

They are set on **System > Remote Control Settings**, kept in the database, and used at once, without a restart.

| Field | Setting | Default | Values |
|---|---|---|---|
| Remote Control Account | `phones.control_user` | empty: remote control is off, the phones are still listed | the user ID of a CUCM user: 128 characters at most, without quotation marks, slashes, `:` or control characters |
| Remote Control Account Password | | not set | the password of this account, typed twice. It is tested before it is saved, and never shown again |
| Live View Refresh | `phones.live_view_seconds` | 3 | 2 to 60 seconds |

The connection to CUCM, the administrators and the time zone are Voice Apps', the same for every application:
**Navigation > Voice Apps Administration**. PRC takes a change there within 30 seconds.

`voice-prc settings` lists every setting, its value and where it comes from.

## Configuration file

`/etc/voice-prc/config.toml` holds only what PRC needs before its database and its pages exist. The installer writes it
once, from `config.example.toml`, and never changes it afterwards. No password is in it. After a change by hand:
`systemctl restart voice-prc`.

| Setting | As installed | What it is |
|---|---|---|
| `database.path` | `/var/lib/voice-prc/voice-prc.db` | the database, an absolute path |
| `web.listen_socket` | `/run/voice-prc/http.sock` | the Unix socket where Apache reaches the service |
| `web.listen_host` | `127.0.0.1` | the TCP address, used only when `web.listen_socket` is empty |
| `web.listen_port` | `8087` | the TCP port, in the same case |
| `web.trusted_proxies` | `127.0.0.1`, `::1` | over TCP only: the addresses Apache connects from. The pages refuse any other address |
| `web.admin_base_url` | `https://svc.example.net/prc` | the address of the pages, with the name of your server. The origin of every form is checked against it. Empty: no pages |

- An unknown or misspelled setting is an error, never ignored: the service does not start, and `voice-prc check` says
  why.
- A setting of the pages, or of Voice Apps, written in this file is ignored: `voice-prc check` and `voice-prc settings`
  name it.
- **Another name for the server**: only when Voice Apps was installed again under this name (`voice-apps-update --host`
  prints it). Change it in `web.admin_base_url`, then install PRC again, with the same link: its Apache files are
  written for this name. Only the name may change: Apache serves the pages at `/prc/`.
- **Another folder for the database**: it must belong to the user `voice-prc`. The service may only write in
  `/var/lib/voice-prc`: allow the other folder with `systemctl edit voice-prc`, and the lines `[Service]` and
  `ReadWritePaths=/the/folder`.
- **Leave `web.listen_socket` as it is**: PRC's two Apache files name this socket, and each upgrade writes these files
  again.
- `VOICE_PRC_CONFIG` in the environment, or `-c FILE`, names another file for a command.

## The phones

### What is read in CUCM

Voice Apps reads the phones, once for all its applications. PRC itself asks CUCM only about its remote control account.

| What | Read by | When |
|---|---|---|
| the desk phones: description, type, device pool, owner, lines | Voice Apps (AXL) | every 15 minutes, and when a page opens and they are older than 5 minutes. For a phone that is unknown or not controlled yet: older than 1 minute |
| the phones that each user controls, and the active end users | the same | the same |
| where each phone is registered, and its IP address | Voice Apps (RisPort70) | when a page shows it, and before anything is sent to the phone, if it is older than 1 minute |
| the remote control account: does it exist, which phones does it control, its access control groups | PRC (AXL) | when it is saved or tested, when a phone refuses it, and at each `voice-prc check` and `voice-prc screenshot`. While CUCM says that it cannot be used: when a page opens, every 5 minutes at most |

- A desk phone is a phone whose device name begins with `SEP`. CTI ports, templates, Jabber and the other devices are
  left out.
- Voice Apps reads each list once a minute at most, and asks where the phones are twice a minute at most, for 1000
  phones each time ([its limits](https://github.com/darkponay/voice-apps/blob/main/docs/reference.md#network)). So with
  more than 1000 phones, the list of the phones takes registrations that are older: one minute for each 1000.
- A page waits a few seconds for CUCM, then shows what is known. Refresh it to see what came meanwhile.
- What CUCM says of the account when PRC asks it counts more than an older list of Voice Apps.
- A reading of the phones that fails is asked for again after 30 seconds. The last good list stays meanwhile. Where the
  phones are registered is asked again when a page needs it.
- When the publisher changes on Voice Apps Administration, all that was known is dropped first: nothing goes to an
  address that another CUCM gave.
- Nothing of the phones is in PRC's database: after a restart, PRC asks Voice Apps, which keeps its lists.

### What is sent to a phone

| Request | For |
|---|---|
| `GET http://<phone>/CGI/Screenshot` | the screen. Most models send a BMP picture, some a PNG. The page always shows a PNG |
| `POST http://<phone>/CGI/Execute` | a key (`Key:Soft1`) or a number (`Dial:1002`), in a `CiscoIPPhoneExecute` |

Both carry the user ID and the password of the remote control account. A phone gets a request only if:

- it is a desk phone of CUCM;
- the remote control account controls it, as last read;
- CUCM said less than 15 minutes ago that it is registered, with an IP address.

All this is checked again just before the request goes, because it may have waited for its turn. The address always
comes from CUCM, never from the browser. `voice-prc screenshot` also asks CUCM itself about the account each time.

Transfer, Conference and Hold are `Key:FixedFeature1`
to `3` on the 8800, 8900, 9800 and 9900 phones. On the others, Hold is `Key:Hold`. Cisco describes these requests in
its *Cisco Unified IP Phone Services Application Development Notes*.

### How the remote control account is tested

**Save** (when the account or its password changed) and **Test Account** do this:

1. They read in CUCM what the account is, which phones it controls, and its access control groups. If the account is
   unknown, inactive, or controls no phone, the test stops here: its password is not sent.
2. They ask CUCM the question that a phone asks: may this account, with this password, control this phone? The phone is
   the first one of its Controlled Devices, by name. The page asked is
   `https://cucm-pub.example.net:8443/ccmcip/authenticate.jsp`. The phones themselves ask the address given by
   **URL Authentication** in CUCM.

So a test that succeeds proves the password and the account, not the network of the phones nor their **Web Access**.

### Limits

| What | Limit |
|---|---|
| Requests to all the phones together | 2 at once; 1 until a phone has accepted the account |
| Requests to one phone | one screen and one key at a time |
| Waiting for its turn | 10 seconds, then nothing is sent, and the page says so |
| Connection to a phone | 3 seconds |
| Answer of a phone | 12 seconds for a screen, 6 seconds for a key |
| Waiting for CUCM when a page opens | 8 seconds, then the page shows what is known |
| Waiting for the screen when a page opens | 15 seconds |
| A screen less than 1 second old | shown to the other administrators too, unless a key was sent since |
| A picture | 2048 pixels on each side, 8 MB |
| Line keys | the first 16 |
| A number to dial | 32 digits |

A key is never sent a second time by PRC itself.

## Refused passwords

CUCM locks an account after too many wrong passwords. How many depends on its credential policy:

| Credential policy of CUCM 15 | Locks after | For how long |
|---|---|---|
| Default Credential Policy | 5 failed logons in 30 minutes | 30 minutes |
| Enhanced Security Credential Policy | 3 failed logons in 15 minutes | until an administrator unlocks the account |

**The remote control account.** The service never causes more than 2 refusals in a row. This is a margin: it holds with
both policies.

- All the refusals are counted together: the phones', those of **Save** and **Test Account**, and those of `voice-prc
  screenshot`. A test whose answer never came counts too: the password may have reached CUCM.
- The count is in the database. Neither a restart nor a new password ends it. It ends when CUCM accepts the account,
  or after 30 minutes without a refusal.
- After 2 refusals, nothing is sent with this account before the end of the count.
- `voice-prc screenshot` sends nothing after one refusal. But it does not see the requests that the service has on their
  way: run at the very moment when the service sends a password that has just changed, it can add a third refusal.
- A phone that refuses the account stops the requests to every phone for 35 minutes. Then one request tries again. A
  new password, or a **Test Account** that succeeds, ends this pause.
- Before this pause, PRC reads in CUCM whether the account still controls the phone. If it does not, only this phone is
  refused.
- The wrong passwords sent by another program are not in this count. Keep this account for PRC alone.

**The CUCM account of Voice Apps**, with which PRC checks the remote control account. After one refusal, PRC asks CUCM
nothing for 35 minutes, then sends one request, and so on. A new password saved on Voice Apps Administration is tried
within 30 seconds. This pause is not kept in the database: `systemctl restart voice-prc` ends it. Voice Apps, which
reads the phones with the same account, has its own pause.

## Files and folders

| Path | What it is |
|---|---|
| `/opt/voice-prc/src` | the code, owned by root |
| `/opt/voice-prc/venv` | its Python environment |
| `/usr/local/bin/voice-prc` | the command, a link into this environment |
| `/etc/voice-prc/config.toml` | the [configuration file](#configuration-file): root writes it, the group `voice-prc` reads it (mode 640) |
| `/var/lib/voice-prc/` | the folder of the database, for the user `voice-prc` only (mode 700) |
| `/var/lib/voice-prc/voice-prc.db`, `-wal`, `-shm` | the database: the settings, the passwords, the count of refusals, the last settings that Voice Apps gave (mode 600) |
| `/run/voice-prc/http.sock` | the socket where Apache reaches the service |
| `/run/voice-apps.d/voice-prc/apps.sock` | the socket where PRC asks Voice Apps who is logged in, and gets CUCM's settings and phones |
| `/etc/systemd/system/voice-prc.service` | the service. `voice-prc.service.old`: the one it replaced |
| `/etc/voice-apps.d/voice-prc.toml` | the product file: Voice Apps reads it for the login, the **Navigation** menu, and PRC's right to CUCM's phones (`cucm_phones`) |
| `/etc/apache2/svc.d/voice-prc.conf` | Apache, port 80: sends `/prc/` to HTTPS |
| `/etc/apache2/svc-ssl.d/voice-prc-ssl.conf` | Apache, port 443: the pages |
| `/var/backups/voice-apps/voice-prc/` | Voice Apps' copy of the previous version and of its database |

`svc` is the first part of the server's name: `voice-apps-update --site` prints it. A file of Apache or a product file
that the installer replaced is kept next to it, as `.bak`.

**To copy the database yourself**, as root: `systemctl stop voice-prc`,
`cp -a /var/lib/voice-prc /root/voice-prc.saved`, then `systemctl start voice-prc`. Keep the copy as private as the
original.

## Network

| From | To | Port | For |
|---|---|---|---|
| the administrators' browsers | this server | TCP 443 | the pages (TCP 80 only sends to 443) |
| this server | the CUCM publisher | TCP 8443 | AXL and the test of the remote control account, for PRC; AXL and RisPort70, for Voice Apps |
| this server | the phones | TCP 80 | the screens and the keys |
| the phones | CUCM | TCP 8080 by default | the check of the remote control account (**URL Authentication**) |
| this server | GitHub and PyPI | TCP 443 | the installation and the upgrades only |

The phones never call PRC: PRC calls them.

## The service and Apache

- **The service** is `voice-prc.service`. It runs as the system user `voice-prc`, and starts at boot. Make your own
  changes with `systemctl edit voice-prc`: an upgrade replaces the file of the service itself.
- **Apache** receives the browsers, and gives `/prc/` to the service through its Unix socket. Only the group
  `voice-prc` can open this socket, and Apache's user, `www-data`, is in this group. So no other web application of
  the server should run as `www-data`.
- **Port 80** serves nothing of PRC: `/prc/` is redirected to HTTPS. To check it on the server:

  ```bash
  curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' -H 'Host: svc.example.net' http://127.0.0.1/prc/
  # 301 https://svc.example.net/prc/
  ```

- **CUCM's images** come from Voice Apps' folder, `/var/www/voice-apps/cucm/`. The pages work without them.
- **Without Voice Apps**, nobody can use the pages of PRC, and PRC gets no phones. It keeps the last settings it was
  given, even after a restart, and goes on by itself when Voice Apps answers again.

`/health` gives the state of the service in JSON. It is not published by Apache; on the server:

```bash
curl --unix-socket /run/voice-prc/http.sock http://localhost/health
```

| Key | What it says |
|---|---|
| `ready` | `true` when Voice Apps answers, CUCM is set up, and the phones were read. Else `false`, with the HTTP status 503 |
| `login (voice-apps)` | "answers", "does not answer", or "not asked yet" |
| `CUCM` | "set up", or what is missing |
| `CUCM refused voice-apps' account (minutes before PRC tries again)` | `null` when CUCM did not refuse it to PRC |
| `phones`, `phones controlled` | how many; `null` before the first read |
| `remote control paused (CUCM refused the account, minutes left)` | `null` when the phones may be used |
| `read by voice-apps` | for each list, and for the addresses: how long ago CUCM was asked |
| `problems` | why the `phones` or the `addresses` could not be read, the last time that PRC asked. Empty: all is well. A problem of the `addresses` is dropped after 15 minutes: they are asked for only when a page needs them |

`ready` does not depend on the remote control account.

## Passwords and security

- **The passwords are in the database as they are, not encrypted**: the one of the remote control account, and the one
  of Voice Apps' CUCM account, as Voice Apps last gave it. Only the user `voice-prc` and root can read the database.
  Keep every copy as private. There is no file of passwords.
- **They are never shown again** on a page, never logged, and never printed by a command.
- **The password of the remote control account crosses the network in clear**, to each phone. This is why this account
  must have no role, and why PRC refuses Voice Apps' own account there. If Voice Apps takes this same account later, PRC
  stops sending it to the phones.
- **PRC gets the password of Voice Apps' CUCM account**, to check the remote control account in CUCM, because Voice Apps
  knows it as an application that needs it (`cucm_password`, in Voice Apps' own list of products). Its requests to CUCM
  use HTTPS, and always check CUCM's certificate, as set on Voice Apps Administration.
- **PRC never sees the password of an administrator.** At each page, it asks Voice Apps who is logged in, through a
  socket that only its system user can open.
- **Every administrator** sees and controls every phone that the remote control account controls, and sets every
  setting.
- **The applications share one address**, `https://svc.example.net`. A form of one is worth nothing in another. A page
  is refused if it did not come through Apache's HTTPS site.

## What the installer does

Voice Apps runs `deploy/install.sh`, as root. In this order:

1. It stops before any change if the server does not run Debian 13, or if Voice Apps is missing or older than its
   version 1.4.1 (level 10: `voice-apps-update --require 10`).
2. It creates the system user `voice-prc`.
3. It copies the code to `/opt/voice-prc/src`. It installs Voice Apps' library and PRC in `/opt/voice-prc/venv`: their
   Python libraries come from PyPI. It links `/usr/local/bin/voice-prc`.
4. It creates `/var/lib/voice-prc`, the folder of the database.
5. It writes `/etc/voice-prc/config.toml` for the server's name, which Voice Apps gives (`voice-apps-update --host`). A
   file already there is kept, and its name too.
6. It installs `voice-prc.service`, enables it and restarts it. The file it replaces is kept as `voice-prc.service.old`.
7. It adds `www-data` to the group `voice-prc`, and writes the two Apache files. It restarts Apache only when these
   files or the group changed, after `apache2ctl configtest`. If Apache refuses the files, they are taken back.
8. It writes the product file, `/etc/voice-apps.d/voice-prc.toml`, and runs `voice-apps-update`: the login then knows
   PRC, and **Navigation** lists it.
9. It checks that the login answers (`voice-prc check --login`).

An Apache file or a product file that differs from PRC's is replaced, and kept as `.bak`: the login needs the ones of
this version.

It asks nothing. The Debian packages, Apache's modules, the two sites, their certificate and CUCM's images are Voice
Apps': this installer never changes them, nor the files of the other applications.
