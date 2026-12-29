# Troubleshoot PRC

Search this page for the words you see. "..." stands for a name, a number or a reason. The pages say what is wrong in
their **Status** box.

In the examples, `voice-prc-remote` is the remote control account, and `voice-apps-api` the CUCM account of Voice Apps.

## First checks

On the server, as root. The first line that fails says where to look.

```bash
systemctl status voice-prc --no-pager        # does the service run?
sudo -u voice-prc voice-prc check            # what it needs, one line each
curl --unix-socket /run/voice-prc/http.sock http://localhost/health   # its state: "ready": true when all is well
journalctl -u voice-prc -n 50 --no-pager     # its log, the last lines
systemctl status voice-apps --no-pager       # the login page of every application
```

When all is well, `check` shows this, without the word "WARNING":

```
Configuration  /etc/voice-prc/config.toml
Settings       1 set on the config page, 1 default (see "voice-prc settings")
Login          voice-apps answers on /run/voice-apps.d/voice-prc/apps.sock: CUCM publisher cucm-pub.example.net, time zone Europe/Paris
AXL            https://cucm-pub.example.net:8443/axl/  OK as voice-apps-api, CUCM 15.0.1.12900(234)
Account        voice-prc-remote (System > Remote Control Settings): an application user, 118 desk phone(s) among its Controlled Devices
Phones         120 desk phone(s) in CUCM, 118 controlled by the remote control account, as voice-apps reads them
Addresses      112 of the 120 desk phones registered
Database       /var/lib/voice-prc/voice-prc.db: OK
```

`check` does not test the password of the remote control account: **System > Remote Control Settings > Test
Account** does. On the pages, look at **Device > Phone** first: its Status box says why CUCM or the phones cannot be
used.

Without the command line: **System > Installed Applications**, on Voice Apps Administration, says whether PRC runs.

## The pages do not open

A refused page has a heading, for example "This page is not available now." Search for the sentence under it, or for
the heading when there is no sentence.

