export type ISO8601 = string;
export type Platform = 'douyin' | 'youtube' | 'local';

export interface Page<T> {
  items: T[];
  cursor: string | null;
  total?: number;
}

export interface FacetItem {
  value: string;
  count: number;
}

export interface ArticleEntities {
  creators?: string[];
  people?: string[];
  organizations?: string[];
  brands?: string[];
  products?: string[];
  places?: string[];
  events?: string[];
  [key: string]: string[] | undefined;
}

export interface Health {
  ok: boolean;
  version: string;
  ollama: boolean;
  whisper: boolean;
  db: boolean;
  deploy_commit: string | null;
  deploy_branch: string | null;
  deployed_at: ISO8601 | null;
}

export interface Creator {
  asr_terms?: string[];
  id: number;
  platform: Platform;
  external_id?: string;
  handle: string;
  name: string;
  initial: string;
  bio: string | null;
  region: string | null;
  avatar_url?: string | null;
  verified: boolean;
  followers: number;
  total_likes: number;
  article_count: number;
  video_count: number;
  recent_update_at: ISO8601 | null;
  processing_stopped_at?: ISO8601 | null;
  processing_stop_reason?: string | null;
  is_stopped?: boolean;
  imported_at: ISO8601;
}

export interface Video {
  id: string;
  creator_id: number;
  title: string;
  duration_sec: number;
  likes: number;
  plays: number;
  comments: number;
  shares: number;
  collects: number;
  published_at: ISO8601 | null;
  updated_at: ISO8601;
  cover_url: string | null;
  source_url: string;
  media_url: string | null;
  article_id: string | null;
}

export interface VideoSummary {
  total: number;
  organized: number;
  pending: number;
}

export interface Article {
  id: string;
  video_id: string;
  creator_id: number;
  latest_task_id?: string | null;
  cover_url?: string | null;
  title: string;
  summary: string;
  content_md: string;
  content_html: string;
  word_count: number;
  tags: string[];
  topics: string[];
  entities: ArticleEntities;
  background_notes?: BackgroundNotes | null;
  likes_snapshot: number;
  duration_sec?: number;
  cost_pending?: boolean;
  cost_cny?: number;
  published_at: ISO8601 | null;
  created_at: ISO8601;
  updated_at: ISO8601;
}

export interface ArticleFacets {
  topics: FacetItem[];
  tags: FacetItem[];
}

export interface ArticleBatchResult {
  requested: number;
  matched: number;
  processed: number;
  task_ids: string[];
  missing_ids: string[];
}

export interface ArticleShareItem {
  id: string;
  title: string;
  creator_name: string;
}

export interface ArticleClaudeShare {
  share_id: string;
  file_name: string;
  article_count: number;
  download_url: string;
  writeback_url: string;
  local_file_path: string;
  created_at: ISO8601;
  articles: ArticleShareItem[];
  missing_ids: string[];
}

export interface TaskBatchResult {
  tasks: Task[];
}

export interface BackgroundAlias {
  term: string;
  refers_to: string;
  confidence: 'high' | 'medium' | 'low';
}

export interface BackgroundNotes {
  aliases: BackgroundAlias[];
  context?: string;
}

export interface LocalSource {
  video_id: string;
  filename: string;
  kind: 'txt' | 'srt' | 'vtt';
  sha256: string;
  parser_version: number;
  segment_count: number;
  character_count: number;
  initial_stage: 'correct' | 'organize';
  authorization: string;
  imported_at: ISO8601;
}

export interface ImportRecord extends LocalSource {
  article_id: string | null;
  task_id: string | null;
  status: Task['status'] | null;
  stage: Task['stage'] | null;
  progress: number | null;
  error: string | null;
}

export interface ArticleSource {
  local?: LocalSource | null;
  platform: Platform;
  source_url: string;
  media_url?: string | null;
  duration_sec: number;
  metrics: {
    likes: number;
    comments: number;
    shares: number;
    collects: number;
    plays: number;
  };
  topics: string[];
  creator_snapshot: {
    name: string;
    handle: string;
    avatar_url?: string | null;
    followers: number;
    verified: boolean;
    region: string | null;
  };
}

export interface TranscriptSegment {
  speaker_id?: number | null;
  words?: Array<{ text: string; start_ms: number; end_ms: number; punctuation: string }> | null;
  ts_sec: number | null;
  number?: number | null;
  cue?: string | null;
  start_ms?: number | null;
  end_ms?: number | null;
  char_start?: number | null;
  char_end?: number | null;
  text: string;
}

export interface ArticleDetail extends Article {
  source: ArticleSource;
  segments: TranscriptSegment[];
  raw_text: string | null;
  corrected_text: string | null;
  correction_status: 'pending' | 'ok' | 'skipped' | 'failed' | null;
  corrections: Array<{ from: string; to: string; reason: string }>;
  whisper_model?: string | null;
  whisper_language?: 'zh' | 'auto' | string | null;
  corrector_model?: string | null;
  initial_prompt_used?: string | null;
}

export type TaskStage = 'download' | 'transcribe' | 'correct' | 'organize' | 'save';
export type TaskStatus = 'queued' | 'running' | 'done' | 'failed' | 'canceled';
export type TaskTriggerKind = 'manual' | 'batch' | 'rerun' | 'auto';
export type SystemJobStatus = 'running' | 'done' | 'failed' | 'skipped';

