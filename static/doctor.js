/* Doctor's Desk frontend script (CSP-safe external JS; all API calls via ClinicAuth.authFetch). */
(function () {
  'use strict';

  const API = '';
  const escapeHtml = window.ClinicAuth.escapeHtml;

  let _currentRxId = null;
  let _currentMed = null;

  function ce(ii, ei) {
    document.getElementById(ii).classList.remove('err');
    document.getElementById(ei).classList.remove('show');
  }
  function showErr(id, m) {
    const e = document.getElementById(id);
    e.textContent = m;
    e.classList.add('show');
  }
  function hideErr(id) { document.getElementById(id).classList.remove('show'); }
  function showLoad(id) { document.getElementById(id).classList.add('show'); }
  function hideLoad(id) { document.getElementById(id).classList.remove('show'); }
  function showEl(id) { document.getElementById(id).classList.add('show'); }
  function hideEl(id) { document.getElementById(id).classList.remove('show'); }

  function lock(on) {
    const btn = document.getElementById('btn-submit');
    btn.disabled = on;
    btn.textContent = on ? '⏳ Processing…' : 'Submit Consultation';
    document.getElementById('btn-compare').disabled = on;
  }

  function validate() {
    let ok = true;
    const pid = document.getElementById('pid').value.trim();
    const sym = document.getElementById('sym').value.trim();
    if (!pid) {
      document.getElementById('pid').classList.add('err');
      showEl('e-pid');
      ok = false;
    }
    if (!sym) {
      document.getElementById('sym').classList.add('err');
      document.getElementById('e-sym').textContent = 'Please describe symptoms (required).';
      showEl('e-sym');
      ok = false;
    } else if (sym.length > 1000) {
      document.getElementById('sym').classList.add('err');
      document.getElementById('e-sym').textContent = `Symptoms too long (${sym.length}/1000 chars). Please shorten.`;
      showEl('e-sym');
      ok = false;
    }
    return ok;
  }

  function updateCharCount() {
    const len = document.getElementById('sym').value.length;
    const el = document.getElementById('char-count');
    el.textContent = `${len} / 1000`;
    el.className = 'char-count' + (len > 1000 ? ' over' : len > 800 ? ' warn' : '');
  }

  function payload(mem) {
    return {
      patient_id: document.getElementById('pid').value.trim(),
      symptoms: document.getElementById('sym').value.trim(),
      notes: document.getElementById('notes').value.trim(),
      use_memory: mem,
    };
  }

  function setDemoPatient(id) {
    const el = document.getElementById('pid');
    el.value = id;
    el.classList.remove('err');
    document.getElementById('e-pid').classList.remove('show');
    document.getElementById('risk-pid').value = id;
  }

  /* ── Patient strip ── */
  async function loadStrip() {
    try {
      const res = await window.ClinicAuth.authFetch(`${API}/patients`);
      if (!res.ok) throw new Error(String(res.status));
      const data = await res.json();
      const pts = data.patients || [];

      hideLoad('strip-loading');
      const row = document.getElementById('strip-row');
      if (pts.length === 0) {
        row.innerHTML = '<span class="strip-empty">No patient history yet. Submit a consultation to begin.</span>';
        return;
      }
      row.innerHTML = pts.map((p) => {
        const isNew = p.visit_count <= 1;
        const dt = p.last_visit ? new Date(p.last_visit).toLocaleDateString() : '—';
        return `<div class="pt-card" data-patient-id="${escapeHtml(p.patient_id)}">
          <div class="pt-id">${escapeHtml(p.patient_id)}</div>
          <div class="pt-med">💊 ${escapeHtml(p.last_medicine || 'No Rx yet')}</div>
          <div class="pt-meta">
            <span class="pt-visits">${escapeHtml(p.visit_count)} visit${p.visit_count !== 1 ? 's' : ''} · ${escapeHtml(dt)}</span>
            <span class="badge ${isNew ? 'badge-new' : 'badge-ret'}">${isNew ? 'New' : 'Returning'}</span>
          </div>
        </div>`;
      }).join('');
      row.querySelectorAll('.pt-card').forEach((card) => {
        card.addEventListener('click', (ev) => selectPatient(card.getAttribute('data-patient-id'), ev));
      });
    } catch (_e) {
      document.getElementById('strip-loading').innerHTML =
        '<span style="color:var(--muted);font-size:13px;">Could not load patients</span>';
    }
  }

  function selectPatient(pid, ev) {
    document.getElementById('pid').value = pid;
    document.getElementById('risk-pid').value = pid;
    document.querySelectorAll('.pt-card').forEach((c) => c.classList.remove('selected'));
    if (ev && ev.currentTarget) ev.currentTarget.classList.add('selected');
  }

  function renderMemoryDegradedBanner(d) {
    const existing = document.getElementById('memory-degraded-banner');
    if (!d || !d.memory_degraded) {
      if (existing) existing.classList.remove('show');
      return;
    }
    let banner = existing;
    if (!banner) {
      banner = document.createElement('div');
      banner.id = 'memory-degraded-banner';
      banner.className = 'alert alert-orange';
      banner.setAttribute('role', 'alert');
      const rc = document.getElementById('result-card');
      rc.parentElement.insertBefore(banner, rc);
    }
    banner.textContent = '';
    const icon = document.createElement('span');
    icon.textContent = '⚠️';
    const wrap = document.createElement('div');
    const title = document.createElement('strong');
    title.textContent = 'Memory Recall Degraded — ';
    const msg = document.createElement('span');
    const warnings = Array.isArray(d.memory_warnings) && d.memory_warnings.length
      ? d.memory_warnings.join(' ')
      : 'Patient history recall was incomplete; verify allergies and prior meds manually.';
    msg.textContent = warnings;
    wrap.appendChild(title);
    wrap.appendChild(msg);
    banner.appendChild(icon);
    banner.appendChild(wrap);
    banner.classList.add('show');
  }

  /* ── Visit ── */
  async function doVisit() {
    if (!validate()) return;
    hideErr('main-err');
    hideEl('warning');
    hideEl('memory-degraded-banner');
    hideEl('rx-notice');
    hideEl('reject-notice');
    document.getElementById('draft-card').classList.remove('show');
    document.getElementById('cmp-card').style.display = 'none';

    document.getElementById('r-empty').style.display = 'none';
    document.getElementById('r-body').style.display = 'none';
    showLoad('r-loading');
    document.getElementById('alt-card').classList.remove('show');
    lock(true);

    try {
      const res = await window.ClinicAuth.authFetch(`${API}/doctor/visit`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload(document.getElementById('use_mem').checked)),
      });
      if (!res.ok) {
        let d = `Error ${res.status}`;
        try { d = (await res.json()).detail || d; } catch (_err) { /* ignore */ }
        showErr('main-err', `❌ ${d}`);
        return;
      }
      const d = await res.json();
      fillResult(d);
      if (d.warning) {
        document.getElementById('warn-txt').textContent = d.warning;
        showEl('warning');
      }
      showDraftCard(d);
      loadAlternatives(d.prescription.medicine_name);
      loadStrip();
    } catch (e) {
      showErr('main-err', `❌ ${e.message}`);
    } finally {
      hideLoad('r-loading');
      lock(false);
    }
  }

  function fillResult(d) {
    document.getElementById('r-diag').textContent = d.ai_diagnosis || '—';
    document.getElementById('r-med').textContent = d.prescription.medicine_name || '—';
    document.getElementById('r-dose').textContent = d.prescription.dosage || '—';
    document.getElementById('r-inst').textContent = d.prescription.notes || '—';
    document.getElementById('r-reason').textContent = d.ai_reasoning || '—';
    document.getElementById('r-mem').textContent = d.memory_used || 'No memory retrieved';

    const tags = document.getElementById('result-tags');
    tags.innerHTML = [
      d.use_memory ? '<span class="tag tag-blue">🧠 Memory</span>' : '<span class="tag tag-orange">No Memory</span>',
      `<span class="tag tag-orange">📝 Draft #${escapeHtml(d.prescription.prescription_id)}</span>`,
      d.is_new_patient ? '<span class="tag tag-orange">New Patient</span>' : '',
    ].join(' ');

    document.getElementById('r-body').style.display = 'block';
    renderMemoryDegradedBanner(d);

    const memPanel = document.getElementById('mem-panel');
    const memBody = document.getElementById('mem-panel-body');
    if (d.use_memory) {
      const txt = d.is_new_patient
        ? 'No prior history — first visit. New patient bank created.'
        : (d.memory_used && d.memory_used !== 'Memory disabled (use_memory=false)'
          ? d.memory_used
          : 'Bank exists but no relevant memories found for this query.');
      memBody.textContent = txt;
      memPanel.classList.add('show');
    } else {
      memPanel.classList.remove('show');
    }
  }

  function showDraftCard(d) {
    _currentRxId = d.prescription.prescription_id;
    _currentMed = d.prescription.medicine_name;
    document.getElementById('draft-med').value = d.prescription.medicine_name || '';
    document.getElementById('draft-dose').value = d.prescription.dosage || '';
    document.getElementById('btn-approve').disabled = false;
    document.getElementById('btn-approve').textContent = '✅ Approve & Send to Pharmacy';
    document.getElementById('btn-reject-action').disabled = false;
    hideErr('approval-err');
    hideLoad('approval-loading');
    document.getElementById('draft-card').classList.add('show');
  }

  function hideDraftCard() {
    document.getElementById('draft-card').classList.remove('show');
  }

  async function doApprove() {
    if (!_currentRxId) return;
    document.getElementById('btn-approve').disabled = true;
    document.getElementById('btn-reject-action').disabled = true;
    showLoad('approval-loading');
    hideErr('approval-err');

    const med = document.getElementById('draft-med').value.trim();
    const dose = document.getElementById('draft-dose').value.trim();
    const appBtn = document.getElementById('btn-approve');
    appBtn.textContent = '⏳ Sending…';

    try {
      const res = await window.ClinicAuth.authFetch(`${API}/doctor/approve`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ prescription_id: _currentRxId, medicine_name: med, dosage: dose }),
      });
      if (!res.ok) {
        let msg = `Error ${res.status}`;
        try { msg = (await res.json()).detail || msg; } catch (_err) { /* ignore */ }
        showErr('approval-err', `❌ ${msg}`);
        document.getElementById('btn-approve').disabled = false;
        document.getElementById('btn-approve').textContent = '✅ Approve & Send to Pharmacy';
        document.getElementById('btn-reject-action').disabled = false;
        return;
      }
      const rxId = _currentRxId;
      _currentRxId = null;
      hideDraftCard();
      document.getElementById('result-tags').innerHTML = [
        '<span class="tag tag-green">✅ Approved</span>',
        `<span class="tag tag-green">Rx #${escapeHtml(rxId)}</span>`,
      ].join(' ');
      showEl('rx-notice');
      setTimeout(() => hideEl('rx-notice'), 12000);
      loadStrip();
    } catch (e) {
      showErr('approval-err', `❌ ${e.message}`);
      document.getElementById('btn-approve').disabled = false;
      document.getElementById('btn-approve').textContent = '✅ Approve & Send to Pharmacy';
      document.getElementById('btn-reject-action').disabled = false;
    } finally {
      hideLoad('approval-loading');
    }
  }

  async function doReject() {
    if (!_currentRxId) return;
    document.getElementById('btn-approve').disabled = true;
    document.getElementById('btn-reject-action').disabled = true;
    showLoad('approval-loading');
    hideErr('approval-err');

    const rejectedMed = _currentMed;

    try {
      const res = await window.ClinicAuth.authFetch(`${API}/doctor/reject`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ prescription_id: _currentRxId }),
      });
      if (!res.ok) {
        let msg = `Error ${res.status}`;
        try { msg = (await res.json()).detail || msg; } catch (_err) { /* ignore */ }
        showErr('approval-err', `❌ ${msg}`);
        document.getElementById('btn-approve').disabled = false;
        document.getElementById('btn-reject-action').disabled = false;
        return;
      }
      _currentRxId = null;
      hideDraftCard();
      document.getElementById('result-tags').innerHTML = '<span class="tag tag-orange">🚫 Rejected</span>';
      document.getElementById('reject-notice-txt').textContent =
        `AI suggestion for "${rejectedMed || 'this prescription'}" rejected. No prescription sent to pharmacy.`;
      showEl('reject-notice');
      setTimeout(() => hideEl('reject-notice'), 10000);
    } catch (e) {
      showErr('approval-err', `❌ ${e.message}`);
      document.getElementById('btn-approve').disabled = false;
      document.getElementById('btn-reject-action').disabled = false;
    } finally {
      hideLoad('approval-loading');
    }
  }

  /* ── Alternatives ── */
  async function loadAlternatives(medicine) {
    const card = document.getElementById('alt-card');
    card.classList.add('show');
    document.getElementById('alt-medicine-tag').textContent = medicine;
    showLoad('alt-loading');
    hideErr('alt-err');
    document.getElementById('alt-list').innerHTML = '';

    try {
      const res = await window.ClinicAuth.authFetch(`${API}/medicines/alternatives`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ medicine_name: medicine }),
      });
      if (!res.ok) throw new Error(`Server ${res.status}`);
      const data = await res.json();
      renderAlternatives(data.alternatives || []);
    } catch (e) {
      showErr('alt-err', `❌ ${e.message}`);
    } finally {
      hideLoad('alt-loading');
    }
  }

  function renderAlternatives(list) {
    const icons = { in_stock: '✅', low_stock: '⚠️', out_of_stock: '❌', not_stocked: '—' };
    const labels = { in_stock: 'In Stock', low_stock: 'Low Stock', out_of_stock: 'Out of Stock', not_stocked: 'Not Stocked' };

    document.getElementById('alt-list').innerHTML = list.map((a) => `
      <div class="alt-item ${escapeHtml(a.status)}">
        <div class="alt-info">
          <div class="alt-name">${escapeHtml(a.name)}</div>
          <div class="alt-cat">${escapeHtml(a.category)}${a.indication ? ' · ' + escapeHtml(a.indication) : ''}</div>
        </div>
        <div style="text-align:right;">
          <div class="alt-status ${escapeHtml(a.status)}">${icons[a.status] || '—'} ${labels[a.status] || escapeHtml(a.status)}</div>
          ${a.quantity > 0 ? `<div class="alt-qty">Qty: ${escapeHtml(a.quantity)}${a.inventory_name && a.inventory_name !== a.name ? '<br><small>' + escapeHtml(a.inventory_name) + '</small>' : ''}</div>` : ''}
        </div>
      </div>
    `).join('') || '<div style="font-size:13px;color:var(--muted);">No alternatives found.</div>';
  }

  /* ── Compare ── */
  async function doCompare() {
    if (!validate()) return;
    hideErr('main-err');
    hideEl('warning');
    document.getElementById('r-empty').style.display = 'none';
    document.getElementById('r-body').style.display = 'none';
    document.getElementById('alt-card').classList.remove('show');

    const cmpCard = document.getElementById('cmp-card');
    cmpCard.style.display = 'block';
    document.getElementById('cmp-body').style.display = 'none';
    showLoad('cmp-loading');
    lock(true);

    try {
      const [rA, rB] = await Promise.all([
        window.ClinicAuth.authFetch(`${API}/doctor/visit`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload(true)),
        }),
        window.ClinicAuth.authFetch(`${API}/doctor/visit`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload(false)),
        }),
      ]);
      if (!rA.ok || !rB.ok) {
        showErr('main-err', '❌ Server error');
        cmpCard.style.display = 'none';
        return;
      }
      const [dA, dB] = await Promise.all([rA.json(), rB.json()]);
      document.getElementById('cmp-with').innerHTML = formatCmp(dA);
      document.getElementById('cmp-without').innerHTML = formatCmp(dB);
      document.getElementById('cmp-body').style.display = 'grid';
      if (dA.warning) {
        document.getElementById('warn-txt').textContent = dA.warning;
        showEl('warning');
      }
      loadStrip();
    } catch (e) {
      showErr('main-err', `❌ ${e.message}`);
      cmpCard.style.display = 'none';
    } finally {
      hideLoad('cmp-loading');
      lock(false);
    }
  }

  function formatCmp(d) {
    return `
      <div style="margin-bottom:8px;">
        <div class="rx-field-label">Diagnosis</div>
        <div style="font-size:13px;font-weight:600;">${escapeHtml(d.ai_diagnosis || '—')}</div>
      </div>
      <div style="margin-bottom:8px;">
        <div class="rx-field-label">Prescribed</div>
        <div style="font-size:15px;font-weight:700;color:var(--blue);">${escapeHtml(d.prescription.medicine_name)} — ${escapeHtml(d.prescription.dosage)}</div>
      </div>
      <div>
        <div class="rx-field-label" style="margin-bottom:3px;">Memory Used</div>
        <div class="mem-box" style="max-height:70px;">${escapeHtml(d.memory_used || 'None')}</div>
      </div>`;
  }

  /* ── Risk ── */
  async function loadRisk() {
    const pid = document.getElementById('risk-pid').value.trim();
    if (!pid) return;
    const btn = document.getElementById('btn-risk');
    btn.disabled = true;
    btn.textContent = '⏳…';
    hideErr('risk-err');
    document.getElementById('risk-content').classList.remove('show');
    showLoad('risk-loading');

    try {
      const res = await window.ClinicAuth.authFetch(`${API}/patient/${encodeURIComponent(pid)}/summary`);
      if (!res.ok) {
        let d = res.status === 404 ? `No history found for "${pid}"` : `Error ${res.status}`;
        try { d = (await res.json()).detail || d; } catch (_err) { /* ignore */ }
        showErr('risk-err', d);
        return;
      }
      const data = await res.json();
      const summary = data.summary || '';
      if (!summary || summary.toLowerCase().includes('no history') || summary.trim() === '') {
        document.getElementById('risk-content').textContent = 'No history yet for this patient.';
      } else {
        document.getElementById('risk-content').textContent = summary;
      }
      document.getElementById('risk-content').classList.add('show');
    } catch (e) {
      showErr('risk-err', `❌ ${e.message}`);
    } finally {
      hideLoad('risk-loading');
      btn.disabled = false;
      btn.textContent = 'Load';
    }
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
    document.getElementById('pid').addEventListener('input', () => ce('pid', 'e-pid'));
    document.getElementById('sym').addEventListener('input', () => {
      ce('sym', 'e-sym');
      updateCharCount();
    });
    document.querySelectorAll('.demo-row[data-demo-pid]').forEach((row) => {
      row.addEventListener('click', () => setDemoPatient(row.getAttribute('data-demo-pid')));
    });
    document.getElementById('btn-submit').addEventListener('click', doVisit);
    document.getElementById('btn-compare').addEventListener('click', doCompare);
    document.getElementById('btn-risk').addEventListener('click', loadRisk);
    document.getElementById('btn-approve').addEventListener('click', doApprove);
    document.getElementById('btn-reject-action').addEventListener('click', doReject);
    document.getElementById('btn-lookup').addEventListener('click', doDrugLookup);
    document.getElementById('lookup-input').addEventListener('keydown', (ev) => {
      if (ev.key === 'Enter') doDrugLookup();
    });

    window.ClinicAuth.init({
      preferredRole: 'doctor',
      onAuthChange: () => {
        loadStrip();
      },
    });
  });
})();
