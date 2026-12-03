# 2026-12-03 Private accounts and isolated workspaces

## Status

In Progress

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
- Production backup and controlled deployment in progress; final data-integrity verification will be recorded below.

## Open Questions

- Historical requests on October 19 may predate retained application logs. Attribution must remain unknown unless independent evidence is found.
- Initial account credentials are delivered through a private local file, with a required password change on first login.
