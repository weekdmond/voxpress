"""Workspace operations summary. Never expose provider payloads or storage keys."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta

from sqlalchemy import exists, func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from voxpress.config import settings
from voxpress.failures import LABELS, classify_message
from voxpress.models import SystemJobRun, Task, TaskStageRun
from voxpress.task_recovery import RECOVERY_DAYS, review_failures


async def _sync_status(s: AsyncSession, now: datetime, alerts: list[str]) -> dict:
    latest = await s.scalar(
        select(SystemJobRun)
        .where(SystemJobRun.job_key == "creator_refresh", SystemJobRun.status != "running")
        .order_by(SystemJobRun.started_at.desc())
        .limit(1)
    )
    if not settings.creator_refresh_enabled:
        alerts.append("定时同步已关闭")
    elif latest is None:
        alerts.append("尚无已结束的来源同步记录")
    elif now - (latest.finished_at or latest.started_at) > timedelta(
        hours=2 * settings.creator_refresh_interval_hours
    ):
        alerts.append("已超过两个同步周期没有新的刷新结果")
    result = latest.result if latest else {}
    # Earlier runs store only failure rows. Count affected cycles separately
    # from affected creators so repeated failures remain visible after recovery.
    affected = Counter()
    for result_row in await s.scalars(
        select(SystemJobRun.result).where(
            SystemJobRun.job_key == "creator_refresh",
            SystemJobRun.status == "failed",
            SystemJobRun.started_at >= now - timedelta(days=1),
        )
    ):
        affected.update({item.get("platform") for item in result_row.get("failures", [])})
    platforms = []
    for platform, name in (("douyin", "抖音"), ("youtube", "YouTube")):
        counts = result.get("platforms", {}).get(platform)
        reasons = Counter()
        for item in result.get("failures", []) + result.get("skipped", []):
            if item.get("platform") != platform or item.get("reason") in {
                "来源已暂停同步",
                "本轮抖音同步已暂停",
            }:
                continue
            code = item.get("category") or classify_message(
                "sync", item.get("error") or item.get("reason")
            )
            reasons[LABELS.get(code, LABELS["other"])] += 1
        if reasons:
            alerts.append(
                name + "同步异常，" + "、".join(f"{key} {n} 个来源" for key, n in reasons.items())
            )
        platforms.append(
            {"platform": platform, "counts": counts, "failed_cycles": affected[platform]}
        )
    if (
        latest
        and latest.status == "failed"
        and not result.get("platforms")
        and not any(item.get("platform") for item in result.get("failures", []))
    ):
        alerts.append("最近一次来源刷新失败，请查看系统任务详情")
    return {
        "finished_at": (latest.finished_at or latest.started_at) if latest else None,
        "platforms": platforms,
        "compensated": result.get("compensated", 0),
    }


async def operations_monitor(s: AsyncSession, offset: int, limit: int) -> dict:
    now = await s.scalar(select(func.now()))
    cutoff = now - timedelta(days=RECOVERY_DAYS)
    finished = func.coalesce(Task.finished_at, Task.started_at) >= cutoff
    done, delayed = (
        await s.execute(
            select(
                func.count().filter(Task.status == "done", finished),
                func.count().filter(
                    Task.status == "queued", Task.attempt_count > 0, Task.run_after > now
                ),
            )
        )
    ).one()
    failures = Counter()
    for stage, code, error in await s.execute(
        select(Task.stage, Task.failure_code, Task.error).where(Task.status == "failed", finished)
    ):
        failures[LABELS.get(code or classify_message(stage, error), LABELS["other"])] += 1
    failed = failures.total()
    # Count actual attempts (including failures), never add the task rollup a second time.
    runs = TaskStageRun
    attempts = select(runs.model, runs.cost_cny, runs.cost_pending).where(
        func.coalesce(runs.started_at, runs.updated_at) >= cutoff,
        (runs.cost_cny > 0) | runs.cost_pending,
    )
    # Some historical imports have a bill on the task and no stage records.
    legacy = select(literal("历史任务").label("model"), Task.cost_cny, Task.cost_pending).where(
        finished,
        (Task.cost_cny > 0) | Task.cost_pending,
        ~exists().where(runs.task_id == Task.id),
    )
    ledger = attempts.union_all(legacy).subquery().c
    costs = (
        await s.execute(
            select(
                ledger.model, func.sum(ledger.cost_cny), func.count().filter(ledger.cost_pending)
            )
            .group_by(ledger.model)
            .order_by(func.sum(ledger.cost_cny).desc(), ledger.model)
        )
    ).all()
    alerts = []
    sync = await _sync_status(s, now, alerts)
    review = await review_failures(s, offset, limit)
    pending = sum(row[2] for row in costs)
    if review["total"]:
        alerts.append(f"有 {review['total']} 条自动转译失败后仍未生成文稿")
    if pending:
        alerts.append(f"有 {pending} 次模型调用费用待核对，已记录金额可能不完整")
    return {
        "days": RECOVERY_DAYS,
        "done": done,
        "failed": failed,
        "success_rate": round(100 * done / (done + failed), 1) if done + failed else None,
        "delayed": delayed,
        "alerts": alerts,
        "sync": sync,
        "review": review,
        "reasons": [{"label": label, "count": n} for label, n in failures.most_common()],
        "models": [
            {"model": model or "未知模型", "cost_cny": float(total), "pending": n}
            for model, total, n in costs
        ],
        "cost_cny": float(sum(row[1] for row in costs)),
        "pending": pending,
    }
