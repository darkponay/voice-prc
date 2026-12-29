# Use PRC

The pages, what you do with them, then the commands of the server. The first settings are in [Set up](setup.md#first-setup).

## The pages

Open `https://svc.example.net/prc/`, or choose "Phone Remote Control" in **Navigation**, then **Go**. The login is
[the one of every application of the server](https://github.com/darkponay/voice-apps/blob/main/docs/use.md#the-login).
The pages look and work like CUCM's own administration pages, in English. Each page has its help: **Help > This Page**.

| Menu | What it is for |
|---|---|
| **System > Remote Control Settings** | the remote control account, its password, and how often the live view reads a screen |
| **Device > Phone** | the list of the desk phones ("Find and List Phones"), then the screen and the keys of each one ("Remote Control") |
| **Help > Contents**, **Help > This Page** | the online help, in a window of its own |
| **Help > About** | the page that opens first: the version, when CUCM was last read, your previous login |

The **Status** box, at the top of each page, says what the last action did and what is wrong.

Every administrator may use every page, and control every phone that the remote control account controls.

The pictures in these documents show made-up data, with simple icons in place of CUCM's.

## Find a phone

1. Open **Device > Phone**. The list shows every desk phone of CUCM.

   ![Find and List Phones: ten phones of three sites, one not registered, one unknown, two not controlled](images/phones.png)

2. In **Find Phone where**, choose a field and a condition, type a text, then **Find**. The fields are Device Name,
   Description, Directory Number, Device Type, Device Pool, Owner User ID and IP Address. The condition is "begins with"
   at first: choose "contains" for a word inside a description.
3. Click a column's title to sort the list.

The list remembers your last search until you log out. **Clear Filter** shows all the phones again.

Two columns say whether you can use a phone:

| Column | Value | Meaning |
|---|---|---|
| **Status** | Registered, PartiallyRegistered | the phone is in service. The name of its CUCM node follows: "Registered with cucm-sub" |
| | UnRegistered, Rejected | the phone is not in service: PRC cannot reach it |
| | Unknown | CUCM knows no registration of the phone (it was not connected since CUCM started), or did not say for 15 minutes where it is |
| **Remote Control** | Controlled | the remote control account controls the phone: you can see its screen and press its keys |
| | Not controlled | [let PRC control it](#let-prc-control-another-phone) |

The list is 5 minutes old at most, and the registrations one minute (one more minute for each 1000 phones above the
first 1000). When they are older, they are read again in CUCM as the page opens: this may take a few seconds. The Status
box says when the phones were last read, and why when CUCM does not answer.

## See the screen of a phone

1. Open **Device > Phone**, and click the name of the phone. Its page shows what CUCM knows of the phone. Under that,
   **Phone Screen and Keys** shows the screen as it is now, with the time.
2. Click **Refresh** to take the screen again.
3. Click **Start Live View** to see it change: PRC takes the screen every 3 seconds. Click **Stop Live View** to end.

- An older phone takes a few seconds to send its screen.
- The live view stops while the browser's tab is hidden, and goes on when you come back to it.
- The live view needs JavaScript. The rest of the page works without it.
- Watching is not a use of your session: after 25 minutes without a click, the page asks whether you are still there.

## Press the keys of a phone

1. Open the page of the phone, as above.
2. In **Phone Screen and Keys**, click a key, beside the screen. The Status box says "“Softkey 1” sent to
   SEP00AA00000001.", and the screen is taken again.

When PRC cannot reach the phone, its page has no keys, and the Status box says why.

**A key does what a finger does.** A call answered, made or ended here is a real call, on this phone.

The keys are sent in the order you press them, and the same key twice is two presses. When one fails, the Status box
says why. With JavaScript, a line under the key says it too, and the ones that you pressed after it are not sent.

| Keys | Which ones |
|---|---|
| Softkeys | Softkey 1 to Softkey 5: the ones under the screen, from the left |
| Navigation | Up, Left, Select, Right, Down, Back |
| Keypad | 0 to 9, `*` and `#` |
| Lines | the lines of the phone in CUCM, up to 16 |
| Features | Messages, Directories, Services, Settings, Info, Applications, Contacts |
| Call | 8800, 8900, 9800 and 9900 phones: Transfer, Conference, Hold, Release. Other phones: Hold, Release (Transfer and Conference are softkeys there) |
| Audio | Headset, Speaker, Mute, Volume Down, Volume Up |

Not every phone has every key. A phone refuses a key whose name it does not know, and the page says so. But it may
ignore, without a word, a key that its model lacks or a softkey that it does not show: look at the screen after the
key.

## Dial a number

1. Open the page of the phone, as above.
2. In **Dial**, type the number, then click **Dial**. The phone dials it at once, on its first line.

A number has 1 to 32 digits, `*` and `#` included, and may begin with `+`. Spaces, dots, dashes, slashes and brackets
are dropped. Dial it as from the phone itself, with the prefix for outside calls if there is one. A number with another
character stays in the field, with what is wrong under it: nothing was sent.

## Let PRC control another phone

1. In Cisco Unified CM Administration, open **User Management > Application User**, then the remote control account.
2. In **Device Information**, move the phone to **Controlled Devices**, then **Save**.
3. Check that **Web Access** is **Enabled** on the phone ([The phones](setup.md#the-phones)).
4. In PRC, open the page of the phone. While the phone is not controlled, its page has CUCM read again, once a minute at
   most: if the page still says so, refresh it after a minute.

A phone that was just added to CUCM is in the list after 5 minutes at most.

## Change the remote control account

**When its password changes in CUCM**, change it in PRC right after:

1. Open **System > Remote Control Settings**.
2. Type the new password in **Remote Control Account Password**, and again in the field under it, then **Save**. PRC
   tests it, and uses it at once.

Do not use the phones' pages between the two: a phone would refuse the old password, and
[CUCM counts the refusals](reference.md#refused-passwords).

**To take another account**, type its user ID and its password (twice), then **Save**. PRC never sends a saved password
for another account.

**To turn remote control off**, empty **Remote Control Account**, then **Save**. The phones are still listed.

## Change the live view

1. Open **System > Remote Control Settings**.
2. Type a number of seconds in **Live View Refresh**, from 2 to 60, then **Save**.

A phone's page that is already open keeps the old value until you load it again.

The column **Suggested Value** shows PRC's own value. To go back to it, click **Set to Default**, then **Save**.

## See who pressed a key

On the server, as root:

```bash
journalctl -u voice-prc | grep 'remote control:'
```

Without the date and the time at their beginning, the lines are:

```
INFO voiceprc.remote: remote control: bjones sent Key:Soft1 to SEP00AA00000001 (192.0.2.50): Key:Soft1 done
INFO voiceprc.remote: remote control: bjones sent Dial:1002 to SEP00AA00000001 (192.0.2.50): Dial:1002 done
```

Each key and each number is there, with the administrator, the phone, and what the phone answered. Looking at a screen
is not logged.

## Commands

Run them on the server as the user `voice-prc`. As root, they refuse: a file of the database that belongs to root could
stop the service.

```bash
sudo -u voice-prc voice-prc check
```

An alias makes it shorter: `alias voice-prc='sudo -u voice-prc voice-prc'`

| Command | What it does |
|---|---|
| `voice-prc check` | tests the login (Voice Apps), what CUCM says of the remote control account, the phones that Voice Apps gives, and the database; ends with 1 when one of the first three does not work |
| `voice-prc check --login` | the same without CUCM: nothing is sent to it |
| `voice-prc phones [TEXT]` | lists the desk phones: model, registration, IP address, controlled or not, numbers. With TEXT: those whose name, description or number holds it |
| `voice-prc screenshot SEP... FILE.png` | saves the screen of a phone in a file; ends with 1 when the screen was not taken |
| `voice-prc settings` | lists every setting, its value and where it comes from. For the password: only when and by whom it was set |
| `voice-prc serve` | the service itself: systemd runs it |

- `-c FILE`, before the command, names another configuration file, and `-v` shows more messages.
- A command ends with 2 when the configuration file or the database cannot be used, and `phones` and `screenshot` when
  Voice Apps does not give them the phones, or CUCM does not answer `screenshot`. It says why.
- No command changes a setting: the pages do.
- `check` and `screenshot` send the password of the CUCM account once more each time. Do not repeat them while CUCM
  refuses it. `phones` asks only Voice Apps.
- `screenshot` sends nothing to the phone if the remote control account was refused less than 30 minutes ago.

```bash
sudo -u voice-prc voice-prc phones 1001     # the phones whose name, description or number has "1001"
sudo -u voice-prc voice-prc screenshot SEP00AA00000001 /tmp/screen.png
```
