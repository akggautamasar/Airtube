# Airtube

A private, mobile-friendly downloader for videos, Reels, audio and photos, with an optional owner-only Telegram bot. Use only for downloads you have permission to make and that the service allows.

## Find media

- **Paste link** recognizes single public media links. Open **Supported sites** to filter the named platforms, including Instagram, YouTube, TikTok, Snapchat Spotlight, Bluesky, Vimeo, Flickr, Loom, Audiomack and ESPNcricinfo. Site support depends on availability and the installed extractor. Share links and content restricted by sign-in, region or audience may fail.
- **Search** looks up titles on YouTube, YouTube Music, JioSaavn, SoundCloud, Audius, Internet Archive, Wikimedia Commons, Bilibili or Niconico. Tap a result, then choose quality and audio with the format buttons.
- **Photo** accepts a direct photo link or a page that publishes a preview image. A page preview may be a thumbnail or site logo. Use the direct image address for the source file. One image at a time.
- **Recent downloads** shows up to 12 prepared files from both Telegram and the website. Use **Save** for a standard download or tap the title to reopen download options, including **Fast download** on supported browsers.
- Other public HTTPS sites can work if they link directly to supported media or publish an Open Graph audio or video file. The fallback does not run scripts, load embedded players or bypass source restrictions. It checks addresses before each connection and redirect and sends no account cookies. Supported file types include JPEG, PNG, GIF, WebP, AVIF, MP4, WebM, MOV, MKV, MP3, M4A, AAC, FLAC, Ogg and WAV. The source must send an appropriate content type. Direct files are limited to 40 MiB for images or 12 GiB for audio and video, subject to free disk space.

## Airtube Music

Open **Music** on the downloader or visit `/music` with the same private login. Search by song, artist or video title. The featured mix and mood buttons run live searches. Tap a track to play it, or use its menu to queue it, find another version, or add it to a playlist. The player supports seeking, shuffle, repeat, volume, media keys on supported devices and original audio downloads. Some browsers need a second tap on Play.

