/* LTFRB: send a dispatch order to field officers, or cancel one.
   Used on Dispatch orders and Active violations. The page sets window.MS_OFFICERS to the
   enforcer accounts: [{username, name, agency, shift}], on duty first. */
(function () {
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c];
    });
  }

  window.sendOfficer = async function (puvId, plate, why) {
    var officers = window.MS_OFFICERS || [];
    var opts = '<option value="">Any field officer on duty</option>' + officers.map(function (o) {
      return '<option value="' + esc(o.username) + '">' + esc(o.name) + (o.agency ? ' · ' + esc(o.agency) : '') + ' (' + esc(o.shift) + ')</option>';
    }).join('');
    var r = await Swal.fire({
      title: 'Send an officer to ' + plate + '?',
      html: '<div style="text-align:left;font-size:14px;">'
          + (why ? '<p style="margin:0 0 14px;color:var(--text-muted);">' + esc(why) + '</p>' : '')
          + '<label for="dp-officer" style="font-weight:700;font-size:13px;">Send to</label>'
          + '<select id="dp-officer" class="swal2-select" style="display:block;width:100%;margin:6px 0 16px;">' + opts + '</select>'
          + '<label for="dp-note" style="font-weight:700;font-size:13px;">Note for the officer <span style="font-weight:500;color:var(--text-muted);">(optional)</span></label>'
          + '<textarea id="dp-note" class="swal2-textarea" maxlength="300" style="display:block;width:100%;margin:6px 0 0;"></textarea>'
          + '</div>',
      showCancelButton: true, confirmButtonText: 'Send order', confirmButtonColor: '#2F6F5A', focusConfirm: false,
      preConfirm: function () {
        return { officer: document.getElementById('dp-officer').value, note: document.getElementById('dp-note').value };
      }
    });
    if (!r.isConfirmed) return;
    showLoader('Sending...');
    var res = await fetch('/api/ltfrb/dispatch', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ puv_id: puvId, officer: r.value.officer, note: r.value.note })
    });
    var d = await res.json().catch(function () { return {}; });
    hideLoader();
    if (!d.success) { popAlert('Not sent', d.error || 'Please try again.', 'error'); return; }
    await Swal.fire({ icon: 'success', title: 'Order sent',
                      text: 'Sent to ' + d.officer_name + '. The driver\'s screen shows a dispatch notice until an officer files the interception.',
                      confirmButtonColor: '#2F6F5A' });
    location.reload();
  };

  window.cancelOrder = async function (orderId, plate) {
    var r = await Swal.fire({
      title: 'Cancel the order for ' + plate + '?', text: 'Officers stop seeing it as an LTFRB order, and the driver\'s notice goes away.',
      icon: 'warning', showCancelButton: true, confirmButtonText: 'Yes, cancel it', cancelButtonText: 'Keep it', confirmButtonColor: '#2F6F5A'
    });
    if (!r.isConfirmed) return;
    showLoader('Cancelling...');
    var res = await fetch('/api/ltfrb/dispatch/' + encodeURIComponent(orderId) + '/cancel', { method: 'POST' });
    var d = await res.json().catch(function () { return {}; });
    hideLoader();
    if (!d.success) { popAlert('Not cancelled', d.error || 'Please try again.', 'error'); return; }
    location.reload();
  };
})();
