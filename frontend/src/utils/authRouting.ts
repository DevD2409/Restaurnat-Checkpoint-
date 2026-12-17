import type { User } from '../types';

export interface PasswordValidationResult {
  valid: boolean;
  error: string | null;
}

/**
 * Resolve the landing route for an authenticated user based on rotation state and role.
 * Never sends a PLATFORM_SUPER_ADMIN with restaurant_id=null to /admin/overview.
 */
export function getDefaultRouteForUser(user: User | null | undefined): string {
  if (!user) {
    return '/login';
  }
  if (user.must_change_password) {
    return '/change-password';
  }

  switch (user.role) {
    case 'PLATFORM_SUPER_ADMIN':
      return '/platform';
    case 'RESTAURANT_OWNER':
    case 'RESTAURANT_MANAGER':
    case 'ADMIN':
    case 'MANAGER':
      return '/admin/overview';
    case 'KITCHEN':
      return '/kitchen';
    case 'WAITER':
    case 'CASHIER':
      return '/staff';
    default:
      return '/menu';
  }
}

/**
 * Determine whether a protected route must redirect before rendering.
 * Returns target redirect path or null if access is allowed.
 */
export function getProtectedRouteRedirect(
  user: User | null | undefined,
  loading: boolean,
  currentPath: string,
  allowedRoles?: string[]
): string | null {
  if (loading) {
    return null;
  }
  if (!user) {
    return '/login';
  }

  const normalizedPath = currentPath.replace(/\/+$/, '') || '/';
  if (user.must_change_password) {
    return normalizedPath === '/change-password' ? null : '/change-password';
  }

  if (allowedRoles && allowedRoles.length > 0 && !allowedRoles.includes(user.role)) {
    return getDefaultRouteForUser(user);
  }

  // Prevent a platform super-admin without a tenant assignment from landing on tenant-scoped admin pages
  if (
    user.role === 'PLATFORM_SUPER_ADMIN' &&
    !user.restaurant_id &&
    normalizedPath.startsWith('/admin')
  ) {
    return '/platform';
  }

  return null;
}

/**
 * Validate self-service password rotation inputs on the client before submitting.
 * Matches backend rules in backend/app/routers/auth.py.
 */
export function validatePasswordChange(
  currentPassword: string,
  newPassword: string,
  confirmPassword: string
): PasswordValidationResult {
  if (!currentPassword) {
    return { valid: false, error: 'Current password is required.' };
  }
  if (!newPassword || newPassword.length < 8) {
    return { valid: false, error: 'New password must be at least 8 characters long.' };
  }
  if (newPassword === currentPassword) {
    return { valid: false, error: 'New password must be different from your current password.' };
  }
  if (newPassword !== confirmPassword) {
    return { valid: false, error: 'New password and confirmation do not match.' };
  }
  return { valid: true, error: null };
}

/**
 * Block opening protected staff/platform WebSocket channels while password rotation is pending.
 * Customer table channels using QR/table sessions are evaluated separately.
 */
export function shouldBlockProtectedWebSocket(
  user: User | null | undefined,
  channelOrPath: string
): boolean {
  if (!user?.must_change_password) {
    return false;
  }
  const cleanPath = channelOrPath.replace(/^\/+/, '');
  const isTableChannel = cleanPath.startsWith('table/') || cleanPath.includes('/table/');
  return !isTableChannel;
}
