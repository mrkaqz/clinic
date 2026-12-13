/* Draws the dashboard charts from the JSON block #dash-data (no inline scripts: CSP script-src 'self'). */
(function () {
  "use strict";
  var el = document.getElementById("dash-data");
  if (!el || typeof Chart === "undefined") {
    var fb = document.getElementById("chart-fallback");
    if (fb) fb.hidden = false;
    return;
  }
  var d = JSON.parse(el.textContent);
  // Okabe-Ito colour-blind-safe palette
  var C = { blue: "#0072B2", orange: "#E69F00", green: "#009E73", verm: "#D55E00", purple: "#CC79A7", sky: "#56B4E9", grey: "#7a7a7a" };
  var PALETTE = [C.blue, C.orange, C.green, C.verm, C.purple, C.sky, C.grey];
  var fmt = function (v) {
    return v == null ? "" : Number(v).toLocaleString("th-TH", { minimumFractionDigits: 0, maximumFractionDigits: 2 });
  };
  var tipMoney = { callbacks: { label: function (c) {
    var v = typeof c.parsed === "number" ? c.parsed : (c.chart.options.indexAxis === "y" ? c.parsed.x : c.parsed.y);
    var name = c.dataset.label || c.label || "";
    return (name ? name + ": " : "") + fmt(v) + " บาท";
  } } };
  var moneyAxis = { ticks: { callback: function (v) { return fmt(v); } } };
  Chart.defaults.font.family = '"Sarabun","Noto Sans Thai","Leelawadee UI",Tahoma,system-ui,sans-serif';
  Chart.defaults.maintainAspectRatio = false;
  Chart.defaults.responsive = true;

  function make(id, cfg) {
    var c = document.getElementById(id);
    if (c) new Chart(c, cfg);
  }

  make("ch-daily", { type: "line", data: { labels: d.daily.labels, datasets: [
    { label: "ยอดที่คีย์", data: d.daily.expected, borderColor: C.blue, backgroundColor: C.blue, tension: 0.2, spanGaps: false },
    { label: "ยอดจริง", data: d.daily.actual, borderColor: C.orange, backgroundColor: C.orange, borderDash: [6, 3], tension: 0.2 }
  ] }, options: { plugins: { tooltip: tipMoney }, scales: { y: moneyAxis, x: { title: { display: true, text: "วันที่" } } } } });

  make("ch-mix", { type: "doughnut", data: { labels: d.mix.labels, datasets: [
    { data: d.mix.values, backgroundColor: [C.blue, C.orange, C.green] }
  ] }, options: { plugins: { tooltip: tipMoney, legend: { position: "bottom" } } } });

  make("ch-exp", { type: "bar", data: { labels: d.expenses.labels, datasets: [
    { label: "รายจ่าย", data: d.expenses.values, backgroundColor: C.verm }
  ] }, options: { indexAxis: "y", plugins: { tooltip: tipMoney, legend: { display: false } }, scales: { x: moneyAxis } } });

  var T = d.trend, prevBe = T.year_be - 1;
  make("ch-trend", { type: "line", data: { labels: T.labels, datasets: [
    { label: "รายได้ " + T.year_be, data: T.income, borderColor: C.blue, backgroundColor: C.blue, tension: 0.2 },
    { label: "กำไร " + T.year_be, data: T.profit, borderColor: C.green, backgroundColor: C.green, tension: 0.2 },
    { label: "รายได้ " + prevBe, data: T.prev_income, borderColor: C.sky, backgroundColor: C.sky, borderDash: [6, 3], tension: 0.2 },
    { label: "กำไร " + prevBe, data: T.prev_profit, borderColor: C.orange, backgroundColor: C.orange, borderDash: [6, 3], tension: 0.2 }
  ] }, options: { plugins: { tooltip: tipMoney, legend: { position: "bottom" } }, scales: { y: moneyAxis } } });

  make("ch-div", { type: "bar", data: { labels: d.dividends.labels, datasets: d.dividends.datasets.map(function (s, i) {
    return { label: s.name, data: s.values, backgroundColor: PALETTE[i % PALETTE.length], stack: "div" };
  }) }, options: { plugins: { tooltip: tipMoney, legend: { position: "bottom" } },
    scales: { x: { stacked: true }, y: Object.assign({ stacked: true }, moneyAxis) } } });
})();
