# PRC

**Phone Remote Control**: PRC shows the screen of Cisco IP phones and presses their keys, from the web.

Not a Cisco product.

## What it is for

A user calls about a desk phone. You need to see what this phone shows, and to press a key or two on it. PRC does this
from a web page: nobody walks to the phone.

It is for the administrators of a Cisco Unified Communications Manager (CUCM) with Cisco desk phones. With it, they
help a user, check a phone's settings, or try a feature on a phone that is far away.

![Remote Control: the page of a Cisco 7965 during a call: what CUCM knows of it, its screen, its keys beside it, and a number to dial](docs/images/phone.png)

The phone's screen in this picture is the one of Cisco's Phone Guide for the 7965G and 7945G, © Cisco Systems, Inc.

## What it does

- **The desk phones of CUCM in one list**: their lines, their registration, their IP address, and whether PRC may
  control them. Search and sort as on CUCM's own pages.
- **The screen of a phone**, as it is now.
- **A live view**: the screen is read again every few seconds while you watch it.
- **The keys of the phone**: softkeys, navigation, keypad, lines, features, call and audio keys. A key acts at once,
  and the page shows the screen as the phone redrew it.
- **A number to dial** on the phone.
- **A log**: each key and each number, with the administrator's user ID and the phone.
- **Care with the password**: PRC stops sending a refused password before CUCM locks the account.

## What it does not do

- It never writes to CUCM: it adds no phone, and changes none.
- It gives neither the phone's sound nor its video, and no gesture on a touch screen: one button is one key.
- It does not control Webex (MPP) phones nor collaboration (CE) devices: they lack the interface it uses. It does not
  list Jabber nor CTI ports.
- It cannot encrypt what it sends to the phones: they take these requests over plain HTTP only. For this reason, it
  uses a CUCM account that has no right at all.
- It has no users of its own: every administrator of the server sees and controls every phone that PRC may control.

## How it works

```
administrator's browser ── HTTPS ── Apache ── PRC ── Voice Apps ── AXL, RisPort70 ── CUCM publisher
                                               │                                            ▲
                                               └── HTTP (port 80) ── phone ─────────────────┘ authenticate.jsp
                                                   /CGI/Screenshot                            (the phone checks
                                                   /CGI/Execute                                the account)
```

PRC gets the phones from Voice Apps, which reads them in CUCM once for all the applications: their description and who
controls them (AXL), and where each one is registered (RisPort70). The phone's own web server does the rest: it sends a
picture of its screen, and it takes the keys to press.

A phone obeys only a CUCM account that controls it. This is the **remote control account**, which you create in CUCM for
PRC. At each request, the phone asks CUCM whether the account and its password are right. PRC itself asks CUCM (AXL)
only about this account: when you save it or test it, and when a phone refuses it.

It is installed by [Voice Apps](https://github.com/darkponay/voice-apps), next to the other applications of the same
server, and shares their login page and their menu.

## Documentation

| You want to | Read |
|---|---|
| install it, make its first settings, upgrade it, remove it | [Set up](docs/setup.md) |
| work with its pages and its commands | [Use](docs/use.md) |
| find what is wrong, and correct it | [Troubleshoot](docs/troubleshoot.md) |
| look up a setting, a file, a port, what the installer does | [Reference](docs/reference.md) |
| work on its code | [Develop](docs/develop.md) |

The pages have their own help: **Help > Contents**, and **Help > This Page**.

## Status

> PRC 0.4.1. It needs Voice Apps 1.4.1 or later. Its screen and its keys work on a real Cisco 7975. The other models
> were tested with simulated phones only: see [what was not tested](docs/develop.md#not-tested).
