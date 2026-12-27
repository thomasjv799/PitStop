// Theme, dialogs and sheets, form feedback and fleet search. Loaded on every
// page. Each section is its own function and finds its own elements, so a page
// without one of them is simply a page without one of them.
//
// Other scripts may use:
//   PitStop.dialog.open(dialogOrId, { trigger, instant, focus })
//   PitStop.dialog.close(dialogOrId, { instant })
//   PitStop.toast("Link copied")
(function () {
  "use strict";

  var PitStop = window.PitStop = window.PitStop || {};

  // ── theme ──────────────────────────────────────────────────────────────
  // Three states: "system" (no attribute, CSS follows prefers-color-scheme),
  // "light" and "dark". base.html defines applyTheme and runs it before first
  // paint; this handles switching and the pressed state. No colour has a
  // transition, so a change repaints once.

  function initTheme() {
    var KEY = "pitstop-theme";

    function stored() {
      try { return localStorage.getItem(KEY) || "system"; } catch (e) { return "system"; }
    }

    function mark(choice) {
      document.querySelectorAll("[data-theme-set]").forEach(function (b) {
        b.setAttribute("aria-pressed", String(b.dataset.themeSet === choice));
      });
    }

    mark(stored());

    document.addEventListener("click", function (event) {
      var button = event.target.closest("[data-theme-set]");
      if (!button) return;
      var choice = button.dataset.themeSet;
      window.applyTheme(choice);
      try {
        if (choice === "system") localStorage.removeItem(KEY);
        else localStorage.setItem(KEY, choice);
      } catch (e) { /* private mode: the choice just won't persist */ }
      mark(choice);
    });

    // Another tab, or this page coming back from the bfcache, may have an
    // older choice on it.
    function resync() { window.applyTheme(stored()); mark(stored()); }
    window.addEventListener("storage", function (e) { if (e.key === KEY) resync(); });
    window.addEventListener("pageshow", function (e) { if (e.persisted) resync(); });
  }

  // ── the bottom sheet ───────────────────────────────────────────────────
  // Below 640px a dialog is a sheet, and one spring owns its position for
  // opening, dragging, letting go and closing. A CSS transition cannot be
  // caught mid-flight or take over the finger's speed; this can.

  var narrow = window.matchMedia("(max-width: 40em)");
  var coarse = window.matchMedia("(pointer: coarse)");
  var calm = window.matchMedia("(prefers-reduced-motion: reduce)");

  var STRETCH = 60;          // how far the sheet can be pulled above its place
  var DECELERATION = 0.998;  // the scroll-like glide used to project a flick

  function rubberband(over) {
    return (over * STRETCH * 0.55) / (STRETCH + 0.55 * over);
  }
  function unrubber(y) {     // the inverse, for a grab while it is stretched
    return (y * STRETCH) / (0.55 * (STRETCH - y));
  }

  function createSheet(dialog) {
    var y = 0, velocity = 0, height = 1, frame = 0, drag = null;

    function place(next) {
      y = next;
      dialog.style.transform = y ? "translate3d(0," + y.toFixed(2) + "px,0)" : "";
      dialog.style.setProperty("--scrim", String(Math.max(0, Math.min(1, 1 - y / height))));
    }

    function stop() { cancelAnimationFrame(frame); frame = 0; }

    // `response` is roughly the time to arrive, in seconds; `damping` 1 has no
    // overshoot. Starts from wherever the sheet is, at the speed it has.
    function spring(target, damping, response, arrived) {
      stop();
      var stiffness = Math.pow(2 * Math.PI / response, 2);
      var friction = 4 * Math.PI * damping / response;
      var last = performance.now();
      frame = requestAnimationFrame(function step(now) {
        var remaining = Math.min(0.064, Math.max(0, (now - last) / 1000));
        last = now;
        while (remaining > 0) {
          var dt = Math.min(remaining, 0.004);
          velocity += (-stiffness * (y - target) - friction * velocity) * dt;
          y += velocity * dt;
          remaining -= dt;
        }
        if (target > 0 && y >= height) { place(height); arrived(); return; }
        if (target === 0 && Math.abs(y) < 0.4 && Math.abs(velocity) < 8) {
          velocity = 0; place(0); frame = 0; return;
        }
        place(y);
        frame = requestAnimationFrame(step);
      });
    }

    // Read again whenever it is about to matter: the panel grows and shrinks
    // with the screen, and a stale height would let go of it half way down.
    function measure() { height = dialog.offsetHeight || 1; }

    function dismiss() {
      measure();
      if (calm.matches) { finish(); return; }
      // Aim past the edge, so it leaves at speed and does not ease to a crawl.
      spring(height * 1.25, 1, 0.32, finish);
    }

    function finish() { dialog.dataset.instant = ""; dialog.close(); }

    dialog.querySelectorAll("[data-sheet-handle]").forEach(function (handle) {
      handle.addEventListener("pointerdown", function (e) {
        if (!narrow.matches || drag || !e.isPrimary || e.button !== 0) return;
        if (e.target.closest("button, a, input, select, textarea")) return;
        stop();                                       // catch it where it is
        velocity = 0;
        measure();
        handle.setPointerCapture(e.pointerId);
        drag = {
          id: e.pointerId,
          offset: e.clientY - (y < 0 ? -unrubber(-y) : y),
          trail: [{ t: e.timeStamp, y: e.clientY }]
        };
      });

      handle.addEventListener("pointermove", function (e) {
        if (!drag || e.pointerId !== drag.id) return;
        var raw = e.clientY - drag.offset;
        place(raw < 0 ? -rubberband(-raw) : raw);
        drag.trail.push({ t: e.timeStamp, y: e.clientY });
        // Only the last tenth of a second says how fast it was going when let
        // go. A finger that stopped first was not throwing anything.
        while (drag.trail.length > 1 && e.timeStamp - drag.trail[0].t > 100) drag.trail.shift();
      });

      function release(e, cancelled) {
        if (!drag || e.pointerId !== drag.id) return;
        var recent = drag.trail.filter(function (p) { return e.timeStamp - p.t <= 100; });
        drag = null;
        var first = recent[0], last = recent[recent.length - 1];
        velocity = !cancelled && recent.length > 1 && last.t > first.t
          ? (last.y - first.y) / (last.t - first.t) * 1000 : 0;

        var lands = y + velocity / 1000 * DECELERATION / (1 - DECELERATION);
        if (!cancelled && lands > height / 2) dismiss();
        else if (calm.matches) { velocity = 0; place(0); }
        else spring(0, velocity ? 0.85 : 1, 0.32);
      }
      handle.addEventListener("pointerup", function (e) { release(e, false); });
      handle.addEventListener("pointercancel", function (e) { release(e, true); });
      handle.addEventListener("lostpointercapture", function (e) { release(e, true); });
    });

    return {
      enter: function () {
        measure();
        velocity = 0;
        place(height);
        spring(0, 1, 0.36);
      },
      leave: dismiss,
      measure: measure,
      reset: function () {
        stop(); drag = null; velocity = 0; y = 0;
        dialog.style.transform = "";
        dialog.style.removeProperty("--scrim");
      }
    };
  }

  // ── dialogs ────────────────────────────────────────────────────────────
  // Native <dialog>: showModal() makes the page behind inert and handles
  // Escape. What is added here is animation, dismissing by the backdrop, a
  // Tab loop that does not wander into the browser's toolbar, and focus going
  // back to whatever opened it (Safari does not focus a clicked button, so it
  // cannot restore one by itself).

  function initDialogs() {
    var state = new WeakMap();

    function resolve(target) {
      return typeof target === "string" ? document.getElementById(target) : target;
    }

    function prepare(dialog) {
      var known = state.get(dialog);
      if (known) return known;
      known = { sheet: createSheet(dialog), trigger: null, pressedOutside: false };
      state.set(dialog, known);

      function outside(e) {
        var box = dialog.getBoundingClientRect();
        return e.target === dialog && (e.clientX < box.left || e.clientX > box.right ||
                                       e.clientY < box.top || e.clientY > box.bottom);
      }
      // Both ends of the press must be on the backdrop: selecting text and
      // letting go outside is not a dismissal.
      dialog.addEventListener("pointerdown", function (e) { known.pressedOutside = outside(e); });
      dialog.addEventListener("click", function (e) {
        if (known.pressedOutside && outside(e)) close(dialog);
      });

      // Escape. Nothing started from the keyboard animates.
      dialog.addEventListener("cancel", function (e) {
        if (e.target === dialog) dialog.dataset.instant = "";
      });

      dialog.addEventListener("close", function (e) {
        if (e.target !== dialog) return;
        known.sheet.reset();
        var trigger = known.trigger;
        known.trigger = null;
        if (trigger && trigger.isConnected) trigger.focus({ preventScroll: true });
      });

      dialog.addEventListener("keydown", function (e) {
        if (e.key !== "Tab") return;
        var stops = Array.from(dialog.querySelectorAll(
          'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), ' +
          'select:not([disabled]), textarea:not([disabled]), [tabindex="0"]'
        )).filter(function (el) {
          // Tab reaches a radio group once, at the checked one.
          return el.getClientRects().length && (el.type !== "radio" || el.checked);
        });
        if (!stops.length) { e.preventDefault(); return; }
        var first = stops[0], last = stops[stops.length - 1], at = document.activeElement;
        if (e.shiftKey && (at === first || !stops.includes(at))) { e.preventDefault(); last.focus(); }
        else if (!e.shiftKey && at === last) { e.preventDefault(); first.focus(); }
      });
      return known;
    }

    function open(target, options) {
      var dialog = resolve(target), o = options || {};
      if (!dialog || dialog.open) return;
      var known = prepare(dialog);
      known.trigger = o.trigger || document.activeElement;
      known.sheet.reset();
      if (o.instant) dialog.dataset.instant = ""; else delete dialog.dataset.instant;
      dialog.showModal();
      if (narrow.matches && !calm.matches && !o.instant) known.sheet.enter();
      else known.sheet.measure();

      // On touch, focusing a field throws up a keyboard or a date picker nobody
      // asked for, so the heading takes focus and is read out instead.
      var field = dialog.querySelector('input:not([type="hidden"]):not([type="radio"])');
      var heading = dialog.querySelector('[tabindex="-1"]');
      var first = o.focus || (coarse.matches ? heading || field : field || heading);
      if (first) first.focus({ preventScroll: true });
    }

    function close(target, options) {
      var dialog = resolve(target), o = options || {};
      if (!dialog || !dialog.open) return;
      if (o.instant) dialog.dataset.instant = ""; else delete dialog.dataset.instant;
      if (narrow.matches && !calm.matches && !o.instant) prepare(dialog).sheet.leave();
      else dialog.close();
    }

    PitStop.dialog = { open: open, close: close };

    // <button data-dialog-open="some-id"> needs no script of its own.
    document.addEventListener("click", function (event) {
      var closer = event.target.closest('[data-action="close"]');
      if (closer) { close(closer.closest("dialog"), { instant: event.detail === 0 }); return; }
      var opener = event.target.closest("[data-dialog-open]");
      if (opener) open(opener.dataset.dialogOpen, { trigger: opener, instant: event.detail === 0 });
    });

    // Turning the phone changes whether it is a sheet at all.
    function settle() {
      document.querySelectorAll("dialog[open]").forEach(function (d) {
        var known = state.get(d);
        if (known) { known.sheet.reset(); known.sheet.measure(); }
      });
    }
    narrow.addEventListener("change", settle);

    window.addEventListener("pageshow", function (e) {
      if (!e.persisted) return;
      document.querySelectorAll("dialog[open]").forEach(function (d) { close(d, { instant: true }); });
    });
  }

  // A slot may appear more than once in a dialog (the registration is both
  // stated and asked for), so fill every match.
  function fill(root, slot, text) {
    root.querySelectorAll('[data-slot="' + slot + '"]').forEach(function (n) {
      if (n.tagName === "INPUT") n.value = text || ""; else n.textContent = text || "";
    });
  }

  // ── renew / snooze ─────────────────────────────────────────────────────
  // One dialog is reused across the dashboard, the fleet matrix and the
  // vehicle page: a click on any [data-doc] fills it from that element's
  // data-* attributes and points the three forms at the right endpoints.

  function initDocDialog() {
    var dialog = document.getElementById("doc-dialog");
    if (!dialog) return;

    var forms = {};
    dialog.querySelectorAll("[data-form]").forEach(function (f) { forms[f.dataset.form] = f; });

    // "−11d" is right for a chip and wrong for a sentence.
    function days(d) {
      var n = Number(d.daysText.replace(/\D/g, ""));
      return n + (n === 1 ? " day" : " days");
    }
    function expires(d) {
      return parseInt(d.daysText, 10) === 0
        ? "Expires today."
        : "Expires " + d.dateText + ", in " + days(d) + ".";
    }
    var STATE_TEXT = {
      na: function (d) { return "No " + d.label + " date recorded."; },
      ok: expires,
      soon: expires,
      overdue: function (d) { return "Expired " + d.dateText + ", " + days(d) + " ago."; },
      snoozed: function (d) {
        var text = d.snoozeUntil
          ? "Snoozed until " + d.snoozeUntil
          : "Reminders paused indefinitely";
        if (d.snoozeReason) text += ": “" + d.snoozeReason + "”";
        if (d.snoozeBy) text += " · set by " + d.snoozeBy;
        return text + ".";
      }
    };

    function ladderText(d) {
      if (d.status === "na") return "";
      var line = d.sent + " of " + d.total + " reminders sent";
      if (d.archived) return line + ". Off while the vehicle is archived.";
      if (d.status === "snoozed") return line + ". The sweep skips this document while it is paused.";
      if (d.nextOffset === "") return line + ". There are no more to send.";
      if (d.nextDate === "today") return line + ". The next is due today.";
      return line + ". Next on " + d.nextDate + ".";
    }

    document.addEventListener("click", function (event) {
      var cell = event.target.closest("[data-doc]");
      if (!cell) return;
      var d = cell.dataset;

      fill(dialog, "label", d.label);
      fill(dialog, "reg", d.reg);
      fill(dialog, "nickname", d.nickname === d.reg ? "" : d.nickname);
      fill(dialog, "state", (STATE_TEXT[d.status] || STATE_TEXT.ok)(d));
      fill(dialog, "ladder", ladderText(d));
      fill(dialog, "field", d.field);

      // Renew is keyed on the registration number; snooze on the vehicle id,
      // matching the db/client.py helpers each one calls.
      forms.renew.action = "/vehicles/" + encodeURIComponent(d.reg) + "/renew";
      forms.snooze.action = "/vehicles/" + encodeURIComponent(d.vehicleId) + "/snooze";
      forms.unsnooze.action = "/vehicles/" + encodeURIComponent(d.vehicleId) + "/unsnooze";

      // Whatever was typed for the last document is not about this one.
      forms.renew.reset();
      forms.snooze.reset();
      forms.renew.elements.new_date.value = d.date || "";
      forms.snooze.elements.reason.value = d.snoozeReason || "";

      // A paused document offers Resume instead of another Snooze; renewing
      // stays available either way.
      forms.snooze.hidden = d.status === "snoozed" || Boolean(d.archived);
      forms.unsnooze.hidden = d.status !== "snoozed";

      PitStop.dialog.open(dialog, { trigger: cell, instant: event.detail === 0 });
    });
  }

  // ── delete ─────────────────────────────────────────────────────────────
  // Shared by the fleet list and the vehicle page, so the trigger says which
  // vehicle it is about.

  function initDeleteDialog() {
    var dialog = document.getElementById("delete-dialog");
    if (!dialog) return;
    var form = dialog.querySelector('[data-form="delete"]');

    document.addEventListener("click", function (event) {
      var trigger = event.target.closest('[data-action="open-delete"]');
      if (!trigger) return;
      fill(dialog, "del-name", trigger.dataset.nickname || trigger.dataset.reg);
      fill(dialog, "del-reg", trigger.dataset.reg);
      form.action = "/vehicles/" + encodeURIComponent(trigger.dataset.reg) + "/delete";
      form.reset();
      PitStop.dialog.open(dialog, { trigger: trigger, instant: event.detail === 0 });
    });
  }

  // ── costs ──────────────────────────────────────────────────────────────
  // One confirmation for every row, and the add form reopened, at the mistake,
  // when the server sent it back.

  function initCosts() {
    var remove = document.getElementById("cost-delete-dialog");
    document.addEventListener("click", function (event) {
      var trigger = event.target.closest('[data-action="open-cost-delete"]');
      if (!trigger || !remove) return;
      fill(remove, "cost-what", trigger.dataset.what);
      remove.querySelector("form").action = "/costs/" + encodeURIComponent(trigger.dataset.costId) + "/delete";
      PitStop.dialog.open(remove, {
        trigger: trigger, instant: event.detail === 0,
        focus: remove.querySelector('.dialog-actions [data-action="close"]')
      });
    });

    var add = document.querySelector("#cost-dialog[data-has-errors]");
    if (add) PitStop.dialog.open(add, {
      instant: true, focus: add.querySelector('[aria-invalid="true"]'),
      trigger: document.querySelector('[data-dialog-open="cost-dialog"]')
    });
  }

  // ── forms ──────────────────────────────────────────────────────────────
  // A submitted button shows it is working and cannot be pressed twice. A form
  // whose response is a download never leaves the page: give it data-no-busy.

  function initForms() {
    var LET_GO = 10000;      // the visitor may have pressed Stop

    function release(button) {
      button.disabled = false;
      button.removeAttribute("aria-busy");
    }

    document.addEventListener("submit", function (event) {
      var form = event.target;
      var button = event.submitter || form.querySelector('[type="submit"]');
      if (!button || "noBusy" in form.dataset) return;
      // After the event, so another listener can still cancel it and the
      // button's own name and value are still sent.
      setTimeout(function () {
        if (event.defaultPrevented) return;
        button.setAttribute("aria-busy", "true");
        button.disabled = true;
        setTimeout(release, LET_GO, button);
      }, 0);
    });

    // Back from the bfcache the page is exactly as it was left: mid-submit.
    window.addEventListener("pageshow", function (event) {
      if (event.persisted) document.querySelectorAll('[aria-busy="true"]').forEach(release);
    });

    // iOS only applies :active, the pressed state, once something listens.
    document.addEventListener("touchstart", function () {}, { passive: true });
  }

  // ── fleet search ───────────────────────────────────────────────────────

  // Each vehicle is on the page twice, as a table row and as a phone's card, so
  // both are filtered and vehicles are counted, not elements.

  function initFleetSearch() {
    var input = document.getElementById("fleet-search");
    if (!input) return;
    var rows = Array.from(document.querySelectorAll("[data-vehicle-row]"));
    var results = document.querySelector("[data-fleet-results]");
    var count = document.getElementById("fleet-count");
    var none = document.getElementById("fleet-no-results");

    function vehicles(list) {
      return new Set(list.map(function (row) { return row.dataset.vehicleRow; })).size;
    }
    var total = vehicles(rows);

    function plain(text) { return text.toLocaleLowerCase().replace(/[^\p{L}\p{N}]/gu, ""); }

    function filter() {
      var query = plain(input.value);
      rows.forEach(function (row) { row.hidden = !plain(row.dataset.search).includes(query); });
      var visible = vehicles(rows.filter(function (row) { return !row.hidden; }));
      count.textContent = (query ? visible + " of " : "") + total + (total === 1 ? " vehicle" : " vehicles");
      results.hidden = visible === 0;
      none.hidden = visible !== 0;
    }
    input.addEventListener("input", filter);
    if (input.value) filter();      // the browser restored a search on Back

    document.addEventListener("click", function (event) {
      if (!event.target.closest('[data-action="clear-search"]')) return;
      input.value = "";
      filter();
      input.focus();
    });

    // "/" goes to the search, as it does on most sites with one, unless it is
    // being typed into something or a dialog has the screen.
    document.addEventListener("keydown", function (event) {
      if (event.key !== "/" || event.ctrlKey || event.metaKey || event.altKey) return;
      if (event.defaultPrevented || document.querySelector("dialog[open]")) return;
      if (event.target.closest('input, textarea, select, [contenteditable]:not([contenteditable="false"])')) return;
      event.preventDefault();
      input.focus();
      input.select();
    });
  }

  // ── toast ──────────────────────────────────────────────────────────────

  PitStop.toast = function (message) {
    var host = document.querySelector("[data-toasts]");
    if (!host) return;
    var el = document.createElement("div");
    el.className = "toast";
    el.textContent = message;
    host.append(el);
    setTimeout(function () {
      el.dataset.leaving = "";
      setTimeout(function () { el.remove(); }, 250);
    }, 3500);
  };

  initTheme();
  initDialogs();
  initDocDialog();
  initDeleteDialog();
  initCosts();
  initForms();
  initFleetSearch();
})();