- **Top sources** (All in Telegram) mixes YouTube, JioSaavn and SoundCloud. You can also select any of the nine sources individually. Mixed searches run in parallel and can return partial results. Complete lists stay cached for three minutes. Partial lists retry after 12 seconds. Artwork is loaded from the source.
- **JioSaavn** uses [AirSongs](https://airsongsapi.vercel.app/) for both the website and Telegram. It uses the audio URLs supplied by the search response for eligible tracks, with a ten-minute metadata cache. It stores the public song page for later playback, checks the identity on refresh and also recognizes older Airtube IDs. No bitrates are manufactured from preview links.
- AirSongs may flag tracks as disabled, DRM or Pro-only. For these, **Find match** (↗ in Telegram) sends the title and artist to YouTube Music and YouTube. Airtube accepts only a close match by title, artist, version and length. The match is labelled with the service that supplied the recording. Matches can differ from the original or be unavailable. You can also open the JioSaavn page from track options.
- **Audius** includes artist-enabled downloads with public access. **Internet Archive** searches Creative Commons and public-domain audio items by title or creator. It prefers FLAC and WAV over compressed copies of the same track. **Wikimedia Commons** searches original audio files by title. Use the source page to check licensing and attribution. These three catalogues limit each file to 220 MB.
- The web player shows the codec and bitrate or sample rate detected by FFprobe when available. Use the download icon for the prepared file. Telegram reports the quality of its playback copy. It can require AAC conversion. The **Original FLAC** or **Original WAV** link preserves the original file. In Choose quality mode, the corresponding document button sends it through Telegram when size permits.
- The authenticated API serves `/music/search`, `/music/play`, `/music/library` and `/music/settings`. First playback waits for the shared worker to prepare audio. Ready web tracks reuse their cached job, with HTTP range requests for seeking. Stopping a wait in the browser leaves server preparation running. A failed track during automatic advance can skip ahead twice.
- Likes and playlists are shared with the paired bot. They persist as metadata in the existing Docker volume alongside bot preferences. The library allows 50 named playlists and 2,000 total entries including likes. Queue and history are local to this browser. The bot thumbnail switch controls Airtube previews and uploaded thumbnails. Telegram may show its own artwork. Only use sources and files you are authorized to access and save.

## Private Telegram bot

Use a dedicated bot. Only the paired Telegram user can request files in a private chat. Group messages and other senders are ignored. The bot connects out to Telegram using long polling. There is no new public port, webhook or change to Caddy. Messages and uploaded files go through Telegram, so avoid sending sensitive or signed links.

1. In [@BotFather](https://t.me/BotFather), send `/newbot`, choose a display name and an available username ending in `bot`. Keep the token private.
2. Finish active downloads before rebuilding. From an interactive SSH shell on the VM, run the following for an installation using the existing host Caddy. Replace the example hostname with your own HTTPS origin. Requires Python 3 and Docker Compose v2.24 or newer.
3. Paste the token only at the hidden terminal prompt. Open the one-time Telegram link printed by setup and press **Start** within five minutes. Keep the link private. The command continues once paired.

```bash
cd /opt/airtube &&
git pull --ff-only &&
python3 deploy/setup_telegram.py https://airtube.duckdns.org &&
sudo docker compose --profile telegram up -d --build &&
sudo docker compose --profile telegram ps
```

4. Send `/start` or a public link. The website will show a **Telegram** shortcut when it detects the bot. You can close the SSH session. The website and bot share one worker, the saved YouTube session and the prepared files.

### Updating an already paired bot

Finish active downloads, then update both services from the VM. Bot pairing, playlists, preferences and saved YouTube cookies persist. Recreating the website clears prepared jobs.

```bash
cd /opt/airtube &&
git pull --ff-only &&
sudo docker compose --profile telegram up -d --build &&
sudo docker compose --profile telegram ps
```

### Using the bot

Send `/start` and tap **Settings**. Pick **Audio** for one-tap music, or keep the default **Choose quality**. Choose a source and turn thumbnails on or off. Type a title directly and tap a result. **More tracks** opens the next page. Each result list stays available for up to 15 minutes, with the last 12 lists in memory. Audio mode selects the highest reported audio bitrate in the default language when possible. MP3 and AAC can be sent directly. Some sources require conversion for Telegram.

Under a song from search, **Like**, **+ Playlist** and **Next track** save or continue listening. **Download video** opens the original video’s available qualities. Audio-only sources get **Find video** to look up matches on YouTube. You decide which version to use.


Paste a link in your private chat. Airtube checks the link and shows buttons for the resolutions actually available, **Audio only**, and **Original file** before starting a download. Each resolution button includes an approximate source size when the site supplies it. The final playback file can have a different size.

- **Fast** prefers an H.264 stream at that resolution so video encoding can usually be skipped. Choosing a smaller available resolution also reduces transfer time.
- **Convert** means Telegram playback may require H.264 conversion, which takes more time.
- **Original** and **Large** identify options that may be delivered as a document or a private browser link. Qualities above 1080p retain the selected source without video re-encoding.
- Tap **Dismiss** to close a selection or **Cancel** during preparation. Quality buttons expire after 15 minutes or a bot restart. Send the link again to refresh them.

The bot updates progress in one message and includes a video thumbnail when enabled. The caption shows resolution, file size and duration. Commands such as `/audio LINK`, `/720 LINK` and `/best LINK` start their requested download immediately. A search result number follows the current mode.

Tap **Download original** to open the private download in a browser. When available, **Audio only** and **720p** start another download from the same link. These shortcuts remember the last 24 eligible links for up to one hour in bot memory and expire on restart. The bot registers the command menu for the paired chat only.

| Send to the bot | Result |
| --- | --- |
| A link | Show quality and audio buttons before downloading |
| `/file LINK` | Send the usual source selection as a document without Telegram conversion |
| `/720 LINK` | Prefer up to 720p for a smaller video |
| `/best LINK` | Highest available video resolution with sound when available |
| `/audio LINK` | Playable MP3 or M4A, with conversion when necessary |
| `/photo LINK` | Direct image or the page's public preview |
| A title or `/search TITLE` | Search and tap a result, or reply with a number |
| `/audio TITLE`, `/video TITLE` | Override selection mode for one search |
| `/start`, `/settings`, `/sources` | Main menu, audio mode, thumbnails and source preferences |
| `/liked`, `/playlists`, `/newlist NAME` | Open saved tracks or create a playlist |
| `/status`, `/cancel`, `/recent` | Check progress, request cancellation during preparation, or list ready files |

The bot uses the [Telegram video player](https://core.telegram.org/bots/api#sendvideo), music player and photo viewer. JPEG and PNG images up to 9.9 MB are sent as photos, which Telegram may compress. Other images are sent as documents. The original stays available through Airtube.

For playback, an already compatible MP4 with its playback index at the beginning is uploaded directly. Other compatible videos are repackaged into a temporary MP4. It copies compatible H.264 video and AAC audio when possible. If needed, it converts short videos to H.264 and AAC and adjusts the resolution and bitrate to fit the 49 MB upload budget. Converting can take time and reduce quality. Video re-encoding is limited to sources up to 200 MB, 12 minutes and 4K pixel count, with a 10-minute processing timeout. Longer compatible files can still be repackaged. The bot container has a 768 MiB memory limit and uses up to two video encoding threads.

To reduce repeated work, the bot reuses format scans for up to 10 minutes. The website reuses extractor metadata for up to 10 minutes, refreshes it on a download error and enables four simultaneous fragment downloads when the source supports them. After an upload, the bot remembers up to 24 Telegram file IDs for six hours in memory. Repeating the same track selection can resend that file without downloading, converting or uploading it again. Bot restarts clear that memory. These changes do not control the source server's speed or Oracle's connection to Telegram.

If a playback copy cannot be made, the bot falls back to the original document when it fits. Oversized originals requested with `/best` or `/file`, files that cannot fit and failed uploads get an authenticated website download link. Sign in as usual. It contains no password. Open a new file within an hour. Restarting the website clears prepared files.

Setup writes the token, numeric owner ID and HTTPS origin to `.telegram.env` with owner-only permissions. Do not share it or publish the output of `docker compose config`. To change the owner or rotate the token, stop the bot with `sudo docker compose --profile telegram stop telegram`, revoke the old token through BotFather if needed, then repeat setup. For routine updates use `git pull --ff-only && sudo docker compose --profile telegram up -d --build` without pairing again. For a website-only installation leave off `--profile telegram`. If using the optional containerized Caddy, also pass `-f compose.yaml -f compose.public.yaml` as in the deployment guide.

## Public website

For access from any browser without Termux, use the [public HTTPS deployment guide](deploy/README.md). It includes automatic HTTPS, authenticated direct file serving, and Oracle network rules.

## Deploy on Oracle

Requires Git, OpenSSL and Docker Engine with Compose v2.24 or newer. Run on the VM with a Docker-enabled account. The image uses Debian, Node, yt-dlp with its default extras, and FFmpeg. It uses the host architecture (ARM64 or x86-64).

```bash
git clone https://github.com/akggautamasar/Airtube.git
cd Airtube
umask 077
test -f .env || printf 'AIRTUBE_PASSWORD=%s\n' "$(openssl rand -hex 24)" > .env
docker compose up -d --build
docker compose ps
```

Keep that password private. Leave port 18120 closed in Oracle's firewall. On your phone in Termux or on your computer, use your usual SSH key and replace YOUR_VM_IP.

```bash
ssh -N -L 18120:127.0.0.1:18120 ubuntu@YOUR_VM_IP
```

Keep SSH running. Open http://127.0.0.1:18120 and sign in as **air** with the value after the equals sign. HTTP Basic authentication relies on this encrypted tunnel. Do not expose the HTTP port publicly.

## Download

1. Paste a video or Shorts URL and select **Show formats**. Playlist parameters are ignored.
2. Choose **Video + sound** when available. Pick a resolution (3840×2160 for standard 4K or 7680×4320 for standard 8K) and, if offered, an audio track. Format numbers distinguish similar streams. Separate streams are merged into MKV without re-encoding. Combined streams retain their original container. Use a compatible player such as VLC.
3. Choose **Audio only** or **Video only** for standalone source tracks. If a video has sound but no standalone audio, the M4A button converts its audio to AAC.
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

Run `python -m unittest discover -v` for media, private bot, pairing, link matching, session and delivery tests. Telegram and source responses are simulated. Set `CADDY_BIN` to include the optional gateway test. These do not verify YouTube acceptance of real cookies on Oracle.


## Saved login and automatic cookies

The username is `air`. Set `AIRTUBE_PASSWORD` in the private `.env` file to your chosen password of at least eight characters, then recreate the application with `sudo docker compose up -d --build`. Keep the password out of Git. Recreating the app clears prepared download jobs, so finish active downloads first. For the optional containerized public gateway, include both Compose files as described in the deployment guide. A host-installed Caddy needs no configuration change when the password changes.

Saved YouTube cookies are loaded automatically for format lookup and downloads. They live in the persistent `airtube_cache` volume, outside Git and outside the image, and survive application rebuilds and server restarts. Uploading once is sufficient until YouTube expires or revokes the session. The website upload and remove controls remain available.

To import a cookie file already on Oracle without using the website, run from the repository directory

```bash
sudo python3 deploy/import_cookies.py /path/to/cookies.txt
```

Use `-` as the filename to read an export from standard input over SSH. This uses the same YouTube-only filtering as the website and replaces the saved session without restarting the application. Cookie values are passed on standard input and are never printed. Do not use `docker compose down -v` if you want to retain the saved session, since that removes the volume.

## Instagram Stories

Open an active Story and use Share → Copy link. Send it to the paired bot or use **Paste link** on the website for both video and photo Stories. A direct link looks like `https://www.instagram.com/stories/username/1234567890123456789/`. Short share links work when Instagram returns that single Story address. If the redirect fails, copy the full URL while viewing that Story in a browser.

Airtube checks the item ID and prefers the highest accessible resolution. It skips missing items instead of downloading another Story or a video poster. Profiles, entire Story collections, Highlights and expired Stories are unsupported. Only save media you have permission to download.

### Optional Instagram session

Instagram can require sign-in even for public Stories. Only configure this on a trusted single-user server. Anyone with your Airtube login or access to the paired bot can request Stories visible to that account. Change any exposed Airtube password first. Never send a session file through Telegram, chat or GitHub.

Open Airtube settings → Instagram session to save, check or remove your own Instagram-only Netscape cookies file. A saved cookie does not guarantee that Instagram will accept the server. The SSH alternative follows. From the device, replace USER@SERVER with your SSH destination and add your SSH key option if needed.

```sh
ssh USER@SERVER 'cd /opt/airtube && sudo docker compose exec -T airtube python -c "import app,sys; app.save_cookies(sys.stdin.buffer.read(), instagram=True)"' < "$HOME/instagram-cookies.txt"
```

The worker filters Instagram domains, keeps the file separately in its persistent volume and reads it on the next request. No restart is needed. To remove it, run this on the server in the Airtube directory.

```sh
sudo docker compose exec -T airtube python -c 'import app; (app.root / "instagram-cookies.txt").unlink(missing_ok=True)'
```

Instagram may still reject the server or expire a session. Removing the session does not revoke already prepared downloads or Telegram copies.
