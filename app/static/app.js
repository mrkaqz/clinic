/* Shared UI helpers (CSP: script-src 'self', so no inline scripts/handlers). */
(function () {
  "use strict";

  // data-enable-for="a,b": toggled (value kept) so that it is enabled only when the form's select[name=txn_class] has one of those values.
  function applyEnableFor(root) {
    (root || document).querySelectorAll("[data-enable-for]").forEach(function (el) {
      var form = el.closest("form");
      var cls = form && form.querySelector("select[name=txn_class]");
      if (!cls) return;
      var ok = el.getAttribute("data-enable-for").split(",").map(function (s) { return s.trim(); }).indexOf(cls.value) !== -1;
      el.disabled = !ok;
    });
  }

  // Month grid: live treatment = total - surgery - US; Enter / arrows move within a column.
  function num(v) {
    var n = parseFloat(String(v).replace(/,/g, ""));
    return isNaN(n) ? 0 : n;
  }
  function fmt(n) {
    return n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }
  function recompute(tr) {
    var out = tr.querySelector("[data-role=treat]");
    var total = tr.querySelector("input[data-role=total]");
    if (!out || !total) return;
    if (total.value.trim() === "") { out.textContent = "—"; out.classList.remove("neg"); return; }
    var t = num(total.value);
    tr.querySelectorAll("input[data-role=surg],input[data-role=us]").forEach(function (i) { t -= num(i.value); });
    out.textContent = fmt(t);
    out.classList.toggle("neg", t < 0);
  }

  document.addEventListener("input", function (e) {
    var tr = e.target.closest && e.target.closest("table[data-grid] tr[data-day]");
    if (tr && e.target.matches("input.grid-in")) recompute(tr);
  });

  document.addEventListener("keydown", function (e) {
    var el = e.target;
    if (!el.matches || !el.matches("table[data-grid] input.grid-in")) return;
    var step = 0;
    if (e.key === "Enter") step = e.shiftKey ? -1 : 1;
    else if (e.key === "ArrowDown") step = 1;
    else if (e.key === "ArrowUp") step = -1;
    if (!step) return;
    e.preventDefault();
    var td = el.closest("td");
    var idx = Array.prototype.indexOf.call(td.parentNode.children, td);
    var tr = el.closest("tr");
    for (;;) {
      tr = step > 0 ? tr.nextElementSibling : tr.previousElementSibling;
      if (!tr) return;
      var cell = tr.children[idx];
      var next = cell && cell.querySelector("input.grid-in");
      if (next) { next.focus(); next.select(); return; }
    }
  });

  // data-autosubmit on a select: submit its form on change.
  document.addEventListener("change", function (e) {
    var el = e.target;
    if (el.matches && el.matches("select[data-autosubmit]") && el.form) el.form.requestSubmit();
    if (el.matches && el.matches("select[name=txn_class]")) applyEnableFor(el.closest("form") || document);
  });

  // data-once on a form: disable its submit buttons after the first submit (no double click).
  document.addEventListener("submit", function (e) {
    var f = e.target;
    if (!f.matches || !f.matches("form[data-once]")) return;
    setTimeout(function () {
      f.querySelectorAll("button[type=submit],input[type=submit]").forEach(function (b) { b.disabled = true; });
    }, 0);
  });

  // Close the "ระบบ" dropdown on outside click / Escape.
  document.addEventListener("click", function (e) {
    document.querySelectorAll("details.nav-menu[open]").forEach(function (d) {
      if (!d.contains(e.target)) d.removeAttribute("open");
    });
  });
  document.addEventListener("keydown", function (e) {
    if (e.key !== "Escape") return;
    document.querySelectorAll("details.nav-menu[open]").forEach(function (d) { d.removeAttribute("open"); });
  });

  function init(root) {
    applyEnableFor(root);
    (root || document).querySelectorAll("table[data-grid] tr[data-day]").forEach(recompute);
  }
  document.addEventListener("DOMContentLoaded", function () { init(document); });
  document.addEventListener("htmx:load", function (e) { init(e.target); });
})();
