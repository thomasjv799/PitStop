// The vehicle page, the add/edit form and the people page. Loaded with defer
// on those pages only, so app.js has already run and PitStop exists.
(function () {
  "use strict";

  // ── reminder ladder ────────────────────────────────────────────────────
  // CSS shows a step's date on hover and focus. This makes nine steps one Tab
  // stop with arrows between them, and gives a tapped step the focus: Safari
  // does not focus a button because it was touched.

  function initLadder(ladder) {
    var steps = Array.from(ladder.querySelectorAll(".step"));

    function hold(step) {
      steps.forEach(function (s) { s.tabIndex = s === step ? 0 : -1; });
    }
    // Tab lands on the step that matters: the next one, or the last to happen.
    hold(ladder.querySelector(".next") || steps.filter(function (s) {
      return s.parentElement.classList.contains("due");
    }).pop() || steps[0]);

    ladder.addEventListener("click", function (e) {
      var step = e.target.closest(".step");
      if (step) step.focus({ preventScroll: true });
    });
    ladder.addEventListener("focusin", function (e) {
      delete ladder.dataset.quiet;
      hold(e.target);
    });
    ladder.addEventListener("pointerover", function () { delete ladder.dataset.quiet; });

    ladder.addEventListener("keydown", function (e) {
      var at = steps.indexOf(document.activeElement);
      var to = { ArrowRight: at + 1, ArrowLeft: at - 1, Home: 0, End: steps.length - 1 }[e.key];
      if (to === undefined) return;
      e.preventDefault();
      if (steps[to]) steps[to].focus();
    });
  }

  // ── the add/edit form ──────────────────────────────────────────────────

  // The same rule as normalise_registration in web/service.py. The field keeps
  // what was typed; only the plate shows how it will be stored.
  function normalise(raw) { return raw.toUpperCase().replace(/[^\p{L}\p{N}]/gu, ""); }

  function initForm(form) {
    var preview = form.querySelector("[data-plate-preview]");
    var mark = form.elements.registration_number;

    function draw() {
      var text = normalise(mark.value);
      preview.querySelector(".plate-text").textContent = text || preview.dataset.empty;
      preview.classList.toggle("is-empty", !text);
    }
    mark.addEventListener("input", draw);
    draw();                         // the browser may have restored a value

    // "Add details" and the error summary both link to a field. A link only
    // scrolls; this puts the cursor there too.
    function go(hash) {
      var field = hash.length > 1 && document.getElementById(hash.slice(1));
      if (!field || !form.contains(field)) return false;
      field.focus({ preventScroll: true });
      field.scrollIntoView({ block: "center" });
      return true;
    }
    var summary = document.getElementById("form-errors");
    if (summary) {
      summary.focus();
      summary.addEventListener("click", function (e) {
        var link = e.target.closest("a");
        if (link && go(link.hash)) e.preventDefault();
      });
    } else {
      go(location.hash);
    }
  }

  // ── "are you sure" ─────────────────────────────────────────────────────
  // A form with data-confirm is held back until the dialog has said what it
  // will do.

  function initConfirm(dialog) {
    var held = null;
    var button = dialog.querySelector("[data-confirm-yes]");

    document.addEventListener("submit", function (e) {
      var form = e.target;
      if (!form.dataset.confirm) return;
      e.preventDefault();
      held = form;
      dialog.querySelector("h2").textContent = form.dataset.confirm;
      dialog.querySelector("#confirm-text").textContent = form.dataset.confirmText;
      button.textContent = form.dataset.confirmGo;
      // Nothing started from the keyboard animates.
      window.PitStop.dialog.open(dialog, {
        trigger: e.submitter, instant: e.submitter.matches(":focus-visible")
      });
    });

    button.addEventListener("click", function () {
      if (!held) return;
      button.setAttribute("aria-busy", "true");
      button.disabled = true;
      held.submit();                // skips the submit event, so it is not held twice
    });
  }

  var ladders = document.querySelectorAll("[data-ladder]");
  ladders.forEach(initLadder);
  // Escape puts away a date that is in the way, however it was opened.
  if (ladders.length) document.addEventListener("keydown", function (e) {
    if (e.key === "Escape") ladders.forEach(function (l) { l.dataset.quiet = ""; });
  });
  document.querySelectorAll("[data-vehicle-form]").forEach(initForm);
  var confirmDialog = document.getElementById("confirm-dialog");
  if (confirmDialog) initConfirm(confirmDialog);
})();
