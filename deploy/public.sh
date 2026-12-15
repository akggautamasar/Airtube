#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
hostname=${1:-}
if [[ ! "$hostname" =~ ^[a-zA-Z0-9]([a-zA-Z0-9.-]*[a-zA-Z0-9])?$ ]] || [[ "$hostname" != *.* ]]; then
    echo 'Usage: bash deploy/public.sh airtube.example.com'
    exit 1
fi
# Never source .env as shell code or print its credentials.
if [[ ! -f .env ]] || ! grep -q '^AIRTUBE_PASSWORD=.' .env; then
    echo 'Existing .env with AIRTUBE_PASSWORD is required.'
    exit 1
fi
if [[ $(id -u) == 0 ]]; then
    docker_command=(docker)
else
    docker_command=(sudo docker)
fi
# Avoid replacing an unrelated website that already owns the public ports.
for port in 80 443; do
    listeners=$(ss -H -ltn "sport = :$port")
    if [[ -n "$listeners" ]]; then
        ours=$("${docker_command[@]}" ps --filter label=com.docker.compose.project=airtube --filter label=com.docker.compose.service=web --format '{{.ID}}')
        if [[ -z "$ours" ]]; then
            echo "Port $port is already in use. Existing websites were not changed."
            echo 'Check with sudo ss -ltnp and use the existing reverse proxy as described in deploy/README.md.'
            exit 1
        fi
    fi
done
# Preserve the password and all other environment settings.
if grep -q '^AIRTUBE_HOST=' .env; then
    sed -i "s/^AIRTUBE_HOST=.*/AIRTUBE_HOST=$hostname/" .env
else
    printf '\nAIRTUBE_HOST=%s\n' "$hostname" >> .env
fi
chmod 600 .env
"${docker_command[@]}" compose -f compose.yaml -f compose.public.yaml up -d --build
"${docker_command[@]}" compose -f compose.yaml -f compose.public.yaml ps
printf '\nPublic address will be https://%s\n' "$hostname"
echo 'Oracle security rules must permit TCP ports 80 and 443 from the internet.'
echo 'Check certificate issuance with sudo docker compose -f compose.yaml -f compose.public.yaml logs --tail 40 web.'
# This deliberately verifies the public DNS, network path and certificate.
# Certificate issuance can take longer. A failure leaves services running.
if result=$(curl --retry 6 --retry-delay 5 --retry-all-errors --max-time 10 --silent --output /dev/null --write-out '%{http_code}' "https://$hostname/"); then
    if [[ "$result" == 401 ]]; then
        echo 'HTTPS verified. Open the public address and sign in as air with your existing password.'
    else
        echo "Public HTTPS returned HTTP $result. Check web and airtube logs before using it."
    fi
else
    echo 'Public HTTPS is not verified yet. Check DNS, certificate logs, Oracle ingress rules and the host firewall.'
fi
