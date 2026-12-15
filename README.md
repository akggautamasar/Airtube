# Airtube

A private, mobile-friendly YouTube downloader for one person on an Oracle Ubuntu VM. Use only for downloads you have permission to make and that the service allows.

## Public website

For access from any browser without Termux, use the [public HTTPS deployment guide](deploy/README.md). It includes automatic HTTPS, authenticated direct file serving, and Oracle network rules.

## Deploy on Oracle

Requires Git, OpenSSL and Docker Engine with Compose v2. Run on the VM with a Docker-enabled account. The image uses Debian, Node, yt-dlp with its default extras, and FFmpeg. It uses the host architecture (ARM64 or x86-64).

```bash
git clone https://github.com/akggautamasar/Airtube.git
cd Airtube
umask 077
test -f .env || printf 'AIRTUBE_PASSWORD=%s\n' "$(openssl rand -hex 24)" > .env
docker compose up -d --build
docker compose ps
cat .env
```

Keep that password private. Leave port 18120 closed in Oracle's firewall. On your phone in Termux or on your computer, use your usual SSH key and replace YOUR_VM_IP.

```bash
ssh -N -L 18120:127.0.0.1:18120 ubuntu@YOUR_VM_IP
```

Keep SSH running. Open http://127.0.0.1:18120 and sign in as **air** with the value after the equals sign. HTTP Basic authentication relies on this encrypted tunnel. Do not expose the HTTP port publicly.

## Download

1. Paste a video or Shorts URL and select **Show formats**. Playlist parameters are ignored.
2. Choose **Video + sound**. Pick a resolution (3840×2160 for standard 4K or 7680×4320 for standard 8K) and, if offered, an audio track. Format numbers distinguish similar streams. Separate streams are merged into MKV without re-encoding. Combined streams retain their original container. Use a compatible player such as VLC.
3. Alternatively choose **Audio only** or **Video only** for a standalone source track. No MP3 conversion or upscaling.
4. Select **Prepare file**. Progress is per track and can restart for audio. Select **Download** when ready. Completed files expire after an hour unless downloaded. Starting a file download extends retention to 24 hours for later retries. Reloading the page in the same browser restores the most recent job.

## Limits and maintenance

- One job at a time, one server process. Leave at least twice the estimated combined size plus 1 GiB free on Docker's volume disk. Estimates may be missing or inaccurate. Cancellation takes effect at the next progress callback or after processing. Restarting discards cached jobs.
- Only on-demand tracks returned to the VM are available. YouTube may restrict cloud IPs, formats, regions or sign-in requirements. No DRM handling, active live streams or bulk playlist downloads. Optional YouTube cookies can be supplied as described below. Try a short authorized upload before a large download.
- Troubleshoot with `docker compose logs --tail 80` and `df -h`. Keep logs private. For updates use `git pull --ff-only` and `docker compose up -d --build --pull`. If YouTube changes, update the yt-dlp pin in requirements.txt to a tested release and rebuild.
- Local test with Python 3.11+, Node 24 and FFmpeg installed, inside a fresh virtual environment: `pip install -r requirements.txt httpx` then `python test_app.py`. The test substitutes local media for YouTube extraction and exercises actual HTTP downloads, merging, track checks, authentication and range requests.


## YouTube asks you to confirm you are not a bot

This is a response from YouTube to the server's request. Airtube can now use an exported YouTube cookie session for both format discovery and downloads. Cookies may help, but YouTube can still reject the session or the server IP. This feature does not guarantee access or all formats.

Update the VM with `git pull --ff-only` then `sudo docker compose up -d --build`. Refresh the website, open **YouTube session**, choose the exported Netscape `cookies.txt` file and select **Save session**. Retry **Show formats**. Use **Remove saved session** to delete it when no longer needed. Removal waits for the current request to finish.

On Android, Firefox supports the [cookies.txt extension by Lennon Hill](https://addons.mozilla.org/en-US/firefox/addon/cookies-txt/), also listed in the [yt-dlp FAQ](https://github.com/yt-dlp/yt-dlp/wiki/FAQ#how-do-i-pass-cookies-to-yt-dlp). Review its permissions. Allow it in private browsing, open a private tab, sign in to YouTube, visit https://www.youtube.com/robots.txt in that same tab, export cookies for youtube.com, then close the private session. Follow the [upstream export instructions](https://github.com/yt-dlp/yt-dlp/wiki/Extractors#exporting-youtube-cookies) for details and desktop alternatives. YouTube rotates cookies, so a later failure may require a fresh export.

Cookie files give access to your signed-in session. Never post them in chats or commit them. Upstream warns that using an account with yt-dlp can lead to account restrictions. Airtube stores only cookies for youtube.com and its subdomains in the Docker cache volume, with owner-only file permissions. It uses a temporary copy for each request and deletes that copy afterwards. Uploaded cookies persist across container restarts until removed. The upload limit is 256 KiB. The file is not served through download endpoints. Use the existing SSH tunnel or HTTPS to access the private app.

Run `python -m unittest test_app test_session` for local media integration and session handling tests. These do not verify YouTube acceptance of real cookies on Oracle.


## Saved login and automatic cookies

The username is `air`. Set `AIRTUBE_PASSWORD` in the private `.env` file to your chosen password of at least eight characters, then recreate the application with `sudo docker compose up -d --build`. Keep the password out of Git. Recreating the app clears prepared download jobs, so finish active downloads first. For the optional containerized public gateway, include both Compose files as described in the deployment guide. A host-installed Caddy needs no configuration change when the password changes.

Saved YouTube cookies are loaded automatically for format lookup and downloads. They live in the persistent `airtube_cache` volume, outside Git and outside the image, and survive application rebuilds and server restarts. Uploading once is sufficient until YouTube expires or revokes the session. The website upload and remove controls remain available.

To import a cookie file already on Oracle without using the website, run from the repository directory

```bash
sudo python3 deploy/import_cookies.py /path/to/cookies.txt
```

Use `-` as the filename to read an export from standard input over SSH. This uses the same YouTube-only filtering as the website and replaces the saved session without restarting the application. Cookie values are passed on standard input and are never printed. Do not use `docker compose down -v` if you want to retain the saved session, since that removes the volume.
