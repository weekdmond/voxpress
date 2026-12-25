import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { toast } from 'sonner';
import { Button, ConfirmDialog, Icon } from '@/components/primitives';
import { STAGE_LABEL } from '@/components/Task/TaskChainBar';
import { api } from '@/lib/api';
import { formatCost, formatDateTime, formatDuration } from '@/lib/format';
import type { TaskRerunResult, TaskStage } from '@/types/api';
import s from './OperationsMonitor.module.css';

const LIMIT = 20;
const PLATFORMS = { douyin: '抖音', youtube: 'YouTube' };

interface RecoveryItem {
  id: string;
  title: string;
  creator: string;
  platform: keyof typeof PLATFORMS;
  failed_at: string;
  duration_sec: number;
  stage: TaskStage;
  reason: string;
  audio_archived: boolean;
  video_archived: boolean;
  action: string;
  can_resume: boolean;
  cost_pending: boolean;
  check_access: boolean;
}

interface Monitor {
  days: number;
  done: number;
  failed: number;
  success_rate: number | null;
  delayed: number;
  alerts: string[];
  sync: {
    finished_at: string | null;
    compensated: number;
    platforms: {
      platform: keyof typeof PLATFORMS;
      failed_cycles: number;
      counts: { total: number; refreshed: number; failed: number; skipped: number } | null;
    }[];
  };
  review: { total: number; items: RecoveryItem[] };
  reasons: { label: string; count: number }[];
  models: { model: string; cost_cny: number; pending: number }[];
  cost_cny: number;
  pending: number;
}

