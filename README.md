# Screen Hub

Send video, pictures, text, AI pictures and spoken messages to Roku TVs from Home Assistant.

- `hub.py`, `page.html`: the hub, a small web service that renders MP4s with ffmpeg and tells the
  [Media Assistant](https://github.com/MedievalApple/Media-Assistant) Roku channel to play them.
- `*.yaml`: Kubernetes files (namespace `screenhub`, hub and Whisper pods).
- `home-assistant/`: the entries added to Home Assistant.

The TV, NFS and service addresses in these files are from my network. Change them to yours.

Part of my [homelab build guide](https://github.com/milagrofrost/proxmox-packer-cilium-bgp-cloudflare-zero-trust-openwrt-adguard-dns-lets-encrypt-k8s-homelab-of-doom).

`text` is rendered as markdown: headings, bold, italics (shown in colour), lists, quotes, rules
and code. Tables and emoji are not supported there.

`html` is drawn by a headless Chromium in a second container of the same pod, so tables, pictures,
emoji and two-column layouts work. A bare `<table>` or `<ul>` already looks right (dark card, large
text, shrunk until it fits; the page is laid out at 1280x720 and drawn at `RENDER_SIZE`, 1920x1080 here); your own `<style>` and inline styles are allowed. Scripts and
every network request are blocked. `<img src>` can be a link, a `data:` picture or `mqtt:<topic>`: the
latest message on that MQTT topic (a JPEG or PNG, raw or base64), for example a camera snapshot. Only
topics listed in `MQTT_IMAGE_TOPICS` are read. The broker has no login, so neither does the hub.

## Rebuild

1. **TVs:** add the Media Assistant channel to each, and keep "Control by mobile apps" enabled.
   TV names and addresses are in `TVS` in `screenhub.yaml`.
2. **Cluster:** `kubectl apply -k .`
   Needs Cilium LoadBalancer IPAM (the hub is pinned to 10.10.100.35) and the NFS share named in
   `whisper.yaml`.
3. **OpenAI key** (AI pictures and speech; not stored in this repo). In PowerShell:

   ```powershell
   kubectl -n screenhub create secret generic openai "--from-literal=api-key=$(Read-Host -MaskInput 'OpenAI API key')"
   ```

4. **Home Assistant:**
   - Merge `home-assistant/configuration.yaml` into the matching sections of `configuration.yaml`.
   - Add `scripts.yaml` and `automations.yaml` entries to the files of the same names.
   - Create a dashboard with the URL `screen-hub` and paste `dashboard.yaml` into its raw editor.
   - Add the **Wyoming Protocol** integration: the `whisper` service address in `whisper.yaml`,
     port 10300.
   - In the Assist pipeline, set speech-to-text to faster-whisper.
   - Restart Home Assistant.

## API

`POST /api/show` with JSON `{"tv": "tcl65", "text": "hi"}`. Instead of `text`, send `html`, `image` or
`video` (a link; `image` also takes `mqtt:<topic>`), `prompt` (AI picture) or `say` (spoken, with optional `repeat`).
`POST /api/preview` with `{"text": ...}` or `{"html": ...}` returns the card as a PNG without touching a TV.
`tv` can be `all`. `POST /api/stop` with `{"tv": "tcl65"}`.

## Notes

- Spoken messages turn a quieter or muted TV up to `ANNOUNCE_VOLUME` (35; 0 turns this off),
  then put it back.
- The hub has no login of its own. `screenhub.yaml` publishes it through a Cloudflare tunnel, so it
  must sit behind Cloudflare Access. Remove the Gateway, HTTPRoute and TunnelBinding if you have no
  such gate. OpenAI use is capped per hour.
- The hub runs on the Home Assistant image (Python, ffmpeg, Pillow), pinned by digest.
- If OpenAI retires a model, change `IMAGE_MODEL` in `screenhub.yaml`.

## Morning duties

Weekdays at 7:15 both TVs show the Home Assistant to-do list **Morning duties** for an hour, and at
8:15 any TV still showing it is sent home. Edit the list in Home Assistant; an empty list shows
nothing. To rebuild it, add the **Local To-do** integration with a list of that name, then the two
`Screen Hub morning duties` automations. Turn the first one off for holidays.

## After school duties

Weekdays at 3:30 the **After school duties** list shows until 5:00, only on TVs nobody is using
(off, home screen, screensaver or a finished clip). A TV in use at 3:30 is skipped for the day.
It uses `only_if_idle` on `/api/show`. A TV that is off gets turned on.

## Weather and alerts

- The morning card starts with the temperature from `weather.home` and which jacket (heavy below 40°F).
- A freezer above 20°F or the fridge above 45°F for 30 minutes sends a Telegram, and announces on
  the TVs between 7am and 9pm. A probe silent for an hour sends a Telegram.
- The Jackery alert fires when its battery drops under 95% with no input power. It cannot warn of a
  whole-house outage if Home Assistant or the network loses power too.
- The entity names are this house's; set your own, and your Telegram `notify` entity.
