import React, { createContext, useContext, useState, useEffect, useCallback } from 'react';
import { User, UserRole } from '../types';
import { authApi } from '../services/api';

interface AuthContextType {
  user: User | null;
  token: string | null;
  loading: boolean;
  mustChangePassword: boolean;
  login: (credentials: { username: string; password: string }) => Promise<User>;
  refreshUser: () => Promise<User | null>;
  logout: () => void;
  hasRole: (roles: UserRole[]) => boolean;
}

const AuthContext = createContext<AuthContextType | undefined>(undefined);

export const AuthProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const [user, setUser] = useState<User | null>(null);
  const [token, setToken] = useState<string | null>(localStorage.getItem('token'));
  const [loading, setLoading] = useState<boolean>(true);

  const clearSessionState = useCallback(() => {
    localStorage.removeItem('token');
    try {
      sessionStorage.removeItem('smart_restaurant_session_token');
      localStorage.removeItem('smart_restaurant_session_token');
    } catch {
      // ignore
    }
    setToken(null);
    setUser(null);
  }, []);

  const refreshUser = useCallback(async (): Promise<User | null> => {
    const activeToken = token || localStorage.getItem('token');
    if (!activeToken) {
      setUser(null);
      return null;
    }
    try {
      const currentUser = await authApi.getMe();
      setUser(currentUser);
      return currentUser;
    } catch {
      clearSessionState();
      return null;
    }
  }, [token, clearSessionState]);

  useEffect(() => {
    const fetchUser = async () => {
      if (!token) {
        setUser(null);
        setLoading(false);
        return;
      }
      try {
        const currentUser = await authApi.getMe();
        setUser(currentUser);
      } catch {
        clearSessionState();
      } finally {
        setLoading(false);
      }
    };
    fetchUser();
  }, [token, clearSessionState]);

  const login = async (credentials: { username: string; password: string }): Promise<User> => {
    const response = await authApi.login(credentials);
    localStorage.setItem('token', response.access_token);
    setToken(response.access_token);
    try {
      const currentUser = await authApi.getMe();
      const normalizedUser: User = {
        ...currentUser,
        must_change_password:
          currentUser.must_change_password ?? Boolean(response.must_change_password),
      };
      setUser(normalizedUser);
      return normalizedUser;
    } catch (err) {
      clearSessionState();
      throw err;
    }
  };

  const logout = () => {
    clearSessionState();
  };

  const hasRole = (roles: UserRole[]) => {
    if (!user) return false;
    return roles.includes(user.role);
  };

  const mustChangePassword = Boolean(user?.must_change_password);

  return (
    <AuthContext.Provider
      value={{
        user,
        token,
        loading,
        mustChangePassword,
        login,
        refreshUser,
        logout,
        hasRole,
      }}
    >
      {children}
    </AuthContext.Provider>
  );
};

export const useAuth = () => {
  const context = useContext(AuthContext);
  if (!context) {
    throw new Error('useAuth must be used within an AuthProvider');
  }
  return context;
};
