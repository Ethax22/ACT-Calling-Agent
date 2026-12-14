/* Admin dashboard additions (loaded only at /admin, after the test page's own script).
   Adds: who is signed in and Sign out, and the tabs Website chats, Website calls, Leads and
   (administrators only) Audit log. Opening a conversation reuses the call-details drawer
   (openDetails in test.html). Everything a visitor wrote is put in with textContent, never as HTML. */
(async function () {
  const r = await fetch('/admin/api/me');
  if (!r.ok) { location.reload(); return; }          // the session ended: back to the sign-in page
  const me = await r.json();
  const isAdmin = me.role === 'admin';
  document.body.classList.add('role-' + me.role);
  document.title = 'Agni AI admin';
  const small = document.querySelector('.brand small'); if (small) small.textContent = 'Admin';

  /* ---- who is signed in ---- */
  const who = el('div', 'whoami');
  who.appendChild(el('span', 'who-mail', me.email));
  who.appendChild(el('span', 'pill ' + (isAdmin ? 'ok' : ''), isAdmin ? 'Administrator' : 'Staff'));
  const out = el('button', 'btn', 'Sign out');
  out.onclick = async () => { await fetch('/admin/api/logout', {method: 'POST'}); location.reload(); };
  who.appendChild(out);
  document.querySelector('header.top').appendChild(who);

  /* ---- a small form dialog (used for passwords and staff) ---- */
  function formDialog({title, note, fields, submit, onSubmit, cancellable = true}) {
    const scrim = el('div', 'dlg-scrim'), box = el('form', 'dlg-box');
    box.appendChild(el('h2', null, title));
    if (note) box.appendChild(el('p', 'dlg-note', note));
    const inputs = {};
    for (const f of fields) {
      const label = el('label', null, f.label); let input;
      if (f.options) { input = el('select'); f.options.forEach(([v, t]) => { const o = el('option', null, t); o.value = v; input.appendChild(o); }); }
      else { input = el('input'); input.type = f.type || 'text'; if (f.autocomplete) input.autocomplete = f.autocomplete; }
      input.required = f.required !== false; inputs[f.key] = input; label.appendChild(input); box.appendChild(label);
    }
    const msg = el('div', 'dlg-msg'); box.appendChild(msg);
    const row = el('div', 'dlg-row'), save = el('button', 'btn dark', submit || 'Save'); save.type = 'submit';
    if (cancellable) { const c = el('button', 'btn', 'Cancel'); c.type = 'button'; c.onclick = () => scrim.remove(); row.appendChild(c); }
    row.appendChild(save); box.appendChild(row); scrim.appendChild(box); document.body.appendChild(scrim);
    const first = Object.values(inputs)[0]; if (first) first.focus();
    box.onsubmit = async (e) => {
      e.preventDefault(); msg.textContent = ''; save.disabled = true;
      const values = Object.fromEntries(Object.entries(inputs).map(([k, i]) => [k, i.value]));
      try { await onSubmit(values); scrim.remove(); } catch (x) { msg.textContent = x.message || 'Something went wrong.'; save.disabled = false; }
    };
  }
  async function post(path, body, method = 'POST') {
    const r = await fetch(path, {method, headers: {'Content-Type': 'application/json'}, body: body ? JSON.stringify(body) : undefined});
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.detail || 'Something went wrong.');
    return d;
  }
  function changePassword(forced) {
    formDialog({
      title: forced ? 'Choose your own password' : 'Change password', cancellable: !forced, submit: 'Save password',
      note: forced ? 'An administrator set your first password. Choose one only you know (at least 10 characters).' : 'At least 10 characters.',
      fields: [{key: 'current', label: 'Current password', type: 'password', autocomplete: 'current-password'},
               {key: 'new', label: 'New password', type: 'password', autocomplete: 'new-password'},
               {key: 'again', label: 'New password again', type: 'password', autocomplete: 'new-password'}],
      onSubmit: async v => {
        if (v.new !== v.again) throw new Error('The two new passwords are different.');
        await post('/admin/api/password', {current: v.current, new: v.new}); location.reload();
      }});
  }
  if (me.has_password) {
    const pwBtn = el('button', 'btn', 'Change password'); pwBtn.onclick = () => changePassword(false);
    who.insertBefore(pwBtn, out);
  }
  if (me.must_change) changePassword(true);

  /* ---- tabs and sections ---- */
  const nav = document.querySelector('.tabs');
  const main = document.querySelector('main');
  const views = {};                                   // key -> {section, load}
  function addView(key, label, build, load) {
    const b = el('button', null, label); b.dataset.mine = key; nav.appendChild(b);
    const s = el('section'); s.id = 'view-' + key; s.hidden = true; main.appendChild(s);
    build(s); views[key] = {button: b, section: s, load};
    b.onclick = () => showView(key);
  }
  const baseShowView = window.showView;
  window.showView = function (v) {
    for (const [k, x] of Object.entries(views)) { x.section.hidden = k !== v; x.button.classList.toggle('on', k === v); }
    baseShowView(views[v] ? '__none__' : v);
    if (views[v]) { views[v].button.classList.add('on'); views[v].load(); }
  };

  const clip = (t, n) => { t = (t || '').replace(/\s+/g, ' ').trim(); return t.length > n ? t.slice(0, n - 1) + '…' : t; };
  const td = (text, cls) => el('td', cls || null, text == null || text === '' ? '—' : String(text));

  /* A card with a title, a table and a pager; load(page) fills it. */
  function listView(section, title, headers, extraTools) {
    const card = el('div', 'card'); section.appendChild(card);
    const head = el('div', 'table-head'); head.appendChild(el('h1', null, title));
    const tools = el('div', 'head-tools'); (extraTools || []).forEach(t => tools.appendChild(t));
    const refresh = el('button', 'btn', 'Refresh'); tools.appendChild(refresh); head.appendChild(tools); card.appendChild(head);
    const wrap = el('div', 'table-wrap'), table = el('table'), thead = el('thead'), tr = el('tr');
    headers.forEach(h => tr.appendChild(el('th', null, h))); thead.appendChild(tr); table.appendChild(thead);
    const body = el('tbody'); table.appendChild(body); wrap.appendChild(table); card.appendChild(wrap);
    const pager = el('div', 'pager'), range = el('span', null, '–');
    const prev = el('button', 'mini', '‹'), next = el('button', 'mini', '›');
    const nv = el('div', 'nav'); nv.append(prev, range, next); pager.appendChild(el('div')); pager.appendChild(nv); card.appendChild(pager);
    return {body, range, prev, next, refresh, cols: headers.length};
  }
  function fill(v, rows, total, page, per, build) {
    v.body.innerHTML = '';
    if (!rows.length) { const t = el('tr'), c = el('td', 'empty-row', 'Nothing here yet'); c.colSpan = v.cols; t.appendChild(c); v.body.appendChild(t); }
    rows.forEach(row => v.body.appendChild(build(row)));
    v.range.textContent = `${total ? (page - 1) * per + 1 : 0}–${Math.min(page * per, total)} of ${total}`;
    v.prev.disabled = page <= 1; v.next.disabled = page * per >= total;
  }
  function failed(v, what) { v.body.innerHTML = ''; const t = el('tr'), c = el('td', 'empty-row', `Could not load ${what}`); c.colSpan = v.cols; t.appendChild(c); v.body.appendChild(t); }

  /* ---- Website chats and Website calls ---- */
  function conversationView(key, label, kind) {
    let page = 1, v;
    const per = 20;
    const load = async () => {
      try {
        const d = await (await fetch(`/admin/api/conversations?kind=${kind}&page=${page}&per_page=${per}`)).json();
        fill(v, d.conversations, d.total, page, per, c => {
          const tr = el('tr');
          tr.appendChild(td(fmtDate(c.ended_at)));
          tr.appendChild(td(LANG[c.language] || c.language));
          tr.appendChild(td(clip(c.first_question, 90)));
          tr.appendChild(td(c.messages, 'num'));
          if (kind === 'voice') tr.appendChild(td(fmtDur(c.duration_s), 'num'));
          const act = el('td'); act.style.textAlign = 'right';
          const b = el('button', 'link', 'View'); b.onclick = () => openDetails(c.id); act.appendChild(b); tr.appendChild(act);
          return tr;
        });
      } catch (e) { failed(v, label.toLowerCase()); }
    };
    addView(key, label, s => {
      v = listView(s, kind === 'voice' ? 'Website voice calls' : 'Website typed chats',
        [kind === 'voice' ? 'Ended (IST)' : 'Last message (IST)', 'Language', 'First question', 'Messages', ...(kind === 'voice' ? ['Duration'] : []), '']);
      v.prev.onclick = () => { page--; load(); }; v.next.onclick = () => { page++; load(); }; v.refresh.onclick = load;
    }, () => { page = 1; load(); });
  }
  conversationView('web-chats', 'Website chats', 'chat');
  conversationView('web-calls', 'Website calls', 'voice');

  /* ---- Leads ---- */
  {
    let page = 1, v, q = '';
    const per = 50;
    const load = async () => {
      try {
        const d = await (await fetch(`/admin/api/leads?page=${page}&per_page=${per}&q=${encodeURIComponent(q)}`)).json();
        fill(v, d.leads, d.total, page, per, l => {
          const tr = el('tr');
          [l.ts_ist, l.name, l.phone, l.email, l.preferred_course, LANG[l.language] || l.language, l.source].forEach(x => tr.appendChild(td(x)));
          tr.appendChild(td(l.in_sheet ? 'Yes' : 'No'));
          return tr;
        });
      } catch (e) { failed(v, 'leads'); }
    };
    const search = el('input'); search.placeholder = 'Search name, phone, course'; search.className = 'search';
    search.onkeydown = e => { if (e.key === 'Enter') { q = search.value; page = 1; load(); } };
    const dl = el('a', 'btn', 'Download CSV'); dl.href = '/admin/api/leads.csv'; dl.download = 'leads.csv';
    addView('leads', 'Leads', s => {
      v = listView(s, 'Leads captured by the bot', ['Captured (IST)', 'Name', 'Phone', 'Email', 'Course', 'Language', 'From', 'In Google Sheet'], [search, dl]);
      v.prev.onclick = () => { page--; load(); }; v.next.onclick = () => { page++; load(); }; v.refresh.onclick = load;
    }, () => { page = 1; load(); });
  }

  /* ---- Staff (administrators) ---- */
  if (isAdmin) {
    let v;
    const addBtn = el('button', 'btn dark', 'Add person');
    const roles = [['staff', 'Staff (look only)'], ['admin', 'Administrator']];
    addBtn.onclick = () => formDialog({
      title: 'Add a person', submit: 'Add',
      note: 'They sign in with this email and the first password you set (at least 10 characters), then choose their own. Tell them the password yourself; it is not sent anywhere.',
      fields: [{key: 'email', label: 'Email', type: 'email', autocomplete: 'off'}, {key: 'role', label: 'Role', options: roles},
               {key: 'password', label: 'First password', type: 'text', autocomplete: 'off'}],
      onSubmit: async x => { await post('/admin/api/staff', x); load(); }});
    const load = async () => {
      try {
        const d = await (await fetch('/admin/api/staff')).json();
        fill(v, d.staff, d.staff.length, 1, 1000, p => {
          const tr = el('tr');
          tr.appendChild(td(p.email)); tr.appendChild(td(p.role === 'admin' ? 'Administrator' : 'Staff'));
          tr.appendChild(td(p.source === 'account' ? 'Email and password' : 'Google (server list)'));
          tr.appendChild(td(p.disabled ? 'Disabled' : p.locked ? 'Locked for a while' : p.must_change ? 'Must choose a password' : 'Active'));
          tr.appendChild(td(p.last_login ? fmtDate(p.last_login) : ''));
          const act = el('td'); act.style.textAlign = 'right';
          if (p.source === 'account') {
            const reset = el('button', 'link', 'Reset password');
            reset.onclick = () => formDialog({title: 'Reset password', submit: 'Reset', note: `A new first password for ${p.email}; they must change it when they next sign in.`,
              fields: [{key: 'password', label: 'New first password', type: 'text', autocomplete: 'off'}],
              onSubmit: async x => { await post(`/admin/api/staff/${encodeURIComponent(p.email)}/password`, x); load(); }});
            const dis = el('button', 'link', p.disabled ? 'Enable' : 'Disable');
            dis.onclick = async () => { try { await post(`/admin/api/staff/${encodeURIComponent(p.email)}/disabled`, {disabled: !p.disabled}); load(); } catch (x) { alert(x.message); } };
            const del = el('button', 'link', 'Delete');
            del.onclick = async () => { if (!confirm(`Delete the account for ${p.email}?`)) return; try { await post(`/admin/api/staff/${encodeURIComponent(p.email)}`, null, 'DELETE'); load(); } catch (x) { alert(x.message); } };
            act.append(reset, ' ', dis, ' ', del);
          } else act.textContent = 'Change ADMIN_ALLOWED_EMAILS on the server';
          tr.appendChild(act);
          return tr;
        });
        v.range.textContent = `${d.staff.length} ${d.staff.length === 1 ? 'person' : 'people'}`; v.prev.hidden = v.next.hidden = true;
      } catch (e) { failed(v, 'staff'); }
    };
    addView('staff', 'Staff', s => {
      v = listView(s, 'Who can sign in', ['Email', 'Role', 'Signs in with', 'Status', 'Last sign-in (IST)', ''], [addBtn]);
      v.refresh.onclick = load;
    }, load);
  }

  /* ---- Audit log (administrators) ---- */
  if (isAdmin) {
    let page = 1, v;
    const per = 50;
    const load = async () => {
      try {
        const d = await (await fetch(`/admin/api/audit?page=${page}&per_page=${per}`)).json();
        fill(v, d.entries, d.total, page, per, e => {
          const tr = el('tr');
          tr.appendChild(td(fmtDate(e.ts))); tr.appendChild(td(e.email)); tr.appendChild(td(e.action.replace(/[._]/g, ' ')));
          tr.appendChild(td(clip(e.target, 60))); tr.appendChild(td(clip(e.detail, 60))); tr.appendChild(td(e.ip));
          return tr;
        });
      } catch (e) { failed(v, 'the audit log'); }
    };
    addView('audit', 'Audit log', s => {
      v = listView(s, 'Who did what (kept 90 days)', ['When (IST)', 'Who', 'What', 'Item', 'Detail', 'Address']);
      v.prev.onclick = () => { page--; load(); }; v.next.onclick = () => { page++; load(); }; v.refresh.onclick = load;
    }, () => { page = 1; load(); });
  }
})();
