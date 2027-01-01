<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/logo/printwarden-logo-dark.svg">
    <img src="docs/logo/printwarden-logo.svg" alt="PrintWarden logo" width="520">
  </picture>
</p>

# PrintWarden

One app that watches all your Klipper/Moonraker printers from a web page, renders their timelapses off the printer, and looks for failed prints with AI.

> **New here?** The [getting started guide](https://projects.die-hard.net/guides/printwarden-getting-started) walks through what PrintWarden does, trying it in your browser with PrintWarden Lite, and installing it.

It brings three earlier projects together: Printer Monitor (the multi-printer page), Print Watch (failure detection) and TimelapseOffload (timelapse rendering). It runs in Docker on another machine. Nothing is installed on the printers.

**[PrintWarden Lite](https://projects.die-hard.net/printwarden/lite/)** is the monitor on its own: it runs in your browser with no server, without detection or timelapses. The server has **[Pegboard](https://projects.die-hard.net/tools.html)**, the Workshop's printer tools (Printer Plugins Manager, HelixScreen Layout Editor, Spool Rack), as a tab.

![PrintWarden showing five printers: camera, AI Monitor card, remote screen, print preview, temperatures and spools for each](docs/ai-monitor-overview.png)

## Why PrintWarden?

Every part of PrintWarden started as a problem with my own printers. Here is the list.

**Lite** works in your browser with nothing to install. **Server** needs PrintWarden running in Docker on another machine. **Plugin** also needs the small [printer plugin](#printer-plugin).

### "I have five printers and five browser tabs."

One page shows every printer: its camera, its touchscreen, progress, time left, temperatures and the spool in each lane. It finds the printers on your network for you. *(Lite)*

### "I came back to a bird's nest of filament."

PrintWarden runs Obico's spaghetti model on your own machine: no account and no cloud. It learns what each printer normally looks like, so a cluttered camera view doesn't keep setting it off. Set each printer to alert you, or to alert you and pause. *(Server)* See [Failure detection](#failure-detection).

### "The part came off the bed, and nothing looked wrong until it was too late."

The spaghetti model can't see a part that tipped over or got knocked aside, because it still looks like a clean part. A second check watches for parts that moved and tells you within a few minutes. *(Server)* See [Detached parts](#detached-parts).

### "I started a print on top of the last one."

Before a print starts, PrintWarden compares a camera picture with pictures of that bed when empty. If something is on the bed, the print waits before anything homes or moves, and you get the picture with a button to start or cancel. *(Server + Plugin)* See [Printer plugin](#printer-plugin).

### "What if PrintWarden itself is down?"

You choose what happens. By default, the print starts with a warning in the printer's console. Set it to pause, and the print waits until you start or cancel it, so nothing runs without the bed check. The setting lives on the printer, so it works even while PrintWarden is off. *(Plugin)*

### "It paused my print. Now what?"

A window opens on the page with the picture that caused the pause and what found it (spaghetti or a moved part). Look closer, or label it for training, then choose **Resume**, or **Resume & Disable**. That one switches the check to alert only, so it keeps watching but won't pause again. *(Server)*

### "My printer has its own AI, but it pauses and doesn't tell anyone."

When the Snapmaker U1, the Sovol M1D or a Zmod printer with its spaghetti detector pauses by itself, PrintWarden tells you and keeps the picture. On the M1D, it also turns detection on for every print, so you don't have to. *(Server + Plugin)* See [Printer's own AI detection](#printers-own-ai-detection).

### "Timelapses fill up my printer and take forever to render there."

When a print finishes, PrintWarden downloads the frames, renders the video on a faster machine and saves it to your network share. *(Server)* See [Timelapses](#timelapses).

### "My alerts only come to one app."

Discord, Telegram, email and the printer's own console, all at once, each with the picture. *(Server)* See [Alert channels](#alert-channels).

### "Too many false alarms."

Press **Not a failure** to quiet it for the rest of that print. Label the frames it flagged on the AI Training page, and they go into training the next detector. *(Server)* See [Training data](#training-data).

### "I want to check on a print from my phone when I'm out."

Remote access over Tailscale, without opening ports on your router. *(Server)* See [Remote access](#remote-access-tailscale).

### "Which spool is in which lane again?"

The spool in each lane comes from AFC, Spoolman and LaneTag tag readers, which are built in. *(Lite shows spools; the Server adds LaneTag readers)* See [LaneTag Link](#lanetag-link-tag-readers-and-a-scale).

### What about Mainsail, Fluidd and Obico?

- **Mainsail and Fluidd** control one printer. PrintWarden doesn't replace them. It watches all your printers, and **OPEN PRINTER** on a printer's card takes you to Mainsail or Fluidd when you need it.
- **Obico** finds spaghetti. PrintWarden runs the same model locally in one container, and adds the moved-part check, the bed check, the printers' own AI, timelapses and the multi-printer page.

### Also in the box: Pegboard

The Workshop's printer tools in one place: the Printer Plugins Manager, the HelixScreen Layout Editor and Spool Rack. On the server they are the **Pegboard** tab; [Pegboard](https://projects.die-hard.net/tools.html) also runs on its own in your browser.

### Works with

Zmod (AD5X, Creator 5), Kiln OS, Snapmaker U1, Sovol M1D, FLSUN T1 and any printer running Klipper with Moonraker. Nothing has to be installed on a printer. The plugin is optional and adds the bed check and the printers' own AI. See [Not supported](#not-supported).

## Install

PrintWarden is a ready-made image, `ghcr.io/diehardave/printwarden` (amd64 and arm64, so a Raspberry Pi 4/5 works too). One command:

```sh
docker run -d --name printwarden --restart unless-stopped -p 8095:8095   -e TZ=Europe/Berlin   -v printwarden-data:/data -v printwarden-output:/output   ghcr.io/diehardave/printwarden:latest
```

Then open `http://<docker host>:8095/`, click **Settings** and add your printers (or **Find printers** to scan a subnet). They are saved in the `/data` volume. Rendered timelapses land in the `/output` volume.

Portainer, Unraid, TrueNAS or Synology: use the same image, publish port 8095 and mount two volumes, `/data` and `/output` (point `/output` at a share if you want the videos there).

### Without Docker (native install)

On Debian, Ubuntu, Raspberry Pi OS (64-bit), Fedora, Arch or openSUSE:

```sh
curl -fsSL https://raw.githubusercontent.com/DIEHARDave/PrintWarden/main/install.sh | sudo bash
```

It installs Python 3 and ffmpeg from the distro, puts PrintWarden in a virtualenv under `/opt/printwarden`, keeps its data in `/var/lib/printwarden` and runs it as the systemd service `printwarden` (user `printwarden`). Logs: `journalctl -u printwarden -f`. Run it again to update; settings and data stay.

Options: `--output /mnt/nas/timelapses` (where videos go; default `/var/lib/printwarden/timelapses`), `--port 8096`, `--version v0.3.0`, `--tailscale` ([remote access](#remote-access-tailscale)), `--uninstall` (keeps data; add `--purge` to delete it). From a clone, `sudo ./install.sh` installs that checkout. Paths live in `/etc/printwarden/printwarden.env`, the optional `config.yaml` in `/etc/printwarden/`.

Needs Python 3.10 or newer and a 64-bit CPU (x86-64 or ARM64) for failure detection; on 32-bit ARM the page and timelapses still work. Fedora/RHEL need RPM Fusion and openSUSE needs Packman for ffmpeg.

### With Docker Compose

```sh
git clone https://github.com/DIEHARDave/PrintWarden.git
cd PrintWarden
cp .env.example .env      # optional: timezone, NAS share
docker compose up -d
docker compose logs -f
```

- **Lots of timelapses? Keep them outside the container.** Out of the box, `/output` is a Docker volume on the Docker machine's own disk (on Windows and Mac, inside Docker Desktop's virtual disk, which grows and doesn't give space back by itself). Mount a folder instead, e.g. `- D:/Timelapses:/output` under `volumes:` in `docker-compose.yml`, or a NAS share as below. Settings > Storage on the page says where the folder really is.
- **Videos on a NAS (SMB share):** set `COMPOSE_FILE=docker-compose.yml:docker-compose.nas.yml` and the `NAS_*` lines in `.env`. The Docker host needs `cifs-utils`.
- **Printers in a file instead of the page:** `mkdir -p config && cp config.example.yaml config/config.yaml`, edit it, then `docker compose restart`. Printers saved on the page are kept on top of it.
- **Update:** `docker compose pull && docker compose up -d`. Pin a version with `image: ghcr.io/diehardave/printwarden:0.2.0`.
- **Build from source:** `docker compose up -d --build`.
- **From anywhere:** add `docker-compose.tailscale.yml`, see [Remote access](#remote-access-tailscale).
- **File owner:** the container runs as user 1000:1000. Set `PUID` and `PGID` under `environment:` for another owner of the files in `/data`, `/work` and `/output` (it changes their owner at start).

### On Unraid

PrintWarden isn't in Community Applications yet. Save its template on the server first, then pick it:

1. Open Unraid's terminal (the `>_` icon at the top right) and run:

   ```sh
   wget -O /boot/config/plugins/dockerMan/templates-user/my-PrintWarden.xml https://raw.githubusercontent.com/DIEHARDave/PrintWarden/main/unraid/printwarden.xml
   ```

2. Docker tab > **Add Container** > **Template**: pick **PrintWarden** under the user templates, check the paths, then **Apply**.

Don't paste the template address into **Repository**: that field takes the image, `ghcr.io/diehardave/printwarden:latest`. Without the template, fill it in by hand: that Repository, port 8095, paths `/data` and `/output`, and variables `PUID` 99 and `PGID` 100.

The template keeps settings in `/mnt/user/appdata/printwarden/` and runs as `nobody:users`. Point **Timelapses** at a share (e.g. `/mnt/user/timelapses`) to keep videos out of appdata. Open it with **WebUI** on the container's menu, then add printers under **Settings**. On a custom network where the container has its own IP address, the page is at `http://<container IP>:8095/`.

### Requirements

- Printers running Moonraker. Mainsail and Fluidd are not needed (see [Without Mainsail or Fluidd](#without-mainsail-or-fluidd)). For timelapse rendering: [moonraker-timelapse](https://github.com/mainsail-crew/moonraker-timelapse) installed and **enabled**, and the slicer emitting `TIMELAPSE_TAKE_FRAME` per layer.
- The Docker host can reach each printer's Moonraker port (7125). If Moonraker doesn't trust the host's address, set `api_key` for that printer.
- The page talks to Moonraker from your browser, so each printer's `moonraker.conf` has to allow the page's origin:

  ```ini
  [authorization]
  cors_domains:
      http://your-docker-host:8095
  ```

  Spoolman needs CORS allowed as well (`SPOOLMAN_CORS_ORIGIN`).

Tested with Zmod (Flashforge AD5X / Creator 5), Kiln OS, Snapmaker U1, the FLSUN T1 and a stock Klipper/Mainsail Pi.

### Without Mainsail or Fluidd

PrintWarden only needs Moonraker. A few things come from a web interface when there is one:

- **Camera and screen paths.** Moonraker's webcam list usually gives short paths such as `/webcam/?action=stream` or `/screen/`. They are opened on the printer's port 80, the web server Mainsail or Fluidd comes with, which passes `/webcam/` on to the camera. Without a web server there, the page shows "No video" and the server gets no snapshots (no AI Monitor, no bed check). Fix: give the camera its full address in the printer's Moonraker webcam settings or in PrintWarden's Settings (**Custom…**), for example `http://192.168.1.50:8080/?action=stream`, and for the server's snapshots `http://192.168.1.50:8080/?action=snapshot`.
- **The printer's name.** Taken from Fluidd (its instance name), else Mainsail (its printer name). Without either, the tile shows the address until you type a name in Settings.
- **The logo.** Mainsail's theme logo (`config/.theme/sidebar-logo.*`), else the logo picked in Fluidd's theme settings, else Mainsail's own. Without one, the tile simply has no logo.
- **OPEN PRINTER** on the card opens `http://<printer>/`, the web interface.

## The page

![One printer column during a detached-part alert, with flagged frames in the activity list and a Printer Error dialog on the remote screen](docs/moved-part-alert.png)

`http://<docker host>:8095/` opens PrintWarden: the monitor with its Timelapses, AI Monitoring and LaneTag tabs, then a **Pegboard** tab with the Workshop's printer tools (Printer Plugins Manager, the HelixScreen Layout Editor and Spool Rack), all sharing one printer list and one Spoolman address. [PrintWarden Lite](https://projects.die-hard.net/printwarden/lite/) is the same monitor in a browser without a server. PrintWarden on its own is at `/monitor/`; the tools are at `/tools/<name>/`. Pegboard's own page lives here (`printwarden/web/tools/pegboard/`, which the site copies); `tools/sync-pegboard.sh` refreshes the other tools' bundled copies from the site.

One **Settings** window holds everything: Pegboard's **Printers…** and **Settings…** buttons and PrintWarden's own **Settings** button all open PrintWarden's Settings over the whole page, with Pegboard's parts in it (finding printers from the browser or through LaneTag Link, Printventory, the LaneTag Link connection). Each printer's **⟳** reads that printer again: its name from Fluidd or Mainsail, its camera and screen from Moonraker's webcam list (orientation back to the printer's own), and its timelapse kind for AI Monitoring (Render frames with moonraker-timelapse's frames folder, Copy videos for a printer that renders its own, such as the Snapmaker U1). Like every change there, it is kept when you press **Save**.

- **A column per printer** with Camera, Screen, Card, Spools and AI Monitor rows. The slim bar on the left of each row has a grip (drag it onto another row to move it) and a fold arrow (fold the row to a thin strip; it keeps running). The toolbar's **Rows** menu switches rows on or off; rows switched off stop their streams and polling. Every row is as tall as its tallest copy, so rows and columns stay level. Click a tile to enlarge it.
- **Fit to window**: **Width** sizes the tiles to fill the window's width in one line and lets the page scroll down; **Height** fits everything in the window without scrolling.
- **Live video**: the browser plays each printer's MJPEG stream straight from the printer. A stream path ending in `/webrtc` (camera-streamer, such as the Snapmaker U1's `/webcam/webrtc`) shows the printer's own WebRTC player instead: hardware H.264, far lighter on the printer than MJPEG (a live MJPEG viewer can push a printing U1 into a "Timer too close" shutdown). The camera picker in Printers… offers camera-streamer's WebRTC entry and moves a row still on its `stream.mjpg` over to it. An enlarged WebRTC camera pauses its tile, so it takes no extra WebRTC session (the U1 serves four). The camera's rotation and flips follow the printer's Moonraker webcam settings (as set in Mainsail or Fluidd), unless Printers… sets a rotation or flip for that printer. The detectors' boxes from the last checked snapshot are drawn over it, in the AI Training page's problem-type colors: red spaghetti (Obico), orange dashed detached part, and each named problem type in its own color. The tile border turns orange or red on an alert. Each open page pulls one stream per printer, so keep it to a few viewers on weak printer boards.
- **Video through the PrintWarden server**: instead of every browser pulling MJPEG from the printer, the server reads a camera once and sends it on as H.264 over WebRTC (ffmpeg and [MediaMTX](https://github.com/bluenviron/mediamtx), which comes with PrintWarden). A 720p camera at 15 frames a second measured 12.9 Mbit/s as MJPEG and 2.5 as H.264; tiles get a smaller picture and need less still, and a tile you enlarge switches to full size. However many watch, the printer serves one viewer, and ffmpeg runs only while somebody does. **Settings > Remote access > Camera video through this server**: *When I'm away from home* (default, over [Tailscale](#remote-access-tailscale)), *Always* or *Never*, kept per browser. The picture is never better than the printer's own feed: it is the same one, encoded again. Cameras with their own WebRTC player (the Snapmaker U1) keep using it.
  - It needs port **8189**, UDP and TCP, on the server. `docker-compose.yml` and the Unraid template have it; add it to an older setup of your own: `"8189:8189/udp"` and `"8189:8189/tcp"`. Without it, the page goes back to the printer's own feed after a few seconds.
  - Encoding takes processor time, so at most two tiles per CPU core are sent at once, and one enlarged camera per two cores. Further tiles show a snapshot every 2 seconds. In `config.yaml`, `video:` takes `max_tiles`, `port` and `enabled: false`.
- **Cameras not attached to a printer**: in Settings, pick **Custom…** and type the camera's address: `http://192.168.1.50:8080/stream.mjpg` for MJPEG (the browser plays it directly), `rtsp://user:pass@192.168.1.50:554/stream1` for RTSP, or a bare `192.168.1.50:8080/stream` (means `http://`). Browsers can't play RTSP, so the PrintWarden server turns it into MJPEG (`/api/camera.mjpg`, ffmpeg at 5 frames a second, running only while someone watches); RTSP cameras don't play in PrintWarden Lite. **None** leaves a printer without a camera row picture. AI Monitoring and the bed check use the printer's own Moonraker webcam, unless the camera is put **On printer**:
- **On printer** (shown next to such a camera when the page comes from the PrintWarden server): Save adds the camera to the printer's Moonraker webcam list as `PrintWarden camera`, with this server's snapshot address `http://<server>:8095/api/cameras/<printer host>/snapshot.jpg` (built from Settings' web address, else the address the page was opened at, so open the page at an address the printer can reach). The printer's moonraker-timelapse is set to take its frames from it, so a printer without a camera of its own still makes timelapses from its `TIMELAPSE_TAKE_FRAME` G-code, parking included; AI Monitoring and the bed check use it too. An RTSP camera is kept open by one ffmpeg on the server (2 frames a second, closed after 30 minutes with no requests), because opening RTSP for each frame takes longer than the 2 s moonraker-timelapse waits; the first frame after a long pause can be missed. Mainsail and Fluidd show an RTSP camera through `/api/cameras/<printer host>/stream.mjpg`. When the camera gives no picture, the snapshot address drops the connection instead of answering with an error page, which moonraker-timelapse would save as a frame. Unticking it (or removing the printer) takes the entry out again. The camera addresses are kept in `/data/cameras.json`.
- **AI Monitor card**: four chips, **timelapse**, **spaghetti**, **detached** and **bed**, matching the settings under Settings. Grey is off, blue is on or alert, orange is alert + pause. Click **timelapse** to turn it on or off (on brings back the mode set in Settings); click a detection chip to step it through off, alert and alert + pause. Changes are saved on the server at once. The **bed** chip has a dashed border when the printer plugin isn't installed or isn't connected, since no check runs then. Below them: the failure score and its history, the part-position check, the problem types seen, **Not a failure** (silences alerts for the rest of that print; **Undo** turns them back on), **Resume** while the print is paused (asks first, then sends Moonraker's resume), and this print's newest flagged frames with what was detected drawn on them. The state line and **All N frames** open the print's flagged frames on the AI Training page.
- **Spools row**: one entry per physical lane, built from Moonraker's `lane_data` and AFC lane state. Names, colors and weights come from Spoolman; empty lanes show as Empty. **Sync** (optional) sets each loaded spool's Spoolman location to `<printer> <lane>` and clears out-of-date ones; a spool claimed by two printers is flagged and skipped. **Auto sync** (Printers…, on by default) does the same on each refresh while the page is open, but only after two refreshes in a row agree and every lane read worked, so a half-loaded lane or a failed read never clears locations.
- **Console row**: the printer's last 100 console lines (Moonraker's G-code store, as Mainsail shows them) and a line to send G-code. Temperature reports and bare `ok` are left out; **Hide timelapse lines** (Printers…, on by default) also leaves out moonraker-timelapse's per-layer `TIMELAPSE_TAKE_FRAME` commands and the `SET_GCODE_VARIABLE MACRO=TIMELAPSE_TAKE_FRAME ...` reset sent after each frame.
- **Settings**: each printer's host, camera and screen (picked from its Moonraker webcam list, or **Custom…**), the Spoolman URL, and under each row the server settings: **AI Monitoring** (the server handles this printer), timelapse handling (frame download shows for Render frames, video folder and delete-after-copy for Copy videos), both detectors, sensitivities, the bed check, and under ⋯ the Moonraker port and API key. The row's Name is also the printer's name and folder name on the server; when it changes, Save asks whether to move the printer's timelapse and flagged-frame folders to the new name. The section below holds Find printers and the settings for all printers (check interval, threads, Discord webhook, console message, Telegram, email, test alert). Save writes the server side first, and only when something changed.

The page has no login; keep the port on your LAN, like Moonraker itself. The Discord webhook URL, the Telegram bot token and the mail password never leave the server once saved: `GET /api/settings` only reports `discord_webhook_set`, `telegram_token_set` and `smtp_password_set`; a save without one keeps it and an empty one removes it. Changing the mail server, port, security or user name without typing the password again removes the saved password, so it can't be sent to another server.

The page layout and printer list are kept in your browser, per address. **Settings → Export…** and **Import…** move them to another browser. The printers in `DEFAULT_PRINTERS` at the top of the script in `printwarden/web/monitor.html` are the author's own; replace them or set yours up in the page. Server settings are saved in `/data/settings.json`, which from then on replaces the `printers:` list in `config.yaml`. Delete that file to go back to `config.yaml`.

## Timelapses

### How it works

1. Connects to each printer's Moonraker websocket and watches `print_stats`.
2. When a print goes from printing to complete, downloads the frames from Moonraker's `timelapse_frames` file root (read-only HTTP; no SSH or printer-side install).
3. Renders with ffmpeg using the printer's own timelapse settings from Mainsail/Fluidd: frame rate or variable fps/target length, rotation and flip, duplicate last frame, preview image.
4. Saves `timelapse_<file>_<date>.mp4` and a preview `.jpg` to `<output>/<printer>/`.
5. With `delete_frames_after_render` (on by default), removes the frames from the printer once the video is safely on the NAS, where the printer allows it (see below).

On connect it turns off moonraker-timelapse's `autorender` on the printer (`disable_printer_render`). Turn it back on in Mainsail/Fluidd (Settings → Timelapse) if you remove PrintWarden.

If the container was down when a print finished, it renders the leftover frames when it reconnects (`catch_up`). The frames stay on the printer until the next print starts, when moonraker-timelapse deletes them.

### Save Frames (printer-made zips)

If a printer's timelapse settings have **Save Frames** on, moonraker-timelapse writes `timelapse_<file>_<date>_frames.zip` to its `timelapse` folder when a print completes, even with autorender off. PrintWarden then uses that zip: it waits for the zip to finish writing, downloads it in one request, renders it and saves the video as `timelapse_<file>_<date>.mp4`. Once the video is on the NAS it deletes the zip from the printer (`delete_saved_frames`, on by default). Zips don't get wiped when the next print starts, unlike the loose frames, so if the container was down for several prints, every one of them still gets rendered when it reconnects.

Cancelled prints get no zip. With `render_cancelled` they, and printers with Save Frames off, use the frame download below. moonraker-timelapse registers its loose-frames folder read-only. Where that folder sits inside a writable root (Zmod puts it at `gcodes/timelapse/tmp`), PrintWarden deletes the frames through that root after rendering, never while a print is running. Elsewhere (e.g. `printer_data/timelapse_frames` on the T1 or Kiln OS) they stay until the plugin clears them at the next print start.

### Fetching frames as a zip

By default each frame is its own HTTP request, about 1000 for a long print. With `fetch: zip` on a printer, Moonraker's `/server/files/zip` packs the frames into one uncompressed zip (store only, so almost no printer CPU) in `zip_root` (default `timelapse`; the frames root itself is read-only). PrintWarden downloads it in one request and deletes it from the printer. This helps on printers whose file serving drops individual requests (the Creator 5). The printer needs free space in `zip_root` for one extra copy of the frames (checked first). If anything goes wrong, it falls back to frame-by-frame.

### Sync mode (printers that render on-device)

Some printers render timelapses themselves and never expose the raw frames — the Snapmaker U1, for example, renders on the printer and only publishes finished MP4s. There's nothing to offload, so a printer set to `mode: sync` is instead polled on an interval, and any new videos in its file root are copied to `<output>/<printer>/`. Set `delete_after_sync: true` to also remove them from the printer after a successful copy (off by default). See the U1 block in [config.example.yaml](config.example.yaml).

## Failure detection

While a printer is printing, PrintWarden grabs a webcam snapshot every 10 s (the printer's camera from Moonraker's webcam list) and runs [Obico](https://github.com/TheSpaghettiDetective/obico-server)'s open-source failure-detection model on it, on the CPU, inside the container. Scoring follows Obico's own algorithm: each frame's detections are summed, smoothed, and compared against a long-running baseline for that printer, so a printer whose camera always shows some clutter doesn't keep tripping it. The first 30 checks of each print (5 minutes) only learn what the print looks like.

Set per printer (`detect:` in config, or on the web page):

- `off`: no checks (the default).
- `alert`: when the score crosses the warning level, then again at the failure level, send an alert.
- `pause`: alert at the warning level, and at the failure level pause the print through Moonraker (`/printer/print/pause`). Pausing is never cancelling: resume it from Mainsail/Fluidd/the screen if it was a false alarm. After a resume the printer gets the 5-minute grace period again.

Alerts go to a Discord webhook (`notify.discord_webhook`), a Telegram chat and email, each with the snapshot (and, for a detached part, the earlier picture), and, with `notify.console`, to the printer's console as a `RESPOND` message. See [Alert channels](#alert-channels). The frame that triggered each alert or pause is kept in `/data/flagged/<printer>/` and shown on the page. On the page, **Not a failure** silences alerts for the rest of that print. `sensitivity` (default 1.0) scales the score: raise it to catch failures sooner, lower it if a printer gives false alarms.

### Alert channels

Set them under Settings > AI Monitor panel, or in `notify:` in config.yaml. Every alert goes to each channel that is set up, all at once; **Send test alert** sends one to each and says how each went.

- **Discord**: a webhook URL (channel settings > Integrations > Webhooks).
- **Telegram**: make a bot by messaging [@BotFather](https://t.me/BotFather) (`/newbot`) and paste its token. Send the bot any message (for a group or channel, add the bot and write there), then press **Find**: it lists the chats that wrote to the bot in the last 24 hours, and picking one fills in the chat id. Alerts come as a photo with the title and text (two photos for a detached part). A bot with a webhook set elsewhere can't be read by **Find**; type the chat id instead.
- **Email**: any mail account that allows SMTP. `email_to` takes up to 10 addresses. Security is STARTTLS (port 587), SSL/TLS (465) or none (only for a mail server on your own network). The sender is the user name unless `email_from` is set (`Name <address>` works). The mail has the picture inline, with a plain-text part. Gmail: `smtp.gmail.com`, STARTTLS, 587, your address as the user name and an [app password](https://myaccount.google.com/apppasswords).

### Detached parts

The model only knows what loose strands look like. A part that came off the bed, tipped over or was pushed aside still looks like a clean part, so it scores nothing until spaghetti piles up. A second check watches for that, on the same snapshots, with its own per-printer setting `motion:` (`off`, `alert` or `pause`, default `alert`; an old `true`/`false` reads as `alert`/`off`), separate from the spaghetti `detect:` setting:

- It compares the median of the last 2 minutes of snapshots with the median of the 2 minutes before. The median removes the moving toolhead; spots the toolhead kept passing over are left out rather than guessed at.
- Small shifts are tolerated, so the bed lowering, a delta effector rising and new layers growing do not count. A change of light or a bumped camera (most of the picture at once) is skipped.
- A change must cover more than about 1.2% of the picture (scaled by `motion_sensitivity`) and is then only a candidate. It's confirmed once it is still there in frames where the toolhead, read from Klipper, is at least 40 mm from where it was when the change appeared, so a toolhead that sat in one place for a few minutes is not taken for a new object. A move is usually reported 2 to 4 minutes after it happened.
- The alert carries the current snapshot and one from a few minutes earlier (both kept in `/data/flagged/`), and the page outlines the changed area in orange.

Per printer: `motion_sensitivity` (default 1.0; higher catches smaller changes). It cannot see what the toolhead keeps covering, and a slow drift over many minutes is not caught. Checks start once the print is on the plate: from layer 2 when the slicer sends layer info (`SET_PRINT_STATS_INFO`, OrcaSlicer/PrusaSlicer/SuperSlicer do), otherwise after 4 minutes of Klipper print time (which counts from the first extrusion), so heating, probing and purging are not watched. The first 4 minutes after that, and after a resume, only learn the scene.

The model (~200 MB) is downloaded from obico.io into `/data/models` on first use and checked against its SHA-256. One check takes about 0.2 s of CPU on a desktop and somewhat more on a small VM; checks run one at a time across all printers. The model is licensed AGPL-3.0 by Obico and is not part of this repository.

Snapshots are fetched from the printer's web port (the `snapshot_url` in its webcam config, relative URLs on port 80, so through the printer's web server; see [Without Mainsail or Fluidd](#without-mainsail-or-fluidd)). Pick a different camera per printer with `webcam:`.

### Problem types (trial)

A second model, trained by us (`tools/train_detector.py` on public CC BY 4.0 Roboflow sets plus frames labelled here), boxes spaghetti, stringing, under- and over-extrusion, warping, blobs, cracks and loose parts on the same snapshots. It is downloaded (about 11 MB, checked against its SHA-256) from this project's [v0.3.0 release](https://github.com/DIEHARDave/PrintWarden/releases/tag/v0.3.0) into `<data>/models/faults.onnx` the first time a printer has detection on. A `faults.onnx` you train yourself and put there is used as is and never replaced (a new file is picked up at the next check). `detection.problem_types: false` in config.yaml turns it off. It is in trial: it only alerts, never pauses, once a type stays above 50% for 3 checks in a row, once per type per print, and "Not a failure" silences it like the rest. The page draws its boxes in that type's color from the AI Training page, with the type and confidence, and the detection row lists what it sees now. About 0.2 s per check on a 2-vCPU host.

`tools/check_false_alarms.py` runs a model over our own timelapse videos and reports how often it would have flagged a frame; anything it finds on a good print is a false alarm, and those frames belong on the AI Training page as "looks fine" before the next training run.

## Training data

![Error Tagging page with dashed detector boxes on the camera picture and the problem type list, boxes and verdict on the right](docs/label-frame.png)

To build our own failure examples, the camera button at the bottom right of each watched printer's camera on the page takes a fresh frame from that printer and opens it on the AI Training page (`/label/`) in a new tab. Drag boxes round problems and pick their type (spaghetti, part came loose or moved, layer shift, warping, stringing, under-extrusion, over-extrusion, blob, cracks, other; keys 1–9 and 0), say whether the frame shows a problem, looks fine or you are not sure, add a note and save. The buttons above the picture (or the mouse wheel) zoom in; **Zoom to detections** fits the detected and boxed areas, and a right- or middle-button drag (or Space + drag) moves around. **Save and close** goes back to the AI Training list when the frame was opened from it, and closes the tab when it was opened from PrintWarden. Clicking a flagged frame in the AI Monitor card copies that alert frame to the AI Training page, which is how false alarms get recorded.

The list starts with **Needs review**: flagged frames and camera-button frames nobody has labelled yet, from every printer, newest first, with a count per printer (click one to see only that printer). Below are the labelled frames. **Printer** and **Labelled as** filter both, and stay set while you go through frames.

In Pegboard on a PrintWarden server, the AI Training page is also the **AI Monitoring** tab, and the AI Training link in PrintWarden's top bar switches to it.

Frames are kept in `/data/training/` (`<id>.jpg` + `<id>.json` with printer, time, print file and progress, verdict, boxes in pixels and the note). `/label/` lists them, and `/label/?frames=<printer>` shows every flagged frame of a printer's current (or last) print, whose start comes from Klipper's `total_duration`; **Export** (`/api/training/export.zip`) downloads the labelled ones as a YOLO dataset (`images/`, `labels/`, `classes.txt`; a "fine" frame has an empty label file) plus the JSON records.

### Printer's own AI detection

When a printer's own camera detection pauses a print (the Snapmaker U1's defect detection: noodle, residue, dirty bed or dirty nozzle), PrintWarden notifies you and keeps the frame as a flagged frame marked **Printer's AI**, with the printer's code and message. It then waits on the AI Training page like the alerts PrintWarden raises itself. The U1 gives no boxes, only a probability, so draw them when you label it. The U1's **printer AI** chip on the AI Monitor card turns its noodle detection on or off on the printer itself, like its touchscreen does (orange = on: the U1 always pauses). The dirty-bed, residue and nozzle checks keep the settings made on the printer.

The Sovol M1D has a spaghetti detection too. With the printer plugin installed, the AI Monitor card gets a **printer AI** chip and Settings a **Printer's own AI** choice: **Alert** (the default: PrintWarden keeps the frame and notifies, the print goes on), **Alert + pause** (the printer's own macro pauses as well) or **Off** (left as Sovol made it: it pauses, and has to be turned on for every print). With the first two the plugin turns the detection on for each print once the first layer starts. The choice is kept on the printer, so a pause also works while PrintWarden is away.

Zmod printers (AD5X, Creator 5) get the same chip and setting once Zmod's optional [Spaghetti detector](https://github.com/ghzserg/zmod_spaghetti) is installed on them. Zmod runs it during each print by itself.

## Printer plugin

[printwarden-klipper](https://github.com/DIEHARDave/printwarden-klipper) is a small Klipper plugin for the printer. It adds what can only be done there, starting with a bed check at print start. PrintWarden pairs each printer's plugin with itself while the printer is idle. It needs the address printers reach it at: it takes the one the page was first opened at (not localhost). Change it under Settings > AI Monitor panel > PrintWarden address for printers, or set `PRINTWARDEN_URL` (for example `http://192.168.1.10:8095`), which wins. A plugin paired with another PrintWarden that answers is left alone. The AI Monitor row's **bed** chip has a dashed border unless the plugin is connected (not installed, not paired yet, paired with another PrintWarden, or can't reach this one); its tooltip says which, with the plugin's version.

Before each print starts, the plugin asks PrintWarden about the bed (`POST /api/plugin/gate`). PrintWarden takes a camera picture and compares it with pictures of that printer's bed when empty. Each printer's **Bed check** setting decides what a "may not be clear" answer does: **Alert + pause** (the default) holds the print, **Alert** sends the notification and lets the print start, **Off** skips the check (no frame is kept). A print held this way is not started at all, so nothing homes or moves. PrintWarden sends a notification with the picture, what it found boxed in red, and the AI Monitor card shows **Picture**, **Bed is clear, start** and **Cancel print**.

### Setting up the bed check

On the AI Monitor card, **Bed check** shows whether the check is set up; **Set up…** opens it. Clear the bed and press **Bed is empty now**, then drag on the picture to draw the **bed area**: only the bed, without the toolhead, the gantry or the room behind the printer. Until a printer has an empty-bed picture, its prints start as before, with a note in the console. Each start is compared with the closest of up to 24 empty-bed pictures, so save a few over time (chamber light on and off, toolhead where it parks). **Bed is clear, start** on a held print saves the camera view as one too, so a false alarm teaches it. A camera that sees no bed (some printers' cameras only see the toolhead) can't do this check: set that printer's **bed** chip to off.

The printer can save empty-bed pictures too: `PRINTWARDEN_BED_EMPTY PLATE="Textured PEI" Z=120` homes if needed, moves the bed to Z=120 and saves the camera view, labeled with the plate and height (up to 24 pictures per printer, so a few per plate and height). A printer whose bed is out of view at print start can check later in its start G-code: `PRINTWARDEN_CHECK Z=120` after homing, and `PRINTWARDEN_CHECK STAGE=before_mesh` before leveling or purging. A check at a set height compares only with pictures saved at that height (within 3 mm). If one of these later checks finds something and the Bed check is **Alert + pause**, the plugin stops the print (heaters off); with **Alert** it notifies and the print goes on. The setup dialog lists each picture with its plate and height. See the plugin's README for details.

How it compares: local contrast (each pixel against its blurred surroundings) rather than brightness, cell by cell, with a couple of pixels of shift allowed, so room light, the chamber light and exposure don't count; a group of 3 or more changed 8 px cells (at 256 px wide) inside the bed area means something is on the bed. More than 45% of the area changed means the view itself changed (camera moved): the answer is "unsure", which holds the print like "not clear". No camera picture is "unsure" too. The pictures are in `/data/bedcheck/<printer>/` (start frames, the last 60) and `empty/` (empty-bed pictures), the area in `area.json`.

For testing, `POST /api/plugin/gate-test` with `{"printer": "<name>", "result": "not_clear"}` sets the answer for a printer (`clear`, `not_clear`, `unsure`, `off`), until PrintWarden restarts.

## Storage and the Timelapses tab

Settings > **Storage** sets the timelapse folder (inside `output_dir` from config.yaml, or another folder listed under `storage: roots:`), video quality (`crf`, encoder speed), whether cancelled prints get a video, and how space is kept:

- **Low-space alert:** an alert on Discord, Telegram or email (and a red **Timelapses** link on the page) when the disk the timelapses are on has less free space than the level set (10 GB by default). It alerts once, and again only after space has come back.
- **Overwrite oldest** (off by default): deletes the oldest timelapses, with their preview pictures, until free space is back above that level, and keeps them all under a size limit if one is set. Each printer's newest videos (5 by default) always stay. The alert says what was deleted. On a disk shared with other files, those can keep space low, so more old timelapses go.

Changing the folder doesn't move videos already saved. In Docker the folder is a path inside the container: mount it from outside first (see [With Docker Compose](#with-docker-compose)); **Check** next to the folder says whether it is inside the container, a Docker volume or mounted from outside.

Pegboard's **Timelapses** tab (only with the full PrintWarden; also `/files/`, and the Timelapses link in PrintWarden's top bar) lists the videos by printer with their previews and size, plays them in the browser, downloads them and deletes them, one at a time, selected, or all older than some number of days. A video deleted there or by Overwrite oldest isn't copied again from a printer in Copy videos mode.

## LaneTag Link (tag readers and a scale)

Only want to use an Android phone's NFC? That needs no LaneTag Link. Open the
LaneTag tab in Chrome on the phone and tap **Use this phone's NFC**: it opens
[Pegboard](https://projects.die-hard.net/tools/pegboard/#lanetag) on https
(Chrome allows NFC only there), which offers to take over your printer list.
Each printer needs [LaneTag for Klipper](https://github.com/DIEHARDave/lanetag-klipper)
and `https://projects.die-hard.net` in its Moonraker `cors_domains`.

[LaneTag Link](https://github.com/DIEHARDave/LaneTag) (NFC filament tags and
spool weights for your printers and Spoolman) can run inside PrintWarden: a
PN532 board or a LaneTag Bridge on the server's USB reads spool tags, and
Pegboard gets a **LaneTag** tab for it (`/lanetag/`). It is optional and
off unless the image is built with it:

```
LANETAG_LINK="lanetag-link @ git+https://github.com/DIEHARDave/lanetag-link@main" docker-compose up -d --build
```

(or a `lanetag_link-*.whl` in this folder and `LANETAG_LINK=/tmp/<that file>`).
Pass the reader's USB port in under `devices:` in `docker-compose.yml`
(commented there). Inside a container, Link sees Docker's network: on its
Settings tab, enter the server's own address (the one printers see) and your
printers' network. Pegboard shares its printer list with it. Settings live in
`<data>/lanetag-link`.

**Docker on Windows or Mac:** Docker Desktop's containers can't see the
computer's USB ports, so a reader there won't reach Link inside PrintWarden.
Install [LaneTag Link](https://github.com/DIEHARDave/lanetag-link) on the
computer itself instead (it runs on Windows with the reader on a COM port);
Pegboard finds it there and its LaneTag tab uses it, next to PrintWarden in
Docker.

## Remote access (Tailscale)

Reach PrintWarden and the printers from anywhere, at the same addresses as at
home, through your own [Tailscale](https://tailscale.com) network. Nothing is
opened to the internet and no router ports are forwarded. PrintWarden has no
login of its own, so don't publish it any other way (port forwarding, Tailscale
Funnel): anyone who can open it can control the printers.

1. Add Tailscale to the server:
   - **Docker Compose**, in the PrintWarden folder:

     ```sh
     docker compose -f docker-compose.yml -f docker-compose.tailscale.yml up -d
     ```

     To keep it that way for later `docker compose` commands, put
     `COMPOSE_FILE=docker-compose.yml:docker-compose.tailscale.yml` in `.env`.
   - **Native install:** run the installer again with `--tailscale`. It installs
     Tailscale when it isn't there yet and turns on IP forwarding. A machine
     already on Tailscale keeps its sign-in and the routes it offers.
2. On the page, **Settings > Remote access > Sign in to Tailscale**. Do it right
   away: until then, anyone on your network can use that link.
3. Approve the addresses in Tailscale's admin console (the page lists them):
   the machine **printwarden** > **Subnets** > **Review**. Choose **Disable key
   expiry** there too, or it has to sign in again every few months.
4. Install Tailscale on your phone or laptop, sign in with the same account and
   open PrintWarden at its usual address. On Linux, also run
   `sudo tailscale set --accept-routes`. If the page times out on an iPhone or
   iPad, make sure **subnet routing** is turned on in its Tailscale app.

By default only PrintWarden, the printers and Spoolman are reachable; new
printers are added by themselves but need approving once. Each browser adds the
printers and Spoolman it uses; **Remove** takes out one you no longer have, and
it stays out until you add it back. **My whole home
network** needs one approval and also covers everything else at home. Who may
use the addresses is up to your Tailscale access rules.

- **Use IP addresses** for the printers: names such as `t1.local` can't be looked up from away.
- **The same network at both ends:** if the place you are at also uses, say, `192.168.1.x`, some addresses can clash.
- **Cameras** come through the PrintWarden server as light H.264 video while you are away, see [The page](#the-page).
- **Slow or dropping away from home?** Tailscale may be going through one of its relays: `tailscale ping <your phone>` on the server says `via DERP`. A router that changes ports for every destination (strict NAT) causes that. Docker publishes Tailscale's UDP port 41641 (`TS_PORT` in `.env` changes it); forward that UDP port on your router to the PrintWarden computer, and where the router allows it, keep the port unchanged for its outgoing traffic too (a static source NAT), so both ends can connect directly.
- **At home**, turn Tailscale off on the phone if cameras feel slow; otherwise its traffic to the printers takes a detour through the server.
- **Without the page:** `TS_AUTHKEY` in `.env` signs the container in with an auth key; `TS_LOGIN_SERVER` uses your own Headscale server.

[Pegboard](https://projects.die-hard.net/tools/pegboard/) remembers this
server (Settings… > PrintWarden server, or by itself once it has found it) and
switches to it whenever it answers, at home or over Tailscale;
[PrintWarden Lite](https://projects.die-hard.net/printwarden/lite/) then shows a note with an **Open it** link. Checking needs
Chrome or Edge 142 or newer; in other browsers use its **Open it** button. For
that, PrintWarden tells that one site its name and version (`/api/hello`),
nothing else.

## Render on demand

Render whatever frames are on a printer right now, even if they were rendered before:

```sh
docker compose run --rm printwarden render T1
```

## Configuration

See [config.example.yaml](config.example.yaml). Output quality is set there or under Settings > Storage (`ffmpeg.crf`, `ffmpeg.preset`); moonraker-timelapse's `constant_rate_factor` and `extraoutputparams` are ignored, since those are tuned for the printer's CPU.

## Not supported

Printers without moonraker-timelapse and without a Moonraker file root of finished videos: Bambu, stock Creality/Anycubic. (The Snapmaker U1 renders on-device but exposes its videos over Moonraker, so it works in `sync` mode.)

## History

PrintWarden replaces the [printer-monitor](https://github.com/DIEHARDave/printer-monitor) and TimelapseOffload repositories, whose histories are merged in here. The old Print Watch page at `/watch/` now redirects to the main page.

### Training data

The full dataset the shipped model (v4) was trained on is on the same release: [printwarden-training-v4.zip](https://github.com/DIEHARDave/PrintWarden/releases/download/v0.3.0/printwarden-training-v4.zip) (about 670 MB, YOLO format: `train/`, `valid/`, `test/`, `data.yaml` with the 10 problem types, `ATTRIBUTION.txt`). Unzip it, add your own frames exported from the AI Training page, and train with `tools/train_detector.py`.

It combines these CC BY 4.0 sets from Roboflow Universe, relabelled to our problem types:

- [All_Anomalies](https://universe.roboflow.com/3d-printer-failure/all_anomalies-rfe61/dataset/1) by 3d-printer-failure
- [FDM](https://universe.roboflow.com/3d-printer-failure/fdm-w6znp-qnbzd/dataset/2) by 3d-printer-failure
- [3D printing failure](https://universe.roboflow.com/3d-printing-failure/3d-printing-failure/dataset/1) by 3d-printing-failure

plus frames from our own printers labelled on the AI Training page, released under CC BY 4.0 as well.

## License

GPL-3.0. Obico's failure-detection model is AGPL-3.0, downloaded at first use and not part of this repository. Our problem-type model is a YOLO11n fine-tune (Ultralytics, AGPL-3.0) and is AGPL-3.0 too; it is downloaded from the release, not part of the repository. The training data is CC BY 4.0 (see above).
