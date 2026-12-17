import { useEffect, useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { Link } from 'react-router-dom';
import { Page, PageHead } from '@/layouts/AppShell';
import { Button, Icon } from '@/components/primitives';
import { api, apiUrl, ApiError } from '@/lib/api';
import { formatCueTime, formatDateTime } from '@/lib/format';
import type { ImportRecord, LocalSource, TranscriptSegment } from '@/types/api';
import s from './LocalImports.module.css';

interface Preview {
  sha256: string;
  character_count: number;
  segment_count: number;
  first: TranscriptSegment;
  duplicate: ImportRecord | null;
}

interface Row {
  id: string;
  file: File;
  state: 'checking' | 'ready' | 'duplicate' | 'sending' | 'submitted' | 'error';
  preview?: Preview;
  record?: ImportRecord;
  note?: string;
  needsModel?: boolean;
}

interface History {
  items: ImportRecord[];
  total: number;
  pipeline: 'real' | 'stub';
}

const labels = {
  checking: '预检中', ready: '可导入', duplicate: '已跳过',
  sending: '提交中', submitted: '已提交', error: '未通过',
};

const stages = { correct: '校对', organize: '整理', save: '保存', download: '下载', transcribe: '转写' };
const active = (item: ImportRecord) => item.status === 'queued' || item.status === 'running';

function Status({ item }: { item: ImportRecord }) {
  if (active(item)) {
    return <span className={s.progress}>
      {item.status === 'queued' ? '等待' : '正在'}{item.stage && stages[item.stage]} · {item.progress}%
      <progress max="100" value={item.progress ?? 0} aria-label="任务进度" />
    </span>;
  }
  if (item.status === 'failed') return <span className={s.error}>{item.error || '生成失败'}</span>;
  if (item.status === 'canceled') return <span>已取消</span>;
  return <span className={s.success}>{item.article_id ? '已生成' : '原件已保存'}</span>;
}

function RecordLinks({ item }: { item: ImportRecord }) {
  return <div className={s.links}>
    {item.article_id && <Link to={`/articles/${item.article_id}`}>查看文章</Link>}
    {item.task_id && <Link to={`/tasks?task=${item.task_id}`}>任务详情</Link>}
    <a download href={apiUrl(`/api/imports/${item.video_id}/original`)}>下载原件</a>
  </div>;
}

function fileForm(file: File) {
  const form = new FormData();
  form.append('file', file);
  return form;
}

function failure(err: unknown): Partial<Row> {
  return {
    state: 'error',
    note: err instanceof Error ? err.message : '请求失败，请重试',
    needsModel: err instanceof ApiError && err.code === 'model_missing',
  };
}

export function LocalImportsPage() {
  const [rows, setRows] = useState<Row[]>([]);
  const [drag, setDrag] = useState(false);
  const [stage, setStage] = useState<LocalSource['initial_stage']>('organize');
  const [authorized, setAuthorized] = useState(false);
  const [notice, setNotice] = useState('');
  const [offset, setOffset] = useState(0);
  const [busy, setBusy] = useState(false);
  const input = useRef<HTMLInputElement>(null);
  const pending = useRef<AbortController | null>(null);
  const qc = useQueryClient();
  useEffect(() => () => pending.current?.abort(), []);
  const history = useQuery({
    queryKey: ['local-imports', offset],
    queryFn: ({ signal }) => api.get<History>(`/api/imports?offset=${offset}&limit=20`, { signal }),
    staleTime: 0,
    refetchInterval: (query) => query.state.data?.items.some(active) ? 2000 : false,
  });
  const ready = rows.filter((row) => row.state === 'ready');
  const records = history.data?.items ?? [];
  const processing = records.some(active);
  const wasProcessing = useRef(false);
  useEffect(() => {
    if (wasProcessing.current && !processing) {
      for (const key of ['articles', 'article', 'tasks', 'creators']) {
        void qc.invalidateQueries({ queryKey: [key] });
      }
    }
    wasProcessing.current = processing;
  }, [processing, qc]);
  const patch = (id: string, change: Partial<Row>) =>
    setRows((previous) => previous.map((r) => r.id === id ? { ...r, ...change } : r));

  async function inspect(files: File[]) {
    if (!files.length || busy) return;
    if (files.length > 10) {
      setNotice('一次最多选择 10 个文件，请分批导入。');
      return;
    }
    const batch: Row[] = files.map((file) => ({ id: crypto.randomUUID(), file, state: 'checking' }));
    const controller = new AbortController();
    pending.current = controller;
    setNotice('');
    setRows(batch);
    setAuthorized(false);
    setBusy(true);
    const seen = new Map<string, string>();
    for (const { file, id } of batch) {
      if (controller.signal.aborted) return;
      if (file.size > 1024 * 1024 || !/\.(txt|srt|vtt)$/i.test(file.name)) {
        patch(id, { state: 'error', note: '仅支持 1 MiB 以内的 TXT、SRT、VTT 文件' });
        continue;
      }
      try {
        const preview = await api.postForm<Preview>('/api/imports/preview', fileForm(file), { signal: controller.signal });
        const same = seen.get(preview.sha256);
        if (preview.duplicate) {
          patch(id, { state: 'duplicate', record: preview.duplicate, note: '已导入过本文件，不会重复计费' });
        } else if (same) {
          patch(id, { state: 'duplicate', note: `与本批次的「${same}」内容相同，仅处理第一份` });
        } else {
          seen.set(preview.sha256, file.name);
          patch(id, { state: 'ready', preview });
        }
      } catch (err) {
        if (controller.signal.aborted) return;
        patch(id, failure(err));
      }
    }
    setBusy(false);
  }

  async function submit() {
    if (!authorized || busy || !ready.length) return;
    const controller = new AbortController();
    pending.current = controller;
    setBusy(true);
    setOffset(0);
    for (const row of ready) {
      if (controller.signal.aborted) return;
      patch(row.id, { state: 'sending' });
      try {
        const result = await api.postForm<{ item: ImportRecord; duplicate: boolean }>(
          `/api/imports?stage=${stage}&request_id=${row.id}&authorized=true`,
          fileForm(row.file), { signal: controller.signal },
        );
        if (controller.signal.aborted) return;
        patch(row.id, {
          state: result.duplicate ? 'duplicate' : 'submitted', record: result.item,
          note: result.duplicate ? '已有相同内容，没有重复创建任务' : '已加入处理队列',
        });
      } catch (err) {
        if (controller.signal.aborted) return;
        patch(row.id, failure(err));
      }
    }
    setBusy(false);
    setAuthorized(false);
    for (const key of ['local-imports', 'tasks', 'creators', 'articles']) {
      void qc.invalidateQueries({ queryKey: [key] });
    }
  }

  return (
    <Page>
      <PageHead title="导入本地文件" meta={<><Link to="/">返回首页</Link><span>免平台登录 · 不调用语音转写</span></>} />
      <section className={s.panel}>
        <div className={s.heading}>
          <h2>文本与字幕</h2>
          {rows.length > 0 && <Button size="sm" disabled={busy} onClick={() => { setRows([]); setNotice(''); setAuthorized(false); }}>清空选择</Button>}
        </div>
        <input ref={input} hidden type="file" multiple accept=".txt,.srt,.vtt" aria-label="选择本地文件"
          onChange={(event) => { void inspect(Array.from(event.target.files ?? [])); event.target.value = ''; }} />
        <button type="button" className={s.drop} data-drag={drag} aria-disabled={busy}
          onClick={() => { if (!busy) input.current?.click(); }}
          onDragOver={(e) => { e.preventDefault(); if (!busy) setDrag(true); }}
          onDragLeave={() => setDrag(false)}
          onDrop={(e) => { e.preventDefault(); setDrag(false); void inspect(Array.from(e.dataTransfer.files)); }}>
          <span className={s.icon}><Icon name="doc" size={22} /></span>
          <span><strong>{rows.length ? '重新选择文件' : '点击选择或拖入文件'}</strong>
            <small>TXT / SRT / VTT · 每批 10 份以内</small>
          </span>
        </button>
        <p className={s.sub}>选中后会上传至当前工作区预检，确认提交后才保存原件。支持 UTF-8 和带 BOM 的 UTF-16，每份最多 1 MiB、5 万字符、5000 段。</p>
        {notice && <p role="alert" className={s.error}>{notice}</p>}
        {rows.length > 0 && <div aria-live="polite">
          {rows.map((row) => {
            const p = row.preview;
            const current = records.find((item) => item.video_id === row.record?.video_id) ?? row.record;
            return <div key={row.id} className={s.row}>
              <div className={s.info}>
                <strong>{row.file.name}</strong>
                {p && <small>{p.segment_count} 段 · {p.character_count.toLocaleString()} 字符 · {p.first.start_ms != null ? formatCueTime(p.first.start_ms) : '第 1 段'}</small>}
                {p && !row.record && <span className={s.excerpt}>{p.first.text}</span>}
                {row.note && <small className={row.state === 'error' ? s.error : ''}>{row.note}</small>}
                {row.needsModel && <Link to="/settings">配置模型</Link>}
              </div>
              <div className={s.actions}>
                <span className={row.state === 'error' ? s.error : row.state === 'ready' ? s.success : ''}>{labels[row.state]}</span>
                {current && <RecordLinks item={current} />}
              </div>
            </div>;
          })}
        </div>}
        {rows.some((r) => r.state === 'error') && !busy &&
          <div><Button size="sm" onClick={() => void inspect(rows.filter((r) => !r.record).map((r) => r.file))}>重新预检未提交文件</Button></div>}
        {ready.length > 0 && <div className={s.options}>
          <fieldset disabled={busy}>
            <legend>选择处理方式</legend>
            <label><input type="radio" name="stage" checked={stage === 'organize'} onChange={() => setStage('organize')} />直接整理</label>
            <label><input type="radio" name="stage" checked={stage === 'correct'} onChange={() => setStage('correct')} />先校对再整理</label>
          </fieldset>
          <label><input type="checkbox" checked={authorized} disabled={busy} onChange={(e) => setAuthorized(e.target.checked)} />
            我有权保存和处理这些文件，允许将正文发送至当前账号配置的模型。删除文章后仍保留原件。</label>
          <div className={s.footer}>
            <small>{history.data?.pipeline === 'stub' ? '当前为演示模式，生成示例文章，不调用外部模型。' : '模型按实际用量计费。重复和预检失败的文件会跳过。'}</small>
            <Button variant="primary" disabled={!authorized || busy} onClick={() => void submit()}>导入并生成 {ready.length} 篇文章</Button>
          </div>
        </div>}
      </section>

      <section className={s.panel} aria-label="导入记录">
        <div className={s.heading}>
          <h2>导入记录 <span>{history.data?.total ?? 0}</span></h2>
          <Button size="sm" variant="ghost" icon={<Icon name="refresh" size={13} />} onClick={() => void history.refetch()}>刷新</Button>
        </div>
        {history.isError && <p className={s.error}>{history.error.message}</p>}
        {history.isPending && <p className={s.sub}>正在加载…</p>}
        {history.data && !records.length && <p className={s.empty}>导入后可在这里查看处理进度、打开文章或下载原件。</p>}
        {records.map((item) => <div key={item.video_id} className={s.row}>
          <div className={s.info}>
            <strong>{item.filename}</strong>
            <small>{formatDateTime(item.imported_at)} · {item.segment_count} 段 · {item.character_count.toLocaleString()} 字符</small>
            <small title={item.sha256}>版本 {item.sha256.slice(0, 8)}</small>
          </div>
          <div className={s.actions}>
            <Status item={item} />
            <RecordLinks item={item} />
          </div>
        </div>)}
        {history.data && history.data.total > 20 && <div className={s.footer}>
          <Button size="sm" disabled={!offset} onClick={() => setOffset(offset - 20)}>上一页</Button>
          <span>第 {offset / 20 + 1} 页</span>
          <Button size="sm" disabled={offset + 20 >= history.data.total} onClick={() => setOffset(offset + 20)}>下一页</Button>
        </div>}
      </section>
    </Page>
  );
}
