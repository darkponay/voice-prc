# Reference of Cisco PRC

Where everything is, and how Cisco PRC behaves exactly. To do something: [Use](use.md). When something is wrong:
[Troubleshoot](troubleshoot.md).

## Settings

They are set on **System > Remote Control Settings**, kept in the database, and used at once, without a restart.

| Field | Setting | Default | Values |
|---|---|---|---|
| Remote Control Account | `phones.control_user` | empty: remote control is off, the phones are still listed | the user ID of a CUCM user: 128 characters at most, without quotation marks, slashes, `:` or control characters |
| Remote Control Account Password | | not set | the password of this account, typed twice. It is tested before it is saved, and never shown again |
| Live View Refresh | `phones.live_view_seconds` | 3 | 2 to 60 seconds |

The connection to CUCM, the administrators and the time zone are Cisco Apps', the same for every application:
**Navigation > Cisco Apps Administration**. Cisco PRC takes a change there within 30 seconds.

`cisco-prc settings` lists every setting, its value and where it comes from.

## Configuration file

`/etc/cisco-prc/config.toml` holds only what Cisco PRC needs before its database and its pages exist. The installer
writes it once, from `config.example.toml`, and never changes it afterwards. No password is in it. After a change by
hand: `systemctl restart cisco-prc`.

| Setting | As installed | What it is |
|---|---|---|
| `database.path` | `/var/lib/cisco-prc/cisco-prc.db` | the database, an absolute path |
| `web.listen_socket` | `/run/cisco-prc/http.sock` | the Unix socket where Apache reaches the service |
| `web.listen_host` | `127.0.0.1` | the TCP address, used only when `web.listen_socket` is empty |
| `web.listen_port` | `8087` | the TCP port, in the same case |
| `web.trusted_proxies` | `127.0.0.1`, `::1` | over TCP only: the addresses Apache connects from. The pages refuse any other address |
| `web.admin_base_url` | `https://svc.example.net/prc` | the address of the pages, with the name of your server. The origin of every form is checked against it. Empty: no pages |

- An unknown or misspelled setting is an error, never ignored: the service does not start, and `cisco-prc check` says
  why.
- A setting of the pages, or of Cisco Apps, written in this file is ignored: `cisco-prc check` and `cisco-prc settings`
  name it.
- **Another name for the server**: only when Cisco Apps was installed again under this name (`cisco-apps-update --host`
  prints it). Change it in `web.admin_base_url`, then install Cisco PRC again, with the same link: its Apache files are
  written for this name. Only the name may change: Apache serves the pages at `/prc/`.
- **Another folder for the database**: it must belong to the user `cisco-prc`. The service may only write in
  `/var/lib/cisco-prc`: allow the other folder with `systemctl edit cisco-prc`, and the lines `[Service]` and
  `ReadWritePaths=/the/folder`.
- **Leave `web.listen_socket` as it is**: Cisco PRC's two Apache files name this socket, and each upgrade writes these
  files again.
- `CISCO_PRC_CONFIG` in the environment, or `-c FILE`, names another file for a command.

## The phones

### What is read in CUCM

| What | How | When |
|---|---|---|
| the desk phones: description, type, device pool, owner, lines | AXL, on the publisher | every 5 minutes |
| the phones that the remote control account controls | the same | the same, and at once when a phone refuses the account |
| where each phone is registered, and its IP address | RisPort70, on the publisher | every minute |

- A desk phone is a phone whose device name begins with `SEP`. CTI ports, templates, Jabber and the other devices are
  left out.
- All is read again at once when the settings of CUCM change. The phones are read again at once when the remote control
  account changes, and when somebody opens the page of a phone that is unknown or not controlled yet, at most every 30
  seconds.
- A read that fails is tried again after 30 seconds. The last good list stays meanwhile.
- RisPort70 takes 15 queries a minute by default, for all the programs that use it. Cisco PRC makes one, or one for
  each 2000 phones. `cisco-prc check`, `phones` and `screenshot` make their own.
- When the publisher changes on Cisco Apps Administration, the list is emptied first: nothing goes to an address that
  another CUCM gave.

### What is sent to a phone

| Request | For |
|---|---|
| `GET http://<phone>/CGI/Screenshot` | the screen. Most models send a BMP picture, some a PNG. The page always shows a PNG |
| `POST http://<phone>/CGI/Execute` | a key (`Key:Soft1`) or a number (`Dial:1002`), in a `CiscoIPPhoneExecute` |

Both carry the user ID and the password of the remote control account. A phone gets a request only if:

- it is a desk phone of CUCM;
- the remote control account controls it, as last read;
- RisPort70 saw it registered, with an IP address, less than 15 minutes ago.

