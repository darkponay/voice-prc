/* Cisco PRC config page: the live view of a phone's screen (Device > Phone > Phone Remote Control).
   The Content-Security-Policy allows it by its exact address, nothing inline, and lets it call the
   phone pages only (connect-src .../phones/).

   The page works without it: the screen is in the page, each key is a form button, and a key sent
   brings the page back with the new screen. This script sends the same forms with fetch() instead
   (one at a time, in the order pressed: a number typed on the keypad stays in order), then reads
   the screen again; “Start Live View” reads it every data-seconds while the tab is visible, never
   asking for the next screen before the last one came (an older phone takes a few seconds).

   Reading the screen is no use of the session (the server does not count it): an admin who only
   watches is logged out after the idle time, as CUCM would. A key pressed counts. */
(function () {
  "use strict";

  var root = document.getElementById("remote");
  if (!root || typeof window.fetch !== "function" || typeof window.URLSearchParams !== "function") {
    return;
  }
  var data = root.dataset;
  var PERIOD = Math.max(2, Number(data.seconds) || 3) * 1000;
  var screen = document.getElementById("screen");
  var none = document.getElementById("noscreen");
  var takenAt = document.getElementById("screen-at");
  var message = document.getElementById("screen-error");
  var liveButton = document.getElementById("liveview");
  var liveText = document.getElementById("liveview-text");
  var live = false;
  var timer = null;
  var reading = false;  // a screen is being read
  var again = false;  // read it again as soon as the current read ends (a key was pressed meanwhile)
  var queue = [];  // forms waiting to be sent, in the order pressed
  var sending = false;
  var stopped = false;  // the page belongs to an ended or earlier session: it does nothing any more

  function say(text, kind) {
    if (!text) {
      message.hidden = true;
      message.textContent = "";
      return;
    }
    message.textContent = text;
    message.className = "screen-error " + (kind || "error");
    message.hidden = false;
  }

  function stop(login) {
    stopped = true;
    setLive(false);
    if (login) {
      window.location.assign(login);
    }
  }

  // An answer that is not the expected one: the session ended (401, {login}), the page is an
  // earlier session's (409, {stale}), or the phone or Cisco PRC said why not ({error} or {text}).
  // `kind`: of the message when it cannot be read (Apache's own page while Cisco PRC restarts).
  function read(response, kind) {
    return response.json().then(function (body) {
      if (response.status === 401) {
        stop(body.login || data.login);
        return null;
      }
      if (body.stale) {
        stop(null);
        say("This page belongs to an earlier session: reload it.", "error");
        return null;
      }
      body.httpStatus = response.status;
      return body;
    }, function () {
      say("Cisco PRC answered in an unexpected way (HTTP " + response.status + ").", kind || "error");
      return null;
    });
  }

  function show(body) {
    screen.src = body.image;
    screen.width = body.width;
    screen.height = body.height;
    screen.hidden = false;
    if (none) {
      none.hidden = true;
    }
    takenAt.textContent = "Taken at " + body.taken_at + ".";
  }

  function schedule() {
    window.clearTimeout(timer);
    timer = null;
    if (live && !stopped && document.visibilityState !== "hidden") {
      timer = window.setTimeout(refresh, PERIOD);
    }
  }

  function refresh() {
    if (stopped) {
      return;
    }
    if (reading) {
      again = true;
      return;
    }
    reading = true;
    again = false;
    window.fetch(data.screen, {
      credentials: "same-origin",
      cache: "no-store",
      headers: { "Accept": "application/json", "X-CSRF-Token": data.csrf }
    }).then(function (response) {
      return read(response, "error screen-only");  // the next screen ends it
    }).then(function (body) {
      if (body && body.image) {
        show(body);
        if (message.className.indexOf("screen-only") >= 0) {
          say("");
        }
      } else if (body && body.error) {
        say(body.error, "error screen-only");
      }
    }, function () {
      say("Cisco PRC does not answer: the screen is not up to date.", "error screen-only");
    }).then(function () {
      reading = false;
      if (again) {
        refresh();
      } else {
        schedule();
      }
    });
  }

  function setLive(on) {
    live = on;
    if (liveButton) {
      liveText.textContent = on ? "Stop Live View" : "Start Live View";
      liveButton.setAttribute("aria-pressed", on ? "true" : "false");
    }
    if (on) {
      refresh();
    } else {
      window.clearTimeout(timer);
      timer = null;
    }
  }

  function sendNext() {
    if (sending || stopped || !queue.length) {
      return;
    }
    sending = true;
    var item = queue.shift();
    window.fetch(item.action, {
      method: "POST",
      credentials: "same-origin",
      cache: "no-store",
      headers: { "Accept": "application/json" },
      body: item.body
    }).then(function (response) {
      return read(response);
    }).then(function (body) {
      if (body) {
        say(body.text, body.ok ? "ok" : "error");
        // The number dialed: emptied once the server took it (unless typed again meanwhile).
        if (body.ok && item.field && item.field.value === item.typed) {
          item.field.value = "";
        }
      }
    }, function () {
      say("Cisco PRC does not answer: the key may not have been sent.", "error");
    }).then(function () {
      sending = false;
      if (queue.length) {
        sendNext();
      } else {
        refresh();  // the screen as the phone redrew it
      }
    });
  }

  function onSubmit(event) {
    var form = event.currentTarget;
    var body = new URLSearchParams();
    var fields = form.querySelectorAll("input[name]");
    for (var i = 0; i < fields.length; i += 1) {
      body.append(fields[i].name, fields[i].value);
    }
    var button = event.submitter;
    if (form.id === "keyform") {
      if (!button || button.name !== "key") {
        return;  // no key named: the form posts itself (the server says so)
      }
      body.append("key", button.value);
    }
    event.preventDefault();
    if (stopped) {
      return;
    }
    var field = form.id === "dialform" ? form.querySelector("input[name=number]") : null;
    queue.push({ action: form.action, body: body, field: field, typed: field ? field.value : null });
    sendNext();
  }

  ["keyform", "dialform"].forEach(function (id) {
    var form = document.getElementById(id);
    if (form) {
      form.addEventListener("submit", onSubmit);
    }
  });

  if (liveButton) {
    liveButton.hidden = false;
    liveButton.setAttribute("aria-pressed", "false");
    liveButton.addEventListener("click", function () {
      setLive(!live);
    });
  }

  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "hidden") {
      window.clearTimeout(timer);
      timer = null;
    } else if (live) {
      refresh();
    }
  });
}());
