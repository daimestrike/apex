(function () {
 'use strict';
 if (document.body.classList.contains('garage-page') || document.body.classList.contains('home-page') || window.matchMedia('(prefers-reduced-motion: reduce)').matches || !('IntersectionObserver' in window)) return;
 var observer = new IntersectionObserver(function (entries) {
  entries.forEach(function (entry) {
   if (!entry.isIntersecting) return;
   // Animate only passive presentation; fields, notices and purchase actions stay still.
   entry.target.classList.add('site-reveal');
   observer.unobserve(entry.target);
  });
 }, { threshold:.08 });
 document.querySelectorAll('main h1, main .page-lead, main .pcard, main .section-title, main .gallery, main .grid > .card:not(:has(form)), .footer .cols > div').forEach(function (el) { observer.observe(el); });
})();
