/* Pharmacy Counter frontend script (CSP-safe external JS; all API calls via ClinicAuth.authFetch). */
(function () {
  'use strict';

  const API = '';
  const escapeHtml = window.ClinicAuth.escapeHtml;

  let prevCount = null;
  let cdVal = 15;
  let cdTimer = null;
  let allInventory = [];

  function showErr(id, m) {
    const e = document.getElementById(id);
    e.textContent = m;
    e.classList.add('show');
  }
  function hideErr(id) { document.getElementById(id).classList.remove('show'); }
  function showLoad(id) { document.getElementById(id).classList.add('show'); }
  function hideLoad(id) { document.getElementById(id).classList.remove('show'); }

  /* ── Queue ── */
  async function loadQueue(manual) {
    if (manual) document.getElementById('btn-ref').disabled = true;
    hideErr('q-err');
    showLoad('q-load');
    try {
      const res = await window.ClinicAuth.authFetch(`${API}/pharmacy/pending`);
      if (!res.ok) {
        let d = `Error ${res.status}`;
        try { d = (await res.json()).detail || d; } catch (_err) { /* ignore */ }
        showErr('q-err', `❌ ${d}`);
        return;
      }
      const data = await res.json();
      const list = data.pending || [];

      if (prevCount !== null && list.length > prevCount) {
        const n = list.length - prevCount;
        toast(`💊 ${n} new prescription${n > 1 ? 's' : ''} from doctor`);
      }
      prevCount = list.length;

      const el = document.getElementById('queue');
      if (list.length === 0) {
        el.innerHTML = '<div class="empty">No pending prescriptions right now.</div>';
        return;
      }

      el.innerHTML = list.map((rx) => {
        const itemsSummary = Array.isArray(rx.items) && rx.items.length > 1
          ? rx.items.map((it) => `${it.medicine_name} (${it.dosage})`).join(', ')
          : rx.medicine_name;
        return `
        <div class="rx-card" id="rx-${escapeHtml(rx.prescription_id)}">
          <div class="rx-info">
            <div class="rx-id">${escapeHtml(rx.prescription_id)}</div>
            <div class="rx-pt">👤 ${escapeHtml(rx.patient_id)}</div>
            <div class="rx-med">${escapeHtml(itemsSummary)}</div>
            <div class="rx-dose">${escapeHtml(rx.dosage)}</div>
            <div class="rx-time">${escapeHtml(new Date(rx.created_at).toLocaleTimeString())}</div>
          </div>
          <button class="btn-dispense" data-rx-id="${escapeHtml(rx.prescription_id)}" id="db-${escapeHtml(rx.prescription_id)}">Dispense</button>
        </div>`;
      }).join('');
      el.querySelectorAll('.btn-dispense').forEach((btn) => {
        btn.addEventListener('click', () => dispense(btn.getAttribute('data-rx-id')));
      });
    } catch (e) {
      showErr('q-err', `❌ ${e.message}`);
    } finally {
      hideLoad('q-load');
      if (manual) document.getElementById('btn-ref').disabled = false;
    }
  }

  /* ── Dispense ── */
  async function dispense(rxId) {
    const btn = document.getElementById(`db-${rxId}`);
    const item = document.getElementById(`rx-${rxId}`);
    if (btn) btn.disabled = true;
    if (item) item.classList.add('processing');

    hideErr('d-err');
    showLoad('d-load');
    document.getElementById('d-result').textContent = '';

    try {
      const res = await window.ClinicAuth.authFetch(`${API}/pharmacy/dispense`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'Idempotency-Key': `dispense:${rxId}`,
        },
        body: JSON.stringify({ prescription_id: rxId }),
      });
      if (!res.ok) {
        let d = `Error ${res.status}`;
        try { d = (await res.json()).detail || d; } catch (_err) { /* ignore */ }
        showErr('d-err', `❌ ${d}`);
        if (item) item.classList.remove('processing');
        if (btn) btn.disabled = false;
        return;
      }
      const d = await res.json();
      const dispensedLabel = Array.isArray(d.dispensed_items) && d.dispensed_items.length > 1
        ? d.dispensed_items.map((it) => it.medicine_name).join(' + ')
        : d.dispensed_medicine;

      let html = `
        <div class="field"><div class="field-lbl">Patient</div><div class="field-val">${escapeHtml(d.patient_id)}</div></div>
        <div class="field"><div class="field-lbl">Dispensed Medicine</div><div class="field-val big">${escapeHtml(dispensedLabel)}</div></div>
        <div class="field"><div class="field-lbl">Dosage</div><div class="field-val">${escapeHtml(d.dosage)}</div></div>`;

      if (d.stock_warning) {
        html += `<div class="alert alert-red">⚠️ ${escapeHtml(d.stock_warning)}</div>`;
        loadInv();
      }
      if (d.patient_context) {
        html += `<div class="field"><div class="field-lbl">Patient Memory</div><div class="mem-box">${escapeHtml(d.patient_context)}</div></div>`;
      }

      document.getElementById('d-result').innerHTML = html;

      if (item) {
        item.style.transition = 'opacity .4s';
        item.style.opacity = '0';
        setTimeout(() => loadQueue(false), 500);
      }
      loadInv();
    } catch (e) {
      showErr('d-err', `❌ ${e.message}`);
      if (item) item.classList.remove('processing');
      if (btn) btn.disabled = false;
    } finally {
      hideLoad('d-load');
    }
  }

  /* ── Inventory ── */
  async function loadInv() {
    hideErr('i-err');
    showLoad('i-load');
    document.getElementById('inv-search').value = '';
    try {
      const res = await window.ClinicAuth.authFetch(`${API}/inventory`);
      if (!res.ok) {
        let d = `Error ${res.status}`;
        try { d = (await res.json()).detail || d; } catch (_err) { /* ignore */ }
        showErr('i-err', `❌ ${d}`);
        return;
      }
      const data = await res.json();
      allInventory = (data.inventory || []).sort((a, b) => {
        const aL = a.quantity <= a.reorder_threshold;
        const bL = b.quantity <= b.reorder_threshold;
        return aL === bL ? a.medicine_name.localeCompare(b.medicine_name) : (aL ? -1 : 1);
      });
      document.getElementById('inv-count').textContent = `— ${allInventory.length} items`;
      renderInv(allInventory);
    } catch (e) {
      showErr('i-err', `❌ ${e.message}`);
    } finally {
      hideLoad('i-load');
    }
  }

  function filterInv() {
    const q = document.getElementById('inv-search').value.trim().toLowerCase();
    const filtered = q ? allInventory.filter((m) => m.medicine_name.toLowerCase().includes(q)) : allInventory;
    renderInv(filtered);
  }

  function renderInv(items) {
    if (items.length === 0) {
      document.getElementById('inv').innerHTML = '<div class="empty" style="padding:20px 0;">No medicines match your search.</div>';
      return;
    }
    document.getElementById('inv').innerHTML = `
      <table>
        <thead><tr><th>Medicine</th><th>Qty</th><th>Status</th></tr></thead>
        <tbody>${items.map((m) => {
          const low = m.quantity <= m.reorder_threshold;
          return `<tr class="${low ? 'low' : ''}">
            <td>${escapeHtml(m.medicine_name)}</td>
            <td class="${low ? 'qty-low' : 'qty-ok'}">${escapeHtml(m.quantity)}</td>
            <td><span class="badge ${low ? 'badge-low' : 'badge-ok'}">${low ? '⚠️ Low' : '✅ OK'}</span></td>
          </tr>`;
        }).join('')}</tbody>
      </table>`;
  }

  /* ── Toast & Countdown ── */
  function toast(msg) {
    const t = document.getElementById('_toast');
    t.textContent = msg;
    t.style.opacity = '1';
    t.style.pointerEvents = 'all';
    setTimeout(() => { t.style.opacity = '0'; t.style.pointerEvents = 'none'; }, 4500);
  }

  function resetCd() {
    cdVal = 15;
    document.getElementById('cd').textContent = '15s';
  }
  function startCd() {
    if (cdTimer) clearInterval(cdTimer);
    cdTimer = setInterval(() => {
      cdVal--;
      document.getElementById('cd').textContent = cdVal + 's';
      if (cdVal <= 0) {
        if (window.ClinicAuth.getSession()) loadQueue(false);
        resetCd();
      }
    }, 1000);
  }

  /* ── Live Drug Lookup (safe textContent DOM rendering) ── */
  function _sourceBadgeMeta(source) {
    switch (source) {
      case 'local_kb': return { label: 'Local KB', cls: 'tag-green' };
      case 'openfda_rxnorm': return { label: 'OpenFDA + RxNorm', cls: 'tag-blue' };
      case 'openfda': return { label: 'OpenFDA', cls: 'tag-blue' };
      case 'rxnorm': return { label: 'RxNorm', cls: 'tag-blue' };
      default: return { label: 'Unavailable', cls: 'tag-orange' };
    }
  }

  function _renderLookupListSection(parent, title, items, isBoxed) {
    if (!Array.isArray(items) || items.length === 0) return;
    const sec = document.createElement('div');
    sec.className = 'lookup-sec';
    const lbl = document.createElement('div');
    lbl.className = 'lookup-sec-title';
    lbl.textContent = title;
    sec.appendChild(lbl);

    if (isBoxed) {
      const box = document.createElement('div');
      box.className = 'lookup-boxed';
      box.textContent = items.join(' | ');
      sec.appendChild(box);
    } else {
      const ul = document.createElement('ul');
      ul.className = 'lookup-list';
      items.forEach((item) => {
        const li = document.createElement('li');
        li.textContent = String(item);
        ul.appendChild(li);
      });
      sec.appendChild(ul);
    }
    parent.appendChild(sec);
  }

  function _renderDrugLookup(data) {
    const container = document.getElementById('lookup-result');
    container.textContent = '';

    const box = document.createElement('div');
    box.className = 'lookup-box';

    const badges = document.createElement('div');
    badges.className = 'lookup-badges';
    const meta = _sourceBadgeMeta(data.source);
    const srcTag = document.createElement('span');
    srcTag.className = `tag ${meta.cls}`;
    srcTag.textContent = meta.label;
    badges.appendChild(srcTag);

    if (data.cached) {
      const cacheTag = document.createElement('span');
      cacheTag.className = 'tag tag-gray';
      cacheTag.textContent = 'Cached';
      badges.appendChild(cacheTag);
    }
    if (data.rxcui) {
      const rxTag = document.createElement('span');
      rxTag.className = 'tag tag-gray';
      rxTag.textContent = `RxCUI ${data.rxcui}`;
      badges.appendChild(rxTag);
    }
    box.appendChild(badges);

    const titleEl = document.createElement('div');
    titleEl.style.fontWeight = '700';
    titleEl.style.fontSize = '15px';
    titleEl.textContent = data.generic_name || data.query || 'Unknown';
    box.appendChild(titleEl);

    if (Array.isArray(data.brand_names) && data.brand_names.length) {
      const brands = document.createElement('div');
      brands.style.fontSize = '12px';
      brands.style.color = 'var(--muted)';
      brands.style.marginTop = '2px';
      brands.textContent = `Brands: ${data.brand_names.join(', ')}`;
      box.appendChild(brands);
    }

    if (Array.isArray(data.pharm_class) && data.pharm_class.length) {
      const clsEl = document.createElement('div');
      clsEl.style.fontSize = '12px';
      clsEl.style.color = '#374151';
      clsEl.style.marginTop = '4px';
      clsEl.textContent = `Class: ${data.pharm_class.join(', ')}`;
      box.appendChild(clsEl);
    }

    if (data.message && data.source === 'unavailable') {
      const msgEl = document.createElement('div');
      msgEl.style.fontSize = '12px';
      msgEl.style.color = 'var(--orange)';
      msgEl.style.marginTop = '6px';
      msgEl.textContent = data.message;
      box.appendChild(msgEl);
    }

    _renderLookupListSection(box, 'Boxed Warning', data.boxed_warning, true);
    _renderLookupListSection(box, 'Contraindications', data.contraindications, false);
    _renderLookupListSection(box, 'Drug Interactions', data.drug_interactions, false);
    _renderLookupListSection(box, 'Warnings', data.warnings, false);

    container.appendChild(box);
  }

  async function doDrugLookup() {
    const input = document.getElementById('lookup-input');
    const q = input.value.trim();
    if (!q) return;
    const btn = document.getElementById('btn-lookup');
    btn.disabled = true;
    hideErr('lookup-err');
    showLoad('lookup-loading');
    document.getElementById('lookup-result').textContent = '';

    try {
      const res = await window.ClinicAuth.authFetch(`${API}/medicines/lookup?name=${encodeURIComponent(q)}`);
      if (!res.ok) {
        let d = `Error ${res.status}`;
        try { d = (await res.json()).detail || d; } catch (_err) { /* ignore */ }
        showErr('lookup-err', d);
        return;
      }
      const data = await res.json();
      _renderDrugLookup(data);
    } catch (e) {
      showErr('lookup-err', e.message);
    } finally {
      hideLoad('lookup-loading');
      btn.disabled = false;
    }
  }

  /* ── Wire events & boot ── */
  document.addEventListener('DOMContentLoaded', () => {
    document.getElementById('btn-ref').addEventListener('click', () => loadQueue(true));
    document.getElementById('btn-inv-ref').addEventListener('click', loadInv);
    document.getElementById('inv-search').addEventListener('input', filterInv);
    document.getElementById('btn-lookup').addEventListener('click', doDrugLookup);
    document.getElementById('lookup-input').addEventListener('keydown', (ev) => {
      if (ev.key === 'Enter') doDrugLookup();
    });

    resetCd();
    startCd();

    window.ClinicAuth.init({
      preferredRole: 'pharmacist',
      onAuthChange: () => {
        loadQueue(false);
        loadInv();
      },
    });
  });
})();
