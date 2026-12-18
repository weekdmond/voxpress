#!/usr/bin/env bash
# One-time preparation on the current Ubuntu 24.04 host. Re-run after Playwright upgrades.
set -euo pipefail
cd "$(dirname "$0")"
api=/home/work/app/voxpress-api
browsers=/var/cache/voxpress-douyin/browsers
[[ $EUID == 0 && -d "$api/.venv/lib/python3.12/site-packages/playwright" ]] || {
    echo 'Run as root after installing the API Python 3.12 environment.' >&2
    exit 1
}
systemd-analyze verify ./voxpress-douyin.socket ./voxpress-douyin@.service
install -d -m 0755 /var/cache/voxpress-douyin
install -d -m 0755 -o work -g work "$browsers"
sudo -u work env PLAYWRIGHT_BROWSERS_PATH="$browsers" "$api/.venv/bin/python" \
    -m playwright install chromium --only-shell
sudo -u work chmod -R a+rX "$browsers"
install -m 0644 voxpress-douyin.socket voxpress-douyin@.service /etc/systemd/system/
for unit in voxpress-api voxpress-worker; do
    dropin=/etc/systemd/system/$unit.service.d
    install -d -m 0755 "$dropin"
    printf '%s\n' '[Service]' 'Environment=VOXPRESS_DOUYIN_BROWSER_SOCKET=/run/voxpress-douyin.sock' \
        > "$dropin/douyin.conf"
done
systemctl daemon-reload
systemctl enable --now voxpress-douyin.socket
systemctl is-active --quiet voxpress-douyin.socket
echo 'Reader ready. The API and worker will pick up the socket on the next deployment restart.'
