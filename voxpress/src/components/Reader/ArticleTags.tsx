import { useState } from 'react';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { toast } from 'sonner';
import { Button, ConfirmDialog, Icon, Textarea } from '@/components/primitives';
import { api, ApiError } from '@/lib/api';
import type { Article, ArticleDetail } from '@/types/api';

export function ArticleTags({ id, tags }: Pick<Article, 'id' | 'tags'>) {
  const qc = useQueryClient();
  const [draft, setDraft] = useState<string | null>(null);
  const save = useMutation({
    mutationFn: (next: string[]) => api.patch<Article>(`/api/articles/${id}`, { tags: next }),
    onSuccess: (saved) => {
      // A PATCH returns the summary, without the reader's source and transcript.
      qc.setQueryData<ArticleDetail>(['article', id], (prev) =>
        prev ? { ...prev, tags: saved.tags, updated_at: saved.updated_at } : prev,
      );
      void qc.invalidateQueries({ queryKey: ['articles'] });
      setDraft(null);
      toast.success('标签已保存');
    },
    onError: (error) => {
      if (error instanceof ApiError && error.status === 404) {
        void qc.invalidateQueries({ queryKey: ['article', id] });
      }
    },
  });

  function submit() {
    if (draft === null || save.isPending) return;
    const values = draft.split('\n').map((line) => line.trim().replace(/^#+/, '').trim());
    const next = [...new Set(values.filter(Boolean))];
    if (next.length === tags.length && next.every((tag, i) => tag === tags[i])) {
      setDraft(null);
      return;
    }
    save.mutate(next);
  }

  return (
    <>
      <Button
        size="sm"
        aria-haspopup="dialog"
        icon={<Icon name="tag" size={12} />}
        onClick={() => {
          save.reset();
          setDraft(tags.join('\n'));
        }}
      >
        标签
      </Button>
      <ConfirmDialog
        open={draft !== null}
        title="编辑文章标签"
        description="每行一个标签，重复项会自动合并。清空后保存可移除全部标签。"
        confirmLabel={save.isPending ? '正在保存…' : '保存标签'}
        pending={save.isPending}
        onCancel={() => setDraft(null)}
        onConfirm={submit}
      >
        <Textarea
          aria-label="文章标签"
          autoFocus
          rows={5}
          value={draft ?? ''}
          disabled={save.isPending}
          onChange={(event) => setDraft(event.target.value)}
        />
        {save.isError && (
          <p role="alert" style={{ marginTop: 8, color: 'var(--vp-ink-2)' }}>
            标签保存失败，输入已保留，请稍后重试。
          </p>
        )}
      </ConfirmDialog>
    </>
  );
}
