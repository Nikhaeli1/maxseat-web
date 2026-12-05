/* Shared by the account pages: admin Users & accounts, LTFRB Enforcers, co-op Drivers.
   1. The list: pick a group with the round filter buttons, see its accounts as rows, search inside it. Click a row to open it.
   2. The slide-in "create" panel: Auto / Type it for username and password, login texted on create.

   Each page sets window.ACC before calling ubStart():
     ACC.defaultKey      group to show first, e.g. 'all' or 'ltfrb'
     ACC.endpoint        where to POST the new account, e.g. '/api/ltfrb/enforcers'
     ACC.idRole()        which ID series to show on Auto, e.g. 'enforcer'
     ACC.emailRequired() true when the email box must be filled in
     ACC.collect()       { fields: {...} } extra fields for the payload, or { error: '...' }
     ACC.doneTitle()     title on the success screen, e.g. 'Enforcer added'
     ACC.doneExtra(data) optional extra HTML on the success screen
     ACC.finishKey()     group to open after "Done"
     ACC.onOpen()        optional, runs when the panel opens */

window.ACC = window.ACC || {};

function accEl(id) { return document.getElementById(id); }
function accVal(id) { var el = accEl(id); return el ? el.value.trim() : ''; }


/* ═══════════ 1. The list ═══════════ */
var ubKey = null;

function ubBtn(key) { return document.querySelector('.ub-role[data-key="' + key + '"]'); }
function ubCards() { return Array.prototype.slice.call(document.querySelectorAll('#ub-grid .ub-card')); }
function ubIn(card, key) { return (' ' + (card.dataset.groups || '') + ' ').indexOf(' ' + key + ' ') >= 0; }

/* Count the cards in each group (runs on load and after a card is removed). */
function ubCounts() {
  var cards = ubCards();
  document.querySelectorAll('.ub-role').forEach(function (b) {
    b.querySelector('.ub-count').textContent = cards.filter(function (c) { return ubIn(c, b.dataset.key); }).length;
  });
  ubSummary();
}

/* The green strip: total accounts, a short note, and the group being shown. */
function ubSummary() {
  var s = accEl('ub-sum');
  if (!s) return;
  var cards = ubCards(), n = cards.length, nk = s.dataset.noteKey;
  accEl('ub-sum-big').textContent = n + ' ' + (n === 1 ? s.dataset.one : s.dataset.many);
  accEl('ub-sum-note').textContent = nk
    ? cards.filter(function (c) { return ubIn(c, nk); }).length + ' ' + s.dataset.note
    : s.dataset.note;
  var btn = ubKey && ubBtn(ubKey);
  accEl('ub-sum-chip').textContent = btn ? btn.dataset.label + ' · ' + btn.querySelector('.ub-count').textContent : '';
}

function ubPick(key, quiet) {
  if (!ubBtn(key)) key = ACC.defaultKey || document.querySelector('.ub-role').dataset.key;
  ubKey = key;
  document.querySelectorAll('.ub-role').forEach(function (b) {
    var on = b.dataset.key === key;
    b.classList.toggle('on', on);
    b.setAttribute('aria-pressed', on ? 'true' : 'false');
    var row = b.parentElement;
    if (on && row.scrollWidth > row.clientWidth) row.scrollTo({left: b.offsetLeft - 8, behavior: quiet ? 'auto' : 'smooth'});
  });
  var btn = ubBtn(key);
  accEl('ub-sub').textContent = btn.dataset.sub || '';
  accEl('ub-search').placeholder = btn.dataset.hint || 'Search';
  ubSummary();
  ubFilter(accEl('ub-search').value, !quiet);
  /* switching groups opens the first account, the rest stay closed */
  var first = ubCards().filter(function (c) { return !c.hidden; })[0];
  ubCards().forEach(function (c) { ubSetOpen(c, c === first); });
  if (history.replaceState) history.replaceState(null, '', '#' + key);
}

