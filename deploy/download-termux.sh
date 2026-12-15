#!/usr/bin/env bash
# Download a prepared Airtube file over up to four independent HTTPS connections.
set -euo pipefail
umask 077
command -v aria2c >/dev/null || { echo 'Install aria2 with: pkg install aria2'; exit 1; }
read -rp 'Paste the link copied from the ready Download button: ' url
[[ "$url" =~ ^https://airtube\.duckdns\.org/jobs/([a-f0-9]{32})/file$ ]] || { echo 'Expected an Airtube HTTPS download link.'; exit 1; }
id=${BASH_REMATCH[1]}
destination=${1:-"$HOME/storage/downloads"}
[[ -w "$destination" && -d "$destination" ]] || { echo 'Allow Downloads access with termux-setup-storage, or supply a writable directory.'; exit 1; }
read -rp 'File extension shown by Airtube (mkv, mp4, webm, m4a, etc.): ' extension
[[ "$extension" =~ ^[a-zA-Z0-9]{1,8}$ ]] || exit 1
read -rsp 'Airtube password: ' password
echo
conf=$(mktemp)
trap 'rm -f -- "$conf"' EXIT
printf 'http-user=air\nhttp-passwd=%s\n' "$password" > "$conf"
unset password
aria2c --conf-path="$conf" --max-redirect=0 --continue=true --auto-file-renaming=false \
  --split=4 --max-connection-per-server=4 --min-split-size=4M --file-allocation=none \
  --max-tries=5 --retry-wait=3 --dir="$destination" --out="Airtube-$id.$extension" "$url"
