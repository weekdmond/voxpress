# Upgrade Records

This directory is the product and engineering upgrade log for SpeechFolio.

Every non-trivial upgrade should have a short design record before implementation starts. The goal is to keep product intent, data-model choices, rollout order, and verification notes in one place, so later changes do not have to reconstruct context from chat history or commits.

## Required For

- Schema changes or new persisted data fields
- Pipeline behavior changes that affect generated article quality
- LLM prompt, taxonomy, classifier, or model-routing changes
- New background jobs, migrations, or batch backfills
- User-facing workflow changes that affect analytics, digest, import, export, or settings

## Template

```md
# YYYY-MM-DD Upgrade Name

## Status

Proposed | In Progress | Shipped | Superseded

## Context

What problem are we solving, and why now?

## Decision

What are we changing?

## Data Model

Any schema, settings, or migration changes.

## Execution Plan

Ordered steps, including scripts and rollout sequence.

## Verification

Tests, backfills, production checks, and rollback notes.

## Open Questions

Things that need product or engineering decisions later.
```

## Records

- [2026-12-25 抖音视频详情读取](./upgrades/2026-12-25-douyin-detail.md)
- [2026-12-25 自动转译恢复与运行监控](./upgrades/2026-12-25-auto-recovery-monitor.md)
- [2026-12-24 让 AI 阅读当前文稿](./upgrades/2026-12-24-ai-reading.md)
- [2026-12-21 千问 Audio 3.1 长音频转写](./upgrades/2026-12-21-audio-31.md)
- [2026-12-21 转写音频同地域暂存与有限重试](./upgrades/2026-12-21-asr-audio.md)
- [2026-12-18 任务事件流断开与连接回收](./upgrades/2026-12-18-task-stream.md)
- [2026-12-18 阅读器标签编辑和页面加载恢复](./upgrades/2026-12-18-ui-recovery.md)
- [2026-12-18 UI 审查 P1 修复与回归](./upgrades/2026-12-18-ui-p1.md)
- [2026-12-18 YouTube 视频元数据、字幕与音频下载兼容性](./upgrades/2026-12-18-youtube-media.md)
- [2026-12-18 YouTube 频道 ID 修复与来源归属校验](./upgrades/2026-12-18-youtube-channel-id.md)
- [2026-12-18 抖音网页接入兼容性](./upgrades/2026-12-18-douyin-browser.md)
- [2026-12-18 抖音 Cookie 验证与分步报错](./upgrades/2026-12-18-douyin-cookie-check.md)
- [2026-12-17 Local text imports and source verification](./upgrades/2026-12-17-local-text-imports.md)
- [2026-12-17 Media downloads, worker leases and per-attempt costs (verified locally)](./upgrades/2026-12-17-worker-leases-media-and-costs.md)
- [2026-12-17 Task CSV filters and trusted write origins (verified locally)](./upgrades/2026-12-17-task-export-and-origin.md)
- [2026-12-15 Local imports and source-backed Folios chapters (Proposed)](./upgrades/2026-12-15-source-backed-folios.md)
- [2026-12-04 MonoCloud official client trial](./upgrades/2026-12-04-monocloud-official-client.md)
- [2026-12-03 Private accounts and isolated workspaces](./upgrades/2026-12-03-private-accounts.md)
- [2026-05-06 YouTube No Official API Support](./upgrades/2026-05-06-youtube-no-official-api.md)
- [2026-04-29 Mobile Adaptation](./upgrades/2026-04-29-mobile-adaptation.md)
- [2026-04-28 Tag / Topic Taxonomy Upgrade](./upgrades/2026-04-28-tag-topic-taxonomy.md)
- [2026-04-28 Tags / Entities Cleanup](./upgrades/2026-04-28-tags-entities-cleanup.md)