/* Click a row to open its details; one row is open at a time. */
function ubSetOpen(row, on) {
  row.classList.toggle('open', on);
  var head = row.querySelector('.ub-row-head'), body = row.querySelector('.ub-row-body');
  if (head) head.setAttribute('aria-expanded', on ? 'true' : 'false');
  if (body) body.inert = !on;
}
function ubToggle(head) {
  var row = head.closest('.ub-card'), on = !row.classList.contains('open');
  if (on) ubCards().forEach(function (c) { if (c !== row && c.classList.contains('open')) ubSetOpen(c, false); });
  ubSetOpen(row, on);
}

function ubFilter(q, animate) {
  q = (q || '').trim().toLowerCase();
  var grid = accEl('ub-grid'), btn = ubBtn(ubKey), inGroup = 0, shown = 0;
  ubCards().forEach(function (c) {
    var mine = ubIn(c, ubKey);
    if (mine) inGroup++;
    var hit = mine && (!q || (c.dataset.search || '').indexOf(q) >= 0);
    c.hidden = !hit;
    c.classList.toggle('ub-first', hit && shown === 0);       // no line above the first row
    if (hit) { c.style.setProperty('--i', Math.min(shown, 12)); shown++; }
  });
  var empty = grid.querySelector('.ub-empty');
  empty.hidden = shown > 0;
  empty.querySelector('[data-empty-text]').textContent = inGroup
    ? 'No ' + btn.dataset.label.toLowerCase() + ' match "' + q + '".'
    : (btn.dataset.empty || 'Nothing here yet.');
  if (animate) { grid.classList.remove('ub-in'); void grid.offsetWidth; grid.classList.add('ub-in'); }
}

/* Fade a row out after its account is removed, then update the counts. */
function ubRemoveCard(username) {
  var card = document.querySelector('.ub-card[data-username="' + CSS.escape(username) + '"]');
  if (!card) return;
  card.style.transition = 'opacity .25s ease, transform .25s ease';
  card.style.opacity = '0'; card.style.transform = 'scale(.96)';
  setTimeout(function () { card.remove(); ubCounts(); ubFilter(accEl('ub-search').value); }, 260);
}

function ubStart() {
  /* The page area has a transform from its fade-in, which would trap a fixed panel inside it.
     Moving the panels to <body> lets them cover the whole screen. */
  document.querySelectorAll('.cd').forEach(function (p) { document.body.appendChild(p); });
  ubCounts();
  ubPick((location.hash || '').replace('#', '') || ACC.defaultKey, true);
}


/* ═══════════ 2. Slide-in panels ═══════════ */
var cd = { role: '', id: '', idOwn: false, pwOwn: false, pw: '', busy: false, lastFocus: null, open: null, data: null };

function cdLockScroll(on) {
  var page = document.querySelector('.main-content');
  document.body.style.overflow = on ? 'hidden' : '';
  if (page) page.style.overflowY = on ? 'hidden' : '';
}

/* Open or close any panel (.cd). The create panel and the edit panel both use this. */
function cdPanel(el, on, focusId) {
  if (on) {
    cd.lastFocus = document.activeElement;
    cd.open = el;
    el.classList.add('open');
    el.setAttribute('aria-hidden', 'false');
    cdLockScroll(true);
    if (focusId) setTimeout(function () { var f = accEl(focusId); if (f) f.focus({preventScroll: true}); }, 380);
  } else {
    el.classList.remove('open');
    el.setAttribute('aria-hidden', 'true');
    cd.open = null;
    cdLockScroll(false);
    if (cd.lastFocus && cd.lastFocus.focus) cd.lastFocus.focus({preventScroll: true});
  }
}

document.addEventListener('keydown', function (e) {
  if (e.key === 'Escape' && cd.open && !cd.busy) cdPanel(cd.open, false);
});
document.addEventListener('click', function (e) {
  if (e.target.classList && e.target.classList.contains('cd-overlay') && !cd.busy) cdPanel(e.target.parentElement, false);
});
/* a warning goes away once they start fixing it */
document.addEventListener('input', function (e) {
  var panel = e.target.closest && e.target.closest('.cd');
  var box = panel && panel.querySelector('.cd-error');
  if (box && !box.hidden) cdError('', box);
});