| What you see | Why | What to do |
|---|---|---|
| The browser finds nothing at `https://svc.example.net/` | Apache or the server is stopped | `apache2ctl configtest`, then `systemctl restart apache2` |
| "The common login of this server does not answer", or `voice-apps does not answer on ...` from `voice-prc check` | Voice Apps' service is stopped: nobody can open the pages, and PRC gets no phones | `systemctl restart voice-apps`; its log: `journalctl -u voice-apps` |
| Apache's "Service Unavailable" at `/prc/` | PRC's service is stopped | `systemctl restart voice-prc`, then the first checks above |
| The login page comes back again and again | PRC's Apache file is not the one of its installer | [Install it again](setup.md#install), with the same link |
| "voice-prc is not among the applications of this server now" | PRC was installed or upgraded a moment ago, or its product file, `/etc/voice-apps.d/voice-prc.toml`, is missing or wrong | Wait a minute. If it stays, install it again, with the same link |
| "HTTPS only." | The request did not come through PRC's Apache file for HTTPS, or that file was changed. Or PRC listens on a TCP address, and Apache's address is not in [`web.trusted_proxies`](reference.md#configuration-file) | Open `https://svc.example.net/prc/`. If it stays, install it again, with the same link |
| "Form refused (wrong origin)." | The address in the browser is not the one of `web.admin_base_url`: another name, or the IP address | Open the pages with the server's exact name: `voice-apps-update --host` prints it |
| "The attempted action was a violation of security protocols and will not be allowed. ...", or "Form refused (expired page)." when you log out | The page was opened before your last login | Open the page again from the menu, then do it again |
| "This form was already sent, or its page is too old: nothing was done again." | A double click, or a page left open for long | Look at the page as it is now, then do it again if needed |
| "The rights cannot be checked: the list of administrators could not be read from CUCM for 15 minutes" | CUCM does not answer Voice Apps. Your session is still there | [Voice Apps' table on CUCM](https://github.com/darkponay/voice-apps/blob/main/docs/troubleshoot.md#cucm) |
| "The requested page does not exist." | The address is not one of PRC's: a mistyped one, for example | "click here", on this page, opens the About page |
| "An error has occurred" | PRC made a mistake: its log says which one | `journalctl -u voice-prc -n 50 --no-pager`. Load the page again; if it stays, `systemctl restart voice-prc` |
| "Not Found" at `/prc/` | `web.admin_base_url` is empty in `/etc/voice-prc/config.toml`: there are no pages then | [Set it](reference.md#configuration-file), then `systemctl restart voice-prc` |
| Your password is refused, nobody can log in | The login page is Voice Apps' | [Its own table](https://github.com/darkponay/voice-apps/blob/main/docs/troubleshoot.md#nobody-can-log-in) |
| CUCM's images are missing | They are Voice Apps' | [Its own table](https://github.com/darkponay/voice-apps/blob/main/docs/troubleshoot.md#images-of-cucm) |

## The service does not start

`journalctl -u voice-prc -n 50 --no-pager` shows a line that begins with `error:`. When the mistake is in the
configuration file, `sudo -u voice-prc voice-prc check` shows it too.

| What you see | Why | What to do |
|---|---|---|
| `configuration file not found: ...` | `/etc/voice-prc/config.toml` is missing | Install it again, with the same link: the installer writes it |
| `...: invalid TOML: ...` | The file is not well written: a quote is missing, for example | Correct the line that the message names |
| `unknown setting(s) in [web]: ...`, or `unknown section or setting at top level: ...` | A name is misspelled: an unknown name is refused | Correct it: [the settings](reference.md#configuration-file) |
| `web.admin_base_url must be an https:// address such as ...` | This address begins with `http://`, or is not complete | Write it as `https://svc.example.net/prc` |
| `cannot open the database ...`, or `cannot create the database folder ...` | The service cannot write in the folder of `database.path`. It may write in `/var/lib/voice-prc` only. (`voice-prc check` does not have this limit: it may say "OK") | Put `/var/lib/voice-prc/voice-prc.db` back in `database.path`. For another folder: make the user `voice-prc` its owner, then `systemctl edit voice-prc`, and write `[Service]` and `ReadWritePaths=/the/folder` on two lines |
| `... was created by a newer version of PRC` | An older version was installed over a newer one, and the newer one changed the database | Install the newer version again |
| `run voice-prc as the owner of ...`, from a command | The command was run as root. The files it leaves could stop the service | `sudo -u voice-prc voice-prc check` |
| `cannot read /etc/voice-prc/config.toml: Permission denied`, from a command | The command was run by another user | The same |

After a correction: `systemctl restart voice-prc`.

A warning `config.toml ...: ignored, ... Remove it from config.toml` stops nothing. What it names has no effect in this
file: it is set on the pages, or on Voice Apps Administration for what every application shares.

## PRC does not read CUCM

The pages say it, and so does `sudo -u voice-prc voice-prc check`. The settings of CUCM are on Voice Apps
Administration, **System > CUCM Settings**. PRC takes a change there within 30 seconds, without a restart.

### The phones

Voice Apps reads them for PRC. Meanwhile the list stays as it was last read. When CUCM does not say where a phone is
registered, its screen and its keys stop 15 minutes after CUCM last said it, which PRC asks only when a page needs it.

| What you see | Why | What to do |
|---|---|---|
| "The phones and who controls them cannot be read in CUCM now. ..." | CUCM refuses this reading to Voice Apps, or does not answer it. The reason follows | [Voice Apps' table on the phones](https://github.com/darkponay/voice-apps/blob/main/docs/troubleshoot.md#the-phones-that-the-applications-ask-for), then [its table on CUCM](https://github.com/darkponay/voice-apps/blob/main/docs/troubleshoot.md#cucm) |
| "CUCM does not say now where all the phones are registered. ..." | The same, for the addresses. "HTTP 403": a role is missing, `Standard CCM Admin Users` or `Standard SERVICEABILITY Read Only` ([CUCM setup](setup.md#cucm-setup)). "HTTP 404": **SOAP - Real-Time Service APIs** does not run | The same first table |
| "Voice Apps does not give PRC the phones of CUCM (...)" | Voice Apps is too old, or PRC's product file was changed by hand | [Upgrade Voice Apps](https://github.com/darkponay/voice-apps/blob/main/docs/setup.md#upgrade), then install PRC again, with the same link |
| "CUCM did not say where 5 of these phones are registered", from a command | Voice Apps asks about 2000 phones a minute at most. Or a phone was not connected since CUCM started, or its CUCM server does not answer | Try again after a minute. `voice-prc phones` then says "not known now" for these phones: look at them, and at the CUCM servers |
| "CUCM did not answer in time: the phones are as they were read ...", or "where the phones are registered is as it was ...", from a command | CUCM is slow, or does not answer | Try again after a minute, then the first table |
| "voice-apps has not read the phones in CUCM yet: ...", from a command | Voice Apps was just installed, or CUCM refuses. The reason follows | Try again after a minute, then the first table |

On the server, `sudo -u voice-apps voice-apps phones` reads them now, and says what is wrong.

### The remote control account in CUCM

PRC itself asks CUCM about this account. These messages come from **Save**, **Test Account**, `voice-prc check` and
`voice-prc screenshot`:

| What you see | Why | What to do |
|---|---|---|
| "CUCM is not set up yet" | Voice Apps does not know the CUCM publisher | Set it up on Voice Apps Administration |
| "PRC does not know CUCM's settings yet" | Voice Apps never answered since PRC was installed | `systemctl status voice-apps`, then `systemctl restart voice-apps` |
| "voice-apps gives PRC no CUCM account to check the remote control account with" | The setup of Voice Apps is not finished, or `/etc/voice-apps.d/voice-prc.toml` was changed by hand | Finish the setup, or install PRC again with the same link |
| "CUCM refuses the password of the account voice-apps-api (locked?)", "CUCM refuses the account voice-apps-api or its password (HTTP 401)", "CUCM is not asked again, so that it does not lock the account" | The account is locked, or its password changed in CUCM | [CUCM refuses the password](#cucm-refuses-the-password) |
| "refuses AXL (HTTP 403)" | A role is missing | Give `Standard AXL API Users` and `Standard AXL API Access` ([CUCM setup](setup.md#cucm-setup)) |
| "refuses PRC's reading of the remote control account" | The read-only role is not enough here | Give `Standard AXL API Access` instead of `Standard AXL Read Only API Access` |
| "does not answer AXL (HTTP 404)" | The service is not active | Cisco Unified Serviceability, **Tools > Service Activation**: **Cisco AXL Web Service** |
| "PRC cannot reach ... on port 8443", "does not answer on port 8443" | The name of the publisher, the network or a firewall | Check the publisher on CUCM Settings, then TCP port 8443 from this server |
| "The CUCM certificate set on Voice Apps Administration cannot be loaded" | The text of the certificate is damaged | Paste it again on CUCM Settings |
| "The certificate presented by ... is not recognized" | CUCM has a new certificate, or one that this server does not trust | [CUCM's certificate](https://github.com/darkponay/voice-apps/blob/main/docs/troubleshoot.md#cucm) |
| "is not issued for this name" | The publisher is set by its address or its short name | Set the full name of CUCM's Tomcat certificate on CUCM Settings |
| "The certificate presented by ... has expired" | CUCM's Tomcat certificate is too old | Renew it in CUCM |
| "CUCM refuses the AXL request" | The AXL version set is newer than CUCM | Set CUCM's own version on CUCM Settings: 15.0 for CUCM 15 |
| "CUCM is limiting requests right now" | Other programs ask CUCM a lot too | Wait a minute, then try again |
| "CUCM answered in an unexpected way" | A fault in CUCM, or another server than CUCM | Read the reason that follows, and check the publisher on CUCM Settings |

### CUCM refuses the password

This is about the account of Voice Apps, `voice-apps-api`. **Device > Phone** says that the phones cannot be read. Voice
Apps, which reads them, waits before it tries again, so that CUCM does not lock the account.

PRC itself uses this account only to check the remote control account. When CUCM refuses it to PRC, PRC asks nothing
more, then tries once every 35 minutes at most, and every page says when it may. The remote control account cannot be
tested nor changed meanwhile.

1. In CUCM, open **User Management > Application User**, the account, then **Edit Credential**.
   **Time Locked Due to Failed Logon Attempts** says whether it is locked.
2. **It is locked**: find who sends a wrong password. Then check **Reset Hack Count** and **Save**, or wait for the end
   of the lock. PRC and Voice Apps go on by themselves at their next try. To make PRC try at once:
   `systemctl restart voice-prc`
3. **Its password changed**: save the new one on Voice Apps Administration, **System > CUCM Settings**. PRC takes it
   within 30 seconds. To save the same password again changes nothing for PRC.

Do not repeat `voice-prc check`, `voice-prc screenshot` nor `voice-apps phones` meanwhile: they send the password each
time.

## A phone is missing, or cannot be used

| What you see | Why | What to do |
|---|---|---|
| The phone is not in the list | A search is active | **Clear Filter** |
| | It was added to CUCM a moment ago | Wait 5 minutes, then open the list again |
| | It is not a desk phone: its device name does not begin with `SEP` | Nothing: Jabber and CTI ports have no screen that PRC can read |
| "The phones have not been read in CUCM yet" | PRC has just started | Wait a moment. If it stays: [PRC does not read CUCM](#prc-does-not-read-cucm) |
| "Where the phones are registered has not been read yet", and every **Status** is Unknown | PRC has just started, or CUCM is slow to answer | Wait a moment, and refresh the page |
| "The item with key "SEP..." was not found in the database." | This phone is not in CUCM, or no longer: it was deleted, or its name is not the one of the address | Open it from the list |
| "The remote control account voice-prc-remote does not control SEP..." | The phone is not in its Controlled Devices | [Let PRC control another phone](use.md#let-prc-control-another-phone) |
| "The remote control account voice-prc-remote did not control SEP... when the phones were last read." | CUCM cannot be read now: a change does not show. The reason follows | [PRC does not read CUCM](#prc-does-not-read-cucm) |
| "SEP... is no longer controlled by the remote control account, or no longer at the same address: nothing was sent to it" | Something changed while the request waited for its turn | Try again: the page then says what changed |
| "is not registered with CUCM (...)" | The phone is off, disconnected, or refused by CUCM. "no registration known": it was not connected since CUCM started | Look at the phone, and at its page in CUCM. Refresh the page a minute after the phone is back |
| "PRC does not know where ... is registered: nothing is sent to it." | CUCM did not say for 15 minutes where this phone is. When CUCM cannot be read, the reason follows. Else the phone was not connected since CUCM started, or its CUCM server does not answer | Refresh the page after a minute. If it stays, with a reason: [PRC does not read CUCM](#prc-does-not-read-cucm); without one: look at the phone, then at the CUCM servers |
| "is registered, but CUCM gives no IP address for it" | CUCM does not know its address | Reset the phone in CUCM |

## The screen or the keys do not work

| What you see | Why | What to do |
|---|---|---|
| "check that Web Access is enabled on it in CUCM" | The phone answered HTTP 403 or 404: its web server is off, or its model has no screenshot | Enable **Web Access** ([The phones](setup.md#the-phones)) |
| "the phone does not answer on port 80" | The network, a firewall, or a phone that restarts | Make the [test below](#does-the-phone-answer) |
| "the phone did not answer in time", "has not sent its screen yet" | The phone is slow or busy | Try again. A key may have been pressed all the same: look at the screen first |
| "The phones are busy with other requests: nothing was sent." | PRC sends at most two requests at once, all phones together | Try again. End the live views that nobody watches |
| "SEP00AA00000001 did not do it: ... URI not found." | This phone does not know this key | Use a softkey, or the menu on its screen |
| "... What was pressed next was not sent." | You pressed other keys before this one failed: PRC dropped them, so that the phone does not get half a number | Look at the screen, then press them again |
| "sent to SEP00AA00000001." but the screen does not change | The phone lacks this key, or the softkey is not on its screen: it says nothing | Choose a key that this phone has |
| "error 6: not supported or not allowed by this model" | The model does not take the request | Nothing: use the phone itself |
| "is in a format PRC cannot read", "a compressed BMP" | The phone sent a picture that PRC does not know | The keys work all the same |
| "Value entered for Number is not valid. 1 to 32 digits: 0 to 9, * and #, a + in front." | Another character is in the number | Type the digits only |
| A number with `+` is refused | Some models may not accept it | Dial it with your prefix for outside calls |
| There is no **Start Live View** button | JavaScript is off, or the phone cannot be used now | Read the Status box. The other buttons work without JavaScript |
| There is no **Phone Screen and Keys** and no **Dial** | PRC cannot reach this phone: it is not controlled, or not registered | Read the Status box: its words are in this table or in the one above |
| "This form was already sent, or its page is too old: nothing was done again." | PRC restarted (an upgrade, for example), you logged in again, or you opened 50 other pages of phones or settings since this one | The page was loaded again: press the key again |
| "PRC answered in an unexpected way (HTTP 503): the key may not have been sent." | The service restarts, or is stopped | Wait a few seconds, then try again. If it stays, load the page again: [The pages do not open](#the-pages-do-not-open) |
| "PRC does not answer: the key may not have been sent.", "the number may not have been dialed.", "the screen is not up to date." | Your browser no longer reaches the server | Check your own network, look at the screen, then try again |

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
| "controls no phone in CUCM" | Its Controlled Devices are empty | [Add the phones](use.md#let-prc-control-another-phone) |
| "controls no phone in CUCM, or is not a CUCM user" | One or the other: Voice Apps' lists do not say which | **Test Account** says which |
| "PRC does not know the CUCM account of this server's applications" | Voice Apps does not give it: PRC cannot tell whether the two accounts are different, and sends nothing | See "voice-apps gives PRC no CUCM account" in [the table above](#the-remote-control-account-in-cucm) |
| "is also the CUCM account of this server's applications", "cannot be the CUCM account of this server's applications" | Its password would go in clear to the phones | Create an account for PRC alone |
| "belongs to ... The phones receive its password in clear" | The account is in an access control group: it has rights | Remove it from the group in CUCM |
| "PRC could not read the account voice-prc-remote in CUCM." | PRC does not read CUCM: the password was not tested | The reason that follows is in [PRC does not read CUCM](#prc-does-not-read-cucm) |
| "CUCM refuses the remote control account ... Refusal 1 of 2" | The password is wrong, or the account is locked or expired | [A refused password](#a-refused-password) |
| "A phone refused the remote control account ... for 35 more minute(s)" | The same, seen by a phone | The same |
| "CUCM refused the remote control account voice-prc-remote 1 time(s) in a row", with `voice-prc screenshot` | The same: this command sends nothing after one refusal | The same |
| "CUCM refused the remote control account voice-prc-remote 2 times in a row" | The same, twice: PRC stops before CUCM locks the account | The same |
| "CUCM says the account no longer controls it" | The phone was taken out of its Controlled Devices | Put it back |
| "CUCM's authentication service did not say whether ... (it answered “ERROR”)" | CUCM could not check the account for this phone | Look at the phone in CUCM, then try again |
| "PRC cannot ask CUCM's authentication service" | TCP port 8443 of the publisher, or its page `/ccmcip/authenticate.jsp`. If the message adds "this test counts as a refusal", do not repeat it | Open `https://cucm-pub.example.net:8443/ccmcip/authenticate.jsp` from the server's network |
| **Test Account** succeeds, but every phone refuses the account | The phones ask another address than the publisher | Check **URL Authentication** in CUCM ([The phones](setup.md#the-phones)) |
| "For another remote control account, type its password" | PRC never sends a saved password for another account | Type the password too |
| "The password typed was not kept" | A password is never shown again, even after a test | Type it again in both fields before **Save** |
| "This password contains characters that CUCM does not accept (or it is too long)." | Nothing was sent to CUCM | Type it again, by hand |
| "CUCM is not answering yet: the test goes on.", "A check with this account is already in progress." | CUCM is slow to answer the test | Wait a minute, then try again |
| "Remote Control Account Password and Confirm Remote Control Account Password fields do not match." | The two fields are different. Nothing was sent to CUCM, nothing was saved | Type the password again in both |
| "This configuration was changed by another administrator while this page was open." | Somebody saved this page after you opened it | Make your change again on the values shown, then **Save** |
| "The saved settings do not give a valid configuration (...): the page shows the ones in service." | The database was changed by hand | **Saved Settings That Cannot Be Used** lists the saved values. Correct the fields, then **Save**: the values of the page replace them |
| "The database could not be written." | The disk is full, or the file cannot be written | `df -h /var/lib/voice-prc`, then the [log](#logs) |
| "Saved, but PRC could not take these settings at once" | The reason is in the message | `systemctl restart voice-prc` |

### A refused password

1. In CUCM, open **User Management > Application User**, the account, then **Edit Credential**. Look whether it is
   locked (**Time Locked Due to Failed Logon Attempts**). If it is, check **Reset Hack Count**, then **Save**.
2. **Its password changed**: type the new one on **System > Remote Control Settings**, then **Save**. PRC uses it at
   once, and the pause ends.
3. **Its password is the same**, and the account is unlocked: click **Test Account**, with both password fields
   empty. Once CUCM accepts the account, the pause ends.

After 2 refusals in a row, PRC sends nothing with this account for 30 minutes: neither to the phones, nor for a test or
a new password. The page says how many minutes are left. [Why 2, and what is counted](reference.md#refused-passwords).

## Installation and upgrade

These messages are in the "Installation Log" of the page "Installation Status". `error:` says what stopped the
installation, `WARNING:` what is still to be done.

| What you see | Why | What to do |
|---|---|---|
| "... needs voice-apps level 10: upgrade Voice Apps first.", "install or upgrade voice-apps (level 10) first" | Voice Apps is missing, or too old. Nothing was changed | [Upgrade Voice Apps](https://github.com/darkponay/voice-apps/blob/main/docs/setup.md#upgrade), then install PRC again |
| "PRC is installed for ... (web.admin_base_url in ...), not ...: to move it, edit web.admin_base_url there first" | The installer was run by hand with another `--host` | Leave `--host` out. To change the name: [Configuration file](reference.md#configuration-file) |
| An error of `pip` | The server cannot download the Python libraries from PyPI | Let it reach `pypi.org` and `files.pythonhosted.org`, port 443, then install again |
| "PRC did not start (above: its last log lines; systemctl status voice-prc)" | The service stops by itself. The lines above this message say why | [The service does not start](#the-service-does-not-start) |
| "Apache refused PRC's snippets (above): they were taken back, apache2 was not restarted" | Apache does not accept its configuration with PRC's two files. The other applications go on | The lines above this message name the file and the line. A file of your own in the same folder, such as `zz-local.conf`, may be the cause: correct it, then install again |
| "Apache refuses its configuration (above; not PRC's snippets: unchanged): apache2 was not restarted" | Another file of Apache is wrong | `apache2ctl configtest` names it. Correct it, then install again |
| "... a ServerAlias of theirs must name ..." | The server's name in Voice Apps is not the one of `web.admin_base_url` | If the server changed its name, correct `web.admin_base_url` in `/etc/voice-prc/config.toml`, then install again |
| "voice-apps-update failed (above)" | Voice Apps could not add PRC to the login and the menu | Correct what the lines above it say, then run `voice-apps-update` |
| "the shared login does not answer PRC (above): systemctl status voice-apps" | It is installed, but Voice Apps' service is stopped, or does not know PRC yet | `systemctl status voice-apps`, then `voice-apps-update`, then the first checks above |

Refusals of a link, "Interrupted", the way back to the previous version:
[Voice Apps](https://github.com/darkponay/voice-apps/blob/main/docs/troubleshoot.md#installation-and-upgrade).

## Logs

```bash
journalctl -u voice-prc -f              # as it comes
journalctl -u voice-prc --since today   # today's
journalctl -u voice-prc | grep 'remote control:'   # the keys, the numbers, and the refusals
journalctl -t voice-apps-install        # the installations and upgrades: who asked, how each one ended
```

**Logged**: each key and each number with the administrator's user ID, each change of a setting, each test of the
remote control account, and what fails. A reading of the phones that fails is written once, when it begins, then when it
works again. Voice Apps' own log (`journalctl -u voice-apps`) says it again every hour.

**Never logged**: the passwords, the pictures of the screens. Looking at a screen leaves no line.

| Line | Meaning |
|---|---|
| `phones: 120 desk phone(s) in CUCM, 118 controlled by the remote control account voice-prc-remote (application)` | CUCM was read, and something changed since the last time |
| `phones: not read in CUCM: ...`, `addresses: not read in CUCM: ...` | Voice Apps cannot read the phones, or where they are registered, and why: [what to do](#the-phones). PRC goes on with the last ones, 15 minutes for the addresses |
| `phones: read in CUCM again`, `addresses: read in CUCM again` | it works again |
| `remote control: SEP00AA00000001 refused the account voice-prc-remote (...)` | a phone refused the account: [what to do](#a-refused-password) |
| `remote control is off: ...` | no phone can be controlled, and why |
| `remote control: bjones sent Key:Soft1 to SEP00AA00000001: not done: ...` | a key was asked, but not pressed, and why |
| `voice-apps does not answer on /run/voice-apps.d/voice-prc/apps.sock` | Voice Apps' service is stopped: nobody can use the pages |
