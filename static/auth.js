/* Shared authentication & authorized fetch helper for Clinic Memory UIs. */
(function (global) {
  'use strict';

  const STORAGE_KEY = 'clinic_auth_session';
  const LEGACY_KEYS = ['clinic_jwt'];
  let _healthCache = null;
  let _pendingLoginPromise = null;
  let _onAuthChange = null;
  let _preferredRole = 'doctor';

  function escapeHtml(val) {
    return String(val ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function _decodeJwtPayload(token) {
    try {
      const part = String(token || '').split('.')[1];
      if (!part) return null;
      const b64 = part.replace(/-/g, '+').replace(/_/g, '/');
      const padded = b64 + '==='.slice((b64.length + 3) % 4);
      const parsed = JSON.parse(atob(padded));
      if (parsed && typeof parsed === 'object') {
        return parsed;
      }
    } catch (_e) {
      return null;
    }
    return null;
  }

  function _isTokenExpired(payload) {
    if (!payload || typeof payload.exp !== 'number') return false;
    return Date.now() / 1000 >= payload.exp - 5;
  }

  function getSession() {
    try {
      const raw = sessionStorage.getItem(STORAGE_KEY);
      if (raw) {
        const parsed = JSON.parse(raw);
        if (parsed && parsed.token) {
          const claims = _decodeJwtPayload(parsed.token);
          if (claims && !_isTokenExpired(claims)) {
            return {
              token: parsed.token,
              username: claims.sub || parsed.username || 'user',
              role: claims.role || parsed.role || 'staff',
            };
          }
          clearSession();
        }
      }
      for (const k of LEGACY_KEYS) {
        const legacyTok = sessionStorage.getItem(k) || localStorage.getItem(k);
        if (legacyTok) {
          const claims = _decodeJwtPayload(legacyTok);
          if (claims && !_isTokenExpired(claims)) {
            const s = { token: legacyTok, username: claims.sub || 'user', role: claims.role || 'staff' };
            sessionStorage.setItem(STORAGE_KEY, JSON.stringify(s));
            return s;
          }
        }
      }
    } catch (_e) {
      return null;
    }
    return null;
  }

  function setSession(token) {
    const claims = _decodeJwtPayload(token) || {};
    const session = {
      token,
      username: claims.sub || 'user',
      role: claims.role || 'staff',
    };
    try {
      sessionStorage.setItem(STORAGE_KEY, JSON.stringify(session));
    } catch (_e) {
      /* ignore storage quota failures */
    }
    _renderAuthPill();
    if (typeof _onAuthChange === 'function') {
      try {
        _onAuthChange(session);
      } catch (_e) {
        /* ignore listener errors */
      }
    }
    return session;
  }

  function clearSession() {
    try {
      sessionStorage.removeItem(STORAGE_KEY);
      for (const k of LEGACY_KEYS) {
        sessionStorage.removeItem(k);
        localStorage.removeItem(k);
      }
    } catch (_e) {
      /* ignore */
    }
    _renderAuthPill();
  }

  async function checkHealth(force) {
    if (_healthCache && !force) return _healthCache;
    try {
      const res = await fetch('/health');
      if (res.ok) {
        _healthCache = await res.json();
        return _healthCache;
      }
    } catch (_e) {
      /* ignore network hiccup */
    }
    return { status: 'unknown', demo_mode: false, integrations: {} };
  }

  function _ensureStyles() {
    if (document.getElementById('clinic-auth-styles')) return;
    const style = document.createElement('style');
    style.id = 'clinic-auth-styles';
    style.textContent = [
      '.ca-pill{display:inline-flex;align-items:center;gap:8px;font-size:12px;font-weight:500;padding:4px 10px;border-radius:999px;background:#f1f5f9;color:#0f172a;border:1px solid #e2e8f0;font-family:inherit;}',
      '.ca-pill-btn{border:none;background:transparent;color:#0f766e;font-weight:600;font-size:11px;cursor:pointer;padding:2px 6px;border-radius:6px;font-family:inherit;transition:background 120ms ease,transform 100ms ease;}',
      '.ca-pill-btn:hover{background:#e6f4f1;}',
      '.ca-pill-btn:active{transform:scale(0.96);}',
      '.ca-backdrop{position:fixed;inset:0;background:rgba(15,23,42,0.45);backdrop-filter:blur(4px);z-index:2000;display:flex;align-items:center;justify-content:center;padding:16px;}',
      '.ca-modal{width:100%;max-width:380px;background:#ffffff;border:1px solid #e2e8f0;border-radius:14px;box-shadow:0 20px 50px rgba(15,23,42,0.18);padding:24px;font-family:Inter,system-ui,-apple-system,sans-serif;color:#0f172a;}',
      '.ca-title{font-size:17px;font-weight:700;letter-spacing:-0.01em;margin-bottom:4px;}',
      '.ca-sub{font-size:13px;color:#64748b;margin-bottom:16px;line-height:1.4;}',
      '.ca-lbl{display:block;font-size:11px;font-weight:600;color:#475569;text-transform:uppercase;letter-spacing:0.05em;margin-bottom:4px;}',
      '.ca-inp{width:100%;height:38px;padding:0 12px;border:1px solid #cbd5e1;border-radius:8px;font-size:14px;font-family:inherit;margin-bottom:12px;color:#0f172a;background:#fff;}',
      '.ca-inp:focus{outline:none;border-color:#0f766e;box-shadow:0 0 0 3px rgba(15,118,110,0.14);}',
      '.ca-err{font-size:12px;color:#b42318;background:#fef3f2;border:1px solid #fecdca;border-radius:8px;padding:8px 10px;margin-bottom:12px;display:none;}',
      '.ca-err.show{display:block;}',
      '.ca-submit{width:100%;height:40px;border:none;border-radius:9px;background:#0f766e;color:#fff;font-size:14px;font-weight:600;cursor:pointer;font-family:inherit;transition:background 150ms ease,transform 100ms ease;}',
      '.ca-submit:hover:not(:disabled){background:#0d6560;}',
      '.ca-submit:active:not(:disabled){transform:scale(0.98);}',
      '.ca-submit:disabled{opacity:0.55;cursor:not-allowed;}',
      '.ca-demo-box{margin-top:16px;padding-top:14px;border-top:1px solid #e2e8f0;}',
      '.ca-demo-lbl{font-size:11px;font-weight:600;color:#64748b;text-transform:uppercase;letter-spacing:0.05em;margin-bottom:8px;}',
      '.ca-demo-row{display:flex;gap:8px;}',
      '.ca-demo-btn{flex:1;height:34px;border:1px solid #cbd5e1;background:#f8fafc;color:#0f172a;border-radius:8px;font-size:12px;font-weight:600;cursor:pointer;font-family:inherit;transition:all 120ms ease;}',
      '.ca-demo-btn:hover{border-color:#0f766e;color:#0f766e;background:#e6f4f1;}',
      '.ca-demo-btn:active{transform:scale(0.97);}',
      '@media (prefers-reduced-motion: reduce){.ca-pill-btn,.ca-submit,.ca-demo-btn{transition:none !important;}}',
    ].join('');
    document.head.appendChild(style);
  }

  function _renderAuthPill() {
    _ensureStyles();
    const host = document.getElementById('clinic-auth-pill');
    if (!host) return;
    host.textContent = '';

    const session = getSession();
    const wrap = document.createElement('span');
    wrap.className = 'ca-pill';

    const label = document.createElement('span');
    label.textContent = session
      ? `${session.username} (${session.role})`
      : 'Not signed in';
    wrap.appendChild(label);

    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'ca-pill-btn';
    btn.textContent = session ? 'Switch' : 'Sign in';
    btn.addEventListener('click', () => {
      openLoginModal({ reason: session ? 'Switch clinic account' : 'Sign in to continue' });
    });
    wrap.appendChild(btn);

    if (session) {
      const outBtn = document.createElement('button');
      outBtn.type = 'button';
      outBtn.className = 'ca-pill-btn';
      outBtn.textContent = 'Sign out';
      outBtn.addEventListener('click', () => {
        clearSession();
        openLoginModal({ reason: 'Signed out. Please sign in.' });
      });
      wrap.appendChild(outBtn);
    }

    host.appendChild(wrap);
  }

  function _mountPillContainer(mountTarget) {
    if (document.getElementById('clinic-auth-pill')) {
      _renderAuthPill();
      return;
    }
    const target =
      (mountTarget && document.querySelector(mountTarget)) ||
      document.querySelector('.topbar');
    if (!target) return;
    const holder = document.createElement('div');
    holder.id = 'clinic-auth-pill';
    target.appendChild(holder);
    _renderAuthPill();
  }

  async function _loginWithCredentials(username, password) {
    const res = await fetch('/auth/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ username, password }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.detail || `Authentication failed (${res.status})`);
    }
    if (!data.access_token) {
      throw new Error('Server did not return an access token');
    }
    return setSession(data.access_token);
  }

  function closeLoginModal() {
    const existing = document.getElementById('clinic-auth-modal');
    if (existing) existing.remove();
  }

  function openLoginModal(options) {
    const opts = options || {};
    if (_pendingLoginPromise) return _pendingLoginPromise;
    _ensureStyles();
    closeLoginModal();

    _pendingLoginPromise = (async () => {
      const health = await checkHealth();
      return new Promise((resolve) => {
        const backdrop = document.createElement('div');
        backdrop.id = 'clinic-auth-modal';
        backdrop.className = 'ca-backdrop';
        backdrop.setAttribute('role', 'dialog');
        backdrop.setAttribute('aria-modal', 'true');
        backdrop.setAttribute('aria-labelledby', 'ca-modal-title');

        const modal = document.createElement('div');
        modal.className = 'ca-modal';

        const title = document.createElement('div');
        title.id = 'ca-modal-title';
        title.className = 'ca-title';
        title.textContent = 'Sign in to Clinic Memory';
        modal.appendChild(title);

        const sub = document.createElement('div');
        sub.className = 'ca-sub';
        sub.textContent = opts.reason || 'Enter your clinic username and password to obtain a Bearer session.';
        modal.appendChild(sub);

        const errEl = document.createElement('div');
        errEl.className = 'ca-err';
        modal.appendChild(errEl);

        const form = document.createElement('form');

        const uLbl = document.createElement('label');
        uLbl.className = 'ca-lbl';
        uLbl.setAttribute('for', 'ca-username');
        uLbl.textContent = 'Username';
        form.appendChild(uLbl);

        const uInp = document.createElement('input');
        uInp.id = 'ca-username';
        uInp.type = 'text';
        uInp.className = 'ca-inp';
        uInp.autocomplete = 'username';
        uInp.required = true;
        form.appendChild(uInp);

        const pLbl = document.createElement('label');
        pLbl.className = 'ca-lbl';
        pLbl.setAttribute('for', 'ca-password');
        pLbl.textContent = 'Password';
        form.appendChild(pLbl);

        const pInp = document.createElement('input');
        pInp.id = 'ca-password';
        pInp.type = 'password';
        pInp.className = 'ca-inp';
        pInp.autocomplete = 'current-password';
        pInp.required = true;
        form.appendChild(pInp);

        const submitBtn = document.createElement('button');
        submitBtn.type = 'submit';
        submitBtn.className = 'ca-submit';
        submitBtn.textContent = 'Sign In';
        form.appendChild(submitBtn);

        const finish = (session) => {
          closeLoginModal();
          _pendingLoginPromise = null;
          resolve(session);
        };

        form.addEventListener('submit', async (ev) => {
          ev.preventDefault();
          errEl.classList.remove('show');
          submitBtn.disabled = true;
          submitBtn.textContent = 'Signing in…';
          try {
            const session = await _loginWithCredentials(uInp.value.trim(), pInp.value);
            finish(session);
          } catch (err) {
            errEl.textContent = err && err.message ? err.message : 'Sign-in failed';
            errEl.classList.add('show');
            submitBtn.disabled = false;
            submitBtn.textContent = 'Sign In';
          }
        });

        modal.appendChild(form);

        if (health && health.demo_mode === true) {
          const demoBox = document.createElement('div');
          demoBox.className = 'ca-demo-box';

          const demoLbl = document.createElement('div');
          demoLbl.className = 'ca-demo-lbl';
          demoLbl.textContent = 'Demo Quick Sign-In';
          demoBox.appendChild(demoLbl);

          const demoRow = document.createElement('div');
          demoRow.className = 'ca-demo-row';

          const demos = [
            { label: 'Doctor', user: 'doctor_demo' },
            { label: 'Pharmacist', user: 'pharmacist_demo' },
            { label: 'Owner', user: 'owner_demo' },
          ];

          demos.forEach((d) => {
            const dBtn = document.createElement('button');
            dBtn.type = 'button';
            dBtn.className = 'ca-demo-btn';
            dBtn.textContent = d.label;
            dBtn.addEventListener('click', async () => {
              errEl.classList.remove('show');
              dBtn.disabled = true;
              try {
                const session = await _loginWithCredentials(d.user, 'demo1234');
                finish(session);
              } catch (err) {
                errEl.textContent = err && err.message ? err.message : 'Demo login failed';
                errEl.classList.add('show');
                dBtn.disabled = false;
              }
            });
            demoRow.appendChild(dBtn);
          });

          demoBox.appendChild(demoRow);
          modal.appendChild(demoBox);
        }

        backdrop.appendChild(modal);
        document.body.appendChild(backdrop);
        uInp.focus();
      });
    })();

    return _pendingLoginPromise;
  }

  async function ensureSession(preferredRole) {
    let session = getSession();
    if (!session) {
      session = await openLoginModal({
        reason: `Sign in (${preferredRole || _preferredRole} access required)`,
      });
    }
    return session;
  }

  async function authFetch(url, options) {
    const opts = Object.assign({}, options || {});
    let session = await ensureSession();
    const headers = Object.assign({}, opts.headers || {});
    if (session && session.token) {
      headers['Authorization'] = `Bearer ${session.token}`;
    }
    if (typeof opts.body === 'string' && !headers['Content-Type']) {
      headers['Content-Type'] = 'application/json';
    }
    opts.headers = headers;

    const res = await fetch(url, opts);
    if (res.status === 401) {
      clearSession();
      session = await openLoginModal({ reason: 'Session expired or unauthorized — please sign in.' });
      if (session && session.token) {
        opts.headers['Authorization'] = `Bearer ${session.token}`;
        return fetch(url, opts);
      }
    }
    return res;
  }

  async function init(config) {
    const cfg = config || {};
    _preferredRole = cfg.preferredRole || 'doctor';
    _onAuthChange = cfg.onAuthChange || null;
    _mountPillContainer(cfg.mountTarget);
    await checkHealth();
    const session = getSession();
    if (!session) {
      await openLoginModal({ reason: 'Please sign in with your clinic account.' });
      return getSession();
    }
    if (typeof _onAuthChange === 'function') {
      _onAuthChange(session);
    }
    return session;
  }

  global.ClinicAuth = {
    escapeHtml,
    checkHealth,
    getSession,
    setSession,
    clearSession,
    openLoginModal,
    closeLoginModal,
    ensureSession,
    authFetch,
    init,
  };
})(window);