/* Random first password. */
function makePassword() {
  var abc = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghjkmnpqrstuvwxyz23456789';
  var out = '', buf = new Uint32Array(10);
  crypto.getRandomValues(buf);
  for (var i = 0; i < buf.length; i++) out += abc[buf[i] % abc.length];
  return out;
}

function cdError(msg, box) {
  box = box || accEl('cd-error');
  box.querySelector('.cd-error-text').textContent = msg || '';
  box.hidden = !msg;
  if (msg) { box.classList.remove('shake'); void box.offsetWidth; box.classList.add('shake'); box.scrollIntoView({behavior: 'smooth', block: 'nearest'}); }
}

function cdBusy(on, btn, busyText, idleText) {
  cd.busy = on;
  btn.disabled = on;
  btn.classList.toggle('busy', on);
  btn.querySelector('.cd-go-text').textContent = on ? busyText : idleText;
}

/* The next free ID number, shown while the username is on Auto. */
async function cdFetchId() {
  var role = ACC.idRole();
  if (!cd.idOwn) accEl('cd-id').value = '…';
  try {
    var res = await fetch('/api/next_id?role=' + encodeURIComponent(role), {cache: 'no-store'});
    var d = await res.json();
    if (ACC.idRole() !== role) return;
    cd.id = d.next_id || '';
  } catch (e) { cd.id = ''; }
  if (!cd.idOwn) accEl('cd-id').value = cd.id || '';
}

/* Username and password: "auto" fills them in, "type" lets the person type their own. */
var CD_NOTES = {
  id: { auto: 'We use the next free ID number. They sign in with this.',
        type: 'Use 3 to 40 letters or numbers. No spaces. They sign in with this.' },
  pw: { auto: 'Made for you. They can change it in Settings.',
        type: 'At least 6 characters. They can change it in Settings.' }
};
function cdMode(which, mode, quiet) {
  var own = mode === 'type';
  var sw = accEl('cd-' + which + '-mode'), input = accEl('cd-' + which), wrap = accEl('cd-' + which + '-wrap');
  if (!quiet && sw.dataset.mode === mode) return;
  sw.dataset.mode = mode;
  sw.querySelectorAll('button').forEach(function (b) { b.setAttribute('aria-pressed', b.dataset.m === mode ? 'true' : 'false'); });
  wrap.classList.toggle('own', own);
  input.readOnly = !own;
  accEl('cd-' + which + '-note').textContent = CD_NOTES[which][mode];
  if (which === 'id') {
    cd.idOwn = own;
    input.value = own ? '' : (cd.id || '…');
    input.placeholder = own ? 'e.g. ' + (cd.id || '2031005') : '';
  } else {
    cd.pwOwn = own;
    accEl('cd-pw-new').hidden = own;
    input.placeholder = own ? 'Type their password' : '';
    input.value = own ? '' : (cd.pw || (cd.pw = makePassword()));
  }
  if (!quiet) {
    input.classList.remove('cd-flash'); void input.offsetWidth; input.classList.add('cd-flash');
    if (own) input.focus();
  }
}

function cdNewPw() {
  cd.pw = makePassword();
  if (!cd.pwOwn) {
    var input = accEl('cd-pw');
    input.value = cd.pw;
    input.animate && input.animate([{opacity: .2}, {opacity: 1}], {duration: 260, easing: 'ease-out'});
  }
}

/* keepModes: "Create another" keeps Auto / Type it as they were left */
function cdReset(keepModes) {
  accEl('cd-form').querySelectorAll('input:not([data-keep]), select').forEach(function (el) {
    if (el.id !== 'cd-id' && el.id !== 'cd-pw') el.value = '';
  });
  cd.pw = makePassword();
  cdMode('id', keepModes && cd.idOwn ? 'type' : 'auto', true);
  cdMode('pw', keepModes && cd.pwOwn ? 'type' : 'auto', true);
  cdError('');
}

function cdShowView(id, instant) {
  var views = ['cd-form', 'cd-ok'];
  var current = views.filter(function (v) { return !accEl(v).hidden; })[0];
  var next = accEl(id);
  if (instant || !current || current === id) {
    views.forEach(function (v) { accEl(v).hidden = v !== id; accEl(v).classList.remove('leaving', 'entering'); });
    return;
  }
  var cur = accEl(current);
  cur.classList.add('leaving');
  setTimeout(function () {
    cur.hidden = true; cur.classList.remove('leaving');
    next.hidden = false; next.classList.remove('entering'); void next.offsetWidth; next.classList.add('entering');
  }, 230);
}

