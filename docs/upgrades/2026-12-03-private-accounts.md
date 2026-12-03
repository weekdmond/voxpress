# 2026-12-03 Private accounts and isolated workspaces

## Status

Completed

## Context

The public deployment accepted unauthenticated imports into one shared database. The owner confirmed that unfamiliar accounts were not theirs. On December 3 the production dataset was reduced to the six explicitly retained creators, with 1,632 articles. The user now requires separate accounts with fully isolated creators, articles, tasks, and configuration.

## Decision

- Require a login for every application API, including downloads, settings, SSE, and API documentation. Only login and a minimal database health probe are public. Public registration is disabled; administrators create accounts.
- Store Argon2 password hashes and hashed, random server-side session tokens. Use HttpOnly/Secure/SameSite cookies, absolute and idle expiry, CSRF tokens, login throttling, and session revocation on password change or account disablement.
- Give each account a PostgreSQL schema derived solely from its server-assigned UUID. Each transaction sets its search path to that schema; requests cannot choose a schema or impersonate an owner. No business tables remain in the public schema after adoption. This also allows two users to independently import the same platform account/video without global uniqueness conflicts.
- Isolate settings, worker execution, SSE channels, local media, export files, and new OSS object keys. New accounts receive no existing API credentials or cookies.
- Move existing business tables into the original owner's schema without rewriting their contents. Preserve legacy import attribution as unknown; do not invent who performed historical imports.
- Record authenticated write attempts and outcomes without request bodies, passwords, session tokens, cookies, or API keys. Record peer and forwarded addresses separately; forwarded addresses are evidence supplied by the proxy chain, not proof of a person's identity.

## Data Model

Public control tables: app_users, auth_sessions, auth_login_limits, audit_events. Each account's schema contains the existing business tables and its own alembic_version. Creator provenance adds imported_by_user_id, import_request_id, and import_method. The account schema determines ownership; imported_by_user_id records attribution only when known.

## Execution Plan

1. Implement authentication, account administration, schema provisioning, and migration support.
2. Bind API transactions, worker loops, media paths, and SSE to the authenticated account.
3. Add login, password change, account administration, and audit views.
4. Test with two isolated accounts using identical creator/video IDs and concurrent pooled connections; verify cross-account reads, writes, files, settings and events fail.
5. Back up production, adopt existing records into the owner account, deploy, and verify anonymous access is denied and the retained dataset is intact.
6. Correct operational host documentation and record historical log retention findings.

## Verification

- 140 offline and PostgreSQL integration tests passed (one live-service test excluded).
- Integration coverage includes concurrent pooled connections, reads/writes/settings, duplicate external IDs, empty new accounts, local exports, real PostgreSQL notifications, worker attribution, CSRF, login throttling, expiry, session revocation, and legacy/future migration rehearsal.
- Frontend production build passed. Browser checks covered login, required password change, account creation/disablement, logout and mobile layout. Fixed 204 response parsing found during the browser check.
- Production deployed with the existing six creators, 3,056 videos, 1,632 articles, 1,958 tasks, 1,633 transcripts and 14,986 transcript segments. Every pre-existing business column matched its pre-migration SHA-256; only settings bootstrap values, migration versions and new provenance columns changed.
- Public verification: health 200; creators, articles, settings, task SSE, exports and anonymous import denied with 401. Owner login succeeded, initial password change enforced, existing service configuration preserved, and logout revoked the session. Nginx serves the SPA at `/openapi.json`; it exposes no API schema.
- Browser verification also covered switching accounts across tabs: the previous account's form values and administrator controls disappear.
- Pre-migration database backup: `/var/backups/voxpress-maintenance/before-private-accounts-20261203.dump` on the DB host, 14 MiB, SHA-256 `f3f9b6eb47c12439ed95bc94ba44b7f9c0e4f1311b3283249220ccb6c06a39ee`; validated with pg_restore. Runtime and local media backup: `/home/work/maintenance/private-accounts-20261203/` on the App host.
- Checked retained Nginx rotations, journald, api.log and worker.log. No corresponding October 19 import records were found, so the historical actor remains unknown.

## Handoff

- Historical attribution remains unknown unless independent evidence is found.
- Initial account credentials are delivered through a private local file, with a required password change on first login.
