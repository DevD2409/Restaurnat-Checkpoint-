import { resolveMediaUrl } from '../config/runtime';

const inFlightRefreshMap = new Map<string, Promise<string | null>>();

export function isPrivateCanonicalMediaUrl(url?: string | null): boolean {
  const trimmed = url?.trim();
  if (!trimmed) {
    return false;
  }
  return trimmed.includes('/api/v1/media/private/');
}

/**
 * Returns the initial image URL for private feedback media:
 * - Uses `signedUrl` when provided.
 * - Uses `photoUrl` only for non-private URLs (e.g. local static development files).
 * - Never exposes `/api/v1/media/private/...` directly as an unauthenticated `<img>` src fallback.
 */
export function getInitialPrivateMediaSrc(
  photoUrl?: string | null,
  signedUrl?: string | null
): string | null {
  const signed = signedUrl?.trim();
  if (signed && !isPrivateCanonicalMediaUrl(signed)) {
    return resolveMediaUrl(signed);
  }
  const canonical = photoUrl?.trim();
  if (canonical && !isPrivateCanonicalMediaUrl(canonical)) {
    return resolveMediaUrl(canonical);
  }
  return null;
}

export interface RefreshPrivateMediaOptions {
  cacheKey: string;
  failedUrl?: string | null;
  hasRetried: boolean;
  fetcher: () => Promise<string | null | undefined>;
}

export interface RefreshPrivateMediaResult {
  url: string | null;
  failed: boolean;
  retried: boolean;
}

export function isCurrentRefreshGeneration(currentGen: number, capturedGen: number): boolean {
  return currentGen === capturedGen;
}

/**
 * Refreshes an expired signed URL at most once per image lifecycle and deduplicates
 * concurrent refresh requests for the same asset key.
 */
export async function refreshPrivateMediaOnce(
  options: RefreshPrivateMediaOptions
): Promise<RefreshPrivateMediaResult> {
  const { cacheKey, failedUrl, hasRetried, fetcher } = options;

  if (hasRetried) {
    return { url: null, failed: true, retried: true };
  }

  let promise = inFlightRefreshMap.get(cacheKey);
  if (!promise) {
    promise = Promise.resolve()
      .then(() => fetcher())
      .then((rawUrl) => {
        const trimmed = rawUrl?.trim();
        if (!trimmed || isPrivateCanonicalMediaUrl(trimmed)) {
          return null;
        }
        return resolveMediaUrl(trimmed);
      })
      .catch(() => null)
      .finally(() => {
        inFlightRefreshMap.delete(cacheKey);
      });
    inFlightRefreshMap.set(cacheKey, promise);
  }

  const nextUrl = await promise;
  if (!nextUrl || (failedUrl && nextUrl === failedUrl)) {
    return { url: null, failed: true, retried: true };
  }
  return { url: nextUrl, failed: false, retried: true };
}
