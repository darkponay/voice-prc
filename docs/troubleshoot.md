# Troubleshoot Cisco PRC

Search this page for the words you see. "..." stands for a name, a number or a reason. The pages say what is wrong in
their **Status** box, and the page of a phone also under the screen.

In the examples, `cisco-prc-remote` is the remote control account, and `cisco-apps-api` the CUCM account of Cisco Apps.

## First checks

On the server, as root. The first line that fails says where to look.

```bash
systemctl status cisco-prc --no-pager        # does the service run?
sudo -u cisco-prc cisco-prc check            # what it needs, one line each
curl --unix-socket /run/cisco-prc/http.sock http://localhost/health   # its state: "ready": true when all is well
journalctl -u cisco-prc -n 50 --no-pager     # its log, the last lines
systemctl status cisco-apps --no-pager       # the login page of every application
```

When all is well, `check` shows this, without the word "WARNING":

```
Configuration  /etc/cisco-prc/config.toml
Settings       1 set on the config page, 1 default (see "cisco-prc settings")
Login          cisco-apps answers on /run/cisco-apps.d/cisco-prc/apps.sock: CUCM publisher cucm-pub.example.net, time zone Europe/Paris
AXL            https://cucm-pub.example.net:8443/axl/  OK as cisco-apps-api, CUCM 15.0.1.12900(234)
Phones         120 desk phone(s) in CUCM, 118 controlled by the remote control account cisco-prc-remote (System > Remote Control Settings)
RisPort70      cucm-pub.example.net  OK: 112 of the 120 desk phones registered
Database       /var/lib/cisco-prc/cisco-prc.db: OK
```

`check` does not test the password of the remote control account: **System > Remote Control Settings > Test
Account** does. On the pages, look at **Device > Phone** first: its Status box says why CUCM or the phones cannot be
used.

Without the command line: **System > Installed Applications**, on Cisco Apps Administration, says whether Cisco PRC
runs.

## The pages do not open

A refused page has a heading, for example "This page is not available now." Search for the sentence under it, or for
the heading when there is no sentence.

