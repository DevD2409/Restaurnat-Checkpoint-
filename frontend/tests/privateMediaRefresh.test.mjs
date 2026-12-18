import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const { transform } = require('sucrase');

const FRONTEND_ROOT = path.resolve(import.meta.dirname, '..');

globalThis.window = {
  __SRMP_CONFIG__: {
    VITE_API_URL: 'https://api.example.test/api/v1',
  },
};

function loadFrontendTsModule(relPath, customMocks = {}) {
  const fullPath = path.resolve(FRONTEND_ROOT, relPath);
  const source = fs.readFileSync(fullPath, 'utf8').replaceAll('import.meta.env', '({})');
  const compiled = transform(source, { transforms: ['typescript', 'imports'] }).code;
  const module = { exports: {} };

  const customRequire = (specifier) => {
    if (customMocks[specifier]) {
      return customMocks[specifier];
    }
    if (specifier.startsWith('.')) {
      const target = path.resolve(path.dirname(fullPath), specifier);
      const tsPath = fs.existsSync(`${target}.ts`) ? `${target}.ts` : `${target}.tsx`;
      return loadFrontendTsModule(path.relative(FRONTEND_ROOT, tsPath), customMocks);
    }
    return require(specifier);
  };

  const fn = new vm.Script(
    `(function(exports, require, module, __filename, __dirname) {\n${compiled}\n})`
  ).runInThisContext();
  fn(module.exports, customRequire, module, fullPath, path.dirname(fullPath));
  return module.exports;
}

const refreshMod = loadFrontendTsModule('src/utils/privateMediaRefresh.ts');

test('M-03: never falls back to unauthenticated /api/v1/media/private URL when signed URL is missing', () => {
  const privateCanonical = '/api/v1/media/private/tenants/1/feedback/review_123.png';

  assert.equal(refreshMod.isPrivateCanonicalMediaUrl(privateCanonical), true);
  assert.equal(refreshMod.getInitialPrivateMediaSrc(privateCanonical, null), null);
  assert.equal(refreshMod.getInitialPrivateMediaSrc(privateCanonical, privateCanonical), null);

  const validSigned = 'https://srmp-media-prod.t3.storage.dev/uploads/tenants/1/feedback/review_123.png?X-Amz-Signature=sig1';
  assert.equal(refreshMod.getInitialPrivateMediaSrc(privateCanonical, validSigned), validSigned);

  // Local development /static fallback remains allowed when not a /media/private route
  assert.equal(
    refreshMod.getInitialPrivateMediaSrc('/static/uploads/tenants/1/feedback/review_123.png', null),
    'https://api.example.test/static/uploads/tenants/1/feedback/review_123.png'
  );
});

test('M-03: refreshes expired signed URL once via authenticated API and prevents infinite retry loops', async () => {
  const expiredSigned = 'https://srmp-media-prod.t3.storage.dev/uploads/tenants/1/feedback/a.png?X-Amz-Signature=old';
  const freshSigned = 'https://srmp-media-prod.t3.storage.dev/uploads/tenants/1/feedback/a.png?X-Amz-Signature=new';
  let calls = 0;

  const firstAttempt = await refreshMod.refreshPrivateMediaOnce({
    cacheKey: 'photo:42',
    failedUrl: expiredSigned,
    hasRetried: false,
    fetcher: async () => {
      calls += 1;
      return freshSigned;
    },
  });

  assert.equal(calls, 1);
  assert.equal(firstAttempt.failed, false);
  assert.equal(firstAttempt.retried, true);
  assert.equal(firstAttempt.url, freshSigned);

  // Second error after retry must stop immediately without calling fetcher again
  const secondAttempt = await refreshMod.refreshPrivateMediaOnce({
    cacheKey: 'photo:42',
    failedUrl: freshSigned,
    hasRetried: firstAttempt.retried,
    fetcher: async () => {
      calls += 1;
      return 'https://srmp-media-prod.t3.storage.dev/uploads/tenants/1/feedback/a.png?X-Amz-Signature=third';
    },
  });

  assert.equal(calls, 1);
  assert.equal(secondAttempt.failed, true);
  assert.equal(secondAttempt.url, null);
});

