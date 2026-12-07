// «Подбор по авто»: шаги и поиск без перезагрузки. Без JS страница работает обычными ссылками и формой.
(function () {
  'use strict';
  var root = document.querySelector('[data-carpick]');
  if (!root || !window.fetch || !window.DOMParser || !window.history.pushState) return;
  var form = document.querySelector('[data-cp-search]');
  var input = form && form.querySelector('input[name="q"]');
  var controller = null;
  var timer = null;

  function searchUrl(q) {
    var url = new URL(form.action, location.href);
    // Скрытые поля формы (раздел, куда вести после выбора) сохраняются и в поиске.
    form.querySelectorAll('input[type="hidden"]').forEach(function (h) { url.searchParams.set(h.name, h.value); });
    if (q) url.searchParams.set('q', q);
    return url.href;
  }

  function load(url, mode) {
    if (controller) controller.abort();
    controller = 'AbortController' in window ? new AbortController() : null;
    root.setAttribute('aria-busy', 'true');
    fetch(url, { signal: controller && controller.signal, headers: { 'X-Requested-With': 'fetch' }, credentials: 'same-origin' })
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.text(); })
      .then(function (html) {
        var doc = new DOMParser().parseFromString(html, 'text/html');
        var next = doc.querySelector('[data-carpick]');
        if (!next) throw new Error('no content');
        root.innerHTML = next.innerHTML;
        root.removeAttribute('aria-busy');
        root.classList.remove('is-swapped');
        void root.offsetWidth;
        root.classList.add('is-swapped');
        document.title = doc.title;
        // «Часто подбирают» нужен только на первом шаге.
        var popular = document.querySelector('.cp-popular');
        var nextPopular = doc.querySelector('.cp-popular');
        if (popular && !nextPopular) popular.hidden = true;
        else if (popular && nextPopular) popular.hidden = false;
        else if (!popular && nextPopular) root.insertAdjacentElement('afterend', document.importNode(nextPopular, true));
        if (mode === 'push') history.pushState({ cp: 1 }, '', url);
        if (mode === 'replace') history.replaceState({ cp: 1 }, '', url);
        if (mode === 'push' && root.getBoundingClientRect().top < 0) root.scrollIntoView({ block: 'start' });
      })
      .catch(function (err) {
        if (err && err.name === 'AbortError') return;
        location.href = url;
      });
  }

  root.addEventListener('click', function (e) {
    var a = e.target.closest('a[data-cp-nav]');
    if (!a || e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    e.preventDefault();
    if (input) input.value = '';
    load(a.href, 'push');
  });

  if (form && input) {
    form.addEventListener('submit', function (e) {
      e.preventDefault();
      clearTimeout(timer);
      load(searchUrl(input.value.trim()), 'push');
    });
    // Поиск по мере ввода: адрес обновляется без новых записей в истории.
    input.addEventListener('input', function () {
      clearTimeout(timer);
      var q = input.value.trim();
      // Первая буква запроса — новая запись (кнопка «Назад» вернёт к шагам), дальше — замена.
      // Одна буква ещё не запрос: шаги остаются как были, а начатый поиск сбрасывается.
      var searching = new URL(location.href).searchParams.has('q');
      if (q.length < 2 && !searching) return;
      timer = setTimeout(function () { load(searchUrl(q.length > 1 ? q : ''), searching ? 'replace' : 'push'); }, 280);
    });
  }

  window.addEventListener('popstate', function () {
    if (input) input.value = new URL(location.href).searchParams.get('q') || '';
    load(location.href, null);
  });
})();
