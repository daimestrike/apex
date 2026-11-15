// Заявка менеджеру: тип заявки меняет заголовок, подсказку и поля без перезагрузки; выбранные фото подписываются.
(function () {
  'use strict';
  var form = document.querySelector('[data-lead-form]');
  if (!form) return;
  var titles = document.querySelectorAll('[data-lf-title]');
  var lead = document.querySelector('[data-lf-lead]');
  var task = form.querySelector('[data-lf-task]');

  form.addEventListener('change', function (e) {
    // Пометка «подходит / не подходит» относится к машине из сессии — после смены машины она уже неверна.
    if (e.target.closest('.lf-car select')) {
      var compat = form.querySelector('.lf-compat');
      if (compat) compat.hidden = true;
    }
    var radio = e.target.closest('input[name="kind"]');
    if (!radio) return;
    titles.forEach(function (el) { el.textContent = radio.dataset.title; });
    if (lead) lead.textContent = radio.dataset.lead;
    if (task) task.placeholder = radio.dataset.task;
    var ask = form.querySelector('[data-lf-ask]');
    if (ask) ask.textContent = radio.dataset.ask;
    form.querySelectorAll('[data-kind-only]').forEach(function (el) { el.hidden = el.dataset.kindOnly !== radio.value; });
    document.title = document.title.replace(/^[^—]+—/, radio.dataset.title + ' —');
    // Адрес запоминает выбор: ссылку можно переслать, а артикул товара сохраняется.
    var url = new URL(location.href);
    url.searchParams.set('kind', radio.value);
    history.replaceState(null, '', url);
  });

  var files = form.querySelector('.lf-drop input[type="file"]');
  var filesLabel = form.querySelector('[data-lf-files]');
  if (files && filesLabel) {
    var empty = filesLabel.textContent;
    files.addEventListener('change', function () {
      var n = files.files.length;
      filesLabel.textContent = n ? 'Выбрано ' + n + ' фото: ' + Array.from(files.files).map(function (f) { return f.name; }).join(', ') : empty;
      files.closest('.lf-drop').classList.toggle('is-filled', n > 0);
    });
  }
})();
