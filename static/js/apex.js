(function () {
  "use strict";

  // Примеры в первом экране меняются только по запросу пользователя.
  // Выбор примера не меняет сохранённую машину — это делает ссылка «Детали».
  function initHero(root) {
    var controls = root.querySelector("[data-hero-controls]");
    if (!controls) return;
    var buttons = Array.from(controls.querySelectorAll("button[aria-controls]"));
    var panels = Array.from(root.querySelectorAll("[data-hero-panel]"));
    var dots = root.querySelector("[data-hero-dots]");
    var dotSpans = dots ? Array.from(dots.querySelectorAll("span")) : [];
    function show(button, index) {
      var target = button.getAttribute("aria-controls");
      panels.forEach(function (panel) { panel.hidden = panel.id !== target; });
      buttons.forEach(function (item) { item.setAttribute("aria-pressed", String(item === button)); });
      dotSpans.forEach(function (dot, i) { dot.classList.toggle("on", i === index); });
    }
    if (dots) dots.hidden = false;
    buttons.forEach(function (button, index) {
      button.addEventListener("click", function () { show(button, index); });
      button.addEventListener("keydown", function (event) {
        var next;
        if (event.key === "ArrowRight") next = (index + 1) % buttons.length;
        else if (event.key === "ArrowLeft") next = (index + buttons.length - 1) % buttons.length;
        else if (event.key === "Home") next = 0;
        else if (event.key === "End") next = buttons.length - 1;
        else return;
        event.preventDefault();
        buttons[next].focus();
        show(buttons[next], next);
      });
    });
    controls.hidden = false;
  }

  function initReveal() {
    var nodes = document.querySelectorAll(".reveal");
    if (!nodes.length) return;
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
      nodes.forEach(function (el) { el.classList.add("is-visible"); });
      return;
    }
    var io = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (entry.isIntersecting) {
          entry.target.classList.add("is-visible");
          io.unobserve(entry.target);
        }
      });
    }, { threshold: 0.08, rootMargin: "0px 0px -48px 0px" });
    nodes.forEach(function (el) { io.observe(el); });
  }

  function initSpotEditor(root) {
    var field = root.closest("form").querySelector("textarea[name$='photo_spots']");
    var frame = root.querySelector(".spot-editor__frame");
    var slot = root.querySelector("[data-spot-slot]");
    var labels = JSON.parse(root.dataset.slots);
    if (!field || !frame) return;
    function read() {
      try { var v = JSON.parse(field.value || "{}"); return v && typeof v === "object" && !Array.isArray(v) ? v : {}; }
      catch (e) { return null; }
    }
    function draw() {
      frame.querySelectorAll(".spot-dot").forEach(function (d) { d.remove(); });
      var spots = read();
      root.classList.toggle("invalid", spots === null);
      Object.keys(spots || {}).forEach(function (key) {
        var xy = spots[key];
        var dot = document.createElement("span");
        dot.className = "spot-dot" + (key === slot.value ? " active" : "") + (xy[0] > 70 ? " flip" : "");
        dot.style.left = xy[0] + "%";
        dot.style.top = xy[1] + "%";
        dot.textContent = labels[key] || key;
        frame.appendChild(dot);
      });
    }
    function write(spots) {
      field.value = JSON.stringify(spots);
      draw();
    }
    frame.addEventListener("click", function (e) {
      var spots = read() || {};
      var box = frame.querySelector("img").getBoundingClientRect();
      var x = Math.round((e.clientX - box.left) / box.width * 100);
      var y = Math.round((e.clientY - box.top) / box.height * 100);
      spots[slot.value] = [Math.min(100, Math.max(0, x)), Math.min(100, Math.max(0, y))];
      write(spots);
    });
    root.querySelector("[data-spot-clear]").addEventListener("click", function () {
      var spots = read() || {};
      delete spots[slot.value];
      write(spots);
    });
    slot.addEventListener("change", draw);
    field.addEventListener("input", draw);
    draw();
  }

  // Подборщик: марка → модель → кузов → рестайлинг. При смене уровня зависимые сбрасываются.
  function initPicker(root) {
    var api = root.dataset.api;
    var levels = ["brand", "model", "body", "ver"];
    var selects = {};
    levels.forEach(function (l) { selects[l] = root.querySelector('[data-level="' + l + '"]'); });
    var imageBox = root.querySelector(".picker-image");
    var versionInput = root.querySelector("[data-version-input]");
    var submit = root.querySelector("[data-picker-submit]");
    var placeholderHTML = imageBox ? imageBox.innerHTML : "";

    function reset(fromIndex) {
      for (var i = fromIndex; i < levels.length; i++) {
        var s = selects[levels[i]];
        if (!s) continue;
        s.innerHTML = '<option value="">—</option>';
        s.disabled = true;
      }
      if (fromIndex <= 3) showImage(null);
      if (versionInput && fromIndex <= 3) versionInput.value = "";
      updateSubmit();
    }

    function updateSubmit() {
      if (!submit) return;
      var needExact = root.dataset.requireExact === "1";
      var ok = needExact ? !!(selects.ver && selects.ver.value) : !!(selects.brand && selects.brand.value);
      submit.disabled = !ok;
    }

    function showImage(item) {
      if (!imageBox) return;
      if (item && item.image) {
        imageBox.innerHTML = '<img src="' + item.image + '" alt="' + (item.caption || "") .replace(/"/g, "&quot;") + '">';
      } else if (item) {
        imageBox.innerHTML = '<div>Изображение этого кузова пока не загружено</div>';
      } else {
        imageBox.innerHTML = placeholderHTML;
      }
    }

    function load(level, parent, selected) {
      var s = selects[level];
      if (!s) return Promise.resolve();
      return fetch(api + "?level=" + level + "&parent=" + encodeURIComponent(parent))
        .then(function (r) { return r.json(); })
        .then(function (data) {
          s.innerHTML = '<option value="">Выберите</option>';
          data.items.forEach(function (it) {
            var o = document.createElement("option");
            o.value = it.id; o.textContent = it.name;
            o._item = it;
            if (String(it.id) === String(selected)) o.selected = true;
            s.appendChild(o);
          });
          s.disabled = data.items.length === 0;
          if (level === "ver" && data.items.length === 1 && !selected) {
            s.selectedIndex = 1;
            s.dispatchEvent(new Event("change"));
          }
        });
    }

    levels.forEach(function (level, idx) {
      var s = selects[level];
      if (!s) return;
      s.addEventListener("change", function () {
        reset(idx + 1);
        if (level === "ver") {
          var opt = s.options[s.selectedIndex];
          showImage(opt && opt._item ? opt._item : null);
          if (versionInput) versionInput.value = s.value;
          updateSubmit();
          return;
        }
        if (s.value && levels[idx + 1]) load(levels[idx + 1], s.value);
        updateSubmit();
      });
    });

    // Восстановление сохранённого выбора.
    var init = root.dataset;
    var chain = Promise.resolve();
    if (init.brand) {
      chain = chain.then(function () { return load("model", init.brand, init.model); });
      if (init.model) chain = chain.then(function () { return load("body", init.model, init.body); });
      if (init.body) chain = chain.then(function () { return load("ver", init.body, init.ver); });
      chain.then(function () {
        var v = selects.ver;
        if (v && v.value) {
          var opt = v.options[v.selectedIndex];
          showImage(opt && opt._item);
        }
        updateSubmit();
      });
    } else {
      reset(1);
    }
    updateSubmit();
  }

  function initGallery(root) {
    var main = root.querySelector(".main img");
    root.querySelectorAll(".thumbs button").forEach(function (btn) {
      btn.addEventListener("click", function () {
        main.src = btn.dataset.src;
        main.alt = btn.dataset.alt || "";
        root.querySelectorAll(".thumbs button").forEach(function (b) { b.classList.remove("active"); });
        btn.classList.add("active");
      });
    });
  }

  // Гараж: смена машины стрелками ← →; активная машина и раздел — в зоне видимости горизонтальных лент.
  function initGarage(root) {
    root.querySelectorAll(".filters-pills a.active, .carpick__item.active").forEach(function (a) {
      var strip = a.parentElement;
      strip.scrollLeft = Math.max(0, a.offsetLeft - (strip.clientWidth - a.offsetWidth) / 2);
    });
    document.addEventListener("keydown", function (e) {
      if (e.altKey || e.ctrlKey || e.metaKey || /INPUT|SELECT|TEXTAREA/.test(document.activeElement.tagName)) return;
      if (e.key === "ArrowLeft" && root.dataset.prev) location.href = root.dataset.prev;
      if (e.key === "ArrowRight" && root.dataset.next) location.href = root.dataset.next;
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll("[data-hero]").forEach(initHero);
    initReveal();
    document.querySelectorAll("[data-garage]").forEach(initGarage);
    // На телефоне фильтры свёрнуты, чтобы товары были видны сразу.
    if (window.innerWidth < 900) {
      document.querySelectorAll("details.mobile-filters, details[data-mobile-collapse]").forEach(function (d) { d.removeAttribute("open"); });
    }
    document.querySelectorAll("[data-picker]").forEach(initPicker);
    document.querySelectorAll("[data-gallery]").forEach(initGallery);
    document.querySelectorAll("[data-autosubmit]").forEach(function (el) {
      el.addEventListener("change", function () { el.form.requestSubmit ? el.form.requestSubmit() : el.form.submit(); });
    });
    // Пересчёт доставки при смене города или способа — без создания заказа.
    document.querySelectorAll("[data-recalc]").forEach(function (el) {
      el.addEventListener("change", function () {
        var form = el.form;
        var flag = document.createElement("input");
        flag.type = "hidden"; flag.name = "recalc"; flag.value = "1";
        form.appendChild(flag);
        form.submit();
      });
    });
    // Защита от двойного клика по кнопке отправки.
    document.querySelectorAll("form[data-once]").forEach(function (form) {
      form.addEventListener("submit", function () {
        form.querySelectorAll("button[type=submit]").forEach(function (b) {
          setTimeout(function () { b.disabled = true; }, 0);
        });
      });
    });
    // Выпадающий подборщик в hero закрывается по клику мимо и по Esc.
    document.querySelectorAll("details.car-hero__change").forEach(function (box) {
      document.addEventListener("click", function (e) { if (box.open && !box.contains(e.target)) box.open = false; });
      document.addEventListener("keydown", function (e) { if (e.key === "Escape") box.open = false; });
    });
    // CRM: строка таблицы открывает карточку; ссылки, кнопки и поля внутри строки работают как обычно.
    document.querySelectorAll("tr[data-href]").forEach(function (row) {
      row.addEventListener("click", function (e) {
        if (e.target.closest("a, button, input, select, textarea, label, summary")) return;
        if (e.metaKey || e.ctrlKey) window.open(row.dataset.href, "_blank");
        else location.href = row.dataset.href;
      });
    });
    // CRM: «/» — к поиску.
    var crmSearch = document.querySelector("[data-crm-search]");
    if (crmSearch) {
      document.addEventListener("keydown", function (e) {
        if (e.key !== "/" || /INPUT|SELECT|TEXTAREA/.test(document.activeElement.tagName)) return;
        e.preventDefault();
        crmSearch.focus();
      });
    }
    // CRM: точки зон на реальном фото кузова — выбрать зону и щёлкнуть по фото.
    document.querySelectorAll("[data-spot-editor]").forEach(initSpotEditor);
    document.querySelectorAll("[data-confirm]").forEach(function (el) {
      el.addEventListener("click", function (e) { if (!confirm(el.dataset.confirm)) e.preventDefault(); });
    });
  });
})();
