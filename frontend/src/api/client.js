import axios from 'axios';

/**
 * Resolves and normalizes the centralized backend API base URL.
 * - Production: reads VITE_API_BASE_URL (or legacy VITE_API_URL) and ensures a single '/api/v1' suffix.
 * - Local dev: falls back to relative '/api/v1' so Vite's dev proxy handles requests.
 */
const rawBaseUrl = import.meta.env.VITE_API_BASE_URL || import.meta.env.VITE_API_URL;

export const resolveApiBaseUrl = (url = rawBaseUrl) => {
  if (!url || !String(url).trim()) {
    return '/api/v1';
  }

  let clean = String(url).trim().replace(/\/+$/, '');
  if (clean.endsWith('/api/v1')) {
    return clean;
  }
  if (clean.endsWith('/api')) {
    return `${clean}/v1`;
  }
  return `${clean}/api/v1`;
};

export const API_BASE_URL = resolveApiBaseUrl();

export const BACKEND_ROOT_URL = (() => {
  if (!rawBaseUrl || !String(rawBaseUrl).trim()) {
    return '';
  }
  return String(rawBaseUrl)
    .trim()
    .replace(/\/+$/, '')
    .replace(/\/api(?:\/v1)?$/, '');
})();

const api = axios.create({
  baseURL: API_BASE_URL,
  headers: {
    'Content-Type': 'application/json',
  },
  timeout: 30000,
});

// Initialize Authorization header from existing token
const storedToken = localStorage.getItem('verifa_token');
if (storedToken) {
  api.defaults.headers.common['Authorization'] = `Bearer ${storedToken}`;
}

// Request interceptor to ensure latest JWT token is always attached
api.interceptors.request.use(
  (config) => {
    const token = localStorage.getItem('verifa_token');
    if (token) {
      config.headers.Authorization = `Bearer ${token}`;
    }
    return config;
  },
  (error) => Promise.reject(error)
);

// Response interceptor to handle unauthenticated 401s on protected pages
api.interceptors.response.use(
  (response) => response,
  (error) => {
    if (error.response && error.response.status === 401) {
      localStorage.removeItem('verifa_token');
      delete api.defaults.headers.common['Authorization'];
      
      const currentPath = window.location.pathname;
      const isPublicAuthPage =
        currentPath === '/login' ||
        currentPath === '/register' ||
        currentPath === '/signup' ||
        currentPath.startsWith('/auth') ||
        currentPath === '/';

      if (!isPublicAuthPage) {
        window.location.href = '/login';
      }
    }
    return Promise.reject(error);
  }
);

export default api;
