import { useState, type FormEvent } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { api } from '@/lib/api';
import { Page, PageHead } from '@/layouts/AppShell';
import { PasswordForm, useAuth, type AccountUser } from '@/features/auth/Auth';
import s from '@/features/auth/Auth.module.css';

interface ManagedUser extends AccountUser { disabled: boolean }
interface Audit { id: string; request_id: string; path: string; status_code: number | null; created_at: string }
function actionName(path: string) {
  if (path.includes('/auth/login')) return '登录';
  if (path.includes('/auth/logout')) return '退出登录';
  if (path.includes('/auth/password')) return '修改密码';
  if (path.includes('/auth/users')) return '管理账号';
  if (path.includes('/resolve')) return '导入来源';
  if (path.includes('/cookie') || path.includes('/settings')) return '更新个人配置';
  if (path.includes('/articles')) return '操作文章';
  if (path.includes('/creators')) return '操作博主';
  if (path.includes('/tasks') || path.includes('/system-jobs')) return '操作任务';
  return '工作区操作';
}

export function AccountPage() {
  const { user, logout, error } = useAuth();
  const client = useQueryClient();
  const [username, setUsername] = useState('');
  const [displayName, setDisplayName] = useState('');
  const [password, setPassword] = useState('');
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const { data: accounts } = useQuery({ queryKey: ['accounts'], queryFn: () => api.get<{ items: ManagedUser[] }>('/api/auth/users'), enabled: !!user?.is_admin });
  const { data: audit } = useQuery({ queryKey: ['account-audit'], queryFn: () => api.get<{ items: Audit[] }>('/api/auth/audit') });
  async function create(event: FormEvent) {
    event.preventDefault(); setBusy(true); setMessage('');
    try {
      await api.post('/api/auth/users', { username, display_name: displayName, password });
      setMessage(`账号 ${username} 已创建，首次登录需修改初始密码。请私下告知对方账号和密码。`);
      setUsername(''); setDisplayName(''); setPassword('');
      void client.invalidateQueries({ queryKey: ['accounts'] });
    } catch (err) { setMessage(err instanceof Error ? err.message : '创建失败'); }
    finally { setBusy(false); }
  }
  async function toggle(account: ManagedUser) {
    try { await api.patch(`/api/auth/users/${account.id}`, { disabled: !account.disabled }); void client.invalidateQueries({ queryKey: ['accounts'] }); }
    catch (err) { setMessage(err instanceof Error ? err.message : '操作失败'); }
  }
  return <Page><PageHead title="我的账号" meta={user?.username} />
    {error && <p role="alert" className={s.message}>{error}</p>}
    <div className={s.grid}>
      <section className={s.panel}><h2>{user?.display_name}</h2><p className={s.hint}>博主、文章、任务和服务凭证仅在你的工作区中使用。</p><button className={s.secondary} onClick={() => void logout()}>退出登录</button></section>
      <section className={s.panel}><PasswordForm /></section>
      {user?.is_admin && <section className={s.panel}><form className={s.form} onSubmit={create}>
        <h2>创建新账号</h2><p className={s.hint}>新账号从空白工作区开始，需要单独配置 API 密钥和平台 Cookie。</p>
        <label>账号<input required minLength={3} maxLength={64} pattern="[a-zA-Z0-9][a-zA-Z0-9_.-]+" autoComplete="off" value={username} onChange={e => setUsername(e.target.value)} /></label>
        <label>显示名称<input required maxLength={80} value={displayName} onChange={e => setDisplayName(e.target.value)} /></label>
        <label>初始密码<input type="password" required minLength={12} maxLength={256} autoComplete="new-password" value={password} onChange={e => setPassword(e.target.value)} /><small>至少 12 个字符；对方首次登录后必须更换。</small></label>
        {message && <p role="status" className={s.message}>{message}</p>}<button disabled={busy} className={s.primary}>{busy ? '正在创建…' : '创建账号'}</button>
      </form></section>}
    </div>
    {user?.is_admin && <section className={`${s.panel} ${s.wide}`}><h2>账号管理</h2><div className={s.rows}>{accounts?.items.map(account => <div className={s.row} key={account.id}><div>{account.display_name}<small>{account.username} · {account.is_admin ? '管理员' : '普通账号'} · {account.disabled ? '已停用' : '可登录'}</small></div>{account.id !== user.id && <button className={s.secondary} onClick={() => void toggle(account)}>{account.disabled ? '启用' : '停用'}</button>}</div>)}</div></section>}
    <section className={`${s.panel} ${s.wide}`}><h2>最近操作</h2><div className={s.rows}>{audit?.items.map(row => <div className={s.row} key={row.id}><div>{actionName(row.path)}<small>{new Date(row.created_at).toLocaleString('zh-CN')} · 请求编号 {row.request_id.slice(0, 8)}</small></div><span>{row.status_code == null ? '结果待确认' : row.status_code < 400 ? '完成' : '未完成'}</span></div>)}{audit?.items.length === 0 && <p className={s.hint}>暂无操作记录</p>}</div></section>
  </Page>;
}
