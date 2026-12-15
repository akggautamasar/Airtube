# Public HTTPS deployment

This optional deployment gives Airtube a browser-accessible address without an SSH tunnel. Caddy obtains and renews the HTTPS certificate. The Python application authenticates each request and authorizes the requested job. Caddy then reads the completed file from a read-only shared volume and sends it directly, including HTTP Range and HEAD support. There is no public directory listing or direct path to cookies or media files.

Use `airtube.duckdns.org` with its A record pointing to `161.118.182.6`. A different domain works too. Remove an incorrect AAAA record if the VM has no working public IPv6. Keep DuckDNS updated if the VM public IP changes.

## Oracle network rules

In the Oracle Console, open the instance's VNIC and subnet, then the attached Security List or Network Security Group. Add stateful ingress rules for source `0.0.0.0/0`, TCP, source port All, and destination port `80`, then another for `443`. Preserve existing SSH rules. Port 80 supports the HTTPS certificate challenge and redirects browsers to HTTPS. No public access to port 18120 is needed.

The host firewall must also permit the published Docker ports. Docker and host firewall interaction depends on the installed rules. Inspect `sudo ufw status` and `sudo iptables -S DOCKER-USER` if external access fails. Avoid flushing firewall rules. If UFW is active, allow `80/tcp` and `443/tcp` using `sudo ufw allow 80/tcp` and `sudo ufw allow 443/tcp`. Do not enable UFW as part of this setup. Restrictive DOCKER-USER rules may need an allow rule for these published ports before a matching DROP or REJECT.

## Deploy

The rebuild restarts Airtube and clears previous jobs and downloaded media. Saved YouTube cookies and the existing Airtube password remain in place. Finish current downloads before updating, or prepare them again afterwards.

On the Oracle VM, run

```bash
cd /opt/airtube
git pull --ff-only
bash deploy/public.sh airtube.duckdns.org
```

The script checks for existing listeners on ports 80 and 443, preserves `.env`, starts the public deployment, and checks HTTPS. Success prints `HTTPS verified`. Caddy will retry certificate issuance if a firewall is blocking it. After opening the ports, check again with

```bash
curl -s -o /dev/null -w '%{http_code}\n' https://airtube.duckdns.org/
sudo docker compose -f compose.yaml -f compose.public.yaml logs --tail 40 web
```

An unauthenticated HTTP status of `401` confirms the application is reachable over verified HTTPS. Sign in as `air` with the password already in `.env`. Termux and SSH can be closed after deployment. The site is internet reachable but remains password protected. Cookies still belong to this single-user installation.

For subsequent updates, always include both Compose files or rerun the script. Do not use only `docker compose up` to update a public installation, as that omits the public environment setting.

## Existing web server

If the script reports a port conflict, inspect `sudo ss -ltnp '( sport = :80 or sport = :443 )'`. Keep the existing website running. Add a virtual host for Airtube to that existing reverse proxy instead. A Caddy virtual host can use

```caddyfile
airtube.duckdns.org {
    reverse_proxy 127.0.0.1:18120
}
```

This simple configuration uses the original application download handler. It still removes the SSH dependency and supports Range requests. It requires a host-installed Caddy that can reach loopback. A containerized reverse proxy needs a reachable upstream address on its Docker network. To obtain the direct-file optimization, integrate the supplied `deploy/Caddyfile`, mount the cache volume read-only into that proxy, and enable `AIRTUBE_ACCEL=1` on the application. Do not expose the shared volume with a general file server.

## Retention and verification

Jobs expire after one hour unless a download request has begun. A file download request extends retention to 24 hours for later Range retries. Any server restart clears jobs. Storage is finite, so large files may require free disk space before another download starts. Direct HTTPS removes Termux and the SSH tunnel from the transfer path. It cannot guarantee a particular throughput, bypass YouTube access requirements, or improve a slow mobile connection or route to Oracle.

Local checks

```bash
python -m unittest test_app test_session
CADDY_BIN=/path/to/caddy python -m unittest test_public
```

The gateway test runs an actual Caddy process against the app and checks unauthenticated access, full downloads, byte ranges, HEAD responses, and denial of raw file and cookie paths. It uses local HTTP and does not prove certificate issuance or internet throughput on Oracle. The gateway image also validates its configuration during every build.
