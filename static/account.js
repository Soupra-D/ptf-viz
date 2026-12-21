/* Folio login, account and user-management page. */
'use strict';

const $ = (selector, root = document) => root.querySelector(selector);

function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, ch => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[ch]));
}

async function readJson(response) {
  const text = await response.text();
  if (!text) return null;
  try {
    return JSON.parse(text);
  } catch (_) {
    return null;
  }
}

function formatDateTime(value) {
  if (!value) return 'Never';
  if (/^\d+$/.test(String(value))) {
    const date = new Date(Number(value) * 1000);
    return Number.isNaN(date.getTime()) ? '—' : date.toLocaleString();
  }
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString();
}

function formatSession(value) {
  const date = new Date(Number(value) * 1000);
  return Number.isNaN(date.getTime()) ? '—' : date.toLocaleString();
}

function safeNext() {
  const raw = new URLSearchParams(location.search).get('next') || '/';
  if (!raw.startsWith('/') || raw.startsWith('//') || raw.includes('\\')) return '/';
  return raw;
}

// ---------------------------------------------------------------------------
// Login / first-run setup
// ---------------------------------------------------------------------------

function initLoginPage() {
  const form = $('#loginForm');
  const notice = $('#authNotice');
  const eyebrow = $('#authEyebrow');
  const title = $('#authTitle');
  const subtitle = $('#authSubtitle');
  const nameInput = $('#loginName');
  const passwordInput = $('#loginPassword');
  const confirmField = $('#confirmField');
  const confirmInput = $('#loginConfirm');
  const passwordHint = $('#passwordHint');
  const submit = $('#loginSubmit');
  let setupMode = false;

  const showNotice = (message, isError = false) => {
    notice.hidden = !message;
    notice.textContent = message || '';
    notice.classList.toggle('error', !!isError);
  };

  const params = new URLSearchParams(location.search);
  if (params.get('changed')) showNotice('Password changed. Sign in with your new password.');
  if (params.get('loggedout')) showNotice('You have been signed out.');

  const applyMode = required => {
    setupMode = required;
    eyebrow.textContent = setupMode ? 'First-run setup' : 'Welcome back';
    title.textContent = setupMode ? 'Create your admin account' : 'Sign in to Folio';
    subtitle.textContent = setupMode
      ? 'Create the first administrator for this workspace. You can add more users afterwards.'
      : 'Enter your username and password to open your portfolio.';
    confirmField.hidden = !setupMode;
    passwordHint.hidden = !setupMode;
    confirmInput.required = setupMode;
    passwordInput.autocomplete = setupMode ? 'new-password' : 'current-password';
    submit.textContent = setupMode ? 'Create admin account' : 'Sign in';
  };

  async function loadStatus() {
    try {
      const response = await fetch('/api/auth/status');
      const data = await readJson(response);
      if (!response.ok) throw new Error((data && data.error) || 'Could not load sign-in status');
      if (data.authenticated) {
        location.replace(
          data.user && data.user.must_change_password
            ? '/account.html?must_change=1'
            : safeNext()
        );
        return;
      }
      applyMode(!!data.setup_required);
    } catch (error) {
      showNotice('Cannot reach Folio: ' + error.message, true);
    }
  }

  form.addEventListener('submit', async event => {
    event.preventDefault();
    showNotice('');
    const name = nameInput.value.trim();
    const password = passwordInput.value;
    const confirm = confirmInput.value;
    if (!name) {
      showNotice('Enter a username.', true);
      nameInput.focus();
      return;
    }
    if (!password) {
      showNotice('Enter a password.', true);
      passwordInput.focus();
      return;
    }
    if (setupMode) {
      if (password.length < 12) {
        showNotice('Use a password of at least 12 characters.', true);
        passwordInput.focus();
        return;
      }
      if (password !== confirm) {
        showNotice('Passwords do not match.', true);
        confirmInput.focus();
        return;
      }
    }
    submit.disabled = true;
    const idleLabel = submit.textContent;
    submit.textContent = setupMode ? 'Creating account…' : 'Signing in…';
    try {
      const response = await fetch(setupMode ? '/api/auth/setup' : '/api/auth/login', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({name, password}),
      });
      const data = await readJson(response);
      if (!response.ok) throw new Error((data && data.error) || `Request failed (${response.status})`);
      location.replace(
        data && data.user && data.user.must_change_password
          ? '/account.html?must_change=1'
          : safeNext()
      );
    } catch (error) {
      showNotice(error.message, true);
      submit.disabled = false;
      submit.textContent = idleLabel;
    }
  });

  loadStatus();
}

