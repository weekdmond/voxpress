import { useRef, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { toast } from 'sonner';
import { Page, PageHead } from '@/layouts/AppShell';
import { Box, Button, Chip, Divider, Field, Input, Row, Select, Textarea } from '@/components/primitives';
import { LoadNotice, LoadingNotice } from '@/components/LoadNotice';
import { api, ApiError, retryRead } from '@/lib/api';
import type { Settings as SettingsT } from '@/types/api';

type SettingsPatch = { [K in keyof SettingsT]?: Partial<SettingsT[K]> };

function cookieLabel(cookie: SettingsT['cookie']) {
  switch (cookie.status) {
    case 'ok': return '验证通过';
    case 'expired': return '需重新登录';
    case 'untested': return '已保存，待验证';
    case 'unverified':
      if (cookie.issue?.reason === 'access_denied' || cookie.issue?.reason === 'client_unrecognized') {
        return '访问受限';
      }
      if (cookie.issue?.reason === 'rate_limited') return '请求受限';
      return '暂未验证';
    default: return '未导入';
  }
}

// A null draft follows server changes. A pending save can only acknowledge the
// exact edit it submitted, never a newer edit or another form's draft.
function useDraft(saved = '', trim = false) {
  const [edit, setEdit] = useState<string | null>(null);
  return {
    value: edit ?? saved,
    change: (value: string) => setEdit(value),
    reset: () => setEdit(null),
    acknowledge: (submitted: string) =>
      setEdit((latest) => (trim ? latest?.trim() : latest) === submitted ? null : latest),
  };
}

const youtubeLabels = {
  missing: '未导入', untested: '已保存，待验证', unverified: '暂未验证',
  partial: '仅元数据可用', ok: '已验证', expired: '需重新登录',
};

// Allowlist export fields. Never serialize arbitrary connection settings or URLs.
function exportableSettings(s: SettingsT) {
  return {
    llm: { backend: s.llm.backend, model: s.llm.model, concurrency: s.llm.concurrency },
    whisper: { model: s.whisper.model, language: s.whisper.language, enable_initial_prompt: s.whisper.enable_initial_prompt, diarization_enabled: s.whisper.diarization_enabled },
    corrector: { enabled: s.corrector.enabled, model: s.corrector.model, template: s.corrector.template },
    article: { generate_background_notes: s.article.generate_background_notes },
    prompt: { version: s.prompt.version, template: s.prompt.template, background_notes_template: s.prompt.background_notes_template },
    topic_taxonomy: s.topic_taxonomy,
    cookie: { status: s.cookie.status, last_tested_at: s.cookie.last_tested_at },
    youtube_cookie: { status: s.youtube_cookie.status, last_tested_at: s.youtube_cookie.last_tested_at },
    youtube_proxy: { configured: !!s.youtube_proxy.url },
    dashscope: { configured: s.dashscope.configured },
    oss: { configured: s.oss.configured, region: s.oss.region },
    storage: { audio_retain_days: s.storage.audio_retain_days, used_bytes: s.storage.used_bytes },
  };
}

export function SettingsPage() {
  const qc = useQueryClient();
  const cookieInputRef = useRef<HTMLInputElement>(null);
  const youtubeCookieInputRef = useRef<HTMLInputElement>(null);
  const [cookieFile, setCookieFile] = useState<File | null>(null);
  const [youtubeCookieFile, setYoutubeCookieFile] = useState<File | null>(null);
  const settingsQuery = useQuery({
    queryKey: ['settings'],
    queryFn: () => api.get<SettingsT>('/api/settings'),
    retry: retryRead,
  });
  const settings = settingsQuery.data;
  const { data: models } = useQuery({
    queryKey: ['models'],
    queryFn: () => api.get<{ llm: string[]; corrector: string[]; transcribe: string[] }>('/api/models'),
    staleTime: 5 * 60_000,
  });

  const prompt = useDraft(settings?.prompt.template);
  const corrector = useDraft(settings?.corrector.template);
  const baseUrl = useDraft(settings?.dashscope.base_url, true);
  const apiKey = useDraft('', true);
  const asrBucket = useDraft(settings?.oss.asr_bucket ?? '', true);
  const proxy = useDraft(settings?.youtube_proxy.url, true);

  const patch = useMutation({
    mutationFn: (p: SettingsPatch) => api.patch<SettingsT>('/api/settings', p),
    scope: { id: 'personal-settings' },
    onMutate: () => qc.getQueryCache().find({ queryKey: ['settings'] }),
    onSuccess: (s, submitted, original) => {
      // Ignore responses from a previous session after the query cache was cleared.
      if (!original || original !== qc.getQueryCache().find({ queryKey: ['settings'] })) return;
      qc.setQueryData(['settings'], s);
      if (submitted.prompt?.template !== undefined) prompt.acknowledge(submitted.prompt.template);
      if (submitted.corrector?.template !== undefined) corrector.acknowledge(submitted.corrector.template);
      if (submitted.dashscope) {
        if (submitted.dashscope.base_url !== undefined) baseUrl.acknowledge(submitted.dashscope.base_url);
        if (submitted.dashscope.api_key) apiKey.acknowledge(submitted.dashscope.api_key);
      }
      if (submitted.youtube_proxy?.url !== undefined) proxy.acknowledge(submitted.youtube_proxy.url);
      if (submitted.oss?.asr_bucket != null) asrBucket.acknowledge(submitted.oss.asr_bucket);
      toast.success('已保存');
    },
    onError: (err: Error) => toast.error(err.message || '保存失败'),
  });

  const testCookie = useMutation({
    mutationFn: async () => {
      if (cookieFile) {
        const form = new FormData();
        form.append('file', cookieFile);
        await api.postForm('/api/cookie', form);
      } else if (!settings || settings.cookie.status === 'missing') {
        throw new Error('请先选择 cookies.txt 文件');
      }
      try {
        return await api.post<{ status: string; detail?: string }>('/api/cookie/test');
      } catch (err) {
        if (err instanceof ApiError) throw err;
        throw new Error('Cookie 已保存，未收到验证结果。请检查网络后重新测试。');
      }
    },
    onSuccess: (r) =>
      r.status === 'ok'
        ? toast.success(r.detail ? `Cookie 测试通过 · ${r.detail}` : 'Cookie 测试通过')
        : toast.warning(r.detail || '暂时无法验证 Cookie，请稍后重试。'),
    onError: (err: Error) => {
      if (err instanceof ApiError && err.code.startsWith('douyin_')) {
        toast.warning(err.message);
      } else {
        toast.error(err.message || 'Cookie 测试失败');
      }
    },
    onSettled: async () => {
      setCookieFile(null);
      if (cookieInputRef.current) cookieInputRef.current.value = '';
      await qc.invalidateQueries({ queryKey: ['settings'] });
    },
  });

  const testYoutubeCookie = useMutation({
    mutationFn: async () => {
      if (youtubeCookieFile) {
        const form = new FormData();
        form.append('file', youtubeCookieFile);
        await api.postForm('/api/youtube-cookie', form);
      } else if (!settings?.youtube_cookie.source_name) {
        throw new Error('请先选择 YouTube cookies.txt 文件');
      }
      return api.post<{ status: string; detail?: string }>('/api/youtube-cookie/test');
    },
    onSuccess: (r) =>
      r.status === 'ok'
        ? toast.success(r.detail ? `YouTube Cookie 测试通过 · ${r.detail}` : 'YouTube Cookie 测试通过')
        : toast.warning(r.detail || 'YouTube Cookie 暂时无法验证，请稍后重试'),
    onError: (err: Error) => toast.error(err.message || 'YouTube Cookie 测试失败'),
    onSettled: async () => {
      setYoutubeCookieFile(null);
      if (youtubeCookieInputRef.current) youtubeCookieInputRef.current.value = '';
      await qc.invalidateQueries({ queryKey: ['settings'] });
    },
  });

  const exportSettings = () => {
    if (!settings) return;
    const payload = {
      exported_at: new Date().toISOString(),
      source: 'speechfolio-settings',
      settings: exportableSettings(settings),
      available_models: models ?? null,
    };
    const blob = new Blob([JSON.stringify(payload, null, 2)], {
      type: 'application/json;charset=utf-8',
    });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    const stamp = new Date().toISOString().replace(/[:]/g, '-').replace(/\.\d+Z$/, 'Z');
    link.href = url;
    link.download = `speechfolio-settings-${stamp}.json`;
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    URL.revokeObjectURL(url);
    toast.success('配置已导出为 JSON');
  };

  const loadError = settingsQuery.isError && (
    <LoadNotice
      title={settings ? '设置刷新失败' : '设置加载失败'}
      detail={settings ? '当前显示上次加载的设置，未保存的输入已保留。' : undefined}
      onRetry={() => void settingsQuery.refetch()}
    />
  );
  if (!settings) {
    return (
      <Page>
        <PageHead title="设置" />
        {loadError || <LoadingNotice />}
      </Page>
    );
  }

  const cookie = settings.cookie;
  const cookieHint = cookie.issue?.message ?? (cookie.status === 'unverified'
    ? '上次测试未记录失败原因，无法判断登录是否失效。请直接重新测试。'
    : null);
  const youtube = settings.youtube_cookie;
  const youtubeCookieChip = (
    <Chip variant={youtube.status === 'ok' ? 'ok' : 'warn'}>{youtubeLabels[youtube.status]}</Chip>
  );
  const dashscopeChip = settings.dashscope.configured ? (
    <Chip variant="ok">已配置</Chip>
  ) : (
    <Chip variant="warn">未配置</Chip>
  );
  const dashscopeDirty =
    baseUrl.value !== settings.dashscope.base_url || apiKey.value.trim().length > 0;
  const youtubeProxyDirty = proxy.value.trim() !== settings.youtube_proxy.url;
  const bucket = asrBucket.value.trim();
  const bucketError = !bucket ? null
    : !/^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$/.test(bucket)
      ? '桶名限 3–63 位小写字母、数字和中划线，首尾不能是中划线。'
      : bucket === settings.oss.bucket ? '临时桶和归档桶需要分开。'
      : !settings.oss.asr_region ? '请先保存百炼北京或新加坡接口地址。' : null;
  const llmModelSuggestions = Array.from(new Set([settings.llm.model, ...(models?.llm ?? [])]));
  const audio31 = settings.whisper.model === 'qwen-audio-3.1-asr-flash-filetrans';
  const whisperModelSuggestions = Array.from(new Set([settings.whisper.model, ...(models?.transcribe ?? [])]));
  const correctorModelSuggestions = Array.from(new Set([settings.corrector.model, ...(models?.corrector ?? [])]));

  const checkboxStyle = {
    display: 'inline-flex',
    alignItems: 'center',
    gap: 10,
    minHeight: 40,
    padding: '0 2px',
    fontSize: 13,
    color: 'var(--vp-ink)',
  } as const;

  return (
    <Page>
      <PageHead
        title="设置"
        meta={
          <>
            <span>SpeechFolio v0.4</span>
            <span>· DashScope 云端模式</span>
          </>
        }
      />
      {loadError}

      <Box>
        <Row between>
          <div>
            <strong style={{ fontSize: 14 }}>配置导出</strong>
            <div style={{ color: 'var(--vp-ink-3)', fontSize: 11.5 }}>
              导出已保存的参数和提示词，省略密钥、Cookie 内容和连接地址。
            </div>
          </div>
          <Button variant="primary" onClick={exportSettings}>
            导出 JSON
          </Button>
        </Row>
      </Box>

      {/* LLM */}
      <Box>
        <Row between>
          <div>
            <strong style={{ fontSize: 14 }}>DashScope 连接</strong>
            <div style={{ color: 'var(--vp-ink-3)', fontSize: 11.5 }}>
              配置 API Key 和兼容接口 Base URL。已保存的密钥不会回显。
            </div>
          </div>
          {dashscopeChip}
        </Row>
        <Divider />
        <Field
          label="API Key"
          help={
            settings.dashscope.configured
              ? '当前已配置 DashScope 凭证；如需更换，输入新的 API Key 后保存'
              : '请输入 DashScope API Key，保存后写入后端 settings 表'
          }
        >
          <Input
            type="password"
            value={apiKey.value}
            placeholder={settings.dashscope.configured ? '已配置，留空表示保持不变' : 'sk-...'}
            onChange={(e) => apiKey.change(e.target.value)}
            mono
          />
        </Field>
        <Field label="Base URL" help="默认使用 DashScope OpenAI 兼容接口地址">
          <Input
            value={baseUrl.value}
            onChange={(e) => baseUrl.change(e.target.value)}
            placeholder="https://dashscope.aliyuncs.com/compatible-mode/v1"
            mono
          />
          <div style={{ display: 'flex', gap: 8, marginTop: 10 }}>
            <Button
              onClick={() => {
                baseUrl.reset();
                apiKey.reset();
              }}
            >
              恢复当前
            </Button>
            <Button
              variant={dashscopeDirty ? 'primary' : 'default'}
              disabled={!dashscopeDirty || patch.isPending}
              onClick={() =>
                patch.mutate({
                  dashscope: {
                    base_url: baseUrl.value.trim(),
                    ...(apiKey.value.trim()
                      ? { api_key: apiKey.value.trim() }
                      : {}),
                  },
                })
              }
            >
              保存
            </Button>
          </div>
        </Field>
      </Box>

      <Box>
        <Row between>
          <div>
            <strong style={{ fontSize: 14 }}>文章整理模型</strong>
            <div style={{ color: 'var(--vp-ink-3)', fontSize: 11.5 }}>
              通过 DashScope 兼容接口调用千问模型
            </div>
          </div>
          <Chip variant={settings.dashscope.configured ? 'ok' : 'warn'}>
            {settings.dashscope.configured ? 'DashScope · 已连接' : 'DashScope · 未配置'}
          </Chip>
        </Row>
        <Divider />
        <Field label="后端">
          <Select value={settings.llm.backend} disabled>
            <option value="dashscope">DashScope (阿里云百炼)</option>
          </Select>
        </Field>
        <Field label="模型" help="前端只提供推荐项选择；后端不会按白名单静默回退">
          <Select
            value={settings.llm.model}
            onChange={(e) =>
              patch.mutate({
                llm: {
                  model: e.target.value,
                },
              })
            }
          >
            {llmModelSuggestions.map((m) => (
              <option key={m} value={m}>
                {m}
              </option>
            ))}
          </Select>
        </Field>
        <Field label="并发数" help="同时发往 DashScope 的整理/纠错请求上限">
          <input
            type="number"
            min={1}
            max={20}
            value={settings.llm.concurrency}
            onChange={(e) =>
              patch.mutate({ llm: { concurrency: Number(e.target.value) || 1 } })
            }
            style={{
              width: 80,
              padding: '8px 10px',
              border: '1px solid var(--vp-line)',
              borderRadius: 'var(--vp-radius)',
              background: 'var(--vp-panel)',
              fontSize: 13,
            }}
          />
        </Field>
      </Box>

      {/* Whisper */}
      <Box>
        <Row between>
          <div>
            <strong style={{ fontSize: 14 }}>Qwen ASR 转写</strong>
            <div style={{ color: 'var(--vp-ink-3)', fontSize: 11.5 }}>
              {audio31 ? 'Audio 3.1 · 按输入和输出 Token 计费' : '云端异步文件转写'}
            </div>
          </div>
          <Chip variant={settings.dashscope.configured ? 'ok' : 'warn'}>
            {settings.dashscope.configured ? 'DashScope · 已连接' : 'DashScope · 未配置'}
          </Chip>
        </Row>
        <Divider />
        <Field label="模型" help="切换仅影响新提交的转写。已提交的任务继续使用原模型。">
          <Select
            aria-label="转写模型"
            value={settings.whisper.model}
            onChange={(e) =>
              patch.mutate({
                whisper: {
                  model: e.target.value,
                  diarization_enabled: false,
                },
              })
            }
          >
            {whisperModelSuggestions.map((m) => (
              <option key={m} value={m}>
                {m}
              </option>
            ))}
          </Select>
        </Field>
        <Field label="语言">
          <Select
            value={settings.whisper.language}
            onChange={(e) =>
              patch.mutate({
                whisper: {
                  language: e.target.value as SettingsT['whisper']['language'],
                },
              })
            }
          >
            <option value="zh">强制中文</option>
            <option value="auto">自动识别</option>
          </Select>
        </Field>
        <Field label="转写上下文" help="把博主术语、来源名和视频标题提供给语音模型。可在博主视频库编辑术语。">
          <label style={checkboxStyle}>
            <input
              type="checkbox"
              aria-label="转写上下文"
              checked={settings.whisper.enable_initial_prompt}
              onChange={(e) =>
                patch.mutate({
                  whisper: {
                    enable_initial_prompt: e.target.checked,
                  },
                })
              }
            />
            <span>{settings.whisper.enable_initial_prompt ? '已启用' : '已关闭'}</span>
          </label>
        </Field>
        {audio31 && (
          <Field label="说话人分离" help={settings.oss.asr_bucket
            ? '适合访谈。仅将转写副本转为单声道，建议音频不超过 2 小时。'
            : '请先保存独立的转写临时桶。'}>
            <label style={checkboxStyle}>
              <input
                type="checkbox"
                aria-label="说话人分离"
                disabled={!settings.oss.asr_bucket || patch.isPending}
                checked={settings.whisper.diarization_enabled}
                onChange={(e) => patch.mutate({ whisper: { diarization_enabled: e.target.checked } })}
              />
              <span>{settings.whisper.diarization_enabled ? '已启用' : '已关闭'}</span>
            </label>
          </Field>
        )}
        <Field
          label="转写临时桶"
          help={bucketError || (
            <>
              {settings.oss.asr_region && <>请使用 {settings.oss.asr_region} 的独立私有 OSS 桶，开启按天过期。</>}
              转写时检查桶配置。留空使用原归档链接。
            </>
          )}
        >
          <Input
            aria-label="转写临时桶"
            aria-invalid={!!bucketError}
            value={asrBucket.value}
            placeholder="填写 OSS 桶名"
            onChange={(e) => asrBucket.change(e.target.value)}
          />
        </Field>
        <Row style={{ justifyContent: 'flex-end' }}>
          <Button
            disabled={!!bucketError || bucket === (settings.oss.asr_bucket ?? '') || patch.isPending}
            onClick={() => patch.mutate({ oss: { asr_bucket: bucket } })}
          >
            保存临时桶
          </Button>
        </Row>
      </Box>

      {/* Corrector */}
      <Box>
        <Row between>
          <div>
            <strong style={{ fontSize: 14 }}>转写纠错</strong>
            <div style={{ color: 'var(--vp-ink-3)', fontSize: 11.5 }}>
              在转写与文章整理之间补一层中文 ASR 纠错
            </div>
          </div>
          <Chip variant={settings.corrector.enabled ? 'ok' : 'warn'}>
            {settings.corrector.enabled ? '已启用' : '已关闭'}
          </Chip>
        </Row>
        <Divider />
        <Field label="自动纠错" help="关闭后会直接用原始逐字稿进入整理阶段">
          <label style={checkboxStyle}>
            <input
              type="checkbox"
              checked={settings.corrector.enabled}
              onChange={(e) =>
                patch.mutate({
                  corrector: {
                    enabled: e.target.checked,
                  },
                })
              }
            />
            <span>{settings.corrector.enabled ? '自动运行 correct 阶段' : '跳过 correct 阶段'}</span>
          </label>
        </Field>
        <Field label="纠错模型" help="前端只显示推荐项；若后端服务不支持，会在调用时返回错误">
          <Select
            value={settings.corrector.model}
            onChange={(e) =>
              patch.mutate({
                corrector: {
                  model: e.target.value,
                },
              })
            }
          >
            {correctorModelSuggestions.map((m) => (
              <option key={m} value={m}>
                {m}
              </option>
            ))}
          </Select>
        </Field>
        <Field label="纠错 Prompt" help="专注同音字、成语、专有名词修正，不负责重写全文">
          <Textarea value={corrector.value} onChange={(e) => corrector.change(e.target.value)} rows={8} />
          <div style={{ display: 'flex', gap: 8, marginTop: 10 }}>
            <Button onClick={() => corrector.reset()}>恢复当前</Button>
            <Button
              variant={corrector.value === settings.corrector.template ? 'default' : 'primary'}
              disabled={corrector.value === settings.corrector.template}
              onClick={() =>
                patch.mutate({
                  corrector: {
                    template: corrector.value,
                  },
                })
              }
            >
              保存
            </Button>
          </div>
        </Field>
      </Box>

      {/* Organizer Prompt */}
      <Box>
        <Row between>
          <div>
            <strong style={{ fontSize: 14 }}>文章整理 Prompt</strong>
            <div style={{ color: 'var(--vp-ink-3)', fontSize: 11.5 }}>
              版本 {settings.prompt.version} · 作用于 organize 阶段
            </div>
          </div>
          <Chip>{prompt.value === settings.prompt.template ? '已同步' : '未保存'}</Chip>
        </Row>
        <Divider />
        <Textarea
          value={prompt.value}
          onChange={(e) => prompt.change(e.target.value)}
          rows={6}
        />
        <div style={{ display: 'flex', gap: 8, marginTop: 10 }}>
          <Button onClick={() => prompt.reset()}>恢复当前</Button>
          <Button
            variant={prompt.value === settings.prompt.template ? 'default' : 'primary'}
            disabled={prompt.value === settings.prompt.template}
            onClick={() =>
              patch.mutate({ prompt: { template: prompt.value } })
            }
          >
            保存
          </Button>
        </div>
      </Box>

      {/* Article enhancement */}
      <Box>
        <Row between>
          <div>
            <strong style={{ fontSize: 14 }}>文章增强</strong>
            <div style={{ color: 'var(--vp-ink-3)', fontSize: 11.5 }}>
              对含有代称、隐语、背景简称的视频，补充可关闭的背景注
            </div>
          </div>
          <Chip variant={settings.article.generate_background_notes ? 'ok' : 'warn'}>
            {settings.article.generate_background_notes ? '生成背景注' : '不生成背景注'}
          </Chip>
        </Row>
        <Divider />
        <Field label="生成背景注" help="只追加到文章末尾，不替换正文原话">
          <label style={checkboxStyle}>
            <input
              type="checkbox"
              checked={settings.article.generate_background_notes}
              onChange={(e) =>
                patch.mutate({
                  article: {
                    generate_background_notes: e.target.checked,
                  },
                })
              }
            />
            <span>{settings.article.generate_background_notes ? '已启用' : '已关闭'}</span>
          </label>
        </Field>
      </Box>

      {/* Cookie */}
      <Box>
        <Row between>
          <div>
            <strong style={{ fontSize: 14 }}>抖音 Cookie</strong>
            <div style={{ color: 'var(--vp-ink-3)', fontSize: 11.5 }}>
              {testCookie.isPending ? '正在检查登录状态、作品列表和视频播放地址，可能需要几十秒。' : '用于读取创作者主页和下载视频'}
            </div>
          </div>
          {testCookie.isPending
            ? <Chip variant="accent">验证中</Chip>
            : <Chip variant={cookie.status === 'ok' ? 'ok' : 'warn'}>{cookieLabel(cookie)}</Chip>}
        </Row>
        <Divider />
        <Field
          label="导入 cookies.txt"
          help={
            cookie.last_tested_at
              ? `上次测试 ${new Date(cookie.last_tested_at).toLocaleString('zh-CN')}`
              : cookie.status !== 'missing'
                ? '文件已保存，点击「重新测试」检查抖音访问情况。'
                : '请上传当前 douyin.com 站点导出的 Netscape cookies.txt，不要用 Export All Cookies'
          }
        >
          <div style={{ display: 'grid', gap: 10 }}>
            <input
              ref={cookieInputRef}
              type="file"
              accept=".txt,text/plain"
              onChange={(e) => setCookieFile(e.target.files?.[0] ?? null)}
              style={{ display: 'none' }}
            />
            <div
              style={{
                minHeight: 44,
                display: 'flex',
                alignItems: 'center',
                padding: '0 12px',
                border: '1px dashed var(--vp-line)',
                borderRadius: 'var(--vp-radius)',
                background: 'var(--vp-soft)',
                color: 'var(--vp-ink-2)',
                fontFamily: 'var(--vp-font-mono)',
                fontSize: 12,
                overflowWrap: 'anywhere',
              }}
            >
              {cookieFile
                ? `已选择 ${cookieFile.name}`
                : cookie.status !== 'missing'
                  ? `已保存 ${cookie.source_name ?? '抖音 Cookie'}`
                  : '尚未选择 cookies.txt 文件'}
            </div>
            {cookieHint && !testCookie.isPending && !cookieFile && (
              <div role="status" style={{
                color: 'var(--vp-ink-2)', fontSize: 13, lineHeight: 1.6,
                borderLeft: '3px solid var(--vp-warn)', paddingLeft: 10,
              }}>
                {cookieHint}
              </div>
            )}
            <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
              <Button disabled={testCookie.isPending} onClick={() => cookieInputRef.current?.click()}>
                选择 cookies.txt
              </Button>
              <Button
                variant="primary"
                disabled={
                  testCookie.isPending ||
                  (!cookieFile && cookie.status === 'missing')
                }
                onClick={() => testCookie.mutate()}
              >
                {testCookie.isPending ? '测试中…' : cookieFile ? '导入并测试' : '重新测试'}
              </Button>
            </div>
          </div>
        </Field>
      </Box>

      <Box>
        <Row between>
          <div>
            <strong style={{ fontSize: 14 }}>YouTube Cookie</strong>
            <div style={{ color: 'var(--vp-ink-3)', fontSize: 11.5 }}>
              用于读取 YouTube 登录态、元数据和字幕
            </div>
          </div>
          {youtubeCookieChip}
        </Row>
        {youtube.detail && <p role="status" style={{ fontSize: 13 }}>{youtube.detail}</p>}
        <Divider />
        <Field
          label="导入 YouTube cookies.txt"
          help={
            settings.youtube_cookie.last_tested_at
              ? `当前文件 ${settings.youtube_cookie.source_name ?? '已导入'} · 上次测试 ${new Date(settings.youtube_cookie.last_tested_at).toLocaleString('zh-CN')}`
              : settings.youtube_cookie.source_name
                ? `当前文件 ${settings.youtube_cookie.source_name} · 尚未测试`
                : '请上传当前 youtube.com / google.com 登录态导出的 Netscape cookies.txt'
          }
        >
          <div style={{ display: 'grid', gap: 10 }}>
            <input
              ref={youtubeCookieInputRef}
              type="file"
              accept=".txt,text/plain"
              onChange={(e) => setYoutubeCookieFile(e.target.files?.[0] ?? null)}
              style={{ display: 'none' }}
            />
            <div
              style={{
                minHeight: 44,
                display: 'flex',
                alignItems: 'center',
                padding: '0 12px',
                border: '1px dashed var(--vp-line)',
                borderRadius: 'var(--vp-radius)',
                background: 'var(--vp-soft)',
                color: 'var(--vp-ink-2)',
                fontFamily: 'var(--vp-font-mono)',
                fontSize: 12,
              }}
            >
              {youtubeCookieFile
                ? `已选择 ${youtubeCookieFile.name}`
                : settings.youtube_cookie.source_name
                  ? `当前已导入 ${settings.youtube_cookie.source_name}`
                  : '尚未选择 YouTube cookies.txt 文件'}
            </div>
            <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
              <Button disabled={testYoutubeCookie.isPending} onClick={() => youtubeCookieInputRef.current?.click()}>
                选择 cookies.txt
              </Button>
              <Button
                variant="primary"
                disabled={
                  testYoutubeCookie.isPending ||
                  (!youtubeCookieFile && !settings.youtube_cookie.source_name)
                }
                onClick={() => testYoutubeCookie.mutate()}
              >
                {testYoutubeCookie.isPending ? '测试中…' : youtubeCookieFile ? '导入并测试' : '重新测试'}
              </Button>
            </div>
          </div>
        </Field>
        <Divider />
        <Field
          label="YouTube Proxy"
          help="支持 HTTP、HTTPS 和 SOCKS5。已保存的代理只显示主机和端口。更换时请填完整地址，清空并保存可移除代理。"
        >
          <Input
            type={proxy.value === settings.youtube_proxy.url ? 'text' : 'password'}
            autoComplete="off"
            value={proxy.value}
            placeholder="socks5://127.0.0.1:1080"
            onChange={(e) => proxy.change(e.target.value)}
            mono
          />
          <div style={{ display: 'flex', gap: 8, marginTop: 10, flexWrap: 'wrap' }}>
            <Button onClick={() => proxy.reset()}>恢复当前</Button>
            <Button
              variant={youtubeProxyDirty ? 'primary' : 'default'}
              disabled={!youtubeProxyDirty || patch.isPending}
              onClick={() => patch.mutate({ youtube_proxy: { url: proxy.value.trim() } })}
            >
              保存代理
            </Button>
          </div>
        </Field>
      </Box>

      {/* Storage */}
      <Box>
        <Row between>
          <div>
            <strong style={{ fontSize: 14 }}>存储</strong>
            <div style={{ color: 'var(--vp-ink-3)', fontSize: 11.5 }}>
              音频临时文件策略 · 已占用 {(settings.storage.used_bytes / 1_048_576).toFixed(0)} MB
            </div>
          </div>
          <Chip>数据库: Postgres 16</Chip>
        </Row>
        <Divider />
        <Field label="音频保留天数" help="0 = 处理后立即删除">
          <input
            type="number"
            min={0}
            max={365}
            value={settings.storage.audio_retain_days}
            onChange={(e) =>
              patch.mutate({
                storage: {
                  audio_retain_days: Number(e.target.value) || 0,
                },
              })
            }
            style={{
              width: 80,
              padding: '8px 10px',
              border: '1px solid var(--vp-line)',
              borderRadius: 'var(--vp-radius)',
              background: 'var(--vp-panel)',
              fontSize: 13,
            }}
          />
        </Field>
      </Box>
    </Page>
  );
}
