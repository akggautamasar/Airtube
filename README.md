# Airtube

A private, mobile-friendly YouTube downloader for one person on an Oracle Ubuntu VM. Use only for downloads you have permission to make and that the service allows.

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
4. Select **Prepare file**. Progress is per track and can restart for audio. Select **Download** when ready. Completed files expire after an hour. Reloading the page in the same browser restores the most recent job.

## Limits and maintenance

- One job at a time, one server process. Leave at least twice the estimated combined size plus 1 GiB free on Docker's volume disk. Estimates may be missing or inaccurate. Cancellation takes effect at the next progress callback or after processing. Restarting discards cached jobs.
- Only on-demand tracks returned to the VM are available. YouTube may restrict cloud IPs, formats, regions or sign-in requirements. No login cookies, DRM handling, active live streams or bulk playlist downloads. Try a short authorized upload before a large download.
- Troubleshoot with `docker compose logs --tail 80` and `df -h`. Keep logs private. For updates use `git pull --ff-only` and `docker compose up -d --build --pull`. If YouTube changes, update the yt-dlp pin in requirements.txt to a tested release and rebuild.
- Local test with Python 3.11+, Node 24 and FFmpeg installed, inside a fresh virtual environment: `pip install -r requirements.txt httpx` then `python test_app.py`. The test substitutes local media for YouTube extraction and exercises actual HTTP downloads, merging, track checks, authentication and range requests.
