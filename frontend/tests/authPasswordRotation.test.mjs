import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const { transform } = require('sucrase');
const React = require('react');
const ReactDOMServer = require('react-dom/server');
const { MemoryRouter, Routes, Route } = require('react-router-dom');

const FRONTEND_ROOT = path.resolve(import.meta.dirname, '..');

function createStorageMock() {
  const store = new Map();
  return {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
    clear: () => store.clear(),
  };
}

globalThis.localStorage = createStorageMock();
globalThis.sessionStorage = createStorageMock();
globalThis.window = { __SRMP_CONFIG__: { VITE_API_URL: 'https://example.test/api/v1' } };

const moduleCache = new Map();

function loadFrontendModule(relOrAbsPath, overrides = {}) {
  const resolved = path.isAbsolute(relOrAbsPath)
    ? relOrAbsPath
    : path.resolve(FRONTEND_ROOT, relOrAbsPath);

  const candidates = [
    resolved,
    `${resolved}.ts`,
    `${resolved}.tsx`,
    `${resolved}.js`,
    path.join(resolved, 'index.ts'),
    path.join(resolved, 'index.tsx'),
  ];
  const filePath = candidates.find((p) => fs.existsSync(p) && fs.statSync(p).isFile());
  if (!filePath) {
    throw new Error(`Cannot resolve module: ${relOrAbsPath}`);
  }

  const cacheKey = `${filePath}::${Object.keys(overrides).sort().join(',')}`;
  if (moduleCache.has(cacheKey) && Object.keys(overrides).length === 0) {
    return moduleCache.get(cacheKey).exports;
  }

  const raw = fs.readFileSync(filePath, 'utf8').replaceAll('import.meta.env', '({})');
  const compiled = transform(raw, {
    transforms: ['typescript', 'jsx', 'imports'],
    jsxRuntime: 'automatic',
    filePath,
  }).code;

  const mod = { exports: {} };
  if (Object.keys(overrides).length === 0) {
    moduleCache.set(cacheKey, mod);
  }

  const localRequire = (spec) => {
    if (overrides[spec]) {
      return overrides[spec];
    }
    if (spec.startsWith('.')) {
      const target = path.resolve(path.dirname(filePath), spec);
      return loadFrontendModule(target, overrides);
    }
    return require(spec);
  };

  const fn = new vm.Script(
    `(function (exports, require, module, __filename, __dirname) {\n${compiled}\n})`,
    { filename: filePath }
  );
  fn.runInThisContext()(mod.exports, localRequire, mod, filePath, path.dirname(filePath));
  return mod.exports;
}

const {
  getDefaultRouteForUser,
  getProtectedRouteRedirect,
  validatePasswordChange,
  shouldBlockProtectedWebSocket,
} = loadFrontendModule('src/utils/authRouting.ts');

const { apiClient, authApi } = loadFrontendModule('src/services/api.ts');
const { AuthProvider } = loadFrontendModule('src/context/AuthContext.tsx');
const { ChangePasswordPage } = loadFrontendModule('src/pages/auth/ChangePasswordPage.tsx');

const pendingSuperAdmin = {
  id: 1,
  restaurant_id: null,
  email: 'superadmin@example.com',
  username: 'superadmin',
  full_name: 'Platform Super Administrator',
  role: 'PLATFORM_SUPER_ADMIN',
  is_active: true,
  must_change_password: true,
};

const activeSuperAdmin = {
  ...pendingSuperAdmin,
  must_change_password: false,
};

const activeOwner = {
  id: 2,
  restaurant_id: 10,
  email: 'owner@example.com',
  username: 'owner',
  full_name: 'Owner',
  role: 'RESTAURANT_OWNER',
  is_active: true,
  must_change_password: false,
};

const activeKitchen = {
  id: 3,
  restaurant_id: 10,
  email: 'chef@example.com',
  username: 'chef',
  full_name: 'Chef',
  role: 'KITCHEN',
  is_active: true,
  must_change_password: false,
};

const activeWaiter = {
  id: 4,
  restaurant_id: 10,
  email: 'waiter@example.com',
  username: 'waiter',
  full_name: 'Waiter',
  role: 'WAITER',
  is_active: true,
  must_change_password: false,
};

