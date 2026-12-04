/* Unified Clinic Memory SPA frontend script (CSP-safe external JS; uses ClinicAuth.authFetch). */
(function () {
  'use strict';

  const API = '';
  const escapeHtml = window.ClinicAuth.escapeHtml;

  let _currentRxId = null;
  let _inventoryData = [];
  let _safetyAlertCount = 0;
  let pendingTimer = null;

  const PATIENTS = {
    patient_001: {
      name: 'Rajesh Kumar',
      age: 54,
      allergies: ['Penicillin'],
      conditions: ['Type 2 Diabetes'],
      meds: ['Metformin 500mg'],
      visits: 2,
      lastVisit: 'Follow-up: fasting glucose 142 mg/dL, throat discomfort',
    },
    patient_002: {
      name: 'Meera Iyer',
      age: 29,
      allergies: [],
      conditions: ['Stage 1 Hypertension'],
      meds: ['Lisinopril 5mg'],
      visits: 1,
      lastVisit: 'BP 148/94, started Lisinopril',
    },
    patient_003: {
      name: 'New Patient',
      age: null,
      allergies: [],
      conditions: [],
      meds: [],
      visits: 0,
      lastVisit: null,
    },
  };

  function toggleSidebar() {
    const sb = document.getElementById('sidebar');
    sb.classList.toggle('open');
    let ov = document.querySelector('.sidebar-overlay');
    if (sb.classList.contains('open')) {
      if (!ov) {
        ov = document.createElement('div');
        ov.className = 'sidebar-overlay';
        ov.addEventListener('click', toggleSidebar);
        document.body.appendChild(ov);
      }
    } else if (ov) {
      ov.remove();
    }
  }

  function switchTab(tab) {
    document.querySelectorAll('.page').forEach((p) => p.classList.remove('active'));
    document.querySelectorAll('.nav-item').forEach((b) => b.classList.remove('active'));

    const page = document.getElementById(`page-${tab}`);
    const btn = document.getElementById(`tab-${tab}`);
    if (page) page.classList.add('active');
    if (btn) btn.classList.add('active');

    const titles = { doctor: 'Doctor Desk', patients: 'Patients', pharmacy: 'Pharmacy', inventory: 'Inventory' };
    document.getElementById('topbar-title').textContent = titles[tab] || tab;

    if (window.ClinicAuth.getSession()) {
      if (tab === 'pharmacy') loadPending();
      if (tab === 'inventory') loadInventory();
      if (tab === 'patients') loadPatients();
    }

    const sb = document.getElementById('sidebar');
    if (sb.classList.contains('open')) toggleSidebar();
  }

  function show(id) { document.getElementById(id)?.classList.remove('hide'); }
  function hide(id) { document.getElementById(id)?.classList.add('hide'); }
  function setText(id, t) { const el = document.getElementById(id); if (el) el.textContent = t; }
  function showFormErr(msg) { setText('form-err-text', msg); show('form-err'); }
  function hideFormErr() { hide('form-err'); }

  function showToast(msg, type, duration) {
    const el = document.getElementById('toast');
    el.textContent = msg;
    el.className = `toast toast-${type || 'green'} show`;
    setTimeout(() => { el.classList.remove('show'); }, duration || 4000);
  }

  function lockConsult(on) {
    const btn = document.getElementById('btn-consult');
    btn.disabled = on;
    btn.innerHTML = on
      ? '<span class="spinner spinner-white"></span> Consulting…'
      : '<svg class="i i-sm" viewBox="0 0 24 24" style="stroke:#fff;"><path d="M4.8 2.3A.3.3 0 1 0 5 2H4a2 2 0 0 0-2 2v5a6 6 0 0 0 6 6 6 6 0 0 0 6-6V4a2 2 0 0 0-2-2h-1a.2.2 0 1 0 .3.3"/><path d="M8 15v1a6 6 0 0 0 6 6 6 6 0 0 0 6-6v-4"/><path d="M22 10 A2 2 0 0 0 20 8 A2 2 0 0 0 18 10"/></svg> Consult';
    document.getElementById('btn-compare').disabled = on;
    document.getElementById('btn-demo-story').disabled = on;
  }

  /* ── Safe DOM-based Confirmation dialog ── */
  function closeConfirm() {
    const c = document.getElementById('confirm-container');
    if (c) c.textContent = '';
  }

  function showConfirm(title, text, onConfirm) {
    const container = document.getElementById('confirm-container');
    container.textContent = '';

    const overlay = document.createElement('div');
    overlay.className = 'confirm-overlay';
    overlay.addEventListener('click', closeConfirm);

    const dialog = document.createElement('div');
    dialog.className = 'confirm-dialog';
    dialog.addEventListener('click', (ev) => ev.stopPropagation());

    const titleEl = document.createElement('div');
    titleEl.className = 'confirm-title';
    titleEl.textContent = title;
    dialog.appendChild(titleEl);

    const textEl = document.createElement('div');
    textEl.className = 'confirm-text';
    textEl.textContent = text;
    dialog.appendChild(textEl);

    const actions = document.createElement('div');
    actions.className = 'confirm-actions';

    const cancelBtn = document.createElement('button');
    cancelBtn.type = 'button';
    cancelBtn.className = 'btn btn-outline btn-sm';
    cancelBtn.textContent = 'Cancel';
    cancelBtn.addEventListener('click', closeConfirm);
    actions.appendChild(cancelBtn);

    const okBtn = document.createElement('button');
    okBtn.type = 'button';
    okBtn.className = 'btn btn-red btn-sm';
    okBtn.textContent = 'Confirm';
    okBtn.addEventListener('click', () => { closeConfirm(); onConfirm(); });
    actions.appendChild(okBtn);

    dialog.appendChild(actions);
    overlay.appendChild(dialog);
    container.appendChild(overlay);
  }

  function toggleStoryDetail() {
    const el = document.getElementById('story-detail');
    const btn = document.getElementById('btn-story-expand');
    if (el.style.display === 'none' || !el.style.display) {
      el.style.display = 'block';
      btn.innerHTML = 'Why memory matters <svg class="i i-xs" viewBox="0 0 24 24"><path d="m18 15-6-6-6 6"/></svg>';
    } else {
      el.style.display = 'none';
      btn.innerHTML = 'Why memory matters <svg class="i i-xs" viewBox="0 0 24 24"><path d="m6 9 6 6 6-6"/></svg>';
    }
  }

  function onPatientChange() {
    const pid = document.getElementById('pid').value;
    const snap = document.getElementById('patient-snapshot');
    const visitChip = document.getElementById('visit-count-chip');

    if (!pid || !PATIENTS[pid]) {
      snap.classList.add('hide');
      visitChip.classList.add('hide');
      return;
    }

    const p = PATIENTS[pid];
    document.getElementById('snap-name').textContent = p.name;
    document.getElementById('snap-meta').textContent = p.age
      ? `Age ${p.age} · ${p.visits} past visit${p.visits !== 1 ? 's' : ''}`
      : 'New patient — no history';

    let chips = '';
    p.allergies.forEach((a) => { chips += `<span class="chip chip-red">${escapeHtml(a)} allergy</span>`; });
    p.conditions.forEach((c) => { chips += `<span class="chip chip-blue">${escapeHtml(c)}</span>`; });
    p.meds.forEach((m) => { chips += `<span class="chip">${escapeHtml(m)}</span>`; });
    if (p.lastVisit) {
      chips += `<span class="chip chip-muted" style="font-style:italic;">Last: ${escapeHtml(p.lastVisit)}</span>`;
    }
    document.getElementById('snap-chips').innerHTML = chips;
    snap.classList.remove('hide');

    visitChip.textContent = p.visits > 0 ? `${p.visits} past visit${p.visits !== 1 ? 's' : ''}` : 'New patient';
    visitChip.classList.remove('hide');
  }

  async function runDemoStory() {
    hideFormErr();
    const pid = 'patient_001';
    const sym = 'cough and sore throat';

    document.getElementById('pid').value = pid;
    onPatientChange();
    document.getElementById('sym').value = sym;

    hide('result-empty'); hide('result-card'); hide('compare-card');
    hide('safety-block-wrap'); hide('decision-card');
    show('demo-progress');
    lockConsult(true);

    try {
      setText('demo-progress-text', 'Step 1: Consulting without memory');
      const r1 = await window.ClinicAuth.authFetch(`${API}/doctor/visit`, {
        method: 'POST',
        body: JSON.stringify({ patient_id: pid, symptoms: sym, use_memory: false }),
      });
      const d1 = r1.ok ? await r1.json() : null;

      show('compare-card');
      document.getElementById('compare-grid').style.display = 'grid';
      if (d1) {
        document.getElementById('cmp-without').innerHTML =
          '<div class="demo-caption caption-step1" style="margin-bottom:10px;">Step 1: Without memory, the AI only sees today\'s symptoms</div>' +
          formatCmp(d1, false);
      }
      document.getElementById('cmp-with').innerHTML =
        '<div class="card-loading" style="padding:20px;"><div class="spinner"></div> Waiting…</div>';

      setText('demo-progress-text', 'Pausing before Step 2');
      await new Promise((r) => setTimeout(r, 1500));

      setText('demo-progress-text', 'Step 2: Consulting with Hindsight memory');
      const r2 = await window.ClinicAuth.authFetch(`${API}/doctor/visit`, {
        method: 'POST',
        body: JSON.stringify({ patient_id: pid, symptoms: sym, use_memory: true }),
      });
      const d2 = r2.ok ? await r2.json() : null;

      if (d2) {
        document.getElementById('cmp-with').innerHTML =
          '<div class="demo-caption caption-step2" style="margin-bottom:10px;">Step 2: With Hindsight memory, it recalls history</div>' +
          formatCmp(d2, true);
        fillResult(d2);
      }
    } catch (e) {
      showFormErr(`Demo error: ${e.message}`);
    } finally {
      hide('demo-progress');
      lockConsult(false);
    }
  }

  function renderMemoryDegradedBanner(d) {
    const existing = document.getElementById('memory-degraded-banner');
    if (!d || !d.memory_degraded) {
      if (existing) existing.classList.add('hide');
      return;
    }
    let banner = existing;
    if (!banner) {
      banner = document.createElement('div');
      banner.id = 'memory-degraded-banner';
      banner.className = 'alert alert-amber';
      banner.setAttribute('role', 'alert');
      banner.style.marginBottom = '12px';
      const rc = document.getElementById('result-card');
      rc.parentElement.insertBefore(banner, rc);
    }
    banner.textContent = '';
    const title = document.createElement('strong');
    title.textContent = 'Memory Recall Degraded: ';
    const msg = document.createElement('span');
    msg.textContent = (Array.isArray(d.memory_warnings) && d.memory_warnings.length)
      ? d.memory_warnings.join(' ')
      : 'Patient history recall was incomplete; verify allergies manually.';
    banner.appendChild(title);
    banner.appendChild(msg);
    banner.classList.remove('hide');
  }

  async function doVisit() {
    hideFormErr();
    const pid = document.getElementById('pid').value;
    const sym = document.getElementById('sym').value.trim();
    if (!pid) { showFormErr('Please select a patient.'); return; }
    if (!sym) { showFormErr('Please describe symptoms.'); return; }

    hide('result-empty'); hide('result-card'); hide('compare-card');
    hide('safety-block-wrap'); hide('decision-card'); hide('memory-degraded-banner');
    hide('status-sent'); hide('status-rejected');
    hide('demo-caption');
    show('result-loading');
    lockConsult(true);

    try {
      const res = await window.ClinicAuth.authFetch(`${API}/doctor/visit`, {
        method: 'POST',
        body: JSON.stringify({
          patient_id: pid,
          symptoms: sym,
          use_memory: document.getElementById('use_mem').checked,
        }),
      });
      if (!res.ok) {
        const d = await res.json().catch(() => ({}));
        showFormErr(d.detail || `Server error ${res.status}. Please try again.`);
        show('result-empty');
        return;
      }
      const d = await res.json();
      fillResult(d);
    } catch (e) {
      showFormErr(`Connection error: ${e.message}. Is the server running?`);
      show('result-empty');
    } finally {
      hide('result-loading');
      lockConsult(false);
    }
  }

  function fillResult(d) {
    const alertText = d.alert || d.warning || '';
    const findings = d.safety_findings || [];
    const hasSafety = alertText || findings.length > 0;

    if (hasSafety) {
      const isAllergy = alertText.toLowerCase().includes('allerg');
      document.getElementById('safety-title').textContent = isAllergy ? 'Allergy Conflict Detected' : 'Safety Alert';

      let detailHtml = '';
      if (alertText) {
        detailHtml += `<div style="font-size:13px;font-weight:600;color:var(--danger);margin-bottom:6px;line-height:1.4;">${escapeHtml(alertText)}</div>`;
      }
      document.getElementById('warning-text-detail').innerHTML = detailHtml;

      if (findings.length > 0) {
        document.getElementById('safety-findings-detail').innerHTML = findings.map((f) => {
          const cls = f.severity === 'contraindicated' ? 'finding-contra'
            : f.severity === 'major' ? 'finding-major'
              : f.severity === 'moderate' ? 'finding-moderate' : 'finding-warning';
          const icon = f.severity === 'contraindicated' || f.severity === 'major'
            ? '<svg class="i i-xs" viewBox="0 0 24 24" style="flex-shrink:0;margin-top:1px;"><circle cx="12" cy="12" r="10"/><path d="M12 8v4"/><path d="M12 16h.01"/></svg>'
            : '<svg class="i i-xs" viewBox="0 0 24 24" style="flex-shrink:0;margin-top:1px;"><path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3"/><path d="M12 9v4"/><path d="M12 17h.01"/></svg>';
          return `<div class="finding-item ${cls}">${icon} <span><strong>${escapeHtml(String(f.severity || '').toUpperCase())}:</strong> ${escapeHtml(f.reason)}</span></div>`;
        }).join('');
      } else {
        document.getElementById('safety-findings-detail').innerHTML = '';
      }

      show('safety-block-wrap');
      _safetyAlertCount++;
      updateStats();
    } else {
      hide('safety-block-wrap');
    }

    if (alertText) {
      document.getElementById('warning-title').textContent = alertText.toLowerCase().includes('allerg') ? 'Allergy Conflict' : 'Safety Alert';
      document.getElementById('warning-text').textContent = alertText;
    }

    setText('r-diag', d.summary || d.ai_diagnosis || '—');

    const rxList = d.rx || [];
    if (rxList.length > 0) {
      let tbl = '<table class="rx-table"><thead><tr><th>Drug</th><th>Dose</th><th>Freq</th><th>Duration</th></tr></thead><tbody>';
      rxList.forEach((r) => {
        tbl += `<tr><td>${escapeHtml(r.drug || '—')}</td><td>${escapeHtml(r.dose || '—')}</td><td>${escapeHtml(r.frequency || '—')}</td><td>${escapeHtml(r.duration || '—')}</td></tr>`;
      });
      tbl += '</tbody></table>';
      document.getElementById('rx-table-wrap').innerHTML = tbl;
    } else {
      document.getElementById('rx-table-wrap').innerHTML =
        `<table class="rx-table"><thead><tr><th>Drug</th><th>Dose</th></tr></thead><tbody>` +
        `<tr><td>${escapeHtml(d.prescription?.medicine_name || '—')}</td><td>${escapeHtml(d.prescription?.dosage || '—')}</td></tr></tbody></table>`;
    }

    const chips = document.getElementById('memory-chips');
    const emptyNote = document.getElementById('memory-empty-note');
    emptyNote.classList.add('hide');

    const memFacts = d.memory_facts || [];
    if (memFacts.length > 0) {
      chips.innerHTML = memFacts.slice(0, 4).map((f) => {
        const fl = String(f).toLowerCase();
        let cls = 'chip';
        if (fl.includes('allerg')) cls = 'chip chip-red';
        else if (fl.includes('diabetes') || fl.includes('hypertension')) cls = 'chip chip-blue';
        else if (fl.includes('metformin') || fl.includes('prescri')) cls = 'chip chip-green';
        return `<span class="${cls}">${escapeHtml(f)}</span>`;
      }).join('');
    } else if (d.is_new_patient) {
      chips.innerHTML = '';
      emptyNote.classList.remove('hide');
    } else if (!d.use_memory) {
      chips.innerHTML = '<span class="chip chip-new">Memory not used</span>';
    } else {
      chips.innerHTML = '<span class="chip chip-muted">No relevant memories</span>';
    }

    const adviceList = d.advice || [];
    if (adviceList.length > 0) {
      document.getElementById('r-advice').innerHTML = adviceList.slice(0, 3).map((a) => `<li>${escapeHtml(a)}</li>`).join('');
      show('advice-wrap');
    } else {
      hide('advice-wrap');
    }
    const followUp = d.follow_up || '';
    if (followUp) {
      document.getElementById('r-followup').textContent = followUp;
      show('r-followup');
    } else {
      hide('r-followup');
    }

    const recallOk = d.use_memory !== false;
    document.getElementById('trace-recall').innerHTML = recallOk ? '<span class="trace-ok">✓</span> recall()' : 'recall()';
    document.getElementById('trace-reason').innerHTML = '<span class="trace-ok">✓</span> reason';
    document.getElementById('trace-retain').innerHTML = recallOk ? '<span class="trace-ok">✓</span> retain()' : 'retain()';
    document.getElementById('trace-saved').style.display = recallOk ? 'inline-flex' : 'none';

    const rawText = d.raw_reasoning || d.ai_reasoning || '';
    document.getElementById('r-raw').textContent = rawText;
    hide('raw-section');

    show('result-card');
    renderMemoryDegradedBanner(d);

    document.getElementById('draft-med').value = d.prescription?.medicine_name || '';
    document.getElementById('draft-dose').value = d.prescription?.dosage || '';
    _currentRxId = d.prescription?.prescription_id;
    show('decision-card');
    document.getElementById('draft-section').style.display = '';
    hide('status-sent'); hide('status-rejected');
  }

  function toggleRaw() {
    const el = document.getElementById('raw-section');
    const btn = document.getElementById('btn-toggle-raw');
    if (el.classList.contains('hide')) {
      el.classList.remove('hide');
      btn.innerHTML = '<svg class="i i-xs" viewBox="0 0 24 24"><path d="m18 15-6-6-6 6"/></svg> Hide AI reasoning';
    } else {
      el.classList.add('hide');
      btn.innerHTML = '<svg class="i i-xs" viewBox="0 0 24 24"><path d="m6 9 6 6 6-6"/></svg> Show AI reasoning';
    }
  }

  async function doApprove() {
    if (!_currentRxId) return;
    const btn = document.getElementById('btn-approve');
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner spinner-white"></span> Sending…';
    document.getElementById('btn-reject').disabled = true;
    hide('draft-err');

    try {
      const res = await window.ClinicAuth.authFetch(`${API}/doctor/approve`, {
        method: 'POST',
        body: JSON.stringify({
          prescription_id: _currentRxId,
          medicine_name: document.getElementById('draft-med').value.trim(),
          dosage: document.getElementById('draft-dose').value.trim(),
        }),
      });
      if (!res.ok) {
        const d = await res.json().catch(() => ({}));
        setText('draft-err-text', d.detail || `Error ${res.status}`);
        show('draft-err');
        btn.disabled = false;
        btn.innerHTML = '<svg class="i i-sm" viewBox="0 0 24 24" style="stroke:#fff;"><polyline points="20 6 9 17 4 12"/></svg> Approve & Send to Pharmacy';
        document.getElementById('btn-reject').disabled = false;
        return;
      }
      _currentRxId = null;
      document.getElementById('draft-section').style.display = 'none';
      show('status-sent');
      showToast('Prescription approved and sent to pharmacy', 'green');
      updateStats();
    } catch (e) {
      setText('draft-err-text', e.message);
      show('draft-err');
      btn.disabled = false;
      btn.innerHTML = '<svg class="i i-sm" viewBox="0 0 24 24" style="stroke:#fff;"><polyline points="20 6 9 17 4 12"/></svg> Approve & Send to Pharmacy';
      document.getElementById('btn-reject').disabled = false;
    }
  }

  function confirmReject() {
    showConfirm(
      'Reject this suggestion?',
      'The AI-suggested prescription will be discarded. No prescription will be sent to the pharmacy. You can always run a new consultation.',
      doReject
    );
  }

  async function doReject() {
    if (!_currentRxId) return;
    document.getElementById('btn-approve').disabled = true;
    document.getElementById('btn-reject').disabled = true;

    try {
      await window.ClinicAuth.authFetch(`${API}/doctor/reject`, {
        method: 'POST',
        body: JSON.stringify({ prescription_id: _currentRxId }),
      });
      _currentRxId = null;
      document.getElementById('draft-section').style.display = 'none';
      show('status-rejected');
      showToast('Prescription rejected', 'amber');
    } catch (_e) {
      document.getElementById('btn-approve').disabled = false;
      document.getElementById('btn-reject').disabled = false;
    }
  }

  async function doCompare() {
    hideFormErr();
    const pid = document.getElementById('pid').value;
    const sym = document.getElementById('sym').value.trim();
    if (!pid) { showFormErr('Please select a patient.'); return; }
    if (!sym) { showFormErr('Please describe symptoms.'); return; }

    hide('result-empty'); hide('result-card'); hide('safety-block-wrap'); hide('decision-card');
    show('compare-card');
    document.getElementById('compare-grid').style.display = 'none';
    show('compare-loading');
    lockConsult(true);

    try {
      const [rOff, rOn] = await Promise.all([
        window.ClinicAuth.authFetch(`${API}/doctor/visit`, {
          method: 'POST',
          body: JSON.stringify({ patient_id: pid, symptoms: sym, use_memory: false }),
        }),
        window.ClinicAuth.authFetch(`${API}/doctor/visit`, {
          method: 'POST',
          body: JSON.stringify({ patient_id: pid, symptoms: sym, use_memory: true }),
        }),
      ]);
      if (!rOff.ok || !rOn.ok) { showFormErr('Server error during comparison'); hide('compare-card'); return; }
      const [dOff, dOn] = await Promise.all([rOff.json(), rOn.json()]);
      const medDiff = dOff.prescription?.medicine_name !== dOn.prescription?.medicine_name;

      document.getElementById('cmp-without').innerHTML = formatCmp(dOff, false, medDiff);
      document.getElementById('cmp-with').innerHTML = formatCmp(dOn, true, medDiff);
      document.getElementById('compare-grid').style.display = 'grid';
    } catch (e) {
      showFormErr(e.message); hide('compare-card');
    } finally {
      hide('compare-loading'); lockConsult(false);
    }
  }

  function formatCmp(d, hasMem, highlightMed) {
    const alertHtml = (d.alert || d.warning)
      ? `<div class="alert alert-red" style="margin-bottom:8px;font-size:12px;padding:6px 10px;"><svg class="i i-sm" viewBox="0 0 24 24" style="flex-shrink:0;"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10"/><path d="M12 8v4"/><path d="M12 16h.01"/></svg> ${escapeHtml(d.alert || d.warning)}</div>`
      : '';

    const summary = escapeHtml(d.summary || d.ai_diagnosis || '—');
    const rxList = d.rx || [];
    let rxHtml;
    if (rxList.length > 0) {
      rxHtml = rxList.map((r) => {
        const safeDrug = escapeHtml(r.drug);
        const name = highlightMed ? `<span class="diff-highlight">${safeDrug}</span>` : safeDrug;
        return `<div style="font-size:13px;font-weight:600;color:var(--primary);">${name}</div><div style="font-size:12px;color:var(--muted);">${escapeHtml(r.dose)} ${escapeHtml(r.frequency)} × ${escapeHtml(r.duration)}</div>`;
      }).join('');
    } else {
      const medName = escapeHtml(d.prescription?.medicine_name || '—');
      const name = highlightMed ? `<span class="diff-highlight">${medName}</span>` : medName;
      rxHtml = `<div style="font-size:13px;font-weight:600;color:var(--primary);">${name}</div><div style="font-size:12px;color:var(--muted);">${escapeHtml(d.prescription?.dosage || '—')}</div>`;
    }

    const memFacts = d.memory_facts || [];
    let memHtml;
    if (hasMem && memFacts.length > 0) {
      memHtml = '<div class="chip-list" style="margin-top:6px;">' + memFacts.slice(0, 3).map((f) => `<span class="chip" style="font-size:11px;">${escapeHtml(f)}</span>`).join('') + '</div>';
    } else if (hasMem) {
      memHtml = '<div style="font-size:11px;color:var(--muted);margin-top:4px;">No memories recalled</div>';
    } else {
      memHtml = '<div style="font-size:11px;color:var(--warn);margin-top:4px;">Memory disabled</div>';
    }

    return `
      ${alertHtml}
      <div style="font-size:13px;font-weight:600;margin-bottom:6px;line-height:1.3;">${summary}</div>
      <div class="result-label">Prescription</div>
      ${rxHtml}
      ${memHtml}
    `;
  }

  async function loadRisk() {
    const pid = document.getElementById('pid').value;
    if (!pid) { showFormErr('Select a patient first.'); return; }
    const btn = document.getElementById('btn-risk');
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner"></span> Synthesizing…';
    hide('risk-err'); hide('risk-result');
    show('risk-loading');

    try {
      const res = await window.ClinicAuth.authFetch(`${API}/patient/${encodeURIComponent(pid)}/summary`);
      if (!res.ok) {
        const d = await res.json().catch(() => ({}));
        setText('risk-err-text', d.detail || `Error ${res.status}`);
        show('risk-err');
        return;
      }
      const data = await res.json();
      const s = data.structured || {};
      const container = document.getElementById('risk-result');
      container.textContent = '';

      if (s.headline) {
        const hl = document.createElement('div');
        hl.className = 'risk-headline';
        hl.textContent = s.headline;
        container.appendChild(hl);
      }
      if (Array.isArray(s.risks) && s.risks.length > 0) {
        const lbl = document.createElement('div');
        lbl.className = 'result-label';
        lbl.style.marginTop = '8px';
        lbl.textContent = 'Risks';
        container.appendChild(lbl);
        const ul = document.createElement('ul');
        ul.className = 'risk-list';
        s.risks.forEach((r) => { const li = document.createElement('li'); li.textContent = r; ul.appendChild(li); });
        container.appendChild(ul);
      }
      if (Array.isArray(s.trends) && s.trends.length > 0) {
        const lbl = document.createElement('div');
        lbl.className = 'result-label';
        lbl.style.marginTop = '8px';
        lbl.textContent = 'Trends';
        container.appendChild(lbl);
        const ul = document.createElement('ul');
        ul.className = 'risk-list';
        s.trends.forEach((t) => { const li = document.createElement('li'); li.textContent = t; ul.appendChild(li); });
        container.appendChild(ul);
      }
      const fullText = s.full_text || data.summary || '';
      if (fullText) {
        const rawBtn = document.createElement('button');
        rawBtn.type = 'button';
        rawBtn.className = 'raw-toggle';
        rawBtn.style.marginTop = '8px';
        rawBtn.textContent = 'Show details';
        const rawDiv = document.createElement('div');
        rawDiv.className = 'raw-text hide';
        rawDiv.textContent = fullText;
        rawBtn.addEventListener('click', () => {
          rawDiv.classList.toggle('hide');
          rawBtn.textContent = rawDiv.classList.contains('hide') ? 'Show details' : 'Hide details';
        });
        container.appendChild(rawBtn);
        container.appendChild(rawDiv);
      }
      if (!container.hasChildNodes()) {
        container.textContent = data.summary || 'No summary available.';
      }
      show('risk-result');
    } catch (e) {
      setText('risk-err-text', `Connection error: ${e.message}`);
      show('risk-err');
    } finally {
      hide('risk-loading');
      btn.disabled = false;
      btn.innerHTML = '<svg class="i i-sm" viewBox="0 0 24 24"><polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/></svg> Generate risk profile';
    }
  }

  async function loadPatients() {
    try {
      const res = await window.ClinicAuth.authFetch(`${API}/patients`);
      if (!res.ok) return;
      const data = await res.json();
      const patients = data.patients || [];
      hide('patients-loading');

      if (patients.length === 0) {
        show('patients-empty');
        return;
      }

      const tbody = document.getElementById('patients-body');
      tbody.innerHTML = patients.map((p) => {
        const visitDate = p.last_visit ? new Date(p.last_visit).toLocaleDateString() : '—';
        return `<tr>
          <td><strong>${escapeHtml(p.patient_id)}</strong></td>
          <td>${escapeHtml(p.last_medicine || '—')}</td>
          <td>${escapeHtml(p.last_dosage || '—')}</td>
          <td class="num">${escapeHtml(p.visit_count || 0)}</td>
          <td class="text-muted">${escapeHtml(visitDate)}</td>
        </tr>`;
      }).join('');
      show('patients-table');

      const badge = document.getElementById('nav-patient-count');
      badge.textContent = patients.length;
      badge.style.display = 'flex';
    } catch (e) {
      console.warn('loadPatients error:', e);
    }
  }

  async function loadPending() {
    try {
      const res = await window.ClinicAuth.authFetch(`${API}/pharmacy/pending`);
      if (!res.ok) return;
      const data = await res.json();
      const list = data.pending || [];
      hide('pending-loading');

      const badge = document.getElementById('nav-pending-count');
      if (list.length > 0) {
        badge.textContent = list.length;
        badge.style.display = 'flex';
      } else {
        badge.style.display = 'none';
      }

      if (list.length === 0) {
        show('pending-empty');
        hide('pending-cards');
      } else {
        hide('pending-empty');
        const container = document.getElementById('pending-cards');
        container.innerHTML = list.map((p) => {
          const patientName = PATIENTS[p.patient_id]?.name || p.patient_id;
          const itemsLabel = Array.isArray(p.items) && p.items.length > 1
            ? p.items.map((it) => it.medicine_name).join(' + ')
            : p.medicine_name;
          return `
          <div class="rx-card">
            <div class="rx-card-patient">
              <svg class="i i-sm" viewBox="0 0 24 24" style="color:var(--muted);"><path d="M19 21v-2a4 4 0 0 0-4-4H9a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/></svg>
              ${escapeHtml(patientName)}
            </div>
            <div class="rx-card-drug">${escapeHtml(itemsLabel)}</div>
            <div class="rx-card-dose">${escapeHtml(p.dosage || '—')}</div>
            <div class="rx-card-time" style="font-family:monospace;">${escapeHtml(p.prescription_id)}</div>
            <div class="rx-card-footer">
              <span class="status-pill pill-pending">Awaiting</span>
              <span style="flex:1;"></span>
              <button class="btn btn-green btn-sm dispense-action-btn" data-rx-id="${escapeHtml(p.prescription_id)}" id="disp-${escapeHtml(p.prescription_id)}">
                <svg class="i i-sm" viewBox="0 0 24 24" style="stroke:#fff;"><polyline points="20 6 9 17 4 12"/></svg>
                Dispense
              </button>
            </div>
          </div>`;
        }).join('');
        container.querySelectorAll('.dispense-action-btn').forEach((btn) => {
          btn.addEventListener('click', () => doDispense(btn.getAttribute('data-rx-id'), btn));
        });
        show('pending-cards');
      }
    } catch (e) {
      console.warn('loadPending error:', e);
    }

    if (pendingTimer) clearTimeout(pendingTimer);
    if (document.getElementById('page-pharmacy').classList.contains('active') && window.ClinicAuth.getSession()) {
      pendingTimer = setTimeout(loadPending, 5000);
    }
  }

  function showDispenseMsg(type, msgText) {
    const el = document.getElementById('dispense-msg');
    el.className = `alert alert-${type}`;
    el.textContent = msgText;
    show('dispense-msg');
    setTimeout(() => hide('dispense-msg'), 8000);
  }

  async function doDispense(rxId, btnEl) {
    btnEl.disabled = true;
    btnEl.innerHTML = '<span class="spinner spinner-white"></span>';
    hide('dispense-msg');

    try {
      const res = await window.ClinicAuth.authFetch(`${API}/pharmacy/dispense`, {
        method: 'POST',
        headers: { 'Idempotency-Key': `dispense:${rxId}` },
        body: JSON.stringify({ prescription_id: rxId }),
      });
      const data = await res.json();
      if (!res.ok) {
        showDispenseMsg('red', String(data.detail || 'Dispense failed'));
        btnEl.disabled = false;
        btnEl.textContent = 'Dispense';
        return;
      }

      const patientLabel = PATIENTS[data.patient_id]?.name || data.patient_id;
      showDispenseMsg('green', `Dispensed ${data.dispensed_medicine} for ${patientLabel}. Inventory updated.`);
      if (data.stock_warning) {
        showToast(`Restock alert: ${data.dispensed_medicine}`, 'amber', 5000);
      }

      loadPending();
      loadInventory();
    } catch (e) {
      showDispenseMsg('red', e.message);
      btnEl.disabled = false;
      btnEl.textContent = 'Dispense';
    }
  }

  async function loadInventory() {
    try {
      const res = await window.ClinicAuth.authFetch(`${API}/inventory`);
      if (!res.ok) return;
      const data = await res.json();
      _inventoryData = data.inventory || [];
      hide('inv-loading');
      renderInventory(_inventoryData);

      const lowCount = _inventoryData.filter((m) => m.quantity <= m.reorder_threshold).length;
      const badge = document.getElementById('nav-low-stock');
      if (lowCount > 0) {
        badge.textContent = lowCount;
        badge.style.display = 'flex';
      } else {
        badge.style.display = 'none';
      }
    } catch (e) {
      console.warn('loadInventory error:', e);
    }
  }

  function renderInventory(inv) {
    const tbody = document.getElementById('inv-body');
    if (inv.length === 0) {
      tbody.innerHTML = '<tr><td colspan="4" style="text-align:center;color:var(--muted);padding:20px;">No matching medicines</td></tr>';
      show('inv-table');
      return;
    }
    tbody.innerHTML = inv.map((m) => {
      const out = m.quantity === 0;
      const low = m.quantity <= m.reorder_threshold;
      let statusHtml, rowBg;
      if (out) {
        statusHtml = '<span style="display:inline-block;font-size:10px;font-weight:700;padding:3px 10px;border-radius:100px;background:var(--red-lt);color:var(--red);text-transform:uppercase;letter-spacing:.04em;">Out of Stock</span>';
        rowBg = 'background:var(--red-lt);';
      } else if (low) {
        statusHtml = '<span style="display:inline-block;font-size:10px;font-weight:700;padding:3px 10px;border-radius:100px;background:var(--amber-lt);color:var(--amber);text-transform:uppercase;letter-spacing:.04em;">Low Stock</span>';
        rowBg = '';
      } else {
        statusHtml = '<span style="display:inline-block;font-size:10px;font-weight:700;padding:3px 10px;border-radius:100px;background:var(--green-lt);color:var(--green);text-transform:uppercase;letter-spacing:.04em;">In Stock</span>';
        rowBg = '';
      }
      return `<tr style="${rowBg}"><td>${escapeHtml(m.medicine_name)}</td><td class="num">${escapeHtml(m.quantity)}</td><td class="num">${escapeHtml(m.reorder_threshold)}</td><td>${statusHtml}</td></tr>`;
    }).join('');
    show('inv-table');
  }

  function filterInventory() {
    const q = document.getElementById('inv-search').value.toLowerCase();
    const lowOnly = document.getElementById('inv-low-only').checked;
    let filtered = _inventoryData;
    if (q) filtered = filtered.filter((m) => m.medicine_name.toLowerCase().includes(q));
    if (lowOnly) filtered = filtered.filter((m) => m.quantity <= m.reorder_threshold);
    renderInventory(filtered);
  }

  async function updateStats() {
    if (!window.ClinicAuth.getSession()) return;
    try {
      const pRes = await window.ClinicAuth.authFetch(`${API}/pharmacy/pending`);
      if (pRes.ok) {
        const pData = await pRes.json();
        document.getElementById('stat-pending').textContent = (pData.pending || []).length;
      }
      const iRes = await window.ClinicAuth.authFetch(`${API}/inventory`);
      if (iRes.ok) {
        const iData = await iRes.json();
        const inv = iData.inventory || [];
        document.getElementById('stat-low-stock').textContent =
          inv.filter((m) => m.quantity <= m.reorder_threshold).length;
      }
      const ptRes = await window.ClinicAuth.authFetch(`${API}/patients`);
      if (ptRes.ok) {
        const ptData = await ptRes.json();
        const totalVisits = (ptData.patients || []).reduce((sum, p) => sum + (p.visit_count || 0), 0);
        document.getElementById('stat-consults').textContent = totalVisits;
      }
      document.getElementById('stat-alerts').textContent = _safetyAlertCount;
    } catch (e) {
      console.warn('updateStats error:', e);
    }
  }

  async function checkHealthUI() {
    const data = await window.ClinicAuth.checkHealth();
    const hi = data.integrations || {};

    const hDot = document.querySelector('#status-hindsight .status-dot');
    if (hDot) {
      hDot.className = `status-dot ${hi.hindsight ? 'dot-green dot-pulse' : 'dot-red'}`;
      document.querySelector('#status-hindsight').lastChild.textContent = hi.hindsight ? ' Hindsight connected' : ' Hindsight offline';
    }
    const aDot = document.querySelector('#status-ai .status-dot');
    if (aDot) {
      aDot.className = `status-dot ${hi.groq ? 'dot-green dot-pulse' : 'dot-red'}`;
      document.querySelector('#status-ai').lastChild.textContent = hi.groq ? ' AI online' : ' AI offline';
    }
    if (data.demo_mode) {
      document.getElementById('status-demo').style.display = 'flex';
      document.getElementById('demo-tag').style.display = 'inline-flex';
    }
  }

  /* ── Wire events & boot ── */
  document.addEventListener('DOMContentLoaded', () => {
    document.getElementById('tab-doctor').addEventListener('click', () => switchTab('doctor'));
    document.getElementById('tab-patients').addEventListener('click', () => switchTab('patients'));
    document.getElementById('tab-pharmacy').addEventListener('click', () => switchTab('pharmacy'));
    document.getElementById('tab-inventory').addEventListener('click', () => switchTab('inventory'));
    document.getElementById('btn-sidebar-toggle').addEventListener('click', toggleSidebar);
    document.getElementById('btn-story-expand').addEventListener('click', toggleStoryDetail);
    document.getElementById('btn-demo-story').addEventListener('click', runDemoStory);
    document.getElementById('pid').addEventListener('change', onPatientChange);
    document.getElementById('btn-consult').addEventListener('click', doVisit);
    document.getElementById('btn-compare').addEventListener('click', doCompare);
    document.getElementById('btn-risk').addEventListener('click', loadRisk);
    document.getElementById('btn-approve').addEventListener('click', doApprove);
    document.getElementById('btn-reject').addEventListener('click', confirmReject);
    document.getElementById('btn-toggle-raw').addEventListener('click', toggleRaw);
    document.getElementById('inv-search').addEventListener('input', filterInventory);
    document.getElementById('inv-low-only').addEventListener('change', filterInventory);

    checkHealthUI();
    window.ClinicAuth.init({
      preferredRole: 'doctor',
      onAuthChange: () => {
        loadPending();
        loadInventory();
        updateStats();
      },
    });
  });
})();
