from __future__ import annotations

from contextlib import ExitStack, contextmanager
from tempfile import TemporaryDirectory
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID


@dataclass(frozen=True, slots=True)
class Tenant:
    id: UUID
    username: str
    display_name: str = ""
    is_admin: bool = False
    must_change_password: bool = False

    @property
    def schema(self) -> str:
        return f"tenant_{self.id.hex}"


_tenant: ContextVar[Tenant | None] = ContextVar("voxpress_tenant", default=None)
_request_id: ContextVar[UUID | None] = ContextVar("voxpress_request_id", default=None)


def current_tenant() -> Tenant | None:
    return _tenant.get()


def require_tenant() -> Tenant:
    tenant = current_tenant()
    if tenant is None:
        raise RuntimeError("An authenticated workspace is required for business data access")
    return tenant


def current_user_id() -> UUID | None:
    tenant = current_tenant()
    return tenant.id if tenant else None


def current_request_id() -> UUID | None:
    return _request_id.get()


@contextmanager
def tenant_scope(tenant: Tenant, request_id: UUID | None = None):
    token = _tenant.set(tenant)
    request_token = _request_id.set(request_id)
    try:
        yield tenant
    finally:
        _request_id.reset(request_token)
        _tenant.reset(token)


def tenant_media_root(base: Path) -> Path:
    tenant = current_tenant()
    return base.parent / "tenants" / tenant.id.hex / base.name if tenant else base


_attempt_dirs: ContextVar[dict[Path, Path] | None] = ContextVar("attempt_dirs", default=None)


def tenant_media_path(base: Path) -> Path:
    root = tenant_media_root(base)
    return (_attempt_dirs.get() or {}).get(root, root)


@contextmanager
def attempt_media_scope(*roots: Path):
    """Keep overlapping attempts from deleting or replacing each other's files."""
    require_tenant()
    with ExitStack() as stack:
        dirs = {}
        for root in roots:
            root.mkdir(parents=True, exist_ok=True)
            dirs[root] = Path(stack.enter_context(TemporaryDirectory(dir=root, prefix=".attempt-")))
        token = _attempt_dirs.set(dirs)
        try:
            yield
        finally:
            _attempt_dirs.reset(token)


def object_key_prefix() -> str:
    tenant = current_tenant()
    return f"tenants/{tenant.id.hex}/" if tenant else ""


def event_channel() -> str:
    return f"task_events_{require_tenant().id.hex}"
