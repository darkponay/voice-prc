# Set up PRC

The examples use `svc.example.net` for the server and `cucm-pub.example.net` for the CUCM publisher. Put your own names
in their place.

## Before you begin

- Voice Apps is installed on the server and set up:
  https://github.com/darkponay/voice-apps, version 1.4.1 or later (its
  [Set up](https://github.com/darkponay/voice-apps/blob/main/docs/setup.md)).
- The server reaches the CUCM publisher on TCP port 8443, and the phones on TCP port 80.
- The phones are Cisco desk phones with the XML API: 78xx, 88xx, 79xx, 69xx, 89xx, 99xx.
- You may create an application user in CUCM, change the phones and the access control groups, and open Cisco Unified
  Serviceability.

## Install

1. Open Voice Apps Administration, `https://svc.example.net/voice-apps/`, then **Software Upgrades > Install/Upgrade**.
2. Paste this link, then **Next**:

   `https://github.com/darkponay/voice-prc`

3. The page says what it found. Click **Install**, and wait for "Installation Status" to say "Installation successful:
   Phone Remote Control 0.4.0 is installed and running." (with the version you install). You may leave the page
   meanwhile: the installation goes on.

The first installation restarts Apache: every application of the server is unreachable for a few seconds.

PRC is then in the **Navigation** menu, as "Phone Remote Control". Nothing else is to be done on the server, and nothing
is asked: the host's name, the login, the administrators, the connection to CUCM and the time zone are Voice Apps'.

The same on the server's command line, as root: `voice-apps-install https://github.com/darkponay/voice-prc`

(What the installer does: [reference](reference.md#what-the-installer-does). By hand, for development:
[develop](develop.md#install-by-hand).)

## CUCM setup

PRC uses two CUCM accounts:

| Account | For | Set on |
|---|---|---|
| the CUCM account of Voice Apps, for example `voice-apps-api` | reading the phones, who controls them and where they are registered | Voice Apps Administration, already done. Its roles: below |
| the remote control account, for example `voice-prc-remote` | the phones: they obey this account only | PRC, in [First setup](#first-setup) |

### The account that reads CUCM

This is the account of
[Voice Apps' CUCM setup](https://github.com/darkponay/voice-apps/blob/main/docs/setup.md#cucm-setup). Voice Apps reads
the phones with it for PRC, and PRC checks the remote control account with it. This needs more roles than Voice Apps
alone. In Cisco Unified CM Administration:

1. Open **User Management > User Settings > Access Control Group**, then the group of this account.
2. In **Related Links**, choose **Assign Role to Access Control Group**, then **Go**.
3. Click **Assign Role to Group**, and add the roles that are missing:

   | Role | For |
   |---|---|
   | `Standard AXL API Users` | AXL: the phones, who controls them, and the remote control account |
   | `Standard AXL API Access` | the same |
   | `Standard CCM Admin Users` | RisPort70: where each phone is registered, and its IP address |
   | `Standard SERVICEABILITY Read Only` | the same |

   `Standard AXL Read Only API Access` can take the place of `Standard AXL API Access` for PRC, which only reads. If
   CUCM then refuses the reading of the phones or of the account, give `Standard AXL API Access` instead.
4. Click **Save**.

Then in Cisco Unified Serviceability, for the publisher:

1. **Tools > Service Activation**: **Cisco AXL Web Service** is activated.
2. **Tools > Control Center - Network Services**: **SOAP - Real-Time Service APIs** is running.

### The remote control account

A phone shows its screen and takes keys only for a CUCM account that controls it. It asks CUCM at each request. The
password of this account crosses the network **in clear**, because the phones take these requests over plain HTTP
only. So this account gets **no role at all**, and serves nothing else.

1. Open **User Management > Application User**, then **Add New**.
2. **User ID**: `voice-prc-remote`. **Password**: a strong one, used nowhere else.
3. In **Device Information**, move the phones that PRC may control from **Available Devices** to **Controlled Devices**.
4. Add no access control group. Click **Save**.
5. Click **Edit Credential**, check **Does Not Expire**, then **Save**. Without it, the password expires as its
   credential policy says, and you must then change it in CUCM and in PRC.

Good to know:

- PRC refuses the CUCM account of Voice Apps here. It warns when the account belongs to an access control group.
- An end user works too: its phones are then in the Controlled Devices of **User Management > End User**. Do not take
  a user that comes from LDAP: its password is the directory's.
- An application user and an end user must not have the same user ID: PRC would not know which one the phones check.

### The phones

1. **Web Access** is **Enabled** on each phone: **Device > Phone**, the phone,
   **Product Specific Configuration Layout**. It is off by default on many models. Click **Save**, then
   **Apply Config**: the phone resets.
2. **System > Enterprise Parameters**, **Phone URL Parameters**: **URL Authentication** names CUCM's own page. It is
   so by default: `http://cucm-pub.example.net:8080/ccmcip/authenticate.jsp`. The phones ask this page whether the
   account may control them.
3. The firewall lets the server reach the phones on TCP port 80.

## First setup

1. Open `https://svc.example.net/`, choose "Phone Remote Control" in **Navigation**, and log in with your CUCM account.
   The About page opens.
2. Open **System > Remote Control Settings**.
3. **Remote Control Account**: `voice-prc-remote`. **Remote Control Account Password**: its password, typed again in
   **Confirm Remote Control Account Password**.

   ![Remote Control Settings: the account voice-prc-remote, and its password typed twice](images/remote-control-settings.png)

4. Click **Save**. PRC tests the account first, as the phones will check it. The Status box then says "Update
   successful", and the page says when the password was set, and by whom. The password itself is never shown.

If the test fails, nothing is saved, and the page says why: see
[Troubleshoot](troubleshoot.md#the-remote-control-account).

**Test Account** makes the same test and saves nothing. The password is not kept on the page: type it again before you
save.

Until this is done, the phones are listed, but no screen and no key can be used.

## Check that it works

1. Open **Device > Phone**. The list shows the desk phones of CUCM. In the **Remote Control** column, "Controlled" is
   written for the phones of the remote control account.
2. Click a phone that is "Registered" and "Controlled". Its screen shows.
3. Click **Settings**, or **Applications** if the phone has no Settings key. The screen changes, on the page and on
   the phone.
4. On the server, as root: `sudo -u voice-prc voice-prc check`. It says whether PRC gets all it needs from CUCM and from
   Voice Apps, and what is missing otherwise ([an example](troubleshoot.md#first-checks)).

If something is wrong: [Troubleshoot](troubleshoot.md).

## Upgrade

The same as the installation, with the same link: **Software Upgrades > Install/Upgrade**, or, as root on the server,
`voice-apps-install https://github.com/darkponay/voice-prc`. The page shows the version installed and the one it found.

- **What stays**: the settings, the password of the remote control account, and `/etc/voice-prc/config.toml`.
- **What restarts**: PRC. Its pages do not answer for a few seconds, and nobody is logged out. The phones do not notice
  it. Apache restarts only when PRC's Apache files changed: every application of the server is then unreachable for a
  few seconds.
- **If the new version needs a newer Voice Apps**, the page says so, and nothing is changed:
  [upgrade Voice Apps](https://github.com/darkponay/voice-apps/blob/main/docs/setup.md#upgrade) first.
- **If the new version does not run**, the one before comes back by itself:
  [Backups and the way back](https://github.com/darkponay/voice-apps/blob/main/docs/reference.md#backups-and-the-way-back).

## Uninstall

On the server, as root. These commands remove only what is PRC's: first its service, then its Apache files and its place
in the menu, then its files and its user.

```bash
systemctl disable --now voice-prc                # stopped, and no longer started at boot
site=$(voice-apps-update --site)                 # the sites' folders: <site>.d/ and <site>-ssl.d/
rm -f /etc/apache2/$site.d/voice-prc.conf /etc/apache2/$site.d/voice-prc.conf.bak
rm -f /etc/apache2/$site-ssl.d/voice-prc-ssl.conf /etc/apache2/$site-ssl.d/voice-prc-ssl.conf.bak
rm -f /etc/voice-apps.d/voice-prc.toml /etc/voice-apps.d/voice-prc.toml.bak
gpasswd -d www-data voice-prc                    # Apache no longer opens PRC's socket
apache2ctl configtest && systemctl restart apache2
voice-apps-update                                # "Navigation" no longer lists PRC
cp -a /var/lib/voice-prc /root/voice-prc.saved   # only if the database may be needed again
chown -R root:root /root/voice-prc.saved         # (its user's number may be given to another user)
rm -f /etc/systemd/system/voice-prc.service /etc/systemd/system/voice-prc.service.old
rm -rf /etc/systemd/system/voice-prc.service.d   # your changes made with "systemctl edit voice-prc", if any
systemctl daemon-reload
rm -f /usr/local/bin/voice-prc
rm -rf /opt/voice-prc /etc/voice-prc /var/lib/voice-prc
rm -rf /var/backups/voice-apps/voice-prc         # Voice Apps' copy of the previous version and of its database
userdel voice-prc                                # and its group, voice-prc (www-data left it above)
```

- **The database** goes with `/var/lib/voice-prc`. It holds the passwords of the remote control account and of the CUCM
  account of Voice Apps: keep a copy as private as the original. Only root can read `/root`.
- If `database.path`, in `/etc/voice-prc/config.toml`, names another folder, copy or delete that database by hand.
- **What is shared stays**: Voice Apps, its Apache sites, CUCM's images, the other applications and the Debian packages.
- **In CUCM**, only the remote control account remains: delete it if nothing else uses it.
