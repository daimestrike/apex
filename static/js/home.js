// Главная: автосмена машин в первом экране и проявление блоков при прокрутке.
// Работает поверх apex.js (переключение машин по кнопкам остаётся его задачей).
(function () {
  "use strict";
  var reduceMotion = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  // Машины в первом экране меняются сами: полоса на активной кнопке дошла до конца — следующая.
  // Пауза при наведении и фокусе внутри блока; при «меньше движения» — только ручное переключение.
  function initAutoplay(hero) {
    var buttons = Array.from(hero.querySelectorAll("[data-hero-controls] button"));
    if (reduceMotion || buttons.length < 2) return;
    hero.classList.add("is-auto");
    buttons.forEach(function (button, index) {
      var bar = button.querySelector(".ahero__bar");
      if (!bar) return;
      bar.addEventListener("animationend", function () {
        if (button.getAttribute("aria-pressed") === "true") buttons[(index + 1) % buttons.length].click();
      });
    });
    var pause = function () { hero.classList.add("is-paused"); };
    var resume = function () { if (!hero.contains(document.activeElement)) hero.classList.remove("is-paused"); };
    hero.addEventListener("mouseenter", pause);
    hero.addEventListener("mouseleave", resume);
    hero.addEventListener("focusin", pause);
    hero.addEventListener("focusout", function () { setTimeout(resume, 0); });
  }

  // Блоки ниже первого экрана проявляются снизу вверх с небольшой задержкой между соседями.
  // Всё, что оказалось выше кромки экрана (в том числе после прыжка по якорю или End), показывается сразу.
  function initReveal() {
    if (reduceMotion || document.visibilityState !== "visible") return;
    var selector = ".apicker, .section-title, .models__grid > a:not([hidden]), .perks > li, .sections > a, " +
      ".grid.products > *, .howto__steps > li, .cta-band, main > .chips";
    var items = Array.from(document.querySelectorAll(selector)).filter(function (el) {
      return el.getBoundingClientRect().top > window.innerHeight * 0.95;
    });
    items.forEach(function (el) {
      var index = el.parentElement ? Array.prototype.indexOf.call(el.parentElement.children, el) : 0;
      el.style.transitionDelay = Math.min(index % 6, 5) * 80 + "ms";
      el.classList.add("rv");
    });
    var queued = false;
    function check() {
      queued = false;
      var edge = window.innerHeight * 0.9;
      items = items.filter(function (el) {
        if (el.getBoundingClientRect().top > edge) return true;
        el.classList.add("is-in");
        var delay = parseInt(el.style.transitionDelay, 10) || 0;
        // После проявления возвращаем элементу его собственные переходы (наведение карточек).
        setTimeout(function () {
          el.classList.remove("rv");
          el.style.transitionDelay = "";
          el.classList.replace("is-in", "is-done");
        }, 1000 + delay);
        return false;
      });
      if (!items.length) {
        window.removeEventListener("scroll", queue);
        window.removeEventListener("resize", queue);
      }
    }
    function queue() {
      if (queued) return;
      queued = true;
      setTimeout(check, 50);
    }
    window.addEventListener("scroll", queue, { passive: true });
    window.addEventListener("resize", queue);
    // Шаги «Как мы работаем», видимые сразу, тоже заполняют свою шкалу.
    document.querySelectorAll(".howto__steps > li:not(.rv)").forEach(function (li) { li.classList.add("is-done"); });
  }

  // Подбор: шкала заполняется по выбранным уровням, подпись говорит, что выбрать дальше.
  function initPickerProgress(box) {
    var selects = Array.from(box.querySelectorAll("select[data-level]"));
    var state = box.querySelector("[data-pick-state]");
    var names = ["марку", "модель", "кузов", "рестайлинг"];
    if (!selects.length) return;
    function update() {
      var filled = 0;
      for (var i = 0; i < selects.length && selects[i].value; i++) filled = i + 1;
      box.style.setProperty("--p", filled / selects.length);
      if (!state) return;
      if (filled === selects.length) state.textContent = "Машина выбрана — можно смотреть детали";
            else state.textContent = "Шаг " + (filled + 1) + " из " + selects.length + " — выберите " + names[filled];
    }
    box.addEventListener("change", function () { setTimeout(update, 0); });
    update();
  }

  // «Популярные модели»: фильтр по марке. «Все бренды» — первые восемь карточек, марка — все её карточки.
  function initModels(box) {
    var buttons = Array.from(box.querySelectorAll(".models__filter button"));
    var cards = Array.from(box.querySelectorAll(".model-card"));
    var credits = Array.from(box.querySelectorAll(".models__credits [data-brand]"));
    function show(brand) {
      var shown = 0;
      cards.forEach(function (card) {
        var on = brand ? card.dataset.brand === brand : shown < 8;
        if (on) shown++;
        var was = !card.hidden;
        card.hidden = !on;
        card.classList.remove("rv", "is-in");
        if (on && !reduceMotion) {
          card.classList.remove("is-entering");
          void card.offsetWidth;  // перезапуск анимации появления
          card.style.animationDelay = Math.min(shown - 1, 7) * 45 + "ms";
          card.classList.add("is-entering");
        }
        if (!on && was) card.classList.remove("is-entering");
      });
      credits.forEach(function (c) { c.hidden = !!brand && c.dataset.brand !== brand; });
      buttons.forEach(function (b) {
        var on = b.dataset.brand === brand;
        b.classList.toggle("is-on", on);
        b.setAttribute("aria-pressed", String(on));
      });
    }
    buttons.forEach(function (b) { b.addEventListener("click", function () { show(b.dataset.brand); }); });
  }

  // Цифры витрины выбранной машины набегают от нуля.
  function countUp(el) {
    var target = parseInt(el.textContent, 10);
    if (!target || reduceMotion) return;
    var start = null, duration = 900 + Math.min(target, 50) * 12;
    el.textContent = "0";
    function step(t) {
      if (start === null) start = t;
      var k = Math.min(1, (t - start) / duration);
      el.textContent = String(Math.round(target * (1 - Math.pow(1 - k, 3))));
      if (k < 1) requestAnimationFrame(step);
    }
    requestAnimationFrame(step);
    // Если кадры не идут (фоновая вкладка), число всё равно станет верным.
    setTimeout(function () { el.textContent = String(target); }, duration + 400);
  }

  // Подсветка под курсором на стеклянных карточках (как hover-эффект visionOS).
  function initGlow() {
    if (reduceMotion || !window.matchMedia("(hover: hover)").matches) return;
    var selector = ".sections > a, .howto__steps > li, .car-stats a, .pcard, .model-card";
    document.addEventListener("pointermove", function (e) {
      var el = e.target.closest && e.target.closest(selector);
      if (!el) return;
      var r = el.getBoundingClientRect();
      el.style.setProperty("--mx", (e.clientX - r.left) + "px");
      el.style.setProperty("--my", (e.clientY - r.top) + "px");
    }, { passive: true });
  }

  document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll(".apicker").forEach(initPickerProgress);
    document.querySelectorAll("[data-models]").forEach(initModels);
    document.querySelectorAll(".car-stats b").forEach(countUp);
    document.querySelectorAll("[data-hero]").forEach(initAutoplay);
    initReveal();
    initGlow();
  });
})();

// The incomplete-selection CTA opens the same vehicle form used for changing cars.
document.querySelectorAll('a[href="#home-car-picker"]').forEach(function (link) {
  link.addEventListener('click', function () {
    var picker = document.getElementById('home-car-picker');
    if (picker) picker.open = true;
  });
});
