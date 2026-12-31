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

## Examples

Drawn by the hub's own code from made-up data, not photos of a TV.

| Morning duties, lunch money, weather | After school duties |
|---|---|
| ![Morning card with duties, a lunch money table and an hourly weather chart](docs/images/morning-duties.png) | ![After school duties card](docs/images/after-school-duties.png) |
| **Announcement** | **Freezer alert** |
| ![Dinner announcement card](docs/images/announcement.png) | ![Freezer too warm card](docs/images/freezer-alert.png) |
| **School bus map** | |
| ![Live bus map with arrival time and route](docs/images/bus-map.png) | |

The Home Assistant dashboard. This one is a mock-up of `dashboard.yaml`, with the hub's control page on the right:

![Mock-up of the Screen Hub dashboard](docs/images/dashboard.png)

## Install without Kubernetes

For one Linux computer that stays on, on the same network as the TVs: Debian, Ubuntu or a Raspberry Pi
with 64-bit Raspberry Pi OS. It runs as two systemd services. Home Assistant can be on another machine.
Home Assistant OS itself cannot run these services, so use a second computer.
Tested on Ubuntu 24.04 (x86-64); Debian and Raspberry Pi OS have not been tried.

1. **TVs:** add the [Media Assistant](https://github.com/MedievalApple/Media-Assistant) channel to each, and
   keep "Control by mobile apps" enabled.
2. **Install:**

   ```sh
   git clone https://github.com/milagrofrost/screen-hub
   cd screen-hub
   sudo sh local/install.sh
   ```

3. **Settings:** set `TVS` and `PUBLIC_URL`, then restart:

   ```sh
   sudo nano /etc/screenhub/screenhub.env
   sudo systemctl restart screenhub
   ```

4. **OpenAI key** (only for AI pictures and speech):

   ```sh
   sudo install -m 640 -g screenhub /dev/null /etc/screenhub/openai-key
   sudo nano /etc/screenhub/openai-key
   ```

5. **Try it:** open `http://<that computer>:8080`, or

   ```sh
   curl -X POST http://localhost:8080/api/show -H 'Content-Type: application/json' -d '{"tv": "living", "text": "hi"}'
   ```

6. **Home Assistant:** follow [Home Assistant setup](#home-assistant-setup), with this computer's address
   as the hub address. Voice commands also need a Whisper service, such as the Whisper add-on.

The hub has **no login**: anyone on your network can use it. Do not forward port 8080 from the internet.

To update, `git pull` and run `install.sh` again. Logs: `journalctl -u screenhub -u screenhub-render`.
To remove: `sudo systemctl disable --now screenhub screenhub-render`, then delete `/opt/screenhub`,
`/etc/screenhub` and the two `screenhub*.service` files in `/etc/systemd/system`.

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

4. **Home Assistant:** follow [Home Assistant setup](#home-assistant-setup).

## Home Assistant setup

The files in `home-assistant/` are a copy of this house's entries, so edit them before adding them.

### Before you add them

- Add the **Roku** integration for each TV. The automations read each TV's `media_player` entity to
  see what it is showing.
- Add the **Local To-do** integration with two lists, `Morning duties` and `After school duties`
  (or remove those automations and dashboard cards).

### Change these to yours

| What | Value here | Where |
|---|---|---|
| Hub address | `10.10.100.35:8080` | the `rest_command` URLs in `configuration.yaml`, the panel and link in `dashboard.yaml`, `PUBLIC_URL` and the `lbipam` annotation in `screenhub.yaml` |
| TV names | `tcl65`, `tcl55` | `TVS` in `screenhub.yaml`, the `screen_hub_tv` options in `configuration.yaml`, the `tv:` values in `automations.yaml`. They must match |
| TV entities | `media_player.65_tcl_roku_tv`, `media_player.tcl55` | the `player:` values in `automations.yaml` |
| Weather (daily and hourly forecasts) | `weather.home` | the morning duties automation |
| Telegram | `notify.YOUR_TELEGRAM_CHAT` | the alert automations |

### Parts you can leave out

Each of these depends on something you may not have. Delete the entries you don't want.

| Feature | Needs | Delete to leave it out |
|---|---|---|
| Fridge and freezer alerts | temperature probes (`sensor.apollo_temp_*`) | automations `screen_hub_cold_alarm`, `screen_hub_cold_sensor_offline` |
| Power alert | a Jackery battery (`sensor.explorer_1000_*`) | automation `screen_hub_jackery_on_battery` |
| [School bus map](#live-bus-map) | an MQTT broker and something publishing the bus position. Here that is the [`bus-sync` job](https://github.com/milagrofrost/proxmox-packer-cilium-bgp-cloudflare-zero-trust-openwrt-adguard-dns-lets-encrypt-k8s-homelab-of-doom/blob/main/7-all-the-apps/bus.yaml), written for the My Ride K-12 bus app | automations `screen_hub_bus`, `screen_hub_bus_end`, scripts `screen_hub_bus_start`, `screen_hub_bus_stop`, `rest_command.screen_hub_live_stop`, the two bus buttons |
| [Lunch money table](#lunch-money-table) | the lunch sensors below | nothing: the table is hidden when there are none |
| Voice commands | an Assist device, and Whisper for speech to text | automations `screen_hub_voice*` |

### Add them

- Merge `configuration.yaml` into the matching sections of your `configuration.yaml`.
- Add the `scripts.yaml` and `automations.yaml` entries to your files of the same names.
- Restart Home Assistant.
- Create a dashboard with the URL `screen-hub` and paste `dashboard.yaml` into its raw editor.
- For voice: add the **Wyoming Protocol** integration (the `whisper` service address in
  `whisper.yaml`, port 10300), then set speech-to-text to faster-whisper in the Assist pipeline.

## API

`POST /api/show` with JSON `{"tv": "tcl65", "text": "hi"}`. Instead of `text`, send `html`, `image` or
`video` (a link; `image` also takes `mqtt:<topic>`), `prompt` (AI picture) or `say` (spoken, with optional `repeat`).
`POST /api/preview` with `{"text": ...}` or `{"html": ...}` returns the card as a PNG without touching a TV.
`tv` can be `all`. `POST /api/stop` with `{"tv": "tcl65"}`.
`{"tv": "all", "live": "bus"}` shows a [live card](#live-bus-map) (optional `seconds`, `only_if_idle`);
`POST /api/stop` with `{"live": "bus"}` stops it and sends the TVs that took it home.
`POST /api/preview` with `{"live": "bus"}` draws the card from what MQTT said so far, or from made-up
data with `"sample": {"stop": {"lat":..,"lon":..}, "points": [{"lat":..,"lon":..,"time":"...Z","heading":..,"distance_m":..}], "eta": {"minutes": 6, "arrives": "08:14"}, "now": "...Z", "tiles": false}`.

## Notes

- Spoken messages turn a quieter or muted TV up to `ANNOUNCE_VOLUME` (35; 0 turns this off),
  then put it back.
- The hub has no login of its own. `screenhub.yaml` publishes it through a Cloudflare tunnel, so it
  must sit behind Cloudflare Access. Remove the Gateway, HTTPRoute and TunnelBinding if you have no
  such gate. OpenAI use is capped per hour.
- The hub runs on the Home Assistant image (Python, ffmpeg, Pillow), pinned by digest.
- If OpenAI retires a model, change `IMAGE_MODEL` in `screenhub.yaml`.

## Garage camera

`{"tv": "all", "live": "garage"}` puts the garage camera full screen on the TVs, and
`POST /api/stop` with `{"live": "garage"}` stops it. It stops by itself like the bus map does, takes
about 10 s to start and runs some seconds behind. No sound is sent.

The camera (a Tapo, over RTSP) needs its own "camera account", set in the Tapo app. Give it to the hub
in a Secret, then restart it:

```powershell
kubectl -n screenhub create secret generic garage-camera "--from-literal=username=$(Read-Host 'Camera user')" "--from-literal=password=$(Read-Host -MaskInput 'Camera password')"
```

```powershell
kubectl -n screenhub rollout restart deploy/screenhub
```

The hub has no login, so anyone on the home network can start the stream and watch it.

## Live bus map

`{"live": "bus"}` puts the school bus on the TVs: a map with your stop, the bus, its recent trail, and
"Arrives 8:14 AM - 6 min". The hub keeps **one** HLS stream (`/live/bus/index.m3u8`, made by ffmpeg
from one picture drawn about every 2 s when something changes; 2 frames a second, 720p) and points
each TV at it once, so nothing is re-sent while it updates. A second TV joins the same stream. It stops
when no TV is on it (the hub looks every 20 s; a TV sent Home or to another app is let go after a
minute), on `POST /api/stop`, or after `LIVE_MAX_MINUTES` (40), whichever is first. Joining does not extend
that time. It takes 10-15 s to start, and the TV shows it about 10-20 s late, as HLS does.

MQTT topics (`LIVE_TOPICS`; the broker has no login, so the hub has none):

- `bus/mine`, retained, about once a minute from `bus-sync`: `{"bus","lat","lon","speed","heading","time","distance_m"}`.
- `bus/eta`, from `bus-sync`: `{"minutes": 6.4, "arrives": "08:14", "state": "driving"|"waiting"|"at_stop", "time": epoch}`.
  Counted down and used for 5 minutes after `time` (an old retained one is ignored), shown **without** "est.".
  `waiting` means the run has not started and the time is the timetable's: the card says "Due 8:14 AM - in 9 min".
  It is not published once the bus has passed. Without a fresh `bus/eta` the hub estimates from the route (else
  from how fast the bus closed in over the last 5 minutes, else from `speed` in `BUS_SPEED_UNIT`) and writes "est.".
- `bus/route`, from `bus-sync`: `{"coords": [[lat, lon], ...], "dist_m": metres left, "dur_s": planned seconds left, "time": epoch}`,
  the planned bus route from the bus to the stop. While it is under 3 minutes old the card draws it (thinned to about
  600 points), zooms so all of it is in view, and shows "2.6 mi by bus route".
- `bus/stop`, retained: `{"lat":..,"lon":..}`. **The stop is not in this repo.** Publish it once
  (`mosquitto_pub -r -t bus/stop -m '{"lat":..,"lon":..}'`), or make a Secret by hand and restart the hub:
  `kubectl -n screenhub create secret generic bus-stop --from-literal=latlon=LAT,LON`.
  `bus/stop` wins over the Secret.

The card says "Bus not on the map yet" (no position in the last 15 minutes), "Bus has passed" (it came within
250 m and moved away), "Bus is at your stop", and shows "no update for N min" in amber after 3 minutes.
If the bus is too far for the map, an arrow at the edge points to it. Clock times use `TZ`.

**Fallback road route.** With no fresh `bus/route`, and only if `ROUTE_URL` is set (an OSRM-compatible server; it is
empty by default), the hub asks it for the road from the bus to the stop once per bus position (never per frame;
6 s timeout, `ScreenHub` User-Agent) and shows "1.4 mi by road". Without `bus/eta` the arrival is then estimated from
that distance at the bus's recent pace, kept between 0.7x and 3x the router's drive time (marked "est."). A failed
request keeps the last route for 2.5 minutes, then the trail. **Privacy:** with the planned route from MQTT nothing
leaves the house. With `ROUTE_URL` set, the bus's and the stop's coordinates go to that service every minute, so with
a public demo server a third party sees where the stop is. A preview sample can carry `"planned": {"coords": ..., "dist_m": ...}`
(a `bus/route` message), or `"route": {"coords": [[lat, lon], ...], "dist": metres, "dur": seconds}` (a fetched road),
or `"routing": false`.

The map is OpenStreetMap, with the required credit drawn on it. Its tiles (zoom 16, 15, 14 around the
stop, about 35 each) are fetched one at a time with a `ScreenHub` User-Agent, kept on disk and never
fetched per frame; OSM learns the area of the stop from them. If they cannot be fetched the card is a dark
grid with the dots. Use `TILE_URL` for another tile server.

To try it with no TV and no bus: `POST /api/preview` with a `sample` (above). To try the stream,
run `hub.py` locally with `LIVE_TOPICS` set and fetch `/live/bus/index.m3u8`; segments appear within 15 s.

Home Assistant: `script.screen_hub_bus_start` / `_stop` and the automations `Screen Hub school bus map`
(weekdays 8:00, takes over a TV showing the morning duties, otherwise only a TV nobody is using) and
`... end` (8:35). The morning duties end automation now only sends a TV home if it still shows the
1-hour duties card, so it does not cut the bus map at 8:15.

## Morning duties

Weekdays at 7:15 both TVs show the Home Assistant to-do list **Morning duties** for an hour, and at
8:15 any TV still showing it is sent home. Edit the list in Home Assistant; an empty list shows
nothing. To rebuild it, add the **Local To-do** integration with a list of that name, then the two
`Screen Hub morning duties` automations. Turn the first one off for holidays.

The card is HTML: the list and a weather line, the [lunch money table](#lunch-money-table), and an
hourly temperature and precipitation chart for the rest of the day.

### Lunch money table

The morning card has a column per student: money left (marked LOW under $3.10, one meal here) and what
was spent on each of the last three weekdays. The [`msb-sync` job](https://github.com/milagrofrost/proxmox-packer-cilium-bgp-cloudflare-zero-trust-openwrt-adguard-dns-lets-encrypt-k8s-homelab-of-doom/blob/main/7-all-the-apps/msb.yaml)
reads MySchoolBucks and publishes to MQTT. It creates each student's balance sensor by itself. The
purchases sensor you add to `configuration.yaml`, one per student, with the name exactly as
MySchoolBucks has it:

```yaml
mqtt:
  sensor:
    - name: "Student Name recent purchases"
      unique_id: msb_student_name_recent_purchases
      state_topic: "msb/purchases"
      value_template: >-
        {% set s = value_json.students | selectattr('name', 'eq', 'Student Name') | list %}
        {{ s[0].purchases | length if s else 0 }}
      json_attributes_topic: "msb/purchases"
      json_attributes_template: >-
        {% set s = value_json.students | selectattr('name', 'eq', 'Student Name') | list %}
        {{ {'purchases': (s[0].purchases if s else [])} | tojson }}
      icon: mdi:receipt-text
```

The card finds every `sensor.*_recent_purchases` and reads the matching
`sensor.*_school_lunch_lunch_balance`, so no names go in the automation. The column heading is the
first word of the name.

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