test('pending password rotation redirects all protected routes to /change-password without loops', () => {
  assert.equal(getDefaultRouteForUser(pendingSuperAdmin), '/change-password');
  assert.equal(
    getProtectedRouteRedirect(pendingSuperAdmin, false, '/platform', ['PLATFORM_SUPER_ADMIN']),
    '/change-password'
  );
  assert.equal(getProtectedRouteRedirect(pendingSuperAdmin, false, '/admin/overview'), '/change-password');
  assert.equal(getProtectedRouteRedirect(pendingSuperAdmin, false, '/kitchen'), '/change-password');
  assert.equal(getProtectedRouteRedirect(pendingSuperAdmin, false, '/staff'), '/change-password');

  const pendingKitchen = { ...activeKitchen, must_change_password: true };
  assert.equal(getProtectedRouteRedirect(pendingKitchen, false, '/kitchen'), '/change-password');

  // Staying on /change-password returns null to avoid redirect loops
  assert.equal(getProtectedRouteRedirect(pendingSuperAdmin, false, '/change-password'), null);

  // Unauthenticated callers redirect to /login
  assert.equal(getProtectedRouteRedirect(null, false, '/platform'), '/login');
  assert.equal(getProtectedRouteRedirect(null, false, '/admin/overview'), '/login');

  // While loading auth state, no premature redirect occurs
  assert.equal(getProtectedRouteRedirect(null, true, '/platform'), null);
});

test('ProtectedRoute component renders Navigate to /change-password for pending users and permits active super-admin on /platform', () => {
  const realRrd = require('react-router-dom');
  const mockedRrd = {
    ...realRrd,
    Navigate: ({ to }) => React.createElement('div', { 'data-navigate-to': to }, `REDIRECT:${to}`),
  };

  const { ProtectedRoute } = loadFrontendModule('src/components/ProtectedRoute.tsx', {
    '../context/AuthContext': {
      useAuth: () => ({ user: pendingSuperAdmin, loading: false }),
    },
    'react-router-dom': mockedRrd,
  });

  const redirectedHtml = ReactDOMServer.renderToStaticMarkup(
    React.createElement(
      MemoryRouter,
      { initialEntries: ['/platform'] },
      React.createElement(
        Routes,
        null,
        React.createElement(Route, {
          path: '/platform',
          element: React.createElement(
            ProtectedRoute,
            { allowedRoles: ['PLATFORM_SUPER_ADMIN'] },
            React.createElement('div', null, 'PLATFORM_SECRET_PANEL')
          ),
        })
      )
    )
  );
  assert.match(redirectedHtml, /REDIRECT:\/change-password/);
  assert.doesNotMatch(redirectedHtml, /PLATFORM_SECRET_PANEL/);

  const { ProtectedRoute: ActiveProtectedRoute } = loadFrontendModule('src/components/ProtectedRoute.tsx', {
    '../context/AuthContext': {
      useAuth: () => ({ user: activeSuperAdmin, loading: false }),
    },
    'react-router-dom': mockedRrd,
  });
  const allowedHtml = ReactDOMServer.renderToStaticMarkup(
    React.createElement(
      MemoryRouter,
      { initialEntries: ['/platform'] },
      React.createElement(
        Routes,
        null,
        React.createElement(Route, {
          path: '/platform',
          element: React.createElement(
            ActiveProtectedRoute,
            { allowedRoles: ['PLATFORM_SUPER_ADMIN'] },
            React.createElement('div', null, 'PLATFORM_SECRET_PANEL')
          ),
        })
      )
    )
  );
  assert.match(allowedHtml, /PLATFORM_SECRET_PANEL/);
  assert.doesNotMatch(allowedHtml, /REDIRECT:/);
});

test('LoginPage redirects already-authenticated pending user to /change-password and active super-admin to /platform', () => {
  const realRrd = require('react-router-dom');
  const mockedRrd = {
    ...realRrd,
    Navigate: ({ to }) => React.createElement('div', { 'data-navigate-to': to }, `REDIRECT:${to}`),
  };

  const { LoginPage: PendingLoginPage } = loadFrontendModule('src/pages/auth/LoginPage.tsx', {
    '../../context/AuthContext': {
      useAuth: () => ({ user: pendingSuperAdmin, loading: false, login: async () => pendingSuperAdmin }),
    },
    'react-router-dom': mockedRrd,
  });
  const pendingHtml = ReactDOMServer.renderToStaticMarkup(
    React.createElement(MemoryRouter, null, React.createElement(PendingLoginPage))
  );
  assert.match(pendingHtml, /REDIRECT:\/change-password/);

  const { LoginPage: ActiveLoginPage } = loadFrontendModule('src/pages/auth/LoginPage.tsx', {
    '../../context/AuthContext': {
      useAuth: () => ({ user: activeSuperAdmin, loading: false, login: async () => activeSuperAdmin }),
    },
    'react-router-dom': mockedRrd,
  });
  const activeHtml = ReactDOMServer.renderToStaticMarkup(
    React.createElement(MemoryRouter, null, React.createElement(ActiveLoginPage))
  );
  assert.match(activeHtml, /REDIRECT:\/platform/);
});

