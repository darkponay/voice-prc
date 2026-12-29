/* PRC config page: the live view of a phone's screen, and its keys without loading the page (Device > Phone > Remote
   Control). The Content-Security-Policy allows this file by its exact address, nothing inline, and lets it call the phone
   pages only (connect-src .../phones/).

   The page works without it: the screen is in the page, each key is a button of a form, and a key sent brings the page back
   with the new screen. This script sends the same forms with fetch() instead (one at a time, in the order pressed: a number
   typed on the keypad stays in order), then reads the screen again; “Start Live View” reads it every data-seconds while the
   tab is visible, never asking for the next screen before the last one came (an older phone takes a few seconds).

   The page stays as Voice Apps' kit drew it. Its Status box says what the last key or number did, why the screen cannot be
   read, and what every page says while it lasts, in the kit's order. A mistake is also beside what was pressed, as the kit
   writes one under its field. A page of an earlier session, or one that is too old, is loaded again.

   Reading the screen is no use of the session (the server does not count it): an admin who only watches is logged out after
   the idle time, as CUCM would. A key pressed counts. */
(function () {
  "use strict";

  var root = document.getElementById("remote");
  var box = document.querySelector("#contentautoscroll > fieldset");  // Status: the first part of every page
  if (!root || !box || typeof window.fetch !== "function" || typeof window.URLSearchParams !== "function") {
    return;
  }
  var data = root.dataset;
  var PERIOD = Math.max(2, Number(data.seconds) || 3) * 1000;
  var KINDS = { error: "Error Message", warning: "Warning Message", info: "Informational Message" };  // in this order
  var READY = "Status: Ready";
  var screen = document.getElementById("screen");
  var takenAt = document.getElementById("screen-at");
  var liveButtons = document.querySelectorAll('[data-do="live-view"]');  // in the toolbar, and at the bottom
  var rows = box.querySelector("tbody");
  var row = rows.rows[0].cloneNode(true);  // a line of the Status box, as the kit draws it
  var said = JSON.parse(data.said);  // what the Status box says in the page: lists of [kind, text]
  var done = said.done;  // what the last key or number did, until the next one
  var trouble = said.trouble;  // why there is no screen, until one comes
  var notices = said.notices;  // what every page says while it lasts
  var shown = JSON.stringify(lines());
  var live = false;
  var timer = null;
  var reading = false;  // a screen is being read
  var again = false;  // read it again as soon as the current read ends (a key was pressed meanwhile)
  var queue = [];  // forms waiting to be sent, in the order pressed
  var sending = null;  // the one being sent
  var stopped = false;  // the page is being replaced: it does nothing any more

  // The lines of the Status box, each once (a key that failed says more than the screen that failed for the same reason).
  function lines() {
    var all = [];
    function add(line) {
      if (!all.some(function (one) { return one[1].indexOf(line[1]) === 0; })) {
        all.push(line);
      }
    }
    Object.keys(KINDS).forEach(function (kind) {
      done.concat(trouble).filter(function (line) { return line[0] === kind; }).forEach(add);
    });
    if (!all.length) {
      all.push(["info", READY]);
    }
    notices.forEach(add);
    return all;
  }

  // Draws them. Lines that did not change stay as they are, for a screen reader reads new ones aloud: at each key, not at
  // each screen of the live view.
  function say(anew) {
    var now = lines();
    if (!anew && JSON.stringify(now) === shown) {
      return;
    }
    shown = JSON.stringify(now);
    rows.replaceChildren.apply(rows, now.map(function (line) {
      var drawn = row.cloneNode(true);
      var icon = drawn.cells[0].firstElementChild;
      icon.className = "ci-" + line[0];
      icon.setAttribute("aria-label", KINDS[line[0]]);
      drawn.cells[1].textContent = line[1];
      return drawn;
    }));
    keepPlace();
  }

  // The Status box never becomes smaller: the keys are under it, and another one would come under the mouse.
  function keepPlace() {
    box.style.minHeight = Math.max(box.offsetHeight, parseFloat(box.style.minHeight) || 0) + "px";
  }

  // The page as the server draws it now: at the login page once the session ended.
  function leave(go) {
    stopped = true;
    setLive(false);
    go();
  }

  // The server's answer; null when the page is being replaced. An answer that cannot be read (Apache's own page while PRC
  // restarts) is an error, with what it means: `lost`.
  function read(response, lost) {
    return response.json().then(function (body) {
      if (body.login) {  // 401: the session ended
        leave(function () { window.location.assign(body.login); });
        return null;
      }
      if (body.stale) {  // 409: the page of an earlier session, or one that is too old
        leave(function () { window.location.reload(); });
        return null;
      }
      return body;
    }, function () {
      return { status: [["error", "PRC answered in an unexpected way (HTTP " + response.status + "): " + lost]] };
    });
  }

  function schedule() {
    window.clearTimeout(timer);
    timer = null;
    if (live && !stopped && document.visibilityState !== "hidden") {
      timer = window.setTimeout(refresh, PERIOD);
    }
  }

  function show(body) {
    if (body.image) {
      screen.src = body.image;
      screen.width = body.width;
      screen.height = body.height;
      screen.hidden = false;
      takenAt.textContent = "Taken at " + body.taken_at + ".";
    }
    trouble = body.status;
    notices = body.notices || notices;
    say(false);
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
    var lost = "the screen is not up to date.";
    window.fetch(data.screen, {
      credentials: "same-origin",
      cache: "no-store",
      headers: { "Accept": "application/json", "X-CSRF-Token": data.csrf }
    }).then(function (response) {
      return read(response, lost);
    }).then(function (body) {
      if (body) {
        show(body);
      }
    }, function () {
      show({ status: [["error", "PRC does not answer: " + lost]] });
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
    Array.prototype.forEach.call(liveButtons, function (button) {
      var icon = button.querySelector(".toolbarIcon");
      button.lastChild.data = on ? "Stop Live View" : "Start Live View";
      if (icon) {
        icon.classList.toggle("ci-start", !on);
        icon.classList.toggle("ci-cancel", on);
      }
    });
    if (on) {
      refresh();
    } else {
      window.clearTimeout(timer);
      timer = null;
    }
  }

  // What a key or a number did. After one that failed, the next ones are not sent: a number typed on the keypad would reach
  // the phone without one of its digits.
  function ended(item, body) {
    done = body.status;
    notices = body.notices || notices;
    if (!body.ok && queue.length) {
      queue = [];
      done[done.length - 1][1] += " What was pressed next was not sent.";
    }
    say(true);
    mark(item, body);
    if (body.ok && item.field && item.field.value === item.typed) {
      item.field.value = "";  // the number dialed, unless another one was typed meanwhile
    }
  }

  // The mistake beside what was pressed, as the Status box may be out of sight: until the next key or number, and a wrong
  // number's until the next number. Then it is hidden, and its place stays: no other key may come under the mouse, it would be
  // pressed on the phone.
  function mark(item, body) {
    var cell = item.button.closest("td");
    var buttons = cell.querySelectorAll("button");
    var note = cell.querySelector(".problems");
    var wrong = document.getElementById("number-problem");
    Array.prototype.forEach.call(document.querySelectorAll(".problems"), function (one) {
      if (item.field || one !== wrong) {
        one.style.visibility = "hidden";
      }
    });
    if (item.field) {
      item.field.removeAttribute("aria-invalid");
      item.field.removeAttribute("aria-describedby");
    }
    if (body.ok) {
      return;
    }
    if (!note) {
      note = document.createElement("div");
      note.className = "problems";
      cell.appendChild(note);
    }
    note.textContent = done.map(function (line) { return line[1]; }).join(" ");
    note.style.visibility = "";
    note.id = body.refused ? "number-problem" : "";
    if (body.refused) {  // a mistake in the number: nothing was sent
      item.field.setAttribute("aria-invalid", "true");
      item.field.setAttribute("aria-describedby", note.id);
      item.field.focus({ preventScroll: true });
    }
    // In sight, unless there are keys between the one pressed and it.
    if (buttons[buttons.length - 1].getBoundingClientRect().top < item.button.getBoundingClientRect().bottom) {
      note.scrollIntoView({ block: "nearest" });
    }
  }

  function sendNext() {
    if (sending || stopped || !queue.length) {
      return;
    }
    var item = sending = queue.shift();
    var lost = item.field ? "the number may not have been dialed." : "the key may not have been sent.";
    window.fetch(item.form.getAttribute("action"), {  // form.action would be its buttons: that is their name
      method: "POST",
      credentials: "same-origin",
      cache: "no-store",
      headers: { "Accept": "application/json" },
      body: item.body
    }).then(function (response) {
      return read(response, lost);
    }).then(function (body) {
      if (body) {
        ended(item, body);
      }
    }, function () {
      ended(item, { status: [["error", "PRC does not answer: " + lost]] });
    }).then(function () {
      sending = null;
      if (queue.length) {
        sendNext();
      } else {
        refresh();  // the screen as the phone redrew it
      }
    });
  }

  // The page's forms that go to the phone; not Logout, Related Links...
  function ours(form) {
    return Boolean(form) && (form.id === "keyform" || form.id === "pageform");
  }

  function onSubmit(event) {
    var form = event.target;
    var button = event.submitter;
    if (!ours(form) || !button) {
      return;
    }
    event.preventDefault();
    if (stopped) {
      return;
    }
    var field = form.elements.number || null;
    if (field && [sending].concat(queue).some(function (item) { return item && item.typed === field.value; })) {
      return;  // Dial pressed twice: a number is dialed once. The same key twice is two presses
    }
    var body = new URLSearchParams(new FormData(form));
    body.append(button.name, button.value);
    queue.push({ form: form, button: button, body: body, field: field, typed: field ? field.value : null });
    sendNext();
  }

  // Enter held down is one press: else the phone would go on receiving the key long after.
  function onKeyDown(event) {
    if (event.key === "Enter" && event.repeat && ours(event.target.form)) {
      event.preventDefault();
    }
  }

  // At first, room for one more line: what a key did, beside why there is no screen.
  rows.appendChild(row.cloneNode(true));
  keepPlace();
  rows.lastChild.remove();
  box.setAttribute("aria-live", "polite");
  document.getElementById("mainbody").addEventListener("submit", onSubmit);
  document.getElementById("mainbody").addEventListener("keydown", onKeyDown);
  Array.prototype.forEach.call(liveButtons, function (button) {
    button.addEventListener("click", function (event) {
      event.preventDefault();
      setLive(!live);
    });
  });
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "hidden") {
      window.clearTimeout(timer);
      timer = null;
    } else if (live) {
      refresh();
    }
  });
}());
