// The command palette. Markup in _palette.html, data from /palette.json.
//
// Names and owners are typed by people, so nothing here goes through
// innerHTML: every label is a text node.
(function () {
  "use strict";

  var dialog = document.getElementById("palette");
  if (!dialog) return;

  var input = document.getElementById("palette-input");
  var list = document.getElementById("palette-list");
  var note = dialog.querySelector("[data-palette-note]");
  var message = dialog.querySelector("[data-palette-message]");
  var retry = dialog.querySelector("[data-palette-retry]");
  var signin = dialog.querySelector("[data-palette-signin]");
  var status = dialog.querySelector("[data-palette-status]");
  var icons = dialog.querySelector("[data-palette-icons]").content;

  var platform = (navigator.userAgentData && navigator.userAgentData.platform) || navigator.platform || "";
  var apple = /mac|iphone|ipad|ipod/i.test(platform);
  document.querySelectorAll("[data-palette-hint]").forEach(function (el) {
    el.textContent = apple ? "⌘K" : "Ctrl K";
  });
  document.querySelectorAll("[data-palette-open]").forEach(function (el) {
    el.setAttribute("aria-keyshortcuts", apple ? "Meta+K" : "Control+K");
  });
  dialog.querySelector("[data-palette-mod]").textContent = apple ? "⌘" : "Ctrl";

  // ── recent vehicles ────────────────────────────────────────────────────
  // For this tab only, tied to the account, and gone at sign-out. The key
  // catches what signing out does not: a session that expired by itself.

  var RECENT = "pitstop-recent", KEEP = 5;

  function recent() {
    try {
      var saved = JSON.parse(sessionStorage.getItem(RECENT));
      if (saved && saved.account === dialog.dataset.account) return saved.regs;
      sessionStorage.removeItem(RECENT);
    } catch (e) { /* storage is off: there is simply no history */ }
    return [];
  }

  var here = location.pathname.match(/^\/vehicles\/([^/]+)/);
  var regHere = here && here[1] !== "new" ? decodeURIComponent(here[1]) : "";
  var before = recent();
  if (regHere) {
    try {
      sessionStorage.setItem(RECENT, JSON.stringify({
        account: dialog.dataset.account,
        regs: [regHere].concat(before.filter(function (r) { return r !== regHere; })).slice(0, KEEP + 1)
      }));
    } catch (e) { /* as above */ }
  }

  document.addEventListener("submit", function (event) {
    if (event.target.getAttribute("action") !== "/logout") return;
    try { sessionStorage.removeItem(RECENT); } catch (e) { /* as above */ }
  });

  // ── matching ───────────────────────────────────────────────────────────
  // Compared without case, accents, spaces or punctuation. `at` maps each
  // compared character back to where it came from, for the highlight.

  function fold(text) {
    var out = { text: "", at: [], starts: [] }, index = 0, fresh = true;
    for (var ch of text) {
      var kept = ch.normalize("NFKD").toLowerCase()
        .replace(/[\u0300-\u036f]/g, "").replace(/[^\p{L}\p{N}\p{M}]/gu, "");
      if (kept && fresh) out.starts.push(out.text.length);
      for (var i = 0; i < kept.length; i++) out.at.push([index, index + ch.length]);
      out.text += kept;
      fresh = !kept;
      index += ch.length;
    }
    return out;
  }

  var FIELDS = ["name", "reg", "label", "owner", "also"];

  function prepare(item) {
    var folded = {};
    FIELDS.forEach(function (f) { if (item[f]) folded[f] = fold(item[f]); });
    return { item: item, folded: folded };
  }

  // Smaller is better: the start of a field, the start of a word, anywhere.
  function find(entry, term) {
    var best = null;
    FIELDS.forEach(function (field, order) {
      var f = entry.folded[field];
      // The extra words are not on screen, so a letter or two matching one
      // of them would look like a mistake.
      if (!f || (field === "also" && term.length < 3)) return;
      var from = f.text.indexOf(term);
      if (from < 0) return;
      var word = f.starts.find(function (s) { return f.text.startsWith(term, s); });
      var tier = from === 0 ? 0 : word !== undefined ? 1 : 2;
      if (tier === 1) from = word;
      var score = tier * 10 + (order > 2 ? order : 0);
      if (!best || score < best.score) best = { score: score, field: field, from: from, to: from + term.length };
    });
    return best;
  }

  function match(entry, query) {
    var whole = find(entry, fold(query).text);
    if (whole) return { score: whole.score, hits: [whole] };
    // "asha van": each word may be in a different field.
    var terms = query.split(/\s+/).map(function (w) { return fold(w).text; }).filter(Boolean);
    if (terms.length < 2) return null;
    var hits = terms.map(function (t) { return find(entry, t); });
    if (!hits.every(Boolean)) return null;
    return { score: 40 + Math.max.apply(null, hits.map(function (h) { return h.score; })), hits: hits };
  }

  // ── drawing ────────────────────────────────────────────────────────────

  function el(tag, cls) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    return node;
  }

  function write(node, entry, field, hits) {
    var text = entry.item[field], at = entry.folded[field].at, on = new Set();
    (hits || []).forEach(function (h) {
      if (h.field !== field) return;
      for (var i = at[h.from][0]; i < at[h.to - 1][1]; i++) on.add(i);
    });
    for (var i = 0; i < text.length;) {
      var lit = on.has(i), j = i;
      while (j < text.length && on.has(j) === lit) j++;
      if (lit) node.appendChild(el("mark")).textContent = text.slice(i, j);
      else node.append(text.slice(i, j));
      i = j;
    }
    return node;
  }

  var BADGES = {
    overdue: ["Overdue", "badge badge-over"],
    soon: ["Due soon", "badge badge-soon"],
    archived: ["Archived", "badge badge-mute"]
  };

  function option(entry, hits) {
    var item = entry.item, vehicle = "reg" in item;
    var row = el(item.url ? "a" : "div", "palette-row");
    if (item.url) { row.href = item.url; row.tabIndex = -1; }
    row.setAttribute("role", "option");
    row.setAttribute("aria-selected", "false");

    var glyph = icons.querySelector('[data-name="' + (vehicle ? "fleet" : item.icon) + '"] > svg');
    if (glyph) row.append(glyph.cloneNode(true));

    write(row.appendChild(el("span", "palette-title")), entry, vehicle ? "name" : "label", hits);
    if (!vehicle) return row;

    var meta = row.appendChild(el("span", "palette-meta"));
    var plate = meta.appendChild(el("span", "plate plate-sm"));
    write(plate.appendChild(el("span", "plate-text")), entry, "reg", hits);
    var owner = meta.appendChild(el("span", "palette-sub"));
    if (item.owner) write(owner, entry, "owner", hits);
    var badge = BADGES[item.status];
    if (badge) row.appendChild(el("span", badge[1])).textContent = badge[0];
    row.setAttribute("aria-label",
      [item.name, item.reg, item.owner, badge && badge[0]].filter(Boolean).join(", "));
    return row;
  }

  var index = null, shown = [], active = -1, pending = null;

  function setActive(next) {
    if (shown[active]) shown[active].row.setAttribute("aria-selected", "false");
    active = shown.length ? next : -1;
    if (active < 0) { input.removeAttribute("aria-activedescendant"); return; }
    shown[active].row.setAttribute("aria-selected", "true");
    input.setAttribute("aria-activedescendant", shown[active].row.id);
  }

  function move(next) {
    if (!shown.length) return;
    setActive((next + shown.length) % shown.length);
    // The first row brings its heading with it.
    if (active === 0) list.scrollTop = 0;
    else shown[active].row.scrollIntoView({ block: "nearest" });
  }

  // What to list, under which headings.
  function groups(query) {
    if (fold(query).text) {
      // One ranked list. Grouping it by kind would put a poor match for a
      // vehicle above a page that starts with what was typed.
      return [["Results", index.vehicles.concat(index.pages, index.actions).map(function (e) {
        var m = match(e, query);
        return m && { entry: e, hits: m.hits, score: m.score };
      }).filter(Boolean).sort(function (a, b) { return a.score - b.score; })]];
    }
    var known = recent().filter(function (r) { return r !== regHere; }).map(function (r) {
      return index.vehicles.find(function (e) { return e.item.reg === r; });
    }).filter(Boolean).slice(0, KEEP);
    var nearest = index.vehicles.filter(function (e) {
      return e.item.status !== "archived" && e.item.reg !== regHere && !known.includes(e);
    }).slice(0, KEEP - known.length);
    var theme = document.documentElement.dataset.theme || "system";
    return [["Recent", known], ["Vehicles", nearest], ["Pages", index.pages],
            ["Actions", index.actions.filter(function (e) { return e.item.theme !== theme; })]]
      .map(function (g) { return [g[0], g[1].map(function (e) { return { entry: e }; })]; });
  }

  function say(text, options) {
    var o = options || {};
    note.hidden = !text;
    message.textContent = text || "";
    retry.hidden = !o.retry;
    signin.hidden = !o.signin;
  }

  function render() {
    if (!index) return;
    var query = input.value.trim();
    list.replaceChildren();
    shown = []; active = -1;

    groups(query).forEach(function (group, g) {
      var found = group[1];
      if (!found.length) return;
      var box = list.appendChild(el("div", "palette-group"));
      var head = box.appendChild(el("div", "palette-heading"));
      head.id = "palette-group-" + g;
      head.textContent = group[0];
      box.setAttribute("role", "group");
      box.setAttribute("aria-labelledby", head.id);
      found.forEach(function (f) {
        var row = option(f.entry, f.hits);
        row.id = "palette-option-" + shown.length;
        shown.push({ row: row, item: f.entry.item });
        box.append(row);
      });
    });

    list.hidden = !shown.length;
    list.scrollTop = 0;
    input.setAttribute("aria-expanded", String(shown.length > 0));
    setActive(0);
    say(shown.length ? "" : "Nothing matches “" + query + "”.");
    status.textContent = !shown.length ? "Nothing matches"
      : query ? shown.length + (shown.length === 1 ? " result" : " results") : "";
  }

  // ── loading ────────────────────────────────────────────────────────────

  function load() {
    if (index) { render(); return; }
    if (pending) return;
    list.hidden = true;
    say("Loading vehicles and pages…");
    status.textContent = "Loading";

    var request = pending = fetch("/palette.json", { headers: { Accept: "application/json" }, cache: "no-store" })
      .then(function (r) {
        if (!r.ok) throw Object.assign(new Error(), { status: r.status });
        return r.json();
      })
      .then(function (data) {
        if (request !== pending) return;
        index = { vehicles: data.vehicles.map(prepare), pages: data.pages.map(prepare),
                  actions: data.actions.map(prepare) };
        pending = null;
        render();
      })
      .catch(function (error) {
        if (request !== pending) return;
        pending = null;             // so that opening it again tries again
        var out = error.status === 401 || error.status === 403;
        var text = out ? "You are signed out, or no longer have access." : "The list did not load.";
        say(text, { retry: !out, signin: out });
        status.textContent = text;
      });
  }

  // ── opening and closing: no animation, however it was asked for ────────

  var trigger = null, view = window.visualViewport;

  // An on-screen keyboard covers the page without changing its height; only
  // the visual viewport knows how much is left.
  function fit() {
    if (!view) return;
    dialog.style.setProperty("--room", view.height + "px");
    dialog.style.setProperty("--shift", view.offsetTop + "px");
  }

  function open(from) {
    if (dialog.open || document.querySelector("dialog[open]")) return;
    trigger = from || document.activeElement;
    input.value = "";
    fit();
    dialog.showModal();
    input.focus();                  // inside the tap, or iOS shows no keyboard
    load();
    if (view) { view.addEventListener("resize", fit); view.addEventListener("scroll", fit); }
  }

  function close() { if (dialog.open) dialog.close(); }

  dialog.addEventListener("close", function () {
    if (view) { view.removeEventListener("resize", fit); view.removeEventListener("scroll", fit); }
    var to = trigger;
    trigger = null;
    if (to && to.isConnected) to.focus({ preventScroll: true });
  });

  document.addEventListener("click", function (event) {
    var opener = event.target.closest("[data-palette-open]");
    if (opener) open(opener);
  });
  dialog.querySelector("[data-palette-close]").addEventListener("click", close);
  retry.addEventListener("click", function () { input.focus(); load(); });

  // On the way out of a press, and only if it started outside too.
  var pressedOutside = false;
  function outside(e) {
    var box = dialog.getBoundingClientRect();
    return e.target === dialog && (e.clientX < box.left || e.clientX > box.right ||
                                   e.clientY < box.top || e.clientY > box.bottom);
  }
  dialog.addEventListener("pointerdown", function (e) { pressedOutside = outside(e); });
  dialog.addEventListener("click", function (e) { if (pressedOutside && outside(e)) close(); });

  document.addEventListener("keydown", function (event) {
    var held = apple ? event.metaKey && !event.ctrlKey : event.ctrlKey && !event.metaKey;
    if (!held || event.altKey || event.shiftKey || event.defaultPrevented) return;
    // By position when the layout has no Latin K.
    if (event.key.toLowerCase() !== "k" &&
        !(event.code === "KeyK" && !/^[a-z]$/i.test(event.key))) return;
    if (dialog.open) {
      event.preventDefault();
      if (!event.repeat) close();   // a key held a moment too long only opens it
      return;
    }
    // Another dialog is in the middle of something. The key stays the browser's.
    if (document.querySelector("dialog[open]")) return;
    event.preventDefault();
    if (!event.repeat) open();
  });

  // ── choosing ───────────────────────────────────────────────────────────

  function useTheme(theme) {
    close();
    // The shell's own control does the work and stays in step.
    document.querySelector('[data-theme-set="' + theme + '"]').click();
  }

  function choose(newTab) {
    var chosen = shown[active];
    if (!chosen) return;
    if (chosen.item.theme) { useTheme(chosen.item.theme); return; }
    close();
    if (newTab) window.open(chosen.item.url, "_blank", "noopener");
    else location.assign(chosen.item.url);
  }

  input.addEventListener("input", render);

  dialog.addEventListener("keydown", function (event) {
    if (event.isComposing) return;            // Enter is picking a character
    if (event.key === "Escape") { event.preventDefault(); close(); return; }
    if (event.key === "Tab") {
      var stops = [input, dialog.querySelector("[data-palette-close]"), retry, signin]
        .filter(function (s) { return s.getClientRects().length; });
      var step = event.shiftKey ? stops.length - 1 : 1;
      event.preventDefault();
      stops[(stops.indexOf(document.activeElement) + step) % stops.length].focus();
      return;
    }
    if (event.target !== input) return;
    if (event.key === "Enter") { event.preventDefault(); choose(event.metaKey || event.ctrlKey); return; }
    if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    var to = { ArrowDown: active + 1, ArrowUp: active - 1, Home: 0, End: shown.length - 1 }[event.key];
    if (to === undefined) return;
    event.preventDefault();
    move(to);
  });

  function rowAt(event) {
    var row = event.target.closest('[role="option"]');
    return row ? shown.findIndex(function (s) { return s.row === row; }) : -1;
  }
  // Movement, not mouseenter: a pointer at rest must not take the choice when
  // the list changes beneath it.
  list.addEventListener("pointermove", function (event) {
    var at = rowAt(event);
    if (at >= 0 && at !== active) setActive(at);
  });
  list.addEventListener("mousedown", function (event) { event.preventDefault(); });   // keep the caret
  list.addEventListener("click", function (event) {
    var at = rowAt(event);
    if (at < 0) return;
    setActive(at);
    if (shown[at].item.theme) useTheme(shown[at].item.theme);
    else close();                             // the link does the rest, modifiers included
  });

  // Back from the bfcache, possibly after somebody else signed in.
  window.addEventListener("pageshow", function (event) {
    if (!event.persisted) return;
    index = pending = null;
    list.replaceChildren();
    shown = []; active = -1;
  });
})();
