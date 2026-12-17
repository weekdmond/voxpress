# 2026-12-04 MonoCloud official client trial

## Status

Completed on 2026-12-04. The proxy endpoint was restored on the DB/proxy host. A full Worker retry and host reboot were outside this verification. Check the [App host verification record](../../RUNBOOK.md#app-verification) before any application deployment.

## Context

All 13 statically configured Shadowsocks nodes in the existing mihomo configuration fail YouTube connectivity probes. The configuration was last modified on June 9. The user supplied the December 4 MonoCloud Linux desktop guide and authorized trying the official client on the current server.

## Decision

- Trial vendor package 1.6.7 amd64 on the existing Ubuntu 24.04 proxy/DB host.
- Run it as a dedicated unprivileged account with an isolated Xvfb display and a private state directory.
- Expose the temporary login UI only on server loopback and through an SSH tunnel to the operator's machine; no public VNC or web console.
- Keep the existing mihomo service/7890 entry point until authenticated official-client connectivity is verified. Preserve its config and selected routes before any cutover.
- Use the client's local HTTP/SOCKS listener. Avoid host-wide TUN or routing changes for this integration.
- Verify login persistence, process restarts, proxy connectivity, and the failed video's metadata/subtitles before any paid task retry.

## Verification

Official package downloaded from the link in the vendor guide. SHA-256: `3a3a8f373e7ee95462422cef0a60b55b0a4526d42bffb1364d0087b7518083f7`.
Package declares amd64, version 1.6.7, GTK 3 and WebKitGTK 4.1 dependencies. Host is Ubuntu 24.04 x86_64 with no running display server or desktop login service; about 2.7 GiB available RAM and 88 GiB disk before installation.

Installed on the existing proxy/DB host (`43.98.194.178`, private `192.168.233.52`) as the unprivileged `monocloud` system account. The user completed the vendor login in the temporary private display. Client state is stored under `/var/lib/monocloud` with mode 0700.

## Running configuration

- `monocloud-display.service`: Xvfb display `:97`, Unix socket only, Xauthority enabled.
- `monocloud-client.service`: official `/usr/bin/monocloud`, launched through a private D-Bus session. Requires and follows the display service, restarts automatically, and has a 1,200 MiB memory limit. Both units are enabled at boot.
- Client: remembered login, `Relay-SG10`, Smart routing, **Connect on launch enabled**, System proxy off, TUN off. Local HTTP/SOCKS proxy listens only on `127.0.0.1:10801`.
- Existing mihomo HTTP `7890` / SOCKS `7891` entry points remain in place. Added the HTTP outbound `MonoCloud-local` pointing at `127.0.0.1:10801`, selected by `Proxy`, `Streaming`, `StreamingSE`, and `AI`. Existing route rules and direct destinations are preserved. `profile.store-selected` is enabled and selector persistence was verified after restart.
- Application account settings continue to use `http://192.168.233.52:7890`; no application release or business-data migration was needed.
- Temporary VNC/noVNC services, service files, and generated display credentials were removed after verification. Ports 5907/6087 are no longer listening. The private display remains for the client process.

## Results

1. Before the cutover, the official client returned HTTP 204 for both YouTube and Google through port 10801.
2. First restart retained login but did not reconnect: **Connect on launch was disabled by default**. After enabling it, a fresh client restart reconnected automatically without user input.
3. The mihomo candidate configuration passed its native validation. The 7890 proxy chain returned YouTube HTTP 204 after the cutover.
4. Stopped and started the display and client, and restarted mihomo. The complete chain recovered automatically; all four proxy selections remained `MonoCloud-local`. This tests service startup, not a full host reboot.
5. Final checks through the existing private-IP 7890 endpoint: YouTube 204, Google 204, application `/api/health` 200. PostgreSQL remained active throughout.
6. Ran the application's pinned yt-dlp version **2026.03.17**, its Android/Web extractor settings, and the owner's existing YouTube Cookie on the proxy host through the existing endpoint. No ASR or generation job was started:
   - Failed task video `VP2OlIXVMa0`: metadata read succeeded, duration 2,905 seconds; English automatic-caption JSON fetched with HTTP 200 (924,986 bytes).
   - Cookie-test sample `VAZpBcr4_w4`: metadata read succeeded, duration 185 seconds; no caption tracks returned.
7. Task `b7bcc04d-fac5-4972-a526-669dc021e0c4` still contains its original failed execution record. A retry is required to create a new task execution result.

The original SSL EOF failure is resolved in these probes. A full application-worker retry has not been performed. The settings screen's handling of non-login Cookie-test errors remains a separate application issue.

## Operations and recovery

On the proxy/DB host:

```sh
sudo systemctl status monocloud-display monocloud-client mihomo
sudo systemctl restart monocloud-client
curl --fail --max-time 20 --proxy http://127.0.0.1:7890 \
  --output /dev/null --write-out '%{http_code}\n' \
  https://www.youtube.com/generate_204
```

If login expires, recreate a temporary authenticated VNC/noVNC viewer bound only to loopback for display `:97`, and reach it through an SSH local forward. Log in using the official UI, keep Remember me and Connect on launch enabled, and remove the temporary viewer afterward. Do not expose the display or port 10801 publicly. The vendor may invalidate sessions after password changes, device-limit enforcement, or account expiry.

Protected original configuration and selector snapshots are under `/var/backups/monocloud-trial-20261204/` on the proxy host (directory mode 0700). The package and installation log are under `/home/work/maintenance/monocloud-trial-20261204/`.

Rollback requires restoring `mihomo-config-pre-cutover.yaml` to `/etc/mihomo/config.yaml`, restarting mihomo, then stopping/disabling `monocloud-client` and `monocloud-display`. The previous selections are recorded in `selectors-before.json`. **The old static nodes failed connectivity before this change; rollback restores configuration, not working upstream service.** Keep vendor authentication state private.

## References

- [Vendor Linux client guide](https://mymonocloud.com/knowledgebase/install-the-monocloud-client-on-linux), supplied by the user.
- [mihomo HTTP outbound configuration](https://wiki.metacubex.one/en/config/proxies/http/) and [configuration/selector API](https://wiki.metacubex.one/en/api/).