test('role-based routing maps PLATFORM_SUPER_ADMIN to /platform and tenant staff to role portals', () => {
  assert.equal(getDefaultRouteForUser(activeSuperAdmin), '/platform');
  assert.equal(getDefaultRouteForUser(activeOwner), '/admin/overview');
  assert.equal(getDefaultRouteForUser({ ...activeOwner, role: 'RESTAURANT_MANAGER' }), '/admin/overview');
  assert.equal(getDefaultRouteForUser(activeKitchen), '/kitchen');
  assert.equal(getDefaultRouteForUser(activeWaiter), '/staff');
  assert.equal(getDefaultRouteForUser({ ...activeWaiter, role: 'CASHIER' }), '/staff');

  // Super-admin without restaurant_id is redirected away from /admin/overview to /platform
  assert.equal(getProtectedRouteRedirect(activeSuperAdmin, false, '/admin/overview'), '/platform');
  // Tenant owner cannot access /platform
  assert.equal(
    getProtectedRouteRedirect(activeOwner, false, '/platform', ['PLATFORM_SUPER_ADMIN']),
    '/admin/overview'
  );
});

test('password change client validation enforces length, mismatch, and distinct password rules', () => {
  assert.equal(validatePasswordChange('', 'NewSecurePass1!', 'NewSecurePass1!').valid, false);
  assert.equal(validatePasswordChange('OldPass123!', 'short7!', 'short7!').valid, false);
  assert.equal(validatePasswordChange('SamePass123!', 'SamePass123!', 'SamePass123!').valid, false);
  assert.equal(validatePasswordChange('OldPass123!', 'NewSecurePass1!', 'DifferentPass1!').valid, false);
  assert.equal(validatePasswordChange('OldPass123!', 'NewSecurePass1!', 'NewSecurePass1!').valid, true);
});

test('authApi.changePassword calls /auth/change-password and propagates API errors cleanly', async () => {
  const originalPost = apiClient.post;
  let capturedPath = null;
  let capturedPayload = null;

  apiClient.post = async (url, data) => {
    capturedPath = url;
    capturedPayload = data;
    return { data: { message: 'Password updated successfully' } };
  };

  try {
    const res = await authApi.changePassword({
      current_password: 'InitialPassword123!',
      new_password: 'RotatedPassword456!',
    });
    assert.equal(capturedPath, '/auth/change-password');
    assert.deepEqual(capturedPayload, {
      current_password: 'InitialPassword123!',
      new_password: 'RotatedPassword456!',
    });
    assert.equal(res.message, 'Password updated successfully');

    apiClient.post = async () => {
      const err = new Error('Request failed with status code 400');
      err.response = { status: 400, data: { detail: 'Current password is incorrect' } };
      throw err;
    };

    await assert.rejects(
      () => authApi.changePassword({ current_password: 'Wrong', new_password: 'NewPassword123!' }),
      (err) => err?.response?.data?.detail === 'Current password is incorrect'
    );
  } finally {
    apiClient.post = originalPost;
  }
});

test('protected staff and platform WebSocket channels are blocked while password rotation is pending', () => {
  assert.equal(shouldBlockProtectedWebSocket(pendingSuperAdmin, 'admin'), true);
  assert.equal(shouldBlockProtectedWebSocket(pendingSuperAdmin, 'kitchen'), true);
  assert.equal(shouldBlockProtectedWebSocket(pendingSuperAdmin, 'staff'), true);
  assert.equal(shouldBlockProtectedWebSocket(pendingSuperAdmin, 'tenant/1/kitchen'), true);

  // Customer QR table channels remain unaffected
  assert.equal(shouldBlockProtectedWebSocket(pendingSuperAdmin, 'table/5'), false);
  assert.equal(shouldBlockProtectedWebSocket(pendingSuperAdmin, 'tenant/1/table/5'), false);

  // Normal staff access is allowed once password rotation completes
  assert.equal(shouldBlockProtectedWebSocket(activeSuperAdmin, 'admin'), false);
  assert.equal(shouldBlockProtectedWebSocket(activeKitchen, 'kitchen'), false);
  assert.equal(shouldBlockProtectedWebSocket(activeWaiter, 'staff'), false);
});

test('ChangePasswordPage renders current, new, confirm password inputs and sign-out action', () => {
  const html = ReactDOMServer.renderToStaticMarkup(
    React.createElement(
      MemoryRouter,
      { initialEntries: ['/change-password'] },
      React.createElement(
        AuthProvider,
        null,
        React.createElement(
          Routes,
          null,
          React.createElement(Route, {
            path: '/change-password',
            element: React.createElement(ChangePasswordPage),
          })
        )
      )
    )
  );

  assert.match(html, /id="current-password"/);
  assert.match(html, /id="new-password"/);
  assert.match(html, /id="confirm-password"/);
  assert.match(html, /Sign Out/);
});
