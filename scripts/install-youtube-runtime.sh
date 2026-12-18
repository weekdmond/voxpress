#!/usr/bin/env bash
# Ubuntu x86_64. Keep this runtime private to the backend, independent of frontend Node.
set -euo pipefail
[[ $EUID == 0 && $(uname -s) == Linux && $(uname -m) == x86_64 ]] || {
    echo 'Run as root on the production Linux x86_64 host.' >&2
    exit 1
}
for tool in ffmpeg ffprobe; do
    sudo -u work "$tool" -version >/dev/null
done
version=2.9.9
integrity='4nHu+o07n/pof1W6x1gdZXkZ2r+5P1XOaNWxDS5hzUppR2CBA5pLby8qm7d8e/+XsJrwNJwJRhINia6OFeKHXg=='
dest=/usr/local/lib/voxpress-youtube
install -d -o root -g root -m 0755 "$dest"
tmp=$(mktemp -d "$dest/.install.XXXXXXXX")
trap 'rm -rf -- "$tmp"' EXIT
curl --fail --silent --show-error --max-time 90 \
    "https://registry.npmjs.org/@deno/linux-x64-glibc/-/linux-x64-glibc-$version.tgz" -o "$tmp/deno.tgz"
[[ $(openssl dgst -sha512 -binary "$tmp/deno.tgz" | openssl base64 -A) == "$integrity" ]] || {
    echo 'Deno archive checksum mismatch.' >&2
    exit 1
}
tar -xzOf "$tmp/deno.tgz" package/deno > "$tmp/deno"
chmod 0755 "$tmp/deno"
chmod 0711 "$tmp"
sudo -u work "$tmp/deno" --version | grep -F "deno $version "
mv -fT "$tmp/deno" "$dest/deno"