// ---------------------------------------------------------------------------
// Account / admin page
// ---------------------------------------------------------------------------

function initAccountPage() {
  const notice = $('#accountNotice');
  const adminSection = $('#adminSection');
  const usersSection = $('#usersSection');
  const usersBody = $('#usersBody');
  let currentUser = null;
  let users = [];

  const showNotice = (message, kind = '') => {
    notice.hidden = !message;
    notice.textContent = message || '';
    notice.className = 'banner' + (kind ? ' ' + kind : '');
  };

  async function api(path, options = {}) {
    const opts = {headers: {}, ...options};
    if (opts.body !== undefined && typeof opts.body !== 'string') {
      opts.body = JSON.stringify(opts.body);
      opts.headers['Content-Type'] = 'application/json';
    }
    let response;
    try {
      response = await fetch(path, opts);
    } catch (error) {
      throw new Error('Cannot reach Folio: ' + error.message);
    }
    if (response.status === 401) {
      location.replace('/login.html?next=' + encodeURIComponent(location.pathname + location.search));
      throw new Error('Session expired. Sign in again.');
    }
    const data = await readJson(response);
    if (!response.ok) throw new Error((data && data.error) || `Request failed (${response.status})`);
    return data;
  }

  function renderIdentity() {
    $('#accountUsername').textContent = currentUser.name;
    $('#accountRole').textContent = currentUser.is_admin ? 'Administrator' : 'User';
    $('#accountRole').className = 'badge ' + (currentUser.is_admin ? 'blue' : 'neutral');
    $('#accountCreated').textContent = formatDateTime(currentUser.created_at);
    $('#accountLastLogin').textContent = formatDateTime(currentUser.last_login);
    $('#accountSession').textContent = formatSession(currentUser.session_expires);
  }

  function renderUsers() {
    if (!users.length) {
      usersBody.innerHTML = '<tr><td colspan="7" class="placeholder">No accounts found.</td></tr>';
      return;
    }
    usersBody.innerHTML = users.map(user => {
      const isSelf = currentUser && user.id === currentUser.id;
      const status = user.disabled
        ? '<span class="badge negative">Disabled</span>'
        : user.locked
          ? '<span class="badge amber">Locked</span>'
          : '<span class="badge positive">Active</span>';
      const role = user.is_admin
        ? '<span class="badge blue">Admin</span>'
        : '<span class="badge neutral">User</span>';
      const actions = [];
      if (user.locked) {
        actions.push(`<button class="btn ghost small" type="button" data-action="unlock" data-id="${user.id}">Unlock</button>`);
      }
      if (!isSelf) {
        actions.push(user.disabled
          ? `<button class="btn ghost small" type="button" data-action="enable" data-id="${user.id}">Enable</button>`
          : `<button class="btn ghost small" type="button" data-action="disable" data-id="${user.id}">Disable</button>`);
      }
      if (!isSelf) {
        actions.push(`<button class="btn ghost small" type="button" data-action="reset-password" data-id="${user.id}">Reset password</button>`);
      }
      if (!isSelf && user.id !== 1) {
        actions.push(`<button class="btn danger small" type="button" data-action="delete" data-id="${user.id}">Delete</button>`);
      }
      return `<tr>
        <td><strong>${esc(user.name)}</strong>${isSelf ? ' <span class="badge neutral sm">You</span>' : ''}</td>
        <td>${role}</td>
        <td>${status}</td>
        <td class="num">${Number(user.active_sessions || 0)}</td>
        <td>${esc(formatDateTime(user.last_login))}</td>
        <td>${esc(formatDateTime(user.created_at))}</td>
        <td class="right"><div class="user-actions">${actions.join('')}</div></td>
      </tr>`;
    }).join('');
  }

  async function loadUsers() {
    const data = await api('/api/users');
    users = data.users || [];
    renderUsers();
  }

  async function loadAccount() {
    try {
      currentUser = await api('/api/account');
      renderIdentity();
      const mustChange = !!currentUser.must_change_password;
      const isAdmin = !!currentUser.is_admin && !mustChange;
      adminSection.hidden = !isAdmin;
      usersSection.hidden = !isAdmin;
      document.querySelectorAll('.account-actions a.btn').forEach(link => {
        link.hidden = mustChange;
      });
      if (mustChange) {
        showNotice(
          'The initial password from the deployment environment must be changed before continuing.',
          'warn'
        );
        const current = $('#passwordForm').elements.current_password;
        if (current) current.focus();
      } else if (isAdmin) {
        await loadUsers();
      }
    } catch (error) {
      if (error.message !== 'Session expired. Sign in again.') showNotice(error.message, 'error');
    }
  }

  $('#createUserForm').addEventListener('submit', async event => {
    event.preventDefault();
    showNotice('');
    const form = event.target;
    const name = form.elements.name.value.trim();
    const password = form.elements.password.value;
    if (!name) {
      showNotice('Enter a username.', 'warn');
      form.elements.name.focus();
      return;
    }
    if (password.length < 12) {
      showNotice('Initial password must be at least 12 characters.', 'warn');
      form.elements.password.focus();
      return;
    }
    const button = form.querySelector('button[type="submit"]');
    button.disabled = true;
    try {
      await api('/api/users/create', {
        method: 'POST',
        body: {name, password, is_admin: form.elements.is_admin.checked},
      });
      form.reset();
      showNotice(`Created account “${name}”.`);
      await loadUsers();
    } catch (error) {
      showNotice(error.message, 'error');
    } finally {
      button.disabled = false;
    }
  });

  usersBody.addEventListener('click', async event => {
    const button = event.target.closest('button[data-action]');
    if (!button) return;
    const id = Number(button.dataset.id);
    const user = users.find(item => item.id === id);
    if (!user) return;
    const action = button.dataset.action;
    showNotice('');
    try {
      if (action === 'unlock') {
        await api('/api/users/unlock', {method: 'POST', body: {user_id: id}});
        showNotice(`Unlocked ${user.name}.`);
      } else if (action === 'disable') {
        if (!confirm(`Disable ${user.name} and sign them out?`)) return;
        await api('/api/users/disable', {method: 'POST', body: {user_id: id}});
        showNotice(`Disabled ${user.name}.`);
      } else if (action === 'enable') {
        await api('/api/users/enable', {method: 'POST', body: {user_id: id}});
        showNotice(`Enabled ${user.name}.`);
      } else if (action === 'reset-password') {
        const password = prompt(`New password for ${user.name} (at least 12 characters):`);
        if (password === null) return;
        if (password.length < 12) {
          showNotice('Password must be at least 12 characters.', 'warn');
          return;
        }
        await api('/api/users/reset-password', {
          method: 'POST',
          body: {user_id: id, password},
        });
        showNotice(`Reset password for ${user.name}. Active sessions were signed out.`);
      } else if (action === 'delete') {
        if (!confirm(`Delete ${user.name} and their portfolio data? This cannot be undone.`)) return;
        await api('/api/users/delete', {method: 'POST', body: {user_id: id}});
        showNotice(`Deleted ${user.name}.`);
      } else {
        return;
      }
      await loadUsers();
      if (currentUser && currentUser.id === id) {
        currentUser = await api('/api/account');
        renderIdentity();
      }
    } catch (error) {
      if (error.message !== 'Session expired. Sign in again.') showNotice(error.message, 'error');
    }
  });

  $('#refreshUsersBtn').addEventListener('click', async () => {
    try {
      await loadUsers();
      showNotice('User list refreshed.');
    } catch (error) {
      if (error.message !== 'Session expired. Sign in again.') showNotice(error.message, 'error');
    }
  });

  $('#passwordForm').addEventListener('submit', async event => {
    event.preventDefault();
    showNotice('');
    const form = event.target;
    const current_password = form.elements.current_password.value;
    const new_password = form.elements.new_password.value;
    const confirm = form.elements.confirm.value;
    if (!current_password) {
      showNotice('Enter your current password.', 'warn');
      return;
    }
    if (new_password.length < 12) {
      showNotice('New password must be at least 12 characters.', 'warn');
      return;
    }
    if (new_password === current_password) {
      showNotice('New password must differ from your current password.', 'warn');
      return;
    }
    if (new_password !== confirm) {
      showNotice('New passwords do not match.', 'warn');
      return;
    }
    const button = form.querySelector('button[type="submit"]');
    button.disabled = true;
    try {
      await api('/api/account/password', {
        method: 'POST',
        body: {current_password, new_password, confirm},
      });
      location.replace('/login.html?changed=1');
    } catch (error) {
      showNotice(error.message, 'error');
      button.disabled = false;
    }
  });

  $('#logoutBtn').addEventListener('click', async event => {
    const button = event.target;
    button.disabled = true;
    try {
      await api('/api/auth/logout', {method: 'POST', body: {}});
      location.replace('/login.html?loggedout=1');
    } catch (error) {
      showNotice(error.message, 'error');
      button.disabled = false;
    }
  });

  loadAccount();
}

document.addEventListener('DOMContentLoaded', () => {
  if ($('#loginForm')) initLoginPage();
  else if ($('#accountPage')) initAccountPage();
});
