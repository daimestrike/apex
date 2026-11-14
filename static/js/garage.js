/* Motion for the vehicle presentation. Content stays usable without JavaScript. */
(function () {
  'use strict';
  var root = document.querySelector('[data-garage]');
  if (!root) return;
  var reduced = window.matchMedia('(prefers-reduced-motion: reduce)');
  var observer;
  var pending = new Set();
  var frame = 0;
  var photo = root.querySelector('.garage-photo');
  var image = photo && photo.querySelector('img');
  var progress = document.createElement('div');
  progress.className = 'garage-reading-progress';
  progress.setAttribute('aria-hidden', 'true');
  document.body.appendChild(progress);

  function reveal(el) {
    pending.delete(el);
    el.classList.remove('motion-pending');
    el.classList.add('motion-visible');
    if (observer) observer.unobserve(el);
  }
  function update() {
    frame = 0;
    var distance = document.documentElement.scrollHeight - window.innerHeight;
    progress.style.transform = 'scaleX(' + (distance > 0 ? window.scrollY / distance : 0) + ')';
    if (image && !reduced.matches) {
      var rect = photo.getBoundingClientRect();
      if (rect.bottom > 0 && rect.top < window.innerHeight) {
        var shift = Math.max(-22, Math.min(22, (window.innerHeight / 2 - rect.top - rect.height / 2) * .045));
        image.style.setProperty('--photo-shift', shift + 'px');
      }
    }
  }
  function schedule() { if (!frame) frame = requestAnimationFrame(update); }
  function finishMotion() {
    if (!reduced.matches) return;
    pending.forEach(reveal);
    if (observer) observer.disconnect();
    if (image) image.style.removeProperty('--photo-shift');
  }
  if (!reduced.matches && 'IntersectionObserver' in window) {
    observer = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) { if (entry.isIntersecting) reveal(entry.target); });
    }, { threshold: .06, rootMargin: '0px 0px -24px 0px' });
    var targets = root.querySelectorAll('.garage__identity, .garage__intro, .garage-photo, .garage-specs, .garage__shop > .garage__label, .section-title, .gpart, .garage__chapter, .garage__side > .panel, .timeline__item, .log-grid > .form');
    targets.forEach(function (el) {
      // Hash navigation must never leave content above the destination hidden.
      if (el.getBoundingClientRect().bottom < 0) return;
      el.classList.add('motion-pending');
      if (el.classList.contains('gpart')) {
        var index = Array.prototype.indexOf.call(el.parentElement.children, el);
        el.style.setProperty('--reveal-delay', (index % 2) * 90 + 'ms');
      }
      pending.add(el);
      observer.observe(el);
    });
    root.addEventListener('focusin', function (event) {
      var el = event.target.closest('.motion-pending');
      if (el) reveal(el);
    });
  }
  window.addEventListener('scroll', schedule, { passive: true });
  window.addEventListener('resize', schedule, { passive: true });
  reduced.addEventListener('change', finishMotion);
  schedule();
})();
