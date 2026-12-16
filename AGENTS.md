# Instructions for AI agents

Screen Hub sends media and speech to Roku TVs. See [README.md](README.md) for what it is and how to
rebuild it. This repo is **public**: no keys, tokens, or private details.

## Ask the owner before

- Sending anything to a TV. These are real TVs in a home, and announcements are loud.
- Pushing, or applying to the cluster.
- Anything that spends OpenAI money (AI pictures and speech), beyond what was asked.

## Manifests

- The layout follows the homelab build guide: one file per app. `screenhub.yaml` holds, in order,
  Namespace, Secret, Service, Deployment, Gateway, HTTPRoute, TunnelBinding. Don't split it up.
  `whisper.yaml` is separate.
- Apply with `kubectl apply -k .` (never `-f`): kustomize packages `hub.py` and `page.html` into a
  ConfigMap. Run `kubectl diff -k .` first.
- The `cloudflare-api-token-secret` in the YAML is a placeholder that matches the other apps.
- The `openai` secret is created by hand (see README). Never print it, read it out or commit it.
- The hub address, the Whisper cluster address and both images are pinned on purpose.

## Security

- The hub has **no login**. `https://screenhub.frostbit.in` is protected only by Cloudflare Access.
- A request from the owner's own network does not prove the sign-in gate works, and tools that run
  on the owner's PC count as that network. Check from outside, such as a phone off Wi-Fi.

## Oddities

- Roku OS 16 refuses the old "Play on Roku" request. Playback goes through the Media Assistant
  channel (ID 782875), which must be installed on each TV.
- Roku has no "set volume": the hub steps with volume keys and reads `/query/audio-device`.
- `/query/media-player` can still say `play` after a clip has ended.
- TV names are listed twice: `TVS` in `screenhub.yaml` and the Home Assistant dropdown.
- HTML cards are drawn by `render.py` in a second container (Playwright image). It must stay on
  127.0.0.1 with JavaScript and network off: the hub has no login. Don't widen either.
- `mqtt:` pictures only come from the topics in `MQTT_IMAGE_TOPICS`. Don't add broker credentials.
- The hub runs on the Home Assistant image to get Python, ffmpeg and Pillow. It has no font files,
  only Pillow's built-in one (no bullet glyph, no italic, no emoji).
- OpenAI retires models. List what the key can use before changing `IMAGE_MODEL` or `SPEECH_MODEL`.
  AI pictures are made by the hub, not by Home Assistant's OpenAI integration.

## Home Assistant

- It runs as a plain container (no add-ons), with `/config` on NFS.
- `home-assistant/` is a copy of the live entries, not the source that gets deployed. After changing
  Home Assistant, export only the `screen_hub` entries and the Screen Hub dashboard back here.
- The dashboard's embedded panel uses the local `http://` address, so it is blank over HTTPS.

## Checks

There are no automated tests. At least parse `hub.py`, and use `POST /api/preview` to check how
text renders without touching a TV.

## Related

If what runs or how it is exposed changes, the owner's homelab documentation needs the same change.
Ask where it is if you don't have it.
