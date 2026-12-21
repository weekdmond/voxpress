import { useEffect, useMemo, useState } from 'react';
import { Button, Chip } from '@/components/primitives';
import { formatCueTime, formatDuration } from '@/lib/format';
import type { TranscriptSegment } from '@/types/api';
import s from './Reader.module.css';

type CorrectionStatus = 'pending' | 'ok' | 'skipped' | 'failed' | null | undefined;

interface DrawerProps {
  segments: TranscriptSegment[];
  rawText?: string | null;
  correctedText?: string | null;
  correctionStatus?: CorrectionStatus;
  corrections?: Array<{ from: string; to: string; reason: string }>;
  whisperModel?: string | null;
  whisperLanguage?: string | null;
  correctorModel?: string | null;
  initialPromptUsed?: string | null;
}

function locationLabel(segment: TranscriptSegment) {
  if (segment.start_ms != null && segment.end_ms != null) {
    const source = segment.speaker_id != null
      ? `说话人 ${segment.speaker_id + 1} · `
      : segment.number != null ? `#${segment.cue ?? segment.number} · ` : '';
    return `${source}${formatCueTime(segment.start_ms)} – ${formatCueTime(segment.end_ms)}`;
  }
  if (segment.char_start != null) {
    return `第 ${segment.number} 段 · 第 ${segment.char_start + 1}–${segment.char_end} 字符`;
  }
  return segment.ts_sec == null ? '—' : formatDuration(segment.ts_sec);
}

function correctionChip(status: CorrectionStatus) {
  switch (status) {
    case 'ok':
      return <Chip variant="ok">已完成</Chip>;
    case 'skipped':
      return <Chip>未启用纠错</Chip>;
    case 'failed':
      return <Chip variant="danger">纠错失败 · 已降级原稿</Chip>;
    case 'pending':
      return <Chip variant="warn">等待纠错</Chip>;
    default:
      return null;
  }
}

function WordTimes({ words }: { words: NonNullable<TranscriptSegment['words']> }) {
  const [open, setOpen] = useState(false);
  return (
    <details className={s.wordList} onToggle={e => setOpen(e.currentTarget.open)}>
      <summary>逐词时间 · {words.length}</summary>
      {open && words.map((word, i) => (
        <div key={i}>
          <span className={s.ts}>{formatCueTime(word.start_ms)} – {formatCueTime(word.end_ms)}</span>
          {' '}{word.text}{word.punctuation}
        </div>
      ))}
    </details>
  );
}

export function Drawer({
  segments,
  rawText,
  correctedText,
  correctionStatus,
  corrections = [],
  whisperModel,
  whisperLanguage,
  correctorModel,
  initialPromptUsed,
}: DrawerProps) {
  const preferOriginal = segments[0]?.number != null || correctionStatus === 'skipped';
  const [mode, setMode] = useState<'corrected' | 'raw'>(
    !preferOriginal && correctedText?.trim() ? 'corrected' : 'raw',
  );
  useEffect(() => {
    setMode(!preferOriginal && correctedText?.trim() ? 'corrected' : 'raw');
  }, [correctedText, preferOriginal]);
  const correctedParagraphs = useMemo(
    () =>
      (correctedText || '')
        .split('\n')
        .map((part) => part.trim())
        .filter(Boolean),
    [correctedText],
  );
  const rawParagraphs = useMemo(
    () =>
      (rawText || '')
        .split('\n')
        .map((part) => part.trim())
        .filter(Boolean),
    [rawText],
  );

  const meta = [
    whisperModel ? `whisper ${whisperModel}` : null,
    whisperLanguage === 'auto' ? '自动语言' : whisperLanguage === 'zh' ? '中文' : whisperLanguage,
  ].filter(Boolean);

  return (
    <aside className={s.drawer}>
      <div className={s.drawerHead}>
        <div className={s.drawerHeadTop}>
          <span className={s.drawerKicker}>纠错状态</span>
          {correctionChip(correctionStatus)}
        </div>
        <div className={s.drawerModeBar} role="tablist" aria-label="逐字稿版本">
          <Button
            size="sm"
            variant={mode === 'corrected' ? 'primary' : 'default'}
            onClick={() => setMode('corrected')}
            disabled={!correctedText?.trim()}
          >
            纠错后稿
          </Button>
          <Button
            size="sm"
            variant={mode === 'raw' ? 'primary' : 'default'}
            onClick={() => setMode('raw')}
          >
            原始稿
          </Button>
        </div>
        <div className={s.drawerMetaStack}>
          {meta.length ? <span className={s.drawerMeta}>{meta.join(' · ')}</span> : null}
          {mode === 'corrected' && correctorModel ? (
            <span className={s.drawerMeta}>corrector {correctorModel}</span>
          ) : null}
          {initialPromptUsed ? (
            <span className={s.drawerMeta}>initial prompt 已注入</span>
          ) : null}
        </div>
      </div>
      <div className={s.drawerBody}>
        {mode === 'raw' ? (
          segments.map((seg, i) => (
            <div key={`${seg.ts_sec}-${i}`} className={seg.number || seg.start_ms != null ? s.localSeg : s.seg}>
              <span className={s.ts}>{locationLabel(seg)}</span>
              <span>{seg.text}</span>
              {seg.words?.length ? <WordTimes words={seg.words} /> : null}
            </div>
          ))
        ) : correctedParagraphs.length ? (
          <>
            <div className={s.correctedBlock}>
              {correctedParagraphs.map((part, idx) => (
                <p key={idx}>{part}</p>
              ))}
            </div>
            {corrections.length ? (
              <div className={s.changeList}>
                <div className={s.changeListTitle}>本次纠错 {corrections.length} 处</div>
                {corrections.map((change, idx) => (
                  <div key={`${change.from}-${change.to}-${idx}`} className={s.changeItem}>
                    <strong>{change.from}</strong>
                    <span>→</span>
                    <strong>{change.to}</strong>
                    {change.reason ? <em>{change.reason}</em> : null}
                  </div>
                ))}
              </div>
            ) : null}
          </>
        ) : rawParagraphs.length ? (
          <div className={s.correctedBlock}>
            {rawParagraphs.map((part, idx) => (
              <p key={idx}>{part}</p>
            ))}
          </div>
        ) : (
          <div className={s.drawerEmpty}>暂无逐字稿</div>
        )}
      </div>
    </aside>
  );
}
