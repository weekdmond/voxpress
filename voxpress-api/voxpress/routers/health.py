from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text

from voxpress import __version__
from voxpress.db import engine, session_scope
from voxpress.tenancy import current_tenant
from voxpress.deploy_info import load_deploy_info
from voxpress.runtime_settings import load_dashscope_runtime_settings
from voxpress.schemas import HealthOut

router = APIRouter()


@router.get("/api/health")
async def health(request: Request):
    db_ok = True
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception:
        db_ok = False
    dashscope_ok = False
    if current_tenant() is None:
        return JSONResponse({"ok": db_ok, "db": db_ok}, status_code=200 if db_ok else 503)
    if db_ok:
        async with session_scope() as s:
            dashscope_ok = (await load_dashscope_runtime_settings(session=s)).enabled
    deploy = load_deploy_info()
    return HealthOut(
        ok=db_ok and dashscope_ok,
        version=__version__,
        ollama=dashscope_ok,
        whisper=dashscope_ok,
        db=db_ok,
        deploy_commit=deploy.commit,
        deploy_branch=deploy.branch,
        deployed_at=deploy.deployed_at,
    )
