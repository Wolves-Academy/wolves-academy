/* Package + CliQ helpers shared by every payment form.
   - remembers which package chip was picked (window.PKG, and any input[name=sub_package])
   - [data-cliq-method][data-cliq-amount] boxes: shown only for CliQ, with the live bank fee in qirsh */
(function () {
  window.PKG = '';
  function pick(b) {
    window.PKG = b ? (b.dataset.pid || '') : '';
    document.querySelectorAll('input[name=sub_package]').forEach(function (i) { i.value = window.PKG; });
  }
  pick(document.querySelector('.bundle-opt.on'));
  // typing over the chip's price or sessions makes it a custom sale, not that package
  document.addEventListener('input', function (e) {
    var on = document.querySelector('.bundle-opt.on'), id = e.target.id;
    if (!on || !window.PKG) return;
    if (/Price$/.test(id) && e.target.value !== on.dataset.price || /Sessions$/.test(id) && e.target.value !== on.dataset.sessions) pick(null);
  });
  document.addEventListener('click', function (e) {
    var b = e.target.closest && e.target.closest('.bundle-opt');
    if (b) pick(b);
  });

  function q(box, sel) { var s = box.closest('form') || document; return s.querySelector(sel); }
  function sync(box) {
    var m = q(box, box.dataset.cliqMethod), a = q(box, box.dataset.cliqAmount), bank = box.querySelector('input');
    var fee = box.querySelector('[data-feeout]');
    var on = !!m && m.value === 'cliq';
    box.classList.toggle('hidden', !on);
    if (!on) { bank.setCustomValidity(''); return; }
    var amt = parseFloat(a && a.value) || 0, got = parseFloat(bank.value);
    if (isNaN(got)) { fee.textContent = ''; bank.setCustomValidity(''); return; }
    if (got > amt || got < 0) { fee.textContent = box.dataset.bad; bank.setCustomValidity(box.dataset.bad); return; }
    bank.setCustomValidity('');
    fee.textContent = box.dataset.feeText.replace('{n}', Math.round((amt - got) * 1000) / 10);
  }
  document.querySelectorAll('[data-cliq-method]').forEach(function (box) {
    ['input', 'change'].forEach(function (ev) {
      (box.closest('form') || document).addEventListener(ev, function () { sync(box); });
    });
    sync(box);
  });
})();
