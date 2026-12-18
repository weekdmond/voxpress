import { Fragment, createContext, useCallback, useContext, useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { api, ApiError, setCsrfToken } from '@/lib/api';
import s from './Auth.module.css';

export interface AccountUser {
  id: string; username: string; display_name: string; is_admin: boolean; must_change_password: boolean;
}
interface Session { user: AccountUser; csrf_token: string }
interface AuthState {
  user: AccountUser | null; loading: boolean; error: string;
  login: (username: string, password: string) => Promise<void>;
  logout: () => Promise<void>;
  changePassword: (current: string, next: string) => Promise<void>;
  reload: () => Promise<void>;
}
const Context = createContext<AuthState | null>(null);
const mock = import.meta.env.VITE_USE_MOCK === 'true';
const mockUser: AccountUser = { id: 'mock', username: 'demo', display_name: '演示账号', is_admin: false, must_change_password: false };
const sessionKey = 'speechfolio:session-change';
type SessionEvent = 'logout' | 'changed';

export function AuthProvider({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient();
  const [user, setUser] = useState<AccountUser | null>(mock ? mockUser : null);
  const [loading, setLoading] = useState(!mock);
  const [error, setError] = useState('');
  const generation = useRef(0);
  const userId = useRef<string | null>(mock ? mockUser.id : null);
  const channel = useRef<BroadcastChannel | null>(null);
  const changing = useRef(false);
  const notifyTabs = (event: SessionEvent) => {
    // Only send an invalidation signal. Each tab obtains its own authenticated session.
    if (channel.current) channel.current.postMessage(event);
    else {
      try { localStorage.setItem(sessionKey, `${event}:${crypto.randomUUID()}`); }
      catch { /* Storage may be disabled. Focus and visibility checks still run. */ }
    }
  };
  const clear = useCallback(async () => {
    const version = ++generation.current;
    userId.current = null;
    setCsrfToken(''); setUser(null);
    await queryClient.cancelQueries();
    if (version === generation.current) queryClient.clear();
  }, [queryClient]);
  const accept = useCallback(async (session: Session) => {
    const version = ++generation.current;
    await queryClient.cancelQueries(); queryClient.clear();
    if (generation.current !== version) return;
    userId.current = session.user.id;
    setCsrfToken(session.csrf_token); setUser(session.user); setError('');
  }, [queryClient]);
  const reload = useCallback(async () => {
    if (mock || changing.current) return;
    const version = generation.current;
    try {
      const session = await api.get<Session>('/api/auth/session');
      if (generation.current !== version) return;
      if (userId.current !== session.user.id) { await accept(session); return; }
      setCsrfToken(session.csrf_token); setUser(session.user); setError('');
    } catch (err) {
      if (generation.current !== version) return;
      if (err instanceof ApiError && err.status === 401) { await clear(); setError(''); }
      else setError('暂时无法连接登录服务，请稍后重试');
    } finally { setLoading(false); }
  }, [clear, accept]);
  useEffect(() => {
    if (mock) return;
    void reload();
    const timer = window.setInterval(() => void reload(), 60_000);
    const expired = () => void clear();
    const revalidate = () => {
      if (document.visibilityState === 'visible') void reload();
    };
    const restored = (event: PageTransitionEvent) => {
      if (event.persisted) revalidate();
    };
    const invalidate = async (event: unknown) => {
      if (event !== 'logout' && event !== 'changed') return;
      await clear();
      if (event === 'changed') await reload();
    };
    const storage = (event: StorageEvent) => {
      if (event.key === sessionKey) void invalidate(event.newValue?.split(':')[0]);
    };
    if (typeof BroadcastChannel !== 'undefined') {
      channel.current = new BroadcastChannel(sessionKey);
      channel.current.onmessage = (event) => void invalidate(event.data);
    } else {
      window.addEventListener('storage', storage);
    }
    window.addEventListener('speechfolio:unauthorized', expired);
    window.addEventListener('focus', revalidate);
    window.addEventListener('pageshow', restored);
    document.addEventListener('visibilitychange', revalidate);
    return () => {
      clearInterval(timer);
      channel.current?.close();
      channel.current = null;
      window.removeEventListener('storage', storage);
      window.removeEventListener('speechfolio:unauthorized', expired);
      window.removeEventListener('focus', revalidate);
      window.removeEventListener('pageshow', restored);
      document.removeEventListener('visibilitychange', revalidate);
    };
  }, [reload, clear]);
  const replaceSession = async (path: string, payload: Record<string, string>) => {
    const version = ++generation.current;
    changing.current = true;
    try {
      const session = await api.post<Session>(path, payload);
      if (version !== generation.current) return;
      await accept(session);
      notifyTabs('changed');
    } finally { changing.current = false; }
  };
  const login = (username: string, password: string) =>
    replaceSession('/api/auth/login', { username, password });
  const logout = async () => {
    generation.current++;
    changing.current = true;
    try { await api.post('/api/auth/logout'); }
    catch (err) {
      if (!(err instanceof ApiError && err.status === 401)) {
        setError('退出登录失败，请重新尝试');
        return;
      }
    } finally { changing.current = false; }
    notifyTabs('logout');
    await clear();
  };
  const changePassword = (current: string, next: string) =>
    replaceSession('/api/auth/password', { current_password: current, new_password: next });
  return <Context.Provider value={{ user, loading, error, login, logout, changePassword, reload }}>{children}</Context.Provider>;
}

export function useAuth() {
  const value = useContext(Context);
  if (!value) throw new Error('AuthProvider missing');
  return value;
}

export function PasswordForm({ required = false }: { required?: boolean }) {
  const { changePassword } = useAuth();
  const [current, setCurrent] = useState('');
  const [next, setNext] = useState('');
  const [confirm, setConfirm] = useState('');
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  async function submit(event: FormEvent) {
    event.preventDefault();
    if (next !== confirm) { setMessage('两次输入的新密码不一致'); return; }
    setBusy(true); setMessage('');
    try { await changePassword(current, next); setCurrent(''); setNext(''); setConfirm(''); setMessage('密码已更新，其他登录会话已退出'); }
    catch (err) { setMessage(err instanceof Error ? err.message : '修改失败'); }
    finally { setBusy(false); }
  }
  return <form className={s.form} onSubmit={submit}>
    <h2>{required ? '设置你的登录密码' : '修改密码'}</h2>
    {required && <p className={s.hint}>首次登录请更换初始密码，之后即可进入你的工作区。</p>}
    <label>当前密码<input type="password" autoComplete="current-password" required maxLength={256} value={current} onChange={e => setCurrent(e.target.value)} /></label>
    <label>新密码<input type="password" autoComplete="new-password" required minLength={12} maxLength={256} value={next} onChange={e => setNext(e.target.value)} /><small>至少 12 个字符</small></label>
    <label>确认新密码<input type="password" autoComplete="new-password" required minLength={12} maxLength={256} value={confirm} onChange={e => setConfirm(e.target.value)} /></label>
    {message && <p role="status" className={s.message}>{message}</p>}
    <button disabled={busy} className={s.primary}>{busy ? '正在保存…' : '保存密码'}</button>
  </form>;
}

export function AuthGate({ children }: { children: ReactNode }) {
  const { user, loading, error, login, logout, reload } = useAuth();
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  async function submit(event: FormEvent) {
    event.preventDefault(); setBusy(true); setMessage('');
    try { await login(username, password); setPassword(''); }
    catch (err) { setMessage(err instanceof Error ? err.message : '登录失败'); }
    finally { setBusy(false); }
  }
  if (loading) return <div className={s.screen} role="status">正在连接你的工作区…</div>;
  if (user && !user.must_change_password) return <Fragment key={user.id}>{children}</Fragment>;
  return <main className={s.screen}><div className={s.card}>
    <img className={s.brand} src="/brand/speechfolio-wordmark-light.png" alt="SpeechFolio" />
    {user ? <><PasswordForm required />{error && <p role="alert" className={s.message}>{error}</p>}<button className={s.secondary} onClick={() => void logout()}>退出登录</button></> : <form className={s.form} onSubmit={submit}>
      <h1>登录你的工作区</h1><p className={s.hint}>你的博主、文章和个人配置，独立保存。</p>
      <label>账号<input autoComplete="username" autoCapitalize="none" required maxLength={64} value={username} onChange={e => setUsername(e.target.value)} /></label>
      <label>密码<input type="password" autoComplete="current-password" required maxLength={256} value={password} onChange={e => setPassword(e.target.value)} /></label>
      {(message || error) && <p role="alert" className={s.message}>{message || error}</p>}
      <button disabled={busy} className={s.primary}>{busy ? '正在登录…' : '登录'}</button>
      <p className={s.hint}>没有账号？请联系管理员创建。</p>
      {error && <button type="button" className={s.secondary} onClick={() => void reload()}>重新连接</button>}
    </form>}
  </div></main>;
}
