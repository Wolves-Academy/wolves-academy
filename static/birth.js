/* Birth date by picking: day / month / year selects that fill one hidden YYYY-MM-DD field.
   Works the same on Android Chrome, iPhone Safari and desktop (no typing, no tiny calendar). */
(function () {
  const AR = document.documentElement.lang === 'ar';
  const MONTHS = AR ? ['كانون الثاني', 'شباط', 'آذار', 'نيسان', 'أيار', 'حزيران', 'تموز', 'آب', 'أيلول', 'تشرين الأول', 'تشرين الثاني', 'كانون الأول']
                    : ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', 'October', 'November', 'December'];
  function build(box) {
    if (box.dataset.ready) return;
    box.dataset.ready = 1;
    const hid = box.querySelector('input[type=hidden]');
    const mk = (label, opts) => { const s = document.createElement('select'); s.className = 'inp num';
      s.setAttribute('aria-label', label); s.innerHTML = `<option value="">${label}</option>${opts}`; return s; };
    const y0 = new Date().getFullYear(), years = [];
    for (let y = y0 - 3; y >= y0 - 80; y--) years.push(`<option>${y}</option>`);   // kids first: 5-18 are the top of the list
    const d = mk(box.dataset.day, Array.from({ length: 31 }, (_, i) => `<option>${i + 1}</option>`).join(''));
    const m = mk(box.dataset.month, MONTHS.map((n, i) => `<option value="${i + 1}">${n}</option>`).join(''));
    const y = mk(box.dataset.year, years.join(''));
    box.append(d, m, y);
    const m0 = /^(\d{4})-(\d{2})-(\d{2})$/.exec(hid.value);
    if (m0) { if (!years.some(o => o.includes(`>${m0[1]}<`))) y.insertAdjacentHTML('beforeend', `<option>${m0[1]}</option>`);
              y.value = m0[1]; m.value = String(+m0[2]); d.value = String(+m0[3]); }
    const sync = () => {
      let v = '';
      if (d.value && m.value && y.value) {
        const dt = new Date(+y.value, +m.value - 1, +d.value);
        if (dt.getMonth() === +m.value - 1)                            // 31 Feb is not a date
          v = `${y.value}-${String(m.value).padStart(2, '0')}-${String(d.value).padStart(2, '0')}`;
      }
      // something picked but not a full valid date: stop the form instead of silently saving no date
      const bad = !v && (d.value || m.value || y.value);
      box.classList.toggle('invalid', !!bad);
      d.setCustomValidity(bad ? box.dataset.bad : '');
      if (hid.value !== v) { hid.value = v; hid.dispatchEvent(new Event('change', { bubbles: true })); }
    };
    [d, m, y].forEach(s => s.addEventListener('change', sync));
  }
  document.querySelectorAll('.birth-pick').forEach(build);
})();
