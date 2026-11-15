// Витрина: шапка (выпадающие меню, мобильное меню, поиск) на всех страницах и проявление блоков на внутренних.
(function () {
  'use strict';
  var header = document.querySelector('.storefront .header');

  if (header) {
    var drops = Array.from(header.querySelectorAll('.nav-drop'));
    var navToggle = header.querySelector('.nav-toggle');
    var searchToggle = header.querySelector('[data-search-toggle]');
    var searchPanel = document.getElementById('site-search');

    // Открыто только одно меню; клик мимо или Esc закрывает.
    drops.forEach(function (d) {
      d.addEventListener('toggle', function () {
        if (d.open) drops.forEach(function (o) { if (o !== d) o.open = false; });
      });
    });
    function closeAll() { drops.forEach(function (d) { d.open = false; }); }
    document.addEventListener('click', function (e) {
      if (!e.target.closest('.nav-drop')) closeAll();
    });
    document.addEventListener('keydown', function (e) {
      if (e.key !== 'Escape') return;
      closeAll();
      if (header.classList.contains('nav-open')) setNav(false);
    });

    function setNav(open) {
      header.classList.toggle('nav-open', open);
      if (navToggle) navToggle.setAttribute('aria-expanded', String(open));
    }
    if (navToggle) navToggle.addEventListener('click', function () { setNav(!header.classList.contains('nav-open')); });
    // Переход по якорю из меню (подбор, контакты) закрывает мобильное меню.
    header.querySelectorAll('.nav a').forEach(function (a) { a.addEventListener('click', function () { setNav(false); closeAll(); }); });

    if (searchToggle && searchPanel) {
      searchToggle.addEventListener('click', function () {
        var open = searchPanel.hidden;
        searchPanel.hidden = !open;
        searchToggle.setAttribute('aria-expanded', String(open));
        if (open) { var input = searchPanel.querySelector('input'); if (input) input.focus(); }
      });
    }

    // Подсказки под строкой поиска: товары, машины, категории. Без JS форма просто ведёт на страницу поиска.
    var sInput = searchPanel && searchPanel.querySelector('input[data-suggest-url]');
    var sBox = searchPanel && searchPanel.querySelector('.suggest');
    if (sInput && sBox && window.fetch) {
      var sTimer = null, sCtrl = null, sLast = '';
      var hideSuggest = function () { sBox.hidden = true; };
      var runSuggest = function () {
        var q = sInput.value.trim();
        if (q.length < 2) { sLast = ''; sBox.innerHTML = ''; hideSuggest(); return; }
        if (q === sLast) { sBox.hidden = !sBox.innerHTML; return; }
        if (sCtrl) sCtrl.abort();
        sCtrl = 'AbortController' in window ? new AbortController() : null;
        fetch(sInput.dataset.suggestUrl + '?q=' + encodeURIComponent(q), { signal: sCtrl && sCtrl.signal, credentials: 'same-origin' })
          .then(function (r) { return r.ok ? r.text() : ''; })
          .then(function (html) {
            if (sInput.value.trim() !== q) return;
            sLast = q;
            sBox.innerHTML = html;
            sBox.hidden = !html.trim();
          })
          .catch(function () {});
      };
      sInput.addEventListener('input', function () { clearTimeout(sTimer); sTimer = setTimeout(runSuggest, 220); });
      sInput.addEventListener('focus', function () { if (sBox.innerHTML.trim() && sInput.value.trim() === sLast) sBox.hidden = false; });
      // Стрелки ходят по подсказкам, Esc закрывает их.
      searchPanel.addEventListener('keydown', function (e) {
        if (e.key === 'Escape' && !sBox.hidden) { e.stopPropagation(); hideSuggest(); sInput.focus(); return; }
        if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
        var items = Array.from(sBox.querySelectorAll('a.sg-item'));
        if (sBox.hidden || !items.length) return;
        e.preventDefault();
        var i = items.indexOf(document.activeElement);
        if (e.key === 'ArrowDown') (items[i + 1] || items[0]).focus();
        else if (i <= 0) sInput.focus();
        else items[i - 1].focus();
      });
      document.addEventListener('click', function (e) { if (!e.target.closest('.search-form')) hideSuggest(); });
    }

    var scrolled = false;
    function onScroll() {
      var next = window.scrollY > 8;
      if (next !== scrolled) { scrolled = next; header.classList.toggle('is-scrolled', scrolled); }
    }
    window.addEventListener('scroll', onScroll, { passive: true });
    onScroll();
  }

  if (document.body.classList.contains('garage-page') || document.body.classList.contains('home-page') || window.matchMedia('(prefers-reduced-motion: reduce)').matches || !('IntersectionObserver' in window)) return;
  var observer = new IntersectionObserver(function (entries) {
    entries.forEach(function (entry) {
      if (!entry.isIntersecting) return;
      // Анимируется только оформление; поля, уведомления и кнопки покупки остаются на месте.
      entry.target.classList.add('site-reveal');
      observer.unobserve(entry.target);
    });
  }, { threshold: .08 });
  document.querySelectorAll('main h1, main .page-lead, main .pcard, main .section-title, main .gallery, main .grid > .card:not(:has(form)), .footer .cols > div').forEach(function (el) { observer.observe(el); });
})();

/* Кабинет на телефоне: вкладки прокручиваются лентой — показываем активную, а не первую. */
(function () {
  var tabs = document.querySelector(".g-head .tabs");
  var active = tabs && tabs.querySelector("a.active");
  if (!active || tabs.scrollWidth <= tabs.clientWidth) return;
  var shift = active.getBoundingClientRect().left - tabs.getBoundingClientRect().left;
  tabs.scrollLeft += shift - (tabs.clientWidth - active.offsetWidth) / 2;
})();