The address always comes from RisPort70, never from the browser. Transfer, Conference and Hold are `Key:FixedFeature1`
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
| Waiting for the screen when a page opens | 15 seconds |
| A screen less than 1 second old | shown to the other administrators too, unless a key was sent since |
| A picture | 2048 pixels on each side, 8 MB |
| Line keys | the first 16 |
| A number to dial | 32 digits |

A key is never sent a second time by Cisco PRC itself.

## Refused passwords

CUCM locks an account after too many wrong passwords. How many depends on its credential policy:

| Credential policy of CUCM 15 | Locks after | For how long |
|---|---|---|
| Default Credential Policy | 5 failed logons in 30 minutes | 30 minutes |
| Enhanced Security Credential Policy | 3 failed logons in 15 minutes | until an administrator unlocks the account |

**The remote control account.** Cisco PRC never causes more than 2 refusals in a row. This is a margin: it holds with
both policies.

- All the refusals are counted together: the phones', those of **Save** and **Test Account**, and those of `cisco-prc
  screenshot`. A test whose answer never came counts too: the password may have reached CUCM.
- The count is in the database. Neither a restart nor a new password ends it. It ends when CUCM accepts the account,
  or after 30 minutes without a refusal.
- After 2 refusals, nothing is sent with this account before the end of the count.
- A phone that refuses the account stops the requests to every phone for 35 minutes. Then one request tries again. A
  new password, or a **Test Account** that succeeds, ends this pause.
- Before this pause, Cisco PRC reads in CUCM whether the account still controls the phone. If it does not, only this
  phone is refused.
- The wrong passwords sent by another program are not in this count. Keep this account for Cisco PRC alone.

**The CUCM account of Cisco Apps**, with which Cisco PRC reads CUCM. After one refusal, Cisco PRC stops reading for 35
minutes, then sends one request, and so on. A new password saved on Cisco Apps Administration is tried within 30
seconds. This pause is not kept in the database: `systemctl restart cisco-prc` ends it.

## Files and folders

| Path | What it is |
|---|---|
| `/opt/cisco-prc/src` | the code, owned by root |
| `/opt/cisco-prc/venv` | its Python environment |
| `/usr/local/bin/cisco-prc` | the command, a link into this environment |
| `/etc/cisco-prc/config.toml` | the [configuration file](#configuration-file): root writes it, the group `cisco-prc` reads it (mode 640) |
| `/var/lib/cisco-prc/` | the folder of the database, for the user `cisco-prc` only (mode 700) |
| `/var/lib/cisco-prc/cisco-prc.db`, `-wal`, `-shm` | the database: the settings, the passwords, the count of refusals, the last settings that Cisco Apps gave (mode 600) |
| `/run/cisco-prc/http.sock` | the socket where Apache reaches the service |
| `/run/cisco-apps.d/cisco-prc/apps.sock` | the socket where Cisco PRC asks Cisco Apps who is logged in |
| `/etc/systemd/system/cisco-prc.service` | the service. `cisco-prc.service.old`: the one it replaced |
| `/etc/cisco-apps.d/cisco-prc.toml` | the product file: Cisco Apps reads it for the login and the **Navigation** menu |
| `/etc/apache2/svc.d/cisco-prc.conf` | Apache, port 80: sends `/prc/` to HTTPS |
| `/etc/apache2/svc-ssl.d/cisco-prc-ssl.conf` | Apache, port 443: the pages |
| `/var/backups/cisco-apps/cisco-prc/` | Cisco Apps' copy of the previous version and of its database |

`svc` is the first part of the server's name: `cisco-apps-update --site` prints it. A file of Apache or a product file
that the installer replaced is kept next to it, as `.bak`.

**To copy the database yourself**, as root: `systemctl stop cisco-prc`,
`cp -a /var/lib/cisco-prc /root/cisco-prc.saved`, then `systemctl start cisco-prc`. Keep the copy as private as the
original.

## Network

| From | To | Port | For |
|---|---|---|---|
| the administrators' browsers | this server | TCP 443 | the pages (TCP 80 only sends to 443) |
| this server | the CUCM publisher | TCP 8443 | AXL, RisPort70, and the test of the remote control account |
| this server | the phones | TCP 80 | the screens and the keys |
| the phones | CUCM | TCP 8080 by default | the check of the remote control account (**URL Authentication**) |
| this server | GitHub and PyPI | TCP 443 | the installation and the upgrades only |

The phones never call Cisco PRC: Cisco PRC calls them.

## The service and Apache

- **The service** is `cisco-prc.service`. It runs as the system user `cisco-prc`, and starts at boot. Make your own
  changes with `systemctl edit cisco-prc`: an upgrade replaces the file of the service itself.
- **Apache** receives the browsers, and gives `/prc/` to the service through its Unix socket. Only the group
  `cisco-prc` can open this socket, and Apache's user, `www-data`, is in this group. So no other web application of
  the server should run as `www-data`.
- **Port 80** serves nothing of Cisco PRC: `/prc/` is redirected to HTTPS. To check it on the server:

  ```bash
  curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' -H 'Host: svc.example.net' http://127.0.0.1/prc/
  # 301 https://svc.example.net/prc/
  ```

- **CUCM's images** come from Cisco Apps' folder, `/var/www/cisco-apps/cucm/`. The pages work without them.
- **Without Cisco Apps**, Cisco PRC goes on with the last settings it was given, even after a restart: it reads CUCM
  as before. But nobody can use its pages.

`/health` gives the state of the service in JSON. It is not published by Apache; on the server:

```bash
curl --unix-socket /run/cisco-prc/http.sock http://localhost/health
```

| Key | What it says |
|---|---|
| `ready` | `true` when Cisco Apps answers, the phones and their registrations were read, and no read is paused. Else `false`, with the HTTP status 503 |
| `login (cisco-apps)` | "answers", "does not answer", or "not asked yet" |
| `CUCM` | "set up", or what is missing |
| `paused (CUCM refused the password, retried every 35 minutes)` | the reads that wait: `phones`, `registrations` |
| `phones`, `phones controlled` | how many; `null` before the first read |
| `remote control paused (CUCM refused the account, minutes left)` | `null` when the phones may be used |
| `jobs (seconds ago)` | for each read: when it last worked, or its last error |

`ready` does not depend on the remote control account.

## Passwords and security

- **The passwords are in the database as they are, not encrypted**: the one of the remote control account, and the one
  of Cisco Apps' CUCM account, as Cisco Apps last gave it. Only the user `cisco-prc` and root can read the database.
  Keep every copy as private. There is no file of passwords.
- **They are never shown again** on a page, never logged, and never printed by a command.
- **The password of the remote control account crosses the network in clear**, to each phone. This is why this account
  must have no role, and why Cisco PRC refuses Cisco Apps' own account there. If Cisco Apps takes this same account
  later, Cisco PRC stops sending it to the phones.
- **Cisco PRC gets the password of Cisco Apps' CUCM account** because Cisco Apps knows it as an application that needs
  it (`cucm_password`, in Cisco Apps' own list of products). Its requests to CUCM use HTTPS, and always check CUCM's
  certificate, as set on Cisco Apps Administration.
- **Cisco PRC never sees the password of an administrator.** At each page, it asks Cisco Apps who is logged in,
  through a socket that only its system user can open.
- **Every administrator** sees and controls every phone that the remote control account controls, and sets every
  setting.
- **The applications share one address**, `https://svc.example.net`. A form of one is worth nothing in another. A page
  is refused if it did not come through Apache's HTTPS site.

