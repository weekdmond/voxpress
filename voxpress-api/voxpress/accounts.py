"""Administrative account bootstrap. Passwords are read from stdin, never argv."""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys

from sqlalchemy import update, delete
from voxpress import auth
from voxpress.config import settings
from voxpress.db import engine
from voxpress.tenancy import tenant_scope
from voxpress.routers.auth import UserIn, user_payload


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["bootstrap", "create", "reset-password"])
    parser.add_argument("--username", required=True)
    parser.add_argument("--display-name", default="")
    parser.add_argument("--admin", action="store_true")
    parser.add_argument("--password-stdin", action="store_true", required=True)
    args = parser.parse_args()
    password = sys.stdin.read().rstrip("\n")
    spec = UserIn(
        username=args.username,
        display_name=args.display_name or args.username,
        password=password,
        is_admin=args.admin or args.action == "bootstrap",
    )
    await auth.ensure_control_schema()
    if args.action == "reset-password":
        hashed = await auth.hash_password(password)
        async with engine.begin() as conn:
            row = (
                (
                    await conn.execute(
                        update(auth.users)
                        .where(auth.users.c.username == spec.username.lower())
                        .values(password_hash=hashed, must_change_password=True)
                        .returning(auth.users)
                    )
                )
                .mappings()
                .first()
            )
            if not row:
                raise RuntimeError("Account not found")
            await conn.execute(delete(auth.sessions).where(auth.sessions.c.user_id == row["id"]))
        print(json.dumps({"password_reset_for": spec.username}))
        return
    tenant = await auth.provision_user(
        spec.username.lower(),
        spec.display_name,
        password,
        is_admin=spec.is_admin,
        adopt_legacy=args.action == "bootstrap",
    )
    if args.action == "bootstrap":
        # Preserve original media/export files inside the owner's private directory.
        with tenant_scope(tenant):
            pairs = [
                (settings.audio_dir, settings.tenant_audio_dir),
                (settings.video_dir, settings.tenant_video_dir),
                (settings.audio_dir.parent / "shares", settings.tenant_audio_dir.parent / "shares"),
            ]
        for source, target in pairs:
            if source.exists():
                target.mkdir(parents=True, exist_ok=True)
                for path in source.iterdir():
                    if path.is_file() and not path.is_symlink():
                        destination = target / path.name
                        if destination.exists():
                            raise RuntimeError("Refusing to overwrite an existing media file")
                        shutil.move(str(path), str(destination))
    print(json.dumps({"user": user_payload(tenant), "schema": tenant.schema}, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
