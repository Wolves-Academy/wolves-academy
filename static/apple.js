/* Apple-style behaviour: numbers settle, bottom sheets follow the finger and are thrown away with momentum.
   Everything is a progressive enhancement and does nothing under prefers-reduced-motion. */
(function () {
  'use strict';
  var reduce = matchMedia('(prefers-reduced-motion: reduce)').matches;

  /* --- 1. headline numbers count up once (occasional, state indication; skipped for odd formats) --- */
  function countUp(el) {
    var raw = el.textContent.trim();
    if (!/^-?\d[\d,]*(\.\d+)?$/.test(raw)) return;
    var dec = (raw.split('.')[1] || '').length, to = parseFloat(raw.replace(/,/g, ''));
    if (!isFinite(to) || Math.abs(to) < 10 || Math.abs(to) > 1e7) return;
    var t0 = performance.now(), dur = 700, grouped = raw.indexOf(',') > -1;
    (function step(now) {
      var p = Math.min(1, (now - t0) / dur), e = 1 - Math.pow(1 - p, 4);   // ease-out quart
      var v = (to * e).toFixed(dec);
      el.textContent = grouped ? Number(v).toLocaleString('en-US', { minimumFractionDigits: dec, maximumFractionDigits: dec }) : v;
      if (p < 1) requestAnimationFrame(step); else el.textContent = raw;
    })(t0);
  }
  if (!reduce) {
    var seen = new WeakSet(), io = new IntersectionObserver(function (es) {
      es.forEach(function (e) { if (e.isIntersecting && !seen.has(e.target)) { seen.add(e.target); countUp(e.target); io.unobserve(e.target); } });
    }, { threshold: .4 });
    document.querySelectorAll('.big .num, .big.num, .mid.num').forEach(function (n) { if (n.children.length === 0) io.observe(n); });
  }

  /* --- 2. bottom sheets: drag the header down, 1:1 with the finger; release projects momentum --- */
  function project(v) { return (v / 1000) * 0.998 / (1 - 0.998); }   // px, from px/s (UIScrollView deceleration)
  document.addEventListener('pointerdown', function (e) {
    if (reduce || e.pointerType !== 'touch' || !e.target.closest) return;
    var hd = e.target.closest('.ovl .panel-hd'); if (!hd || e.target.closest('button,a,input,select')) return;
    var panel = hd.closest('.panel'), ovl = hd.closest('.ovl');
    if (!panel || innerWidth >= 640) return;
    var y0 = e.clientY, hist = [{ y: y0, t: e.timeStamp }], moved = false, h = panel.getBoundingClientRect().height;
    hd.setPointerCapture(e.pointerId); panel.classList.add('dragging');
    function move(ev) {
      var dy = ev.clientY - y0; moved = moved || Math.abs(dy) > 4;
      if (dy < 0) dy = -Math.min(24, Math.sqrt(-dy) * 2.2);            // rubber band upward
      panel.style.transform = 'translateY(' + dy + 'px)';
      ovl.style.opacity = String(1 - Math.min(.6, Math.max(0, dy) / h));
      hist.push({ y: ev.clientY, t: ev.timeStamp }); if (hist.length > 6) hist.shift();
    }
    function up(ev) {
      hd.removeEventListener('pointermove', move); hd.removeEventListener('pointerup', up); hd.removeEventListener('pointercancel', up);
      var a = hist[0], b = hist[hist.length - 1], v = b.t > a.t ? (b.y - a.y) / (b.t - a.t) * 1000 : 0;
      var end = (ev.clientY - y0) + project(v);
      panel.classList.remove('dragging'); ovl.style.opacity = '';
      if (moved && end > h * .4) {                                        // thrown down: continue from the finger, then close
        panel.style.transition = 'transform .28s cubic-bezier(.23,1,.32,1)'; panel.style.transform = 'translateY(' + h + 'px)';
        setTimeout(function () { ovl.classList.remove('open'); panel.style.transition = ''; panel.style.transform = ''; }, 260);
      } else { panel.style.transform = ''; }
    }
    hd.addEventListener('pointermove', move); hd.addEventListener('pointerup', up); hd.addEventListener('pointercancel', up);
  });

  /* --- 3. press feedback on the pointer-down, not on release (rows and cards) --- */
  document.addEventListener('pointerdown', function (e) {
    var t = e.target.closest && e.target.closest('a.row,button.row,.card-press'); if (!t) return;
    t.classList.add('is-down'); var off = function () { t.classList.remove('is-down'); removeEventListener('pointerup', off, true); removeEventListener('pointercancel', off, true); };
    addEventListener('pointerup', off, true); addEventListener('pointercancel', off, true);
  }, { passive: true });

  /* --- 4. opening an inline form brings it into view; its first field gets focus --- */
  document.addEventListener('toggle', function (e) {
    var d = e.target; if (!d.open || d.classList.contains('relative')) return;
    d.scrollIntoView({ block: 'nearest', behavior: reduce ? 'auto' : 'smooth' });
    var f = d.querySelector('input:not([type=hidden]),select'); if (f && innerWidth >= 640) f.focus({ preventScroll: true });
  }, true);
})();