## What the installer does

Cisco Apps runs `deploy/install.sh`, as root. In this order:

1. It stops before any change if the server does not run Debian 13, or if Cisco Apps is missing or older than level 8
   (`cisco-apps-update --require 8`).
2. It creates the system user `cisco-prc`.
3. It copies the code to `/opt/cisco-prc/src`. It installs Cisco Apps' library and Cisco PRC in `/opt/cisco-prc/venv`:
   their Python libraries come from PyPI. It links `/usr/local/bin/cisco-prc`.
4. It creates `/var/lib/cisco-prc`, the folder of the database.
5. It writes `/etc/cisco-prc/config.toml` for the server's name, which Cisco Apps gives (`cisco-apps-update --host`). A
   file already there is kept, and its name too.
6. It installs `cisco-prc.service`, enables it and restarts it. The file it replaces is kept as `cisco-prc.service.old`.
7. It adds `www-data` to the group `cisco-prc`, and writes the two Apache files. It restarts Apache only when these
   files or the group changed, after `apache2ctl configtest`. If Apache refuses the files, they are taken back.
8. It writes the product file, `/etc/cisco-apps.d/cisco-prc.toml`, and runs `cisco-apps-update`: the login then knows
   Cisco PRC, and **Navigation** lists it.
9. It checks that the login answers (`cisco-prc check --login`).

An Apache file or a product file that differs from Cisco PRC's is replaced, and kept as `.bak`: the login needs the ones
of this version.

It asks nothing. The Debian packages, Apache's modules, the two sites, their certificate and CUCM's images are Cisco
Apps': this installer never changes them, nor the files of the other applications.
