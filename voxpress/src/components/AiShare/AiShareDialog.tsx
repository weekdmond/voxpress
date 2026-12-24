import { useEffect, useMemo, useRef, useState } from 'react';
import { skipToken, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { api, apiUrl } from '@/lib/api';
import { Button, Icon } from '@/components/primitives';
import s from './AiShareDialog.module.css';

interface Props {
  open: boolean;
  articleIds: string[];
  onClose: () => void;
}

interface Preview { markdown: string; fingerprint: string }
interface ReadLink { id: string; url: string; expires_at: string }

export function AiShareDialog({ open, ...props }: Props) {
  if (!open || !props.articleIds.length) return null;
  return <Share key={props.articleIds.join(',')} {...props} />;
}

function Share({ articleIds, onClose }: Omit<Props, 'open'>) {
  const dialog = useRef<HTMLDialogElement>(null);
  const message = useRef<HTMLTextAreaElement>(null);
  const [notice, setNotice] = useState('');
  const client = useQueryClient();
  const [useLink, setUseLink] = useState(false);
  const preview = useQuery({
    queryKey: ['article-reading', articleIds],
    queryFn: ({ signal }) => api.post<Preview>('/api/articles/share/preview', { article_ids: articleIds }, { signal }),
    gcTime: 0,
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
  // Keep a generated link revocable when the dialog is reopened in this tab.
  // AuthProvider clears this in-memory cache on logout or account switch.
  const linkKey = useMemo(
    () => ['article-read-link', articleIds, preview.data?.fingerprint] as const,
    [articleIds, preview.data?.fingerprint],
  );
  const { data: link } = useQuery<ReadLink | null>({
    queryKey: linkKey,
    queryFn: skipToken,
    gcTime: 60 * 60 * 1000,
  });
  const create = useMutation({
    mutationFn: (fingerprint: string) =>
      api.post<ReadLink>('/api/articles/share/link', { article_ids: articleIds, fingerprint }),
    onSuccess: (data) => {
      client.setQueryData(linkKey, data);
      setUseLink(true);
      setNotice('');
    },
    onError: (error) => setNotice(error.message),
    gcTime: 0,
  });
  const revoke = useMutation({
    mutationFn: (id: string) => api.del('/api/articles/share/link/' + id),
    onSuccess: () => {
      client.setQueryData(linkKey, null);
      setUseLink(false);
      setNotice('链接已撤销');
      create.reset();
    },
    onError: (error) => setNotice(error.message),
  });

  useEffect(() => {
    const node = dialog.current!;
    node.showModal();
    return () => node.close();
  }, []);
  useEffect(() => {
    if (!link) return;
    const timer = window.setTimeout(() => {
      client.setQueryData(linkKey, null);
      setUseLink(false);
      setNotice('链接已过期，可以重新生成');
    }, Math.max(0, Date.parse(link.expires_at) - Date.now()));
    return () => window.clearTimeout(timer);
  }, [client, link, linkKey]);

  const markdown = preview.data?.markdown ?? '';
  const url = link ? new URL(apiUrl(link.url), window.location.href).href : '';
  const request = articleIds.length === 1 ? '请先读完这篇文稿，等我提问。' : '请先读完这些文稿，等我提问。';
  const prompt = request + '\n\n' + (useLink && url ? url : markdown);

  async function copy() {
    try {
      await navigator.clipboard.writeText(prompt);
      setNotice('已复制，请粘贴到 AI 对话中');
    } catch {
      message.current?.select();
      setNotice('请手动复制选中的内容');
    }
  }

  function download() {
    const file = URL.createObjectURL(new Blob([markdown], { type: 'text/markdown;charset=utf-8' }));
    const anchor = document.createElement('a');
    anchor.href = file;
    anchor.download = 'SpeechFolio.md';
    anchor.click();
    window.setTimeout(() => URL.revokeObjectURL(file), 1000);
  }

  const busy = create.isPending || revoke.isPending;
  return (
    <dialog
      ref={dialog}
      className={s.dialog}
      aria-label="发给 AI"
      onCancel={(event) => { event.preventDefault(); if (!busy) onClose(); }}
      onClick={(event) => { if (event.target === dialog.current && !busy) onClose(); }}
    >
      <div className={s.body}>
        <header className={s.row}>
          <h2>发给 AI</h2>
          <button className={s.close} onClick={onClose} disabled={busy} aria-label="关闭">×</button>
        </header>
        {preview.isPending ? <p>正在读取文稿…</p> : preview.isError ? (
          <div role="alert">{preview.error.message} <Button onClick={() => preview.refetch()}>重试</Button></div>
        ) : (
          <>
            <div className={s.row}>
              <span>{articleIds.length} 篇文稿 · {markdown.length.toLocaleString()} 字符</span>
              <Button size="sm" variant="ghost" onClick={download} icon={<Icon name="download" size={13} />}>下载文稿</Button>
            </div>
            <textarea ref={message} aria-label="将复制的内容" readOnly value={prompt} className={s.message} />
            <div className={s.actions}>
              <Button variant="primary" onClick={copy} disabled={busy} icon={<Icon name="doc" size={14} />}>
                {useLink ? '复制阅读请求和链接' : '复制阅读请求和全文'}
              </Button>
              {link ? (
                <>
                  <Button disabled={busy} onClick={() => { setUseLink(!useLink); setNotice(''); }}>
                    {useLink ? '改用全文' : '改用链接'}
                  </Button>
                  <Button variant="ghost" disabled={busy} onClick={() => revoke.mutate(link.id)}>撤销链接</Button>
                </>
              ) : (
                <Button disabled={busy} onClick={() => create.mutate(preview.data.fingerprint)}>
                  {create.isPending ? '正在生成…' : '生成只读链接'}
                </Button>
              )}
            </div>
            <p className={s.hint}>
              {link
                ? '持链接者可免登录阅读，最长 1 小时。退出登录、修改文稿或撤销后失效。'
                : '只读链接有效期为 1 小时，任何持有链接的人都能阅读。'}
              {useLink && ' 如果 AI 无法打开链接，可改用全文或上传文稿。'}
            </p>
            {notice && <div className={s.notice} role="status">{notice}</div>}
            <div className={s.services}>
              <span>复制后粘贴到</span>
              <a href="https://chatgpt.com/" target="_blank" rel="noopener noreferrer">ChatGPT</a>
              <a href="https://gemini.google.com/app" target="_blank" rel="noopener noreferrer">Gemini</a>
              <a href="https://claude.ai/new" target="_blank" rel="noopener noreferrer">Claude</a>
            </div>
          </>
        )}
      </div>
    </dialog>
  );
}