export function OperationsMonitor() {
  const qc = useQueryClient();
  const [offset, setOffset] = useState(0);
  const [selected, setSelected] = useState<string[]>([]);
  const [review, setReview] = useState<RecoveryItem[]>([]);
  const { data, isFetching, isError, refetch } = useQuery({
    queryKey: ['system-jobs', 'monitor', offset],
    queryFn: () => api.get<Monitor>(`/api/system-jobs/monitor?offset=${offset}&limit=${LIMIT}`),
    refetchInterval: 60_000,
  });
  useEffect(() => {
    if (data && offset && offset >= data.review.total) setOffset(0);
  }, [data, offset]);

  const recover = useMutation({
    mutationFn: (items: RecoveryItem[]) => api.post<TaskRerunResult>('/api/system-jobs/recover', {
      task_ids: items.map(item => item.id),
      reviewed_ids: items.filter(item => item.cost_pending || item.check_access).map(item => item.id),
      confirm_cost: true,
    }),
    onSuccess: (result) => {
      const skipped = result.skipped_ids.length;
      const notify = result.processed ? toast.success : toast.info;
      notify(`${result.processed} 条已加入队列${skipped ? `，${skipped} 条状态变化或需核对，已跳过` : ''}`);
      setReview([]);
      setSelected([]);
      qc.invalidateQueries({ queryKey: ['tasks'] });
      qc.invalidateQueries({ queryKey: ['system-jobs', 'monitor'] });
    },
    onError: (error: Error) => toast.error(error.message || '续跑失败，请刷新后查看任务状态'),
  });

  if (!data) {
    return isError ? (
      <div role="alert">运行监控加载失败 <Button size="sm" onClick={() => refetch()}>重试</Button></div>
    ) : <p role="status">正在读取运行记录…</p>;
  }
  const { items, total } = data.review;
  const available = items.filter(item => item.can_resume);
  const checked = available.filter(item => selected.includes(item.id));
  const all = available.length > 0 && checked.length === available.length;
  const page = (next: number) => { setOffset(next); setSelected([]); };
  const hasPending = review.some(item => item.cost_pending);
  const hasDenied = review.some(item => item.check_access);
  return (
    <div className={s.monitor}>
      <div className={s.heading}>
        <span>近 {data.days} 天 · 按实际结束的任务统计，重跑单独计次</span>
        <Button size="sm" icon={<Icon name="refresh" size={13} />} disabled={isFetching} onClick={() => refetch()}>
          刷新监控
        </Button>
      </div>
      {isError && <div role="alert" className={s.warning}>本次刷新失败，以下为上次读取的记录</div>}
      <div className={s.metrics}>
        <div>任务成功率<strong>{data.success_rate === null ? '—' : `${data.success_rate}%`}</strong>
          成功 {data.done} · 失败 {data.failed}</div>
        <div>模型费用<strong>{formatCost(data.cost_cny)}</strong>待核 {data.pending} 次</div>
        <div>等待重试<strong>{data.delayed}</strong>当前延迟队列</div>
        <div>未完成视频<strong>{total}</strong>自动转译失败，尚无文稿</div>
      </div>
      {data.alerts.length > 0 && (
        <div className={s.warning} role="status">
          <b>需要关注</b>
          {data.alerts.map(message => <span key={message}>{message}</span>)}
        </div>
      )}
      <div className={s.panels}>
        <section>
          <h3>最近一次来源同步</h3>
          {data.sync.platforms.map(({ platform, counts, failed_cycles }) => (
            <div className={s.row} key={platform}>
              <b>{PLATFORMS[platform]}</b>
              <span>{!counts ? '暂无分平台记录' : !counts.total ? '暂无来源' :
                `成功 ${counts.refreshed} · 失败 ${counts.failed} · 跳过 ${counts.skipped}`}
                {failed_cycles > 0 && <small>近 24 小时有 {failed_cycles} 轮同步失败</small>}
              </span>
            </div>
          ))}
          {data.sync.finished_at && <small>{formatDateTime(data.sync.finished_at)} · 补偿 {data.sync.compensated} 条</small>}
        </section>
        <section>
          <h3>失败原因</h3>
          {data.reasons.map(({ label, count }) => (
            <div key={label} className={s.row}>
              <span>{label}</span>
              <meter aria-label={label} min={0} max={data.failed} value={count} />
              <b>{count}</b>
            </div>
          ))}
          {!data.failed && <small>本期没有失败任务</small>}
        </section>
        <section>
          <h3>模型费用明细</h3>
          {data.models.map(({ model, cost_cny, pending }) => (
            <div className={s.row} key={model}>
              <span>{model}</span>
              <b>{formatCost(cost_cny)}{pending ? ` · ${pending} 次待核` : ''}</b>
            </div>
          ))}
          {!data.models.length && <small>本期没有计费记录</small>}
        </section>
      </div>
      <section>
        <div className={s.heading}>
          <h3>未完成的自动转译 · {total}</h3>
          <Button size="sm" variant="primary" disabled={!checked.length || isError || recover.isPending}
            onClick={() => setReview(checked)}>续跑所选 ({checked.length})</Button>
        </div>
        {total === 0 ? <p>近 {data.days} 天没有待恢复的视频。</p> : (
          <>
            <label className={s.select}>
              <input type="checkbox" checked={all} disabled={!available.length}
                onChange={() => setSelected(all ? [] : available.map(item => item.id))} />
              全选本页可续跑项 ({available.length})
            </label>
            {items.map(item => (
              <div key={item.id} className={s.item}>
                <input type="checkbox" aria-label={`选择${item.title}`} disabled={!item.can_resume}
                  checked={item.can_resume && selected.includes(item.id)}
                  onChange={e => setSelected(e.target.checked ? [...selected, item.id] : selected.filter(id => id !== item.id))} />
                <div>
                  <Link to={`/tasks?task=${item.id}`}>{item.title || '查看任务'}</Link>
                  <small>{PLATFORMS[item.platform]} · {item.creator} · {formatDuration(item.duration_sec)} · {formatDateTime(item.failed_at)}</small>
                </div>
                <div>
                  {STAGE_LABEL[item.stage]} · {item.reason}
                  <small>{item.audio_archived ? '有音频归档' : item.video_archived ? '有视频归档' : '无媒体归档'}
                    {item.cost_pending ? ' · 费用待核' : ''}</small>
                </div>
                <div>{item.action}<small>{item.can_resume ? '可确认续跑' : '需人工核查'}</small></div>
              </div>
            ))}
            {total > LIMIT && <div className={s.pager}>
              <Button size="sm" disabled={offset === 0} onClick={() => page(offset - LIMIT)}>上一页</Button>
              {offset / LIMIT + 1} / {Math.ceil(total / LIMIT)}
              <Button size="sm" disabled={offset + LIMIT >= total} onClick={() => page(offset + LIMIT)}>下一页</Button>
            </div>}
          </>
        )}
      </section>
      <ConfirmDialog open={review.length > 0} title={`确认续跑 ${review.length} 条视频？`}
        description="系统会重新检查任务状态并优先复用可用归档。转写、纠错和整理可能产生新的模型费用。"
        confirmLabel={hasPending || hasDenied ? '已核对，确认续跑' : '确认续跑'}
        pending={recover.isPending} onCancel={() => setReview([])} onConfirm={() => recover.mutate(review)}>
        {hasPending && <p>所选任务存在待核费用，请先核对原模型调用及账单，避免重复提交。</p>}
        {hasDenied && <p>所选视频曾被平台拒绝访问，请先确认访问已恢复。</p>}
      </ConfirmDialog>
    </div>
  );
}
