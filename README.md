# Cisco PRC

Cisco PRC (Cisco Phone Remote Control): see the screen of a Cisco IP phone and press its keys from a web page, through the phone's XML API.

An admin opens **Device > Phone**, finds a desk phone of CUCM, and gets its
Remote Control page: the phone's screen as it is now, its softkeys, navigation
pad, keypad, line keys and feature keys, and a field to dial a number. Each key
pressed goes to the phone at once, and the page shows the screen as the phone
redrew it. "Start Live View" refreshes the screen every few seconds while the
tab is visible. Cisco PRC's admins, the CUCM accounts that CUCM's access control
groups make admins, log in with their CUCM account, as with Cisco PDM and Cisco UMB.

```
admin's browser ── HTTPS ── Apache ── Cisco PRC ── AXL, RisPort70 ── CUCM publisher
                                          │                              ▲
                                          └── HTTP (port 80) ── phone ───┘ authenticate.jsp
                                              /CGI/Screenshot              (the phone checks
                                              /CGI/Execute                  the account)
```

The phones' own web server does the work: `GET /CGI/Screenshot` returns the
screen (a BMP on most models, a PNG on some; Cisco PRC turns it into a PNG), and
`POST /CGI/Execute` takes a `CiscoIPPhoneExecute` with `Key:` and `Dial:` URIs
(Cisco Unified IP Phone Services Application Development Notes). Both need a
user ID and password, which the phone checks with CUCM: a CUCM account whose
Controlled Devices include the phone, the **remote control account** (see "CUCM
setup"). CUCM is never written to.

> Status: written and tested against fakes only (`pytest`). Nothing
> has run against a real CUCM or a real phone yet, and the installer has not run
> on a server. "Not tested" below lists what was taken from Cisco's documents
> and needs checking on a real cluster.

## What it does, and what it never does

- **Device > Phone** ("Find and List Phones") lists the desk phones of CUCM
  (device names starting with `SEP`; Jabber, CTI ports and templates are left
  out), read with Cisco PRC's AXL account every 5 minutes, with their lines, their
  registration and IP address (RisPort70, one query a minute for all the phones),
  and whether the remote control account controls them. Search and sort as on
  CUCM's own Find and List pages.
- A phone's **Remote Control** page takes its screen when it opens. The keys are
  ordinary form buttons: the page works without JavaScript (each key reloads the
  page with the new screen). With JavaScript (`static/remote.js`, allowed by the
  Content Security Policy at its exact address only), keys are sent without
  reloading, and the live view refreshes the screen every
  `phones.live_view_seconds` (3 by default, 2 to 60).
- A request goes to a phone only if it is a desk phone of CUCM, the remote
  control account controls it (as last read), and RisPort70 saw it registered,
  with an IP address, less than 15 minutes ago. The address always comes from
  RisPort70, never from the browser. A phone not found, or not controlled yet,
  makes Cisco PRC read the phones again (at most every 30 seconds), so a phone
  associated a moment ago works without waiting.
- Each key pressed and each number dialled is logged with the admin's user ID,
  the phone and what the phone answered. Watching the live view is not a use of
  the session: the inactivity box still opens after 30 minutes without a click.
- **Cisco PRC never causes more than 2 refusals in a row of the remote control
  account**, fewer than the failed logons that lock it in CUCM (its Credential
  Policy's "Failed Logon": 3 by default; check it on the cluster). One count per
  account, kept in the database (a restart does not reset it), whatever sends
  the password: the phones, "Test Account" on the settings page, or
  `cisco-prc screenshot`. After 2 refusals in a row, nothing is sent with the
  account until 30 minutes pass without one. A phone that refuses it stops
  every phone for 35 minutes (then one request tries again), unless CUCM, read
  again at once, says the account no longer controls that phone. Until a phone
  has accepted the account, requests go one at a time; after that, two at most.
  A phone accepting it ends the count, as in CUCM. Other accounts (Cisco PRC's
  own, admins) are not counted with it: keep the remote control account for
  Cisco PRC alone.
- One screenshot and one key at a time per phone; a screenshot less than a
  second old is shared between admins watching the same phone (never one taken
  while a key was being sent). A key that cannot have its turn within 10
  seconds is not sent at all, and the page says so.

Not included: video, the phone's audio, touch screens' gestures (a key per
button only), Webex/MPP and CE devices (no XML API), and Jabber.

## Install on Debian 13 (behind Apache)

Install cisco-apps first (its README.md, "Install on Debian 13"): it installs
every Debian package Cisco PRC needs (Python, git, Apache...), Apache's modules,
the host's two sites and CUCM's images, which Cisco PRC uses and never changes.
Cisco PRC needs cisco-apps level 3 (cisco-apps 0.3.0 or later): level 2 added
Cisco PRC's entry on the host's root page, level 3 the packages `git` (to clone
and pull this repository), `ca-certificates` (HTTPS to GitHub, PyPI, and CUCM
when no CA certificate is pasted), `curl` (the checks below) and `sudo` (the
commands `sudo -u cisco-prc cisco-prc ...`). Cisco PRC's installer installs no
Debian package. Create Cisco PRC's CUCM account too (see "CUCM setup" below):
the setup wizard tests it.

Then, as root (`su -` or `sudo -i` first if you log in with another account),
clone Cisco PRC's public repository into `/opt/cisco-prc/src` and run its
installer from there:

```bash
git clone https://github.com/darkponay/cisco-prc.git /opt/cisco-prc/src
bash /opt/cisco-prc/src/deploy/install.sh --dry-run   # what it would do; nothing is changed
bash /opt/cisco-prc/src/deploy/install.sh
```

The installer takes the service's host name from cisco-apps
(`cisco-apps-update --host`), else asks for it (or `--host svc.example.net`),
then:

1. checks that cisco-apps (level 3) is there (`cisco-apps-update --require 3`),
   and stops before any change if it is not, or older: install or upgrade
   cisco-apps first;
2. creates the system user `cisco-prc`;
3. installs the clone it runs from, `/opt/cisco-prc/src` (owned by root), in
   `/opt/cisco-prc/venv`, and links `/usr/local/bin/cisco-prc` (run from a copy
   elsewhere, it first copies that copy to `/opt/cisco-prc/src`);
4. creates `/var/lib/cisco-prc` (mode 700, owned by `cisco-prc`), the database's
   folder;
5. writes `/etc/cisco-prc/config.toml`, the bootstrap file (see "Configuration
   and secrets"), for that host name. One that is already there is never
   overwritten;
6. installs the systemd unit `cisco-prc.service`, enables it and (re)starts it;
7. Apache: adds `www-data` to the `cisco-prc` group and Cisco PRC's two snippets
   (`/etc/apache2/<site>.d/cisco-prc.conf` and
   `/etc/apache2/<site>-ssl.d/cisco-prc-ssl.conf`, where `<site>` is the site
   cisco-apps made, `cisco-apps-update --site`), and restarts Apache only when they
   or the group changed, after `apache2ctl configtest` (if Apache refuses them,
   they are taken back, the replaced ones from their `.bak`, and Apache is not
   restarted); then writes the product file
   `/etc/cisco-apps.d/cisco-prc.toml` and runs `cisco-apps-update`, which lists
   Cisco PRC on the host's root page;
8. prints a one-time setup code and the address of the setup wizard.

A file already there that differs from Cisco PRC's is shown, and replaced (kept
as `.bak`) only if you say so; without a terminal, it is kept as it is. Cisco
PDM's, Cisco UMB's and cisco-apps' files are never changed. No secret file at any
point: the passwords and every other setting are set on the config page.

### First setup: the setup wizard

Until CUCM is set up (its address, Cisco PRC's account and its password), the
service runs in setup mode: no CUCM read, `/health` says `"ready": false` and
`"setup_mode": true`, and every page of the config page leads to its setup wizard,
`https://svc.example.net/prc/setup`. Open it at exactly that address
(the one the installer prints); opened by IP address or by another name, its
forms are refused. Type the setup code there ("Code"), then:

1. "CUCM": the publisher, Cisco PRC's AXL account and its password, the AXL
   version and the CA certificate of CUCM's Tomcat (pasted as PEM, or "Use the
   Certificate Presented by CUCM" once its SHA-256 fingerprint is compared with
   CUCM's OS Administration page), tested live: a value that cannot work is not kept;
2. "Administrators": CUCM access control groups and accounts, read live, with the
   accounts that will be able to log in (refused if nobody);
3. "Finish" saves everything at once (nothing is saved before), uses up the code
   and restarts the service in normal mode: CUCM's admins then log in as usual.

Then, logged in, open **System > Remote Control Settings**: type the remote
control account (see "CUCM setup") and its password, "Test Account" if you like
(nothing is saved), "Save", and "Restart Cisco PRC to Apply". Until then the
phones are listed but no screen or key can be used.

A setup code works for an hour (`--minutes`), until the setup is done; only the
last one printed works. Wrong codes are limited per client address (they never end
the code). A new one: `sudo -u cisco-prc cisco-prc setup-code`. A code also opens
the wizard on a service that is set up, starting from the current settings: the
way back in when nobody can log in any more. The code is printed once, kept only
as a digest and never logged.

### Upgrade an existing install

As root: upgrade cisco-apps first when the level Cisco PRC needs changes (its
README.md, "Upgrade"; the installer says so and stops otherwise), then pull the
new version and run the installer again:

```bash
git -C /opt/cisco-prc/src pull --ff-only
bash /opt/cisco-prc/src/deploy/install.sh --dry-run   # nothing is changed
bash /opt/cisco-prc/src/deploy/install.sh
```

An earlier install whose `/opt/cisco-prc/src` is a copy, not a clone: move it
aside (`mv /opt/cisco-prc/src /opt/cisco-prc/src.copy`), clone as in "Install on
Debian 13", run the installer, then delete the old copy.

What the installer does with what it finds:
- `/etc/cisco-prc/config.toml` is left as it is (a setting of the config page
  still in it is ignored: `cisco-prc check` and `cisco-prc settings` name it);
- the systemd unit is replaced by Cisco PRC's; the one it replaces is kept as
  `/etc/systemd/system/cisco-prc.service.old`. Local changes go in a drop-in:
  `systemctl edit cisco-prc`;
- only Cisco PRC's two snippets and its product file are shown and replaced on yes
  (`.bak`);
- cisco-prc is restarted; Apache only if a snippet or the group changed;
- the root page is rebuilt by `cisco-apps-update`; the command's link is refreshed;
- no setup code once CUCM is set up.

### Uninstall

As root, Cisco PRC's own pieces only, in this order: the service; its snippets
and its product file, then Apache and the host's root page without them; then its
files and its user:

```bash
systemctl disable --now cisco-prc                # stopped, and no longer started at boot
site=$(cisco-apps-update --site)                 # the sites' folders: <site>.d/ and <site>-ssl.d/
rm -f /etc/apache2/$site.d/cisco-prc.conf /etc/apache2/$site.d/cisco-prc.conf.bak
rm -f /etc/apache2/$site-ssl.d/cisco-prc-ssl.conf /etc/apache2/$site-ssl.d/cisco-prc-ssl.conf.bak
rm -f /etc/cisco-apps.d/cisco-prc.toml /etc/cisco-apps.d/cisco-prc.toml.bak
gpasswd -d www-data cisco-prc                    # Apache no longer opens Cisco PRC's socket
apache2ctl configtest && systemctl restart apache2
cisco-apps-update                                # the host's root page no longer lists Cisco PRC
cp -a /var/lib/cisco-prc /root/cisco-prc.saved   # only if the database may be needed again
chown -R root:root /root/cisco-prc.saved          # (its user's number may be given to another user)
rm -f /etc/systemd/system/cisco-prc.service /etc/systemd/system/cisco-prc.service.old
rm -rf /etc/systemd/system/cisco-prc.service.d   # a drop-in (systemctl edit cisco-prc), if any
systemctl daemon-reload
rm -f /usr/local/bin/cisco-prc
rm -rf /opt/cisco-prc /etc/cisco-prc /var/lib/cisco-prc   # the clone /opt/cisco-prc/src with it
userdel cisco-prc                                # and its group, cisco-prc (www-data left it above)
```

The database goes with `/var/lib/cisco-prc`: copy it first, as above, if it may
be needed again. It holds the passwords set on the config page, so keep the copy
as private (`/root` is readable by root only). If `database.path` (in
`/etc/cisco-prc/config.toml`) names another folder, copy or delete that database
by hand.

Nothing shared is touched: cisco-apps' sites and their folders, the other
applications' snippets (Cisco PDM's, Cisco UMB's), `/var/www/cisco-apps` and the
Debian packages stay (cisco-apps installed them, for every application). Cisco
PRC never writes to CUCM: only its two accounts and the `Cisco PRC API` access control
group stay there (see "CUCM setup"); delete them if nothing uses them any more.

### Service, Apache and checks

```bash
journalctl -u cisco-prc -f        # "setup mode: CUCM is not set up yet" until the setup wizard is done
curl --unix-socket /run/cisco-prc/http.sock http://localhost/health
curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' -H 'Host: svc.example.net' http://127.0.0.1/prc/
                                  # 301 to https://svc.example.net/prc/
```

The service listens on the Unix socket `/run/cisco-prc/http.sock`
(`web.listen_socket`). Only members of the `cisco-prc` group (`www-data` joins it)
can reach it. Nothing of Cisco PRC is served on port 80: the phones never call
it (Cisco PRC calls them), so `/prc/` on port 80 is only redirected to HTTPS. No
other web application of this host should run as `www-data`, since `www-data`
can open the socket.

If CUCM refuses Cisco PRC's own AXL password, Cisco PRC pauses its CUCM reads
(`/health` lists them as "paused", `"ready": false`, and the config page says
when the next try is), then sends one request again every 35 minutes, as Cisco
PDM does. A changed password: save the new one on "System > CUCM Settings" (it is
tested before it is saved), then "Restart Cisco PRC to Apply". The remote control
account gets the same pause (see above): the phone pages say when the next try is.

Run the command line as the `cisco-prc` user, so that the database files keep the
right owner:

```bash
alias cisco-prc='sudo -u cisco-prc /opt/cisco-prc/venv/bin/cisco-prc -c /etc/cisco-prc/config.toml'
cisco-prc check
cisco-prc phones 1001                       # the phones whose name, description or line has "1001"
cisco-prc screenshot SEP00AA00000001 /tmp/screen.png
```

(`sudo -u cisco-prc cisco-prc check` works too: the installer links
`/usr/local/bin/cisco-prc`, and `/etc/cisco-prc/config.toml` is the default.)

Certificates: if the CUCM Tomcat certificate is not signed by a public CA, paste
its CA (or the self-signed certificate) as PEM on "System > CUCM Settings"
(or in the setup wizard). The phones are reached over plain HTTP: they have no
HTTPS for these requests.

### Config page (HTTPS)

The config page's address, `web.admin_base_url`
(`https://svc.example.net/prc/`), opens Cisco PRC's login page, or its
About page once logged in. The host's own root page
(`https://svc.example.net/`) is cisco-apps': it lists Cisco PRC with
Cisco PDM and Cisco UMB.

Who is an admin is CUCM's decision. Cisco PRC reads from CUCM, every
`web.admin_refresh_seconds` (60, at most 300) and with its own AXL account, the
members of the access control groups in `web.admin_groups` ("Standard CCM Super
Users" by default), application users and active end users, plus the accounts
listed in `web.admin_users` (all three on "System > Configuration Site Access").
If the list cannot be read for 15 minutes, nobody is let in. Every admin may
control every phone the remote control account controls.

Admins log in with their full CUCM user ID and the password they use on Cisco
Unified CM Administration: an application user by one AXL request made with that
account, an end user by User Data Services. Cisco PRC never checks a password
itself and never stores or logs one. A wrong password, an account that is not an
admin and a missing role get the same answer, never sooner than 1.5 seconds.
Failed logins are counted per account and per client address: after 3 failures
for an account (10 for one address; 2 for Cisco PRC's own CUCM account), Cisco PRC
stops trying it until 30 minutes have passed without a failure. Sessions end
after 30 minutes idle, 8 hours at most, or when the service restarts.

The pages look and work like CUCM's own administration pages, in English only.
Cisco PRC shares the origin `https://svc.example.net` with Cisco PDM
and Cisco UMB, with its own cookies (`__Host-cisco-prc`), HTTPS marker and path.

## CUCM setup

### API user (AXL and RisPort70)

Cisco PRC reads CUCM with this account: the phones, the remote control account
and its Controlled Devices, the admins (AXL SQL), and where each phone is
registered (RisPort70). It never writes.

1. **User Management > User Settings > Access Control Group > Add New**: name
   `Cisco PRC API`, then **Assign Role to Group**:
   `Standard AXL API Users`, `Standard AXL Read Only API Access`,
   `Standard CCM Admin Users`, `Standard SERVICEABILITY Read Only`.
2. **User Management > Application User > Add New**: user ID `cisco-prc-api`,
   a strong password, member of `Cisco PRC API`. (The setup wizard takes any
   application user with these roles, as Cisco PDM does.)
3. **Cisco Unified Serviceability > Tools > Service Activation**: **Cisco AXL
   Web Service** active on the publisher; **SOAP - Real-Time Service APIs**
   running.

If `cisco-prc check` reports that the SQL query is refused, replace
`Standard AXL Read Only API Access` with `Standard AXL API Access`.

### Remote control account

The phones check this account with CUCM for each screenshot and each key. Its
password crosses the network **in clear** (the phones speak HTTP only, as for
every push application), so it gets **no role at all** and serves nothing else:
Cisco PRC refuses Cisco PRC's own AXL account there, and warns when the account
belongs to any access control group.

1. **User Management > Application User > Add New**: user ID
   `cisco-prc-remote`, a strong password of its own, no access control group.
   (An end user works too: then its phones go in its "Controlled Devices" on
   **User Management > End User**. Not an LDAP user: its password is the
   directory's.)
2. In its **Device Information**, move every phone it may control to
   **Controlled Devices**. Cisco PRC reads them again every 5 minutes, and at once
   when an admin opens a phone that is not controlled yet.
3. On Cisco PRC: **System > Remote Control Settings**, its user ID and its
   password, "Save", then "Restart Cisco PRC to Apply". The password is tested
   first, as the phones will check it: CUCM's authentication service
   (`https://<publisher>:8443/ccmcip/authenticate.jsp`) asked for one of the
   account's Controlled Devices. A refused password counts toward the account's
   lockout in CUCM, and is counted with the phones' refusals: after 2 refusals in
   a row, nothing is sent with the account (by the page or the phones) until 30
   minutes pass without one.

### The phones

- **Device > Phone > (the phone) > Product Specific Configuration Layout**:
  **Web Access** = Enabled (on many models it is off by default; the phone then
  answers 403 or 404, and the page says so). Saved and applied, the phone resets.
- **System > Enterprise Parameters > Phone URL Parameters**: **URL
  Authentication** must name CUCM's `authenticate.jsp` (CUCM's default,
  `http://<publisher>:8080/ccmcip/authenticate.jsp`): the phones ask it whether
  the remote control account may control them.
- The phones must be reachable from this host on TCP port 80.
- Models: Cisco desk phones with the XML API (78xx, 88xx, 79xx, 69xx, 89xx,
  99xx). A model without screenshots, or without a key Cisco PRC offers, answers
  an error that the page shows; the other keys still work.

## Configuration and secrets

Cisco PRC is configured on its config page, with no secret file to fill. Two places:

- **The bootstrap file**, `/etc/cisco-prc/config.toml` (see `config.example.toml`):
  what Cisco PRC needs before its database and pages exist. The installer writes
  it; edit it by hand only to change the config page's address or where Cisco PRC
  listens (then `systemctl restart cisco-prc`): `database.path`, where the service
  listens (`web.listen_socket`, or `web.listen_host`, `web.listen_port` (8087) and
  `web.trusted_proxies`), and `web.admin_base_url`, the config page's own address
  (every form's origin is checked against it, the setup wizard's first).
- **The config page**, for everything else, kept in the database:

  | Page | Settings |
  |---|---|
  | "System > CUCM Settings" | `cucm.publisher`, `cucm.api_user` and its password, `cucm.axl_version`, the CA certificate (pasted as PEM: `cucm.ca_pem`) |
  | "System > Remote Control Settings" | `phones.control_user` and its password, `phones.live_view_seconds` |
  | "System > Configuration Site Access" | `web.admin_groups`, `web.admin_users`, `web.timezone`, `web.admin_refresh_seconds` |

  Each page shows where each value comes from ("database" or "default"), checks
  the values, and tests live what needs it before saving. Saved settings apply
  when Cisco PRC restarts ("Restart Cisco PRC to Apply": systemd starts it again,
  exit status 75); that logs everyone out and stops every live view.

`cisco-prc settings` lists every setting with its value and where it comes from,
and whether the service would start in setup mode; for a password, only where it
comes from.

Passwords are kept in the database as they are, not encrypted: Cisco PRC makes
the database and its `-wal` and `-shm` files readable by the `cisco-prc` user
only (mode 600). Its backups must stay as private. They are never shown again on
a page, logged or printed by a command.

Unknown or misspelled settings in the file are refused, so a typo never falls
back to a default silently.

## Commands

```bash
cisco-prc setup-code                    # a one-time code for the config page's setup wizard (printed once,
                                        # valid 60 min: --minutes; the previous code stops working);
                                        # --if-needed: only while CUCM is not set up (the installer)
cisco-prc settings                      # every setting the config page sets: its value, where it comes
                                        # from (database, default); a password: where only
cisco-prc check                         # CUCM (AXL, UDS, the admin list, the phones, RisPort70) and the
                                        # database (in setup mode: says so first, and does not test CUCM)
cisco-prc admins                        # who CUCM makes an admin of the config page, and how
                                        # each password will be checked (AXL or UDS)
cisco-prc admins test axluser           # check one admin's password with CUCM, once, as the
                                        # login page will (a wrong one counts toward the lockout)
cisco-prc phones [TEXT]                 # the desk phones: registration, IP address, controlled or not
cisco-prc screenshot SEP... FILE.png    # one phone's screen, as the Remote Control page shows it
                                        # (counted with the service's refusals: it sends nothing
                                        # while the account has a refusal less than 30 minutes old)
cisco-prc serve                         # the service (systemd runs it)
```

## Not tested

Written from Cisco's documents and checked only against fakes; to check on a real cluster:

- CUCM's authentication service: its answer (`AUTHORIZED`, `UN-AUTHORIZED`,
  `ERROR`), its parameters (`UserID`, `Password`, `devicename`) and that it
  answers on port 8443 as on 8080.
- `enduserdevicemap.tkuserassociation = 1` as an end user's Controlled Devices.
- `/CGI/Screenshot` on each model (BMP depths and masks; some answer a PNG; a
  refused account answered as HTTP 401 or as `CiscoIPPhoneError Number="4"`) and
  `/CGI/Execute`'s answers, and what a phone with Web Access disabled answers.
- The key names of each model: `Key:FixedFeature1` to `3` (Transfer,
  Conference, Hold) on the 8800, 8900, 9800 and 9900 phones, `Key:Hold`
  elsewhere, `Key:NavBack`, `Key:Release`, `Key:VolDwn`, `Key:Headset`...; and
  whether a key the model lacks is refused ("URI not found") or dropped silently.
- `Dial:` with a leading `+` (Cisco's notes list only digits, `*`, `#`).
- The Credential Policy of the remote control account on a real cluster
  ("Failed Logon", "Reset Failed Logon Attempts Every"): Cisco PRC assumes at
  least 3 and 30 minutes. The pages copied from Cisco PDM and Cisco UMB (login,
  CUCM Settings) say 5 failures: to check, and align in the three applications.
- The CUCM look of the new pages next to Cisco PDM's and Cisco UMB's.
- The installer, on a real server.

## Development

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[test]'
.venv/bin/pytest
```

The core (login, sessions, settings pages, setup wizard, installer) is copied
from Cisco PDM and Cisco UMB; keep fixes in step with them.
