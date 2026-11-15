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