export interface Task {
  id: string;
  source_url: string;
  title_guess: string;
  creator_id: number | null;
  creator_name: string | null;
  creator_initial: string | null;
  stage: TaskStage;
  status: TaskStatus;
  progress: number;
  eta_sec: number | null;
  detail: string | null;
  article_id: string | null;
  article_title: string | null;
  duration_sec: number;
  cover_url: string | null;
  error: string | null;
  trigger_kind: TaskTriggerKind;
  rerun_of_task_id: string | null;
  resume_from_stage: TaskStage | null;
  primary_model: string | null;
  elapsed_ms: number | null;
  input_tokens: number;
  output_tokens: number;
  total_tokens: number;
  cost_pending?: boolean;
  cost_cny: number;
  started_at: ISO8601;
  updated_at: ISO8601;
  finished_at: ISO8601 | null;
}

export interface TaskStageRun {
  attempt?: number;
  stage: TaskStage;
  status: TaskStatus | 'skipped';
  provider: string | null;
  model: string | null;
  started_at: ISO8601 | null;
  finished_at: ISO8601 | null;
  duration_ms: number | null;
  input_tokens: number;
  output_tokens: number;
  total_tokens: number;
  cost_pending?: boolean;
  cost_cny: number;
  detail: string | null;
  error: string | null;
}

export interface TaskDetail extends Task {
  stage_runs: TaskStageRun[];
  available_rerun_modes: {
    resume?: boolean;
    organize?: boolean;
    full?: boolean;
  };
}

export interface TaskFacetItem {
  value: string;
  count: number;
}

export interface TaskSummary {
  today_tasks: number;
  today_success_rate: number;
  today_cost_pending?: boolean;
  today_cost_cny: number;
  today_total_tokens: number;
  avg_elapsed_ms: number;
  status_counts: Record<string, number>;
  model_facets: TaskFacetItem[];
}

export interface SystemJobRun {
  id: string;
  job_key: string;
  job_name: string;
  trigger_kind: 'scheduled' | 'manual' | 'auto';
  status: SystemJobStatus;
  scope: string | null;
  detail: string | null;
  error: string | null;
  result: {
    failures?: SystemJobResultItem[];
    skipped?: SystemJobResultItem[];
    [key: string]: unknown;
  };
  total_items: number;
  processed_items: number;
  failed_items: number;
  skipped_items: number;
  duration_ms: number | null;
  started_at: ISO8601;
  updated_at: ISO8601;
  finished_at: ISO8601 | null;
}

export interface SystemJobResultItem {
  creator_id?: number;
  platform?: Platform | string;
  name?: string;
  handle?: string | null;
  error?: string;
  reason?: string;
}

export interface SystemJobSummary {
  today_runs: number;
  today_success_rate: number;
  today_processed_items: number;
  today_failed_items: number;
  avg_duration_ms: number;
  status_counts: Record<string, number>;
}

export interface TaskRerunResult {
  requested: number;
  processed: number;
  task_ids: string[];
  skipped_ids: string[];
}

export interface TaskCancelResult {
  requested: number;
  processed: number;
  skipped_ids: string[];
}

export interface Settings {
  llm: {
    backend: 'dashscope';
    model: string;
    concurrency: number;
  };
  whisper: {
    model: string;
    language: 'zh' | 'auto';
    enable_initial_prompt: boolean;
    diarization_enabled: boolean;
  };
  corrector: {
    enabled: boolean;
    model: string;
    template: string;
  };
  article: {
    generate_background_notes: boolean;
  };
  prompt: {
    version: string;
    template: string;
    background_notes_template?: string;
  };
  topic_taxonomy?: {
    version: string;
    taxonomy: { topic: string; subtopics: string[] }[];
    synonyms: Record<string, string>;
  };
  cookie: {
    status: 'missing' | 'untested' | 'ok' | 'expired' | 'unverified';
    issue?: {
      stage: 'login' | 'profile' | 'posts' | 'detail' | 'media';
      reason: 'auth_required' | 'access_denied' | 'client_unrecognized' | 'rate_limited' | 'timeout' | 'network'
        | 'browser_unavailable' | 'browser_busy' | 'cookie_format' | 'verification_required' | 'login_unconfirmed'
        | 'no_sample' | 'unavailable' | 'incomplete' | 'unknown';
      http_status: number | null;
      message: string;
    } | null;
    last_tested_at: ISO8601 | null;
    source_name: string | null;
  };
  youtube_cookie: {
    status: 'missing' | 'untested' | 'unverified' | 'partial' | 'ok' | 'expired';
    detail?: string | null;
    last_tested_at: ISO8601 | null;
    source_name: string | null;
  };
  youtube_proxy: {
    url: string;
  };
  dashscope: {
    configured?: boolean;
    base_url: string;
    api_key?: string | null;
  };
  oss: {
    configured?: boolean;
    region: string | null;
    endpoint: string | null;
    bucket: string | null;
    asr_bucket?: string | null;
    asr_region?: string | null;
  };
  storage: {
    audio_retain_days: number;
    used_bytes: number;
  };
}
