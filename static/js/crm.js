/* CRM: быстрые сроки следующего действия и мелочи рабочих экранов. Без зависимостей. */
(function () {
  "use strict";
  function pad(n) { return String(n).padStart(2, "0"); }
  function local(d) {
    return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) + "T" + pad(d.getHours()) + ":" + pad(d.getMinutes());
  }
  function at(days, hours, minutes) {
    var d = new Date();
    d.setDate(d.getDate() + days);
    d.setHours(hours, minutes || 0, 0, 0);
    return d;
  }
  var PRESETS = [
    ["Через час", function () { var d = new Date(Date.now() + 3600e3); d.setMinutes(Math.ceil(d.getMinutes() / 15) * 15, 0, 0); return d; }],
    ["Сегодня 18:00", function () { return at(0, 18); }],
    ["Завтра 10:00", function () { return at(1, 10); }],
    ["Через 3 дня", function () { return at(3, 10); }],
  ];
  document.querySelectorAll("[data-next-presets]").forEach(function (form) {
    var input = form.querySelector('input[type="datetime-local"]');
    if (!input) return;
    var row = document.createElement("div");
    row.className = "crm-presets";
    row.setAttribute("role", "group");
    row.setAttribute("aria-label", "Быстрый срок");
    PRESETS.forEach(function (p) {
      var d = p[1]();
      if (d < new Date()) return; // «Сегодня 18:00» вечером уже прошло
      var b = document.createElement("button");
      b.type = "button";
      b.textContent = p[0];
      b.addEventListener("click", function () {
        input.value = local(p[1]());
        input.dispatchEvent(new Event("change", { bubbles: true }));
        row.querySelectorAll("button").forEach(function (x) { x.classList.toggle("on", x === b); });
      });
      row.appendChild(b);
    });
    input.insertAdjacentElement("afterend", row);
  });
})();