| What you see | Why | What to do |
|---|---|---|
| The browser finds nothing at `https://svc.example.net/` | Apache or the server is stopped | `apache2ctl configtest`, then `systemctl restart apache2` |
| "The common login of this server does not answer", or `cisco-apps does not answer on ...` from `cisco-prc check` | Cisco Apps' service is stopped: nobody can open the pages. Cisco PRC still reads CUCM meanwhile | `systemctl restart cisco-apps`; its log: `journalctl -u cisco-apps` |
| Apache's "Service Unavailable" at `/prc/` | Cisco PRC's service is stopped | `systemctl restart cisco-prc`, then the first checks above |
| The login page comes back again and again | Cisco PRC's Apache file is not the one of its installer | [Install it again](setup.md#install), with the same link |
| "cisco-prc is not among the applications of this server now" | Cisco PRC was installed or upgraded a moment ago, or its product file, `/etc/cisco-apps.d/cisco-prc.toml`, is missing or wrong | Wait a minute. If it stays, install it again, with the same link |
| "HTTPS only." | The request did not come through Cisco PRC's Apache file for HTTPS, or that file was changed. Or Cisco PRC listens on a TCP address, and Apache's address is not in [`web.trusted_proxies`](reference.md#configuration-file) | Open `https://svc.example.net/prc/`. If it stays, install it again, with the same link |
| "Form refused (wrong origin)." | The address in the browser is not the one of `web.admin_base_url`: another name, or the IP address | Open the pages with the server's exact name: `cisco-apps-update --host` prints it |
| "The attempted action was a violation of security protocols and will not be allowed. ...", or "Form refused (expired page)." when you log out | The page was opened before your last login | Open the page again from the menu, then do it again |
| "This form was already sent, or its page is too old: nothing was done again." | A double click, or a page left open for long | Look at the page as it is now, then do it again if needed |
| "The rights cannot be checked: the list of administrators could not be read from CUCM for 15 minutes" | CUCM does not answer Cisco Apps. Your session is still there | [Cisco Apps' table on CUCM](https://github.com/darkponay/cisco-apps/blob/main/docs/troubleshoot.md#cucm) |
| "The requested page does not exist." | The address is not one of Cisco PRC's: an old bookmark, for example | "click here", on this page, opens the About page |
| "An error has occurred" | Cisco PRC made a mistake: its log says which one | `journalctl -u cisco-prc -n 50 --no-pager`. Load the page again; if it stays, `systemctl restart cisco-prc` |
| "Not Found" at `/prc/` | `web.admin_base_url` is empty in `/etc/cisco-prc/config.toml`: there are no pages then | [Set it](reference.md#configuration-file), then `systemctl restart cisco-prc` |
| Your password is refused, nobody can log in | The login page is Cisco Apps' | [Its own table](https://github.com/darkponay/cisco-apps/blob/main/docs/troubleshoot.md#nobody-can-log-in) |
| CUCM's images are missing | They are Cisco Apps' | [Its own table](https://github.com/darkponay/cisco-apps/blob/main/docs/troubleshoot.md#images-of-cucm) |

## The service does not start

`journalctl -u cisco-prc -n 50 --no-pager` shows a line that begins with `error:`. When the mistake is in the
configuration file, `sudo -u cisco-prc cisco-prc check` shows it too.

| What you see | Why | What to do |
|---|---|---|
| `configuration file not found: ...` | `/etc/cisco-prc/config.toml` is missing | Install it again, with the same link: the installer writes it |
| `...: invalid TOML: ...` | The file is not well written: a quote is missing, for example | Correct the line that the message names |
| `unknown setting(s) in [web]: ...`, or `unknown section or setting at top level: ...` | A name is misspelled: an unknown name is refused | Correct it: [the settings](reference.md#configuration-file) |
| `web.admin_base_url must be an https:// address such as ...` | This address begins with `http://`, or is not complete | Write it as `https://svc.example.net/prc` |
| `cannot open the database ...`, or `cannot create the database folder ...` | The service cannot write in the folder of `database.path`. It may write in `/var/lib/cisco-prc` only. (`cisco-prc check` does not have this limit: it may say "OK") | Put `/var/lib/cisco-prc/cisco-prc.db` back in `database.path`. For another folder: make the user `cisco-prc` its owner, then `systemctl edit cisco-prc`, and write `[Service]` and `ReadWritePaths=/the/folder` on two lines |
| `... was created by a newer version of Cisco PRC` | An older version was installed over a newer one, and the newer one changed the database | Install the newer version again |
| `run cisco-prc as the owner of ...`, from a command | The command was run as root. The files it leaves could stop the service | `sudo -u cisco-prc cisco-prc check` |
| `cannot read /etc/cisco-prc/config.toml: Permission denied`, from a command | The command was run by another user | The same |

After a correction: `systemctl restart cisco-prc`.

A warning `config.toml still sets ...`, or `config.toml still has a [cucm] section`, stops nothing. The setting is
ignored: it is on the pages, or on Cisco Apps Administration for what every application shares. Remove it from the file.

## Cisco PRC does not read CUCM

The pages say it, and so does `sudo -u cisco-prc cisco-prc check`. The settings of CUCM are on Cisco Apps
Administration, **System > CUCM Settings**. Cisco PRC takes a change there within 30 seconds, without a restart.

On **Device > Phone**, the message begins with "Reading the phones in CUCM fails" or "Reading in CUCM where the phones
are registered fails". What follows is in the table.

Meanwhile the list of the phones stays as it was last read. When Cisco PRC cannot read where they are registered, their
screens and their keys work for 15 minutes more, then stop: it no longer knows their addresses.

| What you see | Why | What to do |
|---|---|---|
| "CUCM is not set up yet" | Cisco Apps does not know the CUCM publisher | Set it up on Cisco Apps Administration |
| "Cisco PRC does not know CUCM's settings yet" | Cisco Apps never answered since Cisco PRC was installed | `systemctl status cisco-apps`, then `systemctl restart cisco-apps` |
| "cisco-apps gives Cisco PRC no CUCM account to read the phones with" | The setup of Cisco Apps is not finished, or `/etc/cisco-apps.d/cisco-prc.toml` was changed by hand | Finish the setup, or install Cisco PRC again with the same link |
| "CUCM refuses the password of the account cisco-apps-api (locked?)", "CUCM refuses the account cisco-apps-api or its password (HTTP 401)" | The account is locked, or its password changed in CUCM | [CUCM refuses the password](#cucm-refuses-the-password) |
| "refuses AXL (HTTP 403)" | A role is missing | Give `Standard AXL API Users` and `Standard AXL API Access` ([CUCM setup](setup.md#cucm-setup)) |
| "refuses its reading of the phones" | The read-only role is not enough here | Give `Standard AXL API Access` instead of `Standard AXL Read Only API Access` |
| "refuses RisPort70 (HTTP 403)" | A role is missing | Give `Standard CCM Admin Users` and `Standard SERVICEABILITY Read Only` |
| "does not answer AXL (HTTP 404)" | The service is not active | Cisco Unified Serviceability, **Tools > Service Activation**: **Cisco AXL Web Service** |
| "does not answer RisPort70 (HTTP 404)" | The service does not run | Cisco Unified Serviceability, **Tools > Control Center - Network Services**: **SOAP - Real-Time Service APIs** |
| "Cisco PRC cannot reach ... on port 8443", "does not answer on port 8443", "does not answer RisPort70 on port 8443" | The name of the publisher, the network or a firewall | Check the publisher on CUCM Settings, then TCP port 8443 from this server |
| "The CUCM certificate set on Cisco Apps Administration cannot be loaded" | The text of the certificate is damaged | Paste it again on CUCM Settings |
| "The certificate presented by ... is not recognized" | CUCM has a new certificate, or one that this server does not trust | [CUCM's certificate](https://github.com/darkponay/cisco-apps/blob/main/docs/troubleshoot.md#cucm) |
| "is not issued for this name" | The publisher is set by its address or its short name | Set the full name of CUCM's Tomcat certificate on CUCM Settings |
| "The certificate presented by ... has expired" | CUCM's Tomcat certificate is too old | Renew it in CUCM |
| "CUCM refuses the AXL request" | The AXL version set is newer than CUCM | Set CUCM's own version on CUCM Settings: 15.0 for CUCM 15 |
| "CUCM is limiting requests right now" | Other programs ask CUCM a lot too | Wait: Cisco PRC tries again by itself |
| "CUCM answered in an unexpected way" | A fault in CUCM, or another server than CUCM | Read the reason that follows, and check the publisher on CUCM Settings |

### CUCM refuses the password

This is about the account of Cisco Apps, `cisco-apps-api`. So that CUCM does not lock it, Cisco PRC stops reading
CUCM. It then tries once every 35 minutes, and the pages say when the next try is.

1. In CUCM, open **User Management > Application User**, the account, then **Edit Credential**.
   **Time Locked Due to Failed Logon Attempts** says whether it is locked.
2. **It is locked**: find who sends a wrong password. Then check **Reset Hack Count** and **Save**, or wait for the
   end of the lock. Cisco PRC goes on by itself at its next try. To make it try at once: `systemctl restart cisco-prc`
3. **Its password changed**: save the new one on Cisco Apps Administration, **System > CUCM Settings**. Cisco PRC takes
   it within 30 seconds. To save the same password again changes nothing for Cisco PRC.

Do not repeat `cisco-prc check` meanwhile: it sends the password each time.

## A phone is missing, or cannot be used

| What you see | Why | What to do |
|---|---|---|
| The phone is not in the list | A search is active | **Clear Filter** |
| | It was added to CUCM a moment ago | Wait 5 minutes |
| | It is not a desk phone: its device name does not begin with `SEP` | Nothing: Jabber and CTI ports have no screen that Cisco PRC can read |
| "The phones have not been read in CUCM yet" | Cisco PRC has just started | Wait a moment. If it stays: [Cisco PRC does not read CUCM](#cisco-prc-does-not-read-cucm) |
| "Where the phones are registered has not been read yet", and every **Status** is Unknown | Cisco PRC has just started | Wait a minute, and refresh the page |
| "This phone is not in CUCM (or no longer is)" | It was deleted, or its name is not the one of the address | Open it from the list |
| "The remote control account cisco-prc-remote does not control SEP..." | The phone is not in its Controlled Devices | [Let Cisco PRC control another phone](use.md#let-cisco-prc-control-another-phone) |
| "is not registered with CUCM (RisPort70: ...)" | The phone is off, disconnected, or refused by CUCM | Look at the phone, and at its page in CUCM |
| "Cisco PRC does not know where ... is registered yet" | CUCM does not know this phone: it was not connected since CUCM started | Connect the phone, and wait a minute |
| | Cisco PRC has just started, or cannot read where the phones are registered | Wait a minute. If it stays for every phone: [Cisco PRC does not read CUCM](#cisco-prc-does-not-read-cucm), or "registrations" in the [log](#logs) |
| "Cisco PRC cannot read CUCM now, and no longer knows where ... is registered" | CUCM has not been read for 15 minutes | [Cisco PRC does not read CUCM](#cisco-prc-does-not-read-cucm) |
| "is registered, but RisPort70 gives no IP address for it" | CUCM does not know its address | Reset the phone in CUCM |

## The screen or the keys do not work

| What you see | Why | What to do |
|---|---|---|
| "is Web Access enabled on it in CUCM?" | The phone answered HTTP 403 or 404: its web server is off, or its model has no screenshot | Enable **Web Access** ([The phones](setup.md#the-phones)) |
| "the phone does not answer on port 80" | The network, a firewall, or a phone that restarts | Make the [test below](#does-the-phone-answer) |
| "the phone did not answer in time", "has not sent its screen yet" | The phone is slow or busy | Try again. A key may have been pressed all the same: look at the screen first |
| "The phones are busy with other requests: nothing was sent." | Cisco PRC sends at most two requests at once, all phones together | Try again. End the live views that nobody watches |
| "SEP00AA00000001 did not do it: ... URI not found." | This phone does not know this key | Use a softkey, or the menu on its screen |
| "sent to SEP00AA00000001." but the screen does not change | The phone lacks this key, or the softkey is not on its screen: it says nothing | Choose a key that this phone has |
| "error 6: not supported or not allowed by this model" | The model does not take the request | Nothing: use the phone itself |
| "is in a format Cisco PRC cannot read", "a compressed BMP" | The phone sent a picture that Cisco PRC does not know | The keys work all the same |
| "Type a number of 1 to 32 digits (0-9, * and #, a + in front)." | Another character is in the number | Type the digits only |
| A number with `+` is refused | Some models may not accept it | Dial it with your prefix for outside calls |
| There is no **Start Live View** button | JavaScript is off, or the phone cannot be used now | Read the Status box. The other buttons work without JavaScript |
| There are no **Keys** and no **Dial** | Cisco PRC cannot reach this phone: it is not controlled, or not registered | Read the Status box: its words are in this table or in the one above |
| "This page belongs to an earlier session: reload it." | You logged in again meanwhile | Load the page again |
| "Cisco PRC answered in an unexpected way (HTTP 503)." | The service restarts, or is stopped | Wait a few seconds, then try again. If it stays, load the page again: [The pages do not open](#the-pages-do-not-open) |
| "Cisco PRC does not answer: the key may not have been sent.", "Cisco PRC does not answer: the screen is not up to date." | Your browser no longer reaches the server | Check your own network, look at the screen, then try again |

### Does the phone answer?

On the server, with the address that the page of the phone shows:

```bash
curl -s -m 10 -o /dev/null -w '%{http_code}\n' http://192.0.2.50/CGI/Screenshot
```

- `000`: nothing answers. Look at the network, the firewall (TCP port 80), and the phone.
- `403` or `404`: the phone answers, but Web Access is off, or the model has no screenshot.
- `401`: the phone asks for an account. The network and Web Access are right.

## The remote control account

| What you see | Why | What to do |
|---|---|---|
| "No remote control account is set", "Remote control is not set up" | The account or its password is missing | [First setup](setup.md#first-setup) |
| "The remote control account's password is not set" | The password is missing | Type it on **System > Remote Control Settings**, then **Save** |
| "is not a CUCM user" | Its user ID is wrong, or it was deleted in CUCM | Correct it, or create it ([The remote control account](setup.md#the-remote-control-account)) |
| "is both an application user and an end user in CUCM" | The phones could check one or the other | Take an account of one kind only |
| "is an inactive end user in CUCM" | It probably left the LDAP directory | Take an application user |
| "controls no phone in CUCM" | Its Controlled Devices are empty | [Add the phones](use.md#let-cisco-prc-control-another-phone) |
| "is also the CUCM account of this server's applications", "cannot be the CUCM account of this server's applications" | Its password would go in clear to the phones | Create an account for Cisco PRC alone |
| "belongs to ... The phones receive its password in clear" | The account is in an access control group: it has rights | Remove it from the group in CUCM |
| "Cisco PRC could not read the account cisco-prc-remote in CUCM." | Cisco PRC does not read CUCM: the password was not tested | The reason that follows is in [Cisco PRC does not read CUCM](#cisco-prc-does-not-read-cucm) |
| "CUCM refuses the remote control account ... Refusal 1 of 2" | The password is wrong, or the account is locked or expired | [A refused password](#a-refused-password) |
| "A phone refused the remote control account ... for 35 more minute(s)" | The same, seen by a phone | The same |
| "CUCM refused the remote control account cisco-prc-remote 1 time(s) in a row", with `cisco-prc screenshot` | The same: this command sends nothing after one refusal | The same |
| "CUCM refused the remote control account cisco-prc-remote 2 times in a row" | The same, twice: Cisco PRC stops before CUCM locks the account | The same |
| "CUCM says the account no longer controls it" | The phone was taken out of its Controlled Devices | Put it back |
| "CUCM's authentication service did not say whether ... (it answered “ERROR”)" | CUCM could not check the account for this phone | Look at the phone in CUCM, then try again |
| "Cisco PRC cannot ask CUCM's authentication service" | TCP port 8443 of the publisher, or its page `/ccmcip/authenticate.jsp`. If the message adds "this test counts as a refusal", do not repeat it | Open `https://cucm-pub.example.net:8443/ccmcip/authenticate.jsp` from the server's network |
| **Test Account** succeeds, but every phone refuses the account | The phones ask another address than the publisher | Check **URL Authentication** in CUCM ([The phones](setup.md#the-phones)) |
| "For another remote control account, type its password" | Cisco PRC never sends a saved password for another account | Type the password too |
| "The password typed was not kept" | A password is never shown again, even after a test | Type it again in both fields before **Save** |
| "This password contains characters that CUCM does not accept (or it is too long)." | Nothing was sent to CUCM | Type it again, by hand |
| "CUCM is not answering yet: the test goes on.", "A check with this account is already in progress." | CUCM is slow to answer the test | Wait a minute, then try again |
| "Remote Control Account Password and Confirm Remote Control Account Password fields do not match." | The two fields are different. Nothing was sent to CUCM, nothing was saved | Type the password again in both |
| "This configuration was changed by another administrator while this page was open." | Somebody saved this page after you opened it | Make your change again on the values shown, then **Save** |
| "The saved settings do not give a valid configuration (...): the page shows the ones in service." | The database was changed by hand | **Saved Settings That Cannot Be Used** lists the saved values. Correct the fields, then **Save**: the values of the page replace them |
| "The database could not be written." | The disk is full, or the file cannot be written | `df -h /var/lib/cisco-prc`, then the [log](#logs) |
| "Saved, but Cisco PRC could not take these settings at once" | The reason is in the message | `systemctl restart cisco-prc` |

### A refused password

1. In CUCM, open **User Management > Application User**, the account, then **Edit Credential**. Look whether it is
   locked (**Time Locked Due to Failed Logon Attempts**). If it is, check **Reset Hack Count**, then **Save**.
2. **Its password changed**: type the new one on **System > Remote Control Settings**, then **Save**. Cisco PRC uses
   it at once, and the pause ends.
3. **Its password is the same**, and the account is unlocked: click **Test Account**, with both password fields
   empty. Once CUCM accepts the account, the pause ends.

After 2 refusals in a row, Cisco PRC sends nothing with this account for 30 minutes: neither to the phones, nor for a
test or a new password. The page says how many minutes are left.
[Why 2, and what is counted](reference.md#refused-passwords).

## Installation and upgrade

These messages are in the "Installation Log" of the page "Installation Status". `error:` says what stopped the
installation, `WARNING:` what is still to be done.

| What you see | Why | What to do |
|---|---|---|
| "... needs cisco-apps level 8: upgrade Cisco Apps first.", "install or upgrade cisco-apps (level 8) first" | Cisco Apps is missing, or too old. Nothing was changed | [Upgrade Cisco Apps](https://github.com/darkponay/cisco-apps/blob/main/docs/setup.md#upgrade), then install Cisco PRC again |
| "Cisco PRC is installed for ... (web.admin_base_url in ...), not ...: to move it, edit web.admin_base_url there first" | The installer was run by hand with another `--host` | Leave `--host` out. To change the name: [Configuration file](reference.md#configuration-file) |
| An error of `pip` | The server cannot download the Python libraries from PyPI | Let it reach `pypi.org` and `files.pythonhosted.org`, port 443, then install again |
| "Cisco PRC did not start (above: its last log lines; systemctl status cisco-prc)" | The service stops by itself. The lines above this message say why | [The service does not start](#the-service-does-not-start) |
| "Apache refused Cisco PRC's snippets (above): they were taken back, apache2 was not restarted" | Apache does not accept its configuration with Cisco PRC's two files. The other applications go on | The lines above this message name the file and the line. A file of your own in the same folder, such as `local.conf`, may be the cause: correct it, then install again |
| "Apache refuses its configuration (above; not Cisco PRC's snippets: unchanged): apache2 was not restarted" | Another file of Apache is wrong | `apache2ctl configtest` names it. Correct it, then install again |
| "... a ServerAlias of theirs must name ..." | The server's name in Cisco Apps is not the one of `web.admin_base_url` | If the server changed its name, correct `web.admin_base_url` in `/etc/cisco-prc/config.toml`, then install again |
| "cisco-apps-update failed (above)" | Cisco Apps could not add Cisco PRC to the login and the menu | Correct what the lines above it say, then run `cisco-apps-update` |
| "the shared login does not answer Cisco PRC (above): systemctl status cisco-apps" | It is installed, but Cisco Apps' service is stopped, or does not know Cisco PRC yet | `systemctl status cisco-apps`, then `cisco-apps-update`, then the first checks above |

Refusals of a link, "Interrupted", the way back to the previous version:
[Cisco Apps](https://github.com/darkponay/cisco-apps/blob/main/docs/troubleshoot.md#installation-and-upgrade).

## Logs

```bash
journalctl -u cisco-prc -f              # as it comes
journalctl -u cisco-prc --since today   # today's
journalctl -u cisco-prc | grep 'remote control:'   # the keys, the numbers, and the refusals
journalctl -t cisco-apps-install        # the installations and upgrades: who asked, how each one ended
```

**Logged**: each key and each number with the administrator's user ID, each change of a setting, each test of the
remote control account, and what fails. The same failure is written once, then once an hour.

**Never logged**: the passwords, the pictures of the screens. Looking at a screen leaves no line.

| Line | Meaning |
|---|---|
| `phones: 120 desk phone(s) in CUCM, 118 controlled by the remote control account cisco-prc-remote (application)` | CUCM was read, and something changed since the last time |
| `phones refresh failed: ...`, `registrations refresh failed: ...` | a read of CUCM failed. Cisco PRC tries again every 30 seconds |
| `phones refresh waiting: ...` | nothing is read in CUCM until its settings are complete: the line says what is missing |
| `phones refresh paused: ...` | CUCM refuses the password of its account: [what to do](#cucm-refuses-the-password) |
| `registrations: node(s) did not answer: ...` | a CUCM node did not say which phones it has. Their last known addresses are used for 15 minutes |
| `remote control: SEP00AA00000001 refused the account cisco-prc-remote (...)` | a phone refused the account: [what to do](#a-refused-password) |
| `remote control is off: ...` | no phone can be controlled, and why |
| `remote control: bjones sent Key:Soft1 to SEP00AA00000001: not done: ...` | a key was asked, but not pressed, and why |
| `cisco-apps does not answer on /run/cisco-apps.d/cisco-prc/apps.sock` | Cisco Apps' service is stopped: nobody can use the pages |