function cdOpen() {
  cdShowView('cd-form', true);
  cdReset();
  if (ACC.onOpen) ACC.onOpen();
  cdFetchId();
  cdPanel(accEl('cd'), true, 'cd-first');
}
function cdClose() { if (!cd.busy) cdPanel(accEl('cd'), false); }

async function cdSubmit() {
  if (cd.busy) return;
  var id = cd.idOwn ? accVal('cd-id') : '';
  if (cd.idOwn && !id) { cdError('Type a username, or switch it to Auto.'); return; }
  if (cd.idOwn && !/^[A-Za-z0-9._@-]{3,40}$/.test(id)) { cdError('Username: use 3 to 40 letters, numbers, dot, dash, underscore or @. No spaces.'); return; }
  /* ACC.selfSetup: the person types their own name, number and email later (enforcers, on the app) */
  var selfSetup = !!(ACC.selfSetup && ACC.selfSetup());
  var first = accVal('cd-first'), last = accVal('cd-last');
  if (!selfSetup && (!first || !last)) { cdError('First name and last name are both required.'); return; }
  if (selfSetup && !first !== !last) { cdError('Type both the first and last name, or leave both empty.'); return; }
  var mobile = accVal('cd-mobile'), email = accVal('cd-email');
  if (!mobile && !selfSetup) { cdError('Mobile number is required. We text the login details to it.'); return; }
  if (!email && !selfSetup && ACC.emailRequired && ACC.emailRequired()) { cdError('Email is required for this account.'); return; }
  var pw = cd.pwOwn ? accEl('cd-pw').value : (cd.pw || makePassword());
  if (cd.pwOwn && !pw) { cdError('Type a password, or switch it to Auto.'); return; }
  if (pw.length < 6) { cdError('Password: use at least 6 characters.'); return; }
  var extra = ACC.collect ? ACC.collect() : {};
  if (extra.error) { cdError(extra.error); return; }

  /* An empty username means "give them the next free ID number" (the server picks it). */
  var payload = { username: id, first_name: first, last_name: last, full_name: (first + ' ' + last).trim(),
                  password: pw, mobile: mobile, email: email };
  Object.keys(extra.fields || {}).forEach(function (k) { payload[k] = extra.fields[k]; });

  var go = accEl('cd-go'), idle = go.dataset.idle;
  cdError(''); cdBusy(true, go, 'Creating…', idle);
  var data = {};
  try {
    var res = await fetch(ACC.endpoint, { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload) });
    data = await res.json();
  } catch (e) { data = { error: 'No connection. Please try again.' }; }
  cdBusy(false, go, '', idle);
  if (!data.success) { cdError(data.error || 'Could not create the account. Please try again.'); return; }

  cd.data = data;
  accEl('cd-ok-title').textContent = ACC.doneTitle();
  accEl('cd-ok-id').textContent = data.username || id;
  accEl('cd-ok-pw').textContent = pw;
  accEl('cd-ok-sent').innerHTML = ACC.doneSent ? ACC.doneSent(data, pw)
    : loginSentLines(data.notifications) + (ACC.doneExtra ? ACC.doneExtra(data) : '');
  if (ACC.doneLabels) { var dl = ACC.doneLabels(); accEl('cd-ok-id-label').textContent = dl[0]; accEl('cd-ok-pw-label').textContent = dl[1]; }
  cdShowView('cd-ok');
}

function cdAgain() {
  cdShowView('cd-form');
  setTimeout(function () { cdReset(true); cdFetchId(); accEl(cd.idOwn ? 'cd-id' : 'cd-first').focus({preventScroll: true}); }, 240);
}

function cdFinish() {
  var key = ACC.finishKey ? ACC.finishKey() : ubKey;
  cdClose();
  setTimeout(function () { location.hash = key; location.reload(); }, 320);
}