test('M-03: handles refresh API error gracefully and rejects identical or private canonical refresh results', async () => {
  const failedAuth = await refreshMod.refreshPrivateMediaOnce({
    cacheKey: 'photo:99',
    failedUrl: 'https://srmp-media-prod.t3.storage.dev/a.png?X-Amz-Signature=old',
    hasRetried: false,
    fetcher: async () => {
      throw new Error('401 Unauthorized');
    },
  });
  assert.deepEqual(failedAuth, { url: null, failed: true, retried: true });

  const canonicalBypassAttempt = await refreshMod.refreshPrivateMediaOnce({
    cacheKey: 'photo:100',
    failedUrl: 'https://srmp-media-prod.t3.storage.dev/a.png?X-Amz-Signature=old',
    hasRetried: false,
    fetcher: async () => '/api/v1/media/private/tenants/1/feedback/a.png',
  });
  assert.deepEqual(canonicalBypassAttempt, { url: null, failed: true, retried: true });
});

test('M-03: deduplicates concurrent refresh requests for the same photo key', async () => {
  let calls = 0;
  let resolveFetch;
  const pendingFetch = () =>
    new Promise((resolve) => {
      calls += 1;
      resolveFetch = resolve;
    });

  const p1 = refreshMod.refreshPrivateMediaOnce({
    cacheKey: 'photo:77',
    failedUrl: 'https://srmp-media-prod.t3.storage.dev/b.png?X-Amz-Signature=old',
    hasRetried: false,
    fetcher: pendingFetch,
  });
  const p2 = refreshMod.refreshPrivateMediaOnce({
    cacheKey: 'photo:77',
    failedUrl: 'https://srmp-media-prod.t3.storage.dev/b.png?X-Amz-Signature=old',
    hasRetried: false,
    fetcher: pendingFetch,
  });

  await Promise.resolve();
  resolveFetch('https://srmp-media-prod.t3.storage.dev/b.png?X-Amz-Signature=fresh');
  const [r1, r2] = await Promise.all([p1, p2]);

  assert.equal(calls, 1);
  assert.equal(r1.url, 'https://srmp-media-prod.t3.storage.dev/b.png?X-Amz-Signature=fresh');
  assert.equal(r2.url, 'https://srmp-media-prod.t3.storage.dev/b.png?X-Amz-Signature=fresh');
});

test('M-03: stale async refresh responses are discarded after photo prop change or unmount', async () => {
  let activeGeneration = 1;
  const capturedGenPhoto1 = activeGeneration;

  let finishOldRefresh;
  const oldRefreshPromise = refreshMod.refreshPrivateMediaOnce({
    cacheKey: 'photo:stale-1',
    failedUrl: 'https://srmp-media-prod.t3.storage.dev/1.png?X-Amz-Signature=exp1',
    hasRetried: false,
    fetcher: () =>
      new Promise((resolve) => {
        finishOldRefresh = resolve;
      }),
  });

  // Props change (photo:1 -> photo:2) or component unmounts before old request finishes
  activeGeneration += 1;

  await Promise.resolve();
  finishOldRefresh('https://srmp-media-prod.t3.storage.dev/1.png?X-Amz-Signature=fresh1');
  const staleResult = await oldRefreshPromise;

  assert.equal(staleResult.url, 'https://srmp-media-prod.t3.storage.dev/1.png?X-Amz-Signature=fresh1');
  // Component generation check rejects late state mutation
  assert.equal(refreshMod.isCurrentRefreshGeneration(activeGeneration, capturedGenPhoto1), false);
  assert.equal(refreshMod.isCurrentRefreshGeneration(activeGeneration, activeGeneration), true);

  // Verify PrivateMediaImage source enforces requestGenRef guard across both useEffect and handleImageError
  const componentSrc = fs.readFileSync(
    path.resolve(FRONTEND_ROOT, 'src/components/PrivateMediaImage.tsx'),
    'utf8'
  );
  assert.match(componentSrc, /requestGenRef\.current \+= 1/);
  assert.match(componentSrc, /isCurrentRefreshGeneration\(requestGenRef\.current, gen\)/);
  assert.match(componentSrc, /retriedRef\.current = true/);
});
