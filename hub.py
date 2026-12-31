"""Screen Hub: send video, pictures and text to Roku TVs through Media Assistant."""

import base64
import io
import json
import math
import os
import re
import socket
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from PIL import Image, ImageDraw, ImageEnhance, ImageFont, ImageOps

PUBLIC_URL = os.environ["PUBLIC_URL"].rstrip("/")  # how the TVs reach this hub
TVS = dict(item.split("=", 1) for item in os.environ["TVS"].split(","))
APP_ID = os.environ.get("ROKU_APP_ID", "782875")  # Media Assistant
MEDIA = Path(os.environ.get("MEDIA_DIR", "/media-cache"))
PAGE = (Path(__file__).parent / "page.html").read_bytes()
# Cards and pictures are drawn at this size; the layout itself is designed at 1280x720 and scaled (SCALE).
# Videos stay at 720p (see transcode).
SIZE = tuple(int(n) for n in os.environ.get("RENDER_SIZE", "1280x720").split("x"))
SCALE = SIZE[0] / 1280
MAX_UPLOAD = 500 * 1024 * 1024
MAX_IMAGE = 30 * 1024 * 1024
KEY_FILE = Path(os.environ.get("OPENAI_KEY_FILE", "/secrets/openai/api-key"))
IMAGE_MODEL = os.environ.get("IMAGE_MODEL", "")
PICTURES_PER_HOUR = 20  # the hub has no login, so cap what a visitor can spend
recent_pictures = []
SPEECH_MODEL = os.environ.get("SPEECH_MODEL", "gpt-4o-mini-tts")
SPEECH_VOICE = os.environ.get("SPEECH_VOICE", "alloy")
SPEECH_PER_HOUR = 60
recent_speech = []
ANNOUNCE_VOLUME = int(os.environ.get("ANNOUNCE_VOLUME", "35"))  # 0 leaves volume alone
volume_lock = threading.Lock()
boosts = {}  # TV address -> what to put back after an announcement


class Problem(Exception):
    """An error worth showing to whoever made the request."""


def check_url(url):
    if urlsplit(url).scheme not in ("http", "https"):
        raise Problem("Links must start with http:// or https://")
    return url


def new_file(suffix):
    return MEDIA / f"{uuid.uuid4().hex}{suffix}"


def clean():
    for path in MEDIA.iterdir():
        if path.is_file() and time.time() - path.stat().st_mtime > 6 * 3600:
            path.unlink(missing_ok=True)


def ffmpeg(*args):
    result = subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", *args],
        capture_output=True, text=True, timeout=1800,
    )
    if result.returncode:
        raise Problem(f"ffmpeg could not handle that file: {result.stderr[-300:]}")


def still_to_video(image, seconds):
    """Turn a picture into a silent video of the wanted length."""
    canvas = ImageOps.pad(ImageOps.exif_transpose(image).convert("RGB"), SIZE,
                          color="black")
    png, out = new_file(".png"), new_file(".mp4")
    canvas.save(png)
    ffmpeg("-loop", "1", "-framerate", "10", "-i", str(png),
           "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
           "-t", str(min(seconds, 60)), "-c:v", "libx264", "-preset", "veryfast",
           "-tune", "stillimage", "-pix_fmt", "yuv420p", "-c:a", "aac",
           "-shortest", "-movflags", "+faststart", str(out))
    png.unlink()
    if seconds <= 60:
        return out
    # Encoding an hour takes minutes; repeating one minute without re-encoding takes seconds.
    long = new_file(".mp4")
    ffmpeg("-stream_loop", "-1", "-i", str(out), "-t", str(seconds),
           "-c", "copy", "-movflags", "+faststart", str(long))
    out.unlink()
    return long


INLINE = re.compile(
    r"\*\*(?P<bold>.+?)\*\*|`(?P<code>[^`]+)`|\[(?P<link>[^\]]*)\]\([^)]*\)"
    r"|(?<![\w*])\*(?P<star>[^*\s](?:[^*]*[^*\s])?)\*(?![\w*])"
    r"|(?<!\w)_(?P<under>[^_]+)_(?!\w)")
# Pillow's built-in font has one weight and no italic, so styles use colour
COLOURS = {"plain": "white", "bold": "white", "italic": (150, 200, 255),
           "code": (255, 205, 110)}


def inline(text):
    """Split a line into (text, style) pieces."""
    pieces, at = [], 0
    for match in INLINE.finditer(text):
        pieces.append((text[at:match.start()], "plain"))
        kind = match.lastgroup
        style = {"star": "italic", "under": "italic", "link": "plain"}.get(kind, kind)
        pieces.append((match[kind], style))
        at = match.end()
    pieces.append((text[at:], "plain"))
    return [piece for piece in pieces if piece[0]]


def parse_markdown(text):
    """One block per line: (kind, marker, pieces)."""
    blocks, fenced = [], False
    for line in text.replace("\r", "").strip("\n").split("\n"):
        bare = line.strip()
        if bare.startswith("```"):
            fenced = not fenced
        elif fenced:
            blocks.append(("pre", "", [(line, "code")]))
        elif not bare:
            blocks.append(("gap", "", []))
        elif re.fullmatch(r"(-{3,}|\*{3,}|_{3,})", bare):
            blocks.append(("rule", "", []))
        elif match := re.match(r"(#{1,6})\s+(.*)", bare):
            blocks.append((f"h{min(len(match[1]), 3)}", "", inline(match[2])))
        elif match := re.match(r"([-*+]|\d+[.)])\s+(.*)", bare):
            marker = "\u2022" if match[1] in "-*+" else match[1]
            blocks.append(("item", marker, inline(match[2])))
        elif match := re.match(r">\s?(.*)", bare):
            blocks.append(("quote", "", inline(match[1])))
        else:
            blocks.append(("line", "", inline(bare)))
    return blocks


def plain_text(text):
    """The words without the markdown symbols, for reading aloud."""
    return "\n".join(marker.strip("\u2022") + " " * bool(marker.strip("\u2022"))
                     + "".join(piece for piece, _ in pieces)
                     for _, marker, pieces in parse_markdown(text)).strip()


def layout(draw, blocks, size, width):
    """Wrap the blocks at this text size. Return rows and whether all words fit."""
    rows, fits = [], True
    for kind, marker, pieces in blocks:
        scale = {"h1": 1.6, "h2": 1.3, "h3": 1.1, "pre": 0.8}.get(kind, 1)
        font = ImageFont.load_default(size=round(size * scale))
        height = round(size * scale * 1.3)
        if kind in ("gap", "rule"):
            rows.append((kind, marker, font, [], 0, round(size * 0.7)))
            continue
        indent = {"item": round(size * 1.3), "quote": round(size * 0.8)}.get(kind, 0)
        if kind == "pre":
            tokens = [(pieces[0][0], "code")]
        else:
            tokens = [(t, style) for piece, style in pieces
                      for t in re.split(r"(\s+)", piece) if t]
        row, used, first = [], 0, True
        for token, style in tokens:
            stroke = 1 if style == "bold" or kind.startswith("h") else 0
            wide = draw.textlength(token, font=font) + 2 * stroke
            if token.isspace() and kind != "pre":
                if row:
                    row.append((" ", style, used, stroke))
                    used += draw.textlength(" ", font=font)
                continue
            if row and used + wide > width - indent:
                rows.append((kind, marker if first else "", font, row, used, height))
                row, used, first = [], 0, False
            fits = fits and wide <= width - indent
            row.append((token, style, used, stroke))
            used += wide
        rows.append((kind, marker if first else "", font, row, used, height))
    return rows, fits


def text_card(text):
    """Draw markdown as large as fits on the card."""
    image = Image.new("RGB", SIZE, (18, 24, 38))
    draw = ImageDraw.Draw(image)
    width, height = SIZE[0] - round(140 * SCALE), SIZE[1] - round(80 * SCALE)
    blocks = parse_markdown(text)
    for size in range(round(120 * SCALE), round(17 * SCALE), -round(4 * SCALE)):
        rows, fits = layout(draw, blocks, size, width)
        total = sum(row[5] for row in rows)
        if fits and total <= height:
            break
    else:
        raise Problem("That is too much text for one screen")
    # Lists, quotes and code read best left-aligned; short messages centred
    centred = not any(kind in ("item", "quote", "pre") for kind, _, _ in blocks)
    widest = max((row[4] + (size * 1.3 if row[0] == "item" else 0) for row in rows),
                 default=0)
    left = (SIZE[0] - min(widest, width)) / 2
    y = (SIZE[1] - total) / 2
    for kind, marker, font, row, used, tall in rows:
        x = (SIZE[0] - used) / 2 if centred else left
        if kind == "rule":
            draw.line((70 * SCALE, y + tall / 2, SIZE[0] - 70 * SCALE, y + tall / 2),
                      fill=(110, 125, 150), width=round(3 * SCALE))
        elif kind == "item":
            x += size * 1.3
            if marker == "\u2022":  # the built-in font has no bullet, so draw one
                r, cy = size * 0.13, y + size * 0.6
                draw.ellipse((left + r, cy - r, left + 3 * r, cy + r), fill=(150, 200, 255))
            elif marker:
                draw.text((left, y), marker, font=font, fill=(150, 200, 255))
        elif kind == "quote":
            draw.rectangle((x, y, x + size * 0.15, y + tall), fill=(150, 200, 255))
            x += size * 0.8
        elif kind == "pre":
            draw.rectangle((left - 12 * SCALE, y, left + width + 12 * SCALE, y + tall), fill=(8, 11, 18))
        for token, style, offset, stroke in row:
            colour = COLOURS[style]
            draw.text((x + offset, y), token, font=font, fill=colour,
                      stroke_width=stroke, stroke_fill=colour)
        y += tall
    return image


def fetch_image(url):
    with urllib.request.urlopen(check_url(url), timeout=60) as response:
        data = response.read(MAX_IMAGE + 1)
    if len(data) > MAX_IMAGE:
        raise Problem("That picture is over 30 MB")
    return Image.open(io.BytesIO(data))


# ---------------------------------------------------------------- HTML cards and MQTT pictures

RENDER_URL = os.environ.get("RENDER_URL", "http://127.0.0.1:8081")  # the renderer container in this pod
MQTT_HOST = os.environ.get("MQTT_HOST", "")  # empty turns MQTT pictures off
MQTT_PORT = int(os.environ.get("MQTT_PORT", "1883"))
MQTT_IMAGE_TOPICS = [t for t in os.environ.get("MQTT_IMAGE_TOPICS", "").split(",") if t]  # the only topics read
MAX_MQTT_IMAGE = 5 * 1024 * 1024
snapshots = {}  # MQTT topic -> latest message (a picture, raw or base64)


def mqtt_listen():
    """Keep the latest message of each topic in MQTT_IMAGE_TOPICS, and pass LIVE_TOPICS messages to the live
    cards (retained ones arrive at once).
    The broker has no login, so this connects without one. Reconnects by itself."""
    def enc(text):
        raw = text.encode()
        return struct.pack(">H", len(raw)) + raw

    def size(n):
        out = b""
        while True:
            n, digit = divmod(n, 128)
            out += bytes([digit | (128 if n else 0)])
            if not n:
                return out

    while True:
        try:
            with socket.create_connection((MQTT_HOST, MQTT_PORT), 10) as sock:
                sock.settimeout(30)
                hello = enc("MQTT") + bytes([4, 2]) + struct.pack(">H", 60) + enc("screenhub-" + uuid.uuid4().hex[:8])
                sock.sendall(b"\x10" + size(len(hello)) + hello)
                subs = struct.pack(">H", 1) + b"".join(enc(topic) + b"\x00" for topic in dict.fromkeys(MQTT_IMAGE_TOPICS + LIVE_TOPICS))
                sock.sendall(b"\x82" + size(len(subs)) + subs)
                buf, skip = bytearray(), 0
                while True:
                    try:
                        data = sock.recv(65536)
                    except socket.timeout:
                        sock.sendall(b"\xc0\x00")  # keep-alive ping
                        continue
                    if not data:
                        raise OSError("the broker closed the connection")
                    if skip:  # the rest of a message that was too big to keep
                        drop = min(skip, len(data))
                        skip, data = skip - drop, data[drop:]
                    buf += data
                    while len(buf) >= 2:
                        i, n, mult = 1, 0, 1
                        while i < len(buf):
                            digit = buf[i]
                            i += 1
                            n += (digit & 127) * mult
                            mult *= 128
                            if not digit & 128:
                                break
                        else:
                            break  # the length itself is not all here yet
                        if n > MAX_MQTT_IMAGE + 1000:
                            skip = max(0, i + n - len(buf))
                            del buf[:i + n]
                            continue
                        if len(buf) < i + n:
                            break
                        first, body = buf[0], bytes(buf[i:i + n])
                        del buf[:i + n]
                        if first >> 4 == 3:  # PUBLISH
                            at = 2 + struct.unpack(">H", body[:2])[0]
                            topic = body[2:at].decode(errors="replace")
                            payload = body[at + (2 if (first >> 1) & 3 else 0):]
                            if topic in MQTT_IMAGE_TOPICS:
                                snapshots[topic] = payload
                            if topic in LIVE_TOPICS:
                                live_message(topic, payload)
        except OSError as error:
            print(f"MQTT: {error}; trying again in 15 s", flush=True)
            time.sleep(15)


def picture_bytes(data):
    """A picture's bytes and type, from raw bytes or base64 text."""
    for candidate in (data, None):
        if candidate is None:
            try:
                candidate = base64.b64decode(data.strip(), validate=True)
            except ValueError:
                break
        for head, mime in ((b"\xff\xd8\xff", "image/jpeg"), (b"\x89PNG", "image/png")):
            if candidate.startswith(head):
                return candidate, mime
    raise Problem("That is not a JPEG or PNG picture")


def snapshot(topic):
    if topic not in snapshots:
        raise Problem(f"No picture has arrived on MQTT topic {topic}"
                      + ("" if topic in MQTT_IMAGE_TOPICS or MQTT_HOST else " (MQTT is off)"))
    return picture_bytes(snapshots[topic])


def picture_data_uri(src):
    """Let a card use a link, an MQTT topic ("mqtt:camera/front") or a data: picture."""
    src = src.strip()
    if src.startswith("data:image/"):
        return src
    if src.startswith("mqtt:"):
        data, mime = snapshot(src[5:])
    else:
        with urllib.request.urlopen(check_url(src), timeout=30) as response:
            raw = response.read(MAX_IMAGE + 1)
        if len(raw) > MAX_IMAGE:
            raise Problem("That picture is over 30 MB")
        data, mime = picture_bytes(raw)
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


def inline_pictures(html):
    return re.sub(r"""(<img\b[^>]*?\bsrc\s*=\s*)(["'])(.*?)\2""",
                  lambda m: f'{m[1]}"{picture_data_uri(m[3])}"', html, flags=re.I | re.S)


# The page around whatever HTML Home Assistant sends: the same dark card as text, so a bare <table> looks right.
# The policy blocks scripts and every request but data: pictures (the renderer enforces that too).
HTML_PAGE = """<!doctype html><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'">
<style>
html { background: #121826; color: #fff; font: __SIZE__px/1.3 "DejaVu Sans", "Noto Sans", Arial, sans-serif; }
body { margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center; }
main { box-sizing: border-box; max-width: 100%; padding: 20px 35px; }
h1 { font-size: 1.6em; margin: 0 0 .4em } h2 { font-size: 1.3em; margin: 0 0 .4em } h3 { font-size: 1.1em; margin: 0 0 .4em }
p, ul, ol { margin: .3em 0 }
table { border-collapse: collapse; margin: .3em auto; }
th, td { padding: .2em .7em; border-bottom: 2px solid #34405a; text-align: left; vertical-align: top; white-space: nowrap; }  /* shrink the text, never wrap a cell; add style="white-space: normal" to allow it */
th { color: #96c8ff; } td:first-child, th:first-child { font-weight: bold; }
img { max-width: 100%; height: auto; border-radius: 10px; display: block; margin: .3em auto; }
.low { color: #ffcd6e; }
</style>
<main>__BODY__</main>"""


# Second pass for html_card: cells may wrap (the first column, the row labels, still does not).
WRAP_CELLS = "<style>td, th { white-space: normal } td:first-child, th:first-child { white-space: nowrap }</style>"


def render_html(page):
    request = urllib.request.Request(
        f"{RENDER_URL}/render", data=json.dumps({"html": page, "width": 1280, "height": 720, "scale": SCALE}).encode(),
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return Image.open(io.BytesIO(response.read())).convert("RGB")
    except urllib.error.HTTPError as error:
        raise Problem(f"The HTML renderer refused that page: {error.read()[:200].decode(errors='replace')}") from None
    except OSError as error:
        raise Problem(f"The HTML renderer did not answer: {error}") from None


def html_card(html):
    """Draw HTML as large as fits on the card (the page is laid out at 1280x720 CSS pixels)."""
    body = inline_pictures(html)
    # First shrink the text until it fits (table cells never wrap). A table that is still too wide at the smallest
    # size (long lunch lines, a third column) is let wrap instead of being refused.
    for wrap in ("", WRAP_CELLS):
        for size in range(64, 17, -4):
            image = render_html(HTML_PAGE.replace("__SIZE__", str(size)).replace("__BODY__", wrap + body))
            if image.width <= SIZE[0] and image.height <= SIZE[1]:
                return image
    raise Problem("That is too much for one screen")


def openai(endpoint, body, recent, limit, ready=True):
    """Call OpenAI with the stored key, within an hourly limit."""
    if not KEY_FILE.is_file() or not ready:
        raise Problem("OpenAI is not set up: the key or model is missing")
    now = time.time()
    recent[:] = [t for t in recent if now - t < 3600]
    if len(recent) >= limit:
        raise Problem("The limit for this hour is reached")
    recent.append(now)
    request = urllib.request.Request(
        f"https://api.openai.com/v1/{endpoint}", data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {KEY_FILE.read_text().strip()}",
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=300) as response:
            return response.read()
    except urllib.error.HTTPError as error:
        try:
            message = json.load(error)["error"]["message"]
        except (ValueError, KeyError):
            message = error.reason
        raise Problem(f"OpenAI refused: {message}") from None


def generate_image(prompt):
    """Ask OpenAI to draw the prompt."""
    reply = openai("images/generations",
                   {"model": IMAGE_MODEL, "prompt": prompt,
                    "size": "1536x1024", "n": 1},
                   recent_pictures, PICTURES_PER_HOUR, ready=bool(IMAGE_MODEL))
    data = json.loads(reply)["data"][0]["b64_json"]
    return Image.open(io.BytesIO(base64.b64decode(data)))


def spoken_card(text, repeat):
    """Show the words while a voice reads them."""
    speech = openai("audio/speech",
                    {"model": SPEECH_MODEL, "voice": SPEECH_VOICE,
                     "input": plain_text(text), "response_format": "mp3"},
                    recent_speech, SPEECH_PER_HOUR)
    card = text_card(text)
    mp3, png, out = new_file(".mp3"), new_file(".png"), new_file(".mp4")
    once = new_file(".wav")
    mp3.write_bytes(speech)
    card.save(png)
    ffmpeg("-i", str(mp3), "-af", "apad=pad_dur=1", str(once))  # gap between repeats
    length = float(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(once)],
        capture_output=True, text=True, check=True).stdout)
    # A pause first, so the TV does not clip the opening word while it starts
    ffmpeg("-loop", "1", "-framerate", "10", "-i", str(png),
           "-stream_loop", str(repeat - 1), "-i", str(once),
           "-af", "adelay=1500:all=1,apad", "-t", str(length * repeat + 3.5),
           "-c:v", "libx264", "-preset", "veryfast", "-tune", "stillimage",
           "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "48000", "-ac", "2",
           "-movflags", "+faststart", str(out))
    mp3.unlink()
    once.unlink()
    png.unlink()
    return out, length * repeat + 3.5


def transcode(source, protocols):
    out = new_file(".mp4")
    ffmpeg("-protocol_whitelist", protocols, "-i", source, "-t", "3600",
           "-vf", "scale=1280:720:force_original_aspect_ratio=decrease,"
           "pad=1280:720:(ow-iw)/2:(oh-ih)/2",
           "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-ac", "2", "-movflags", "+faststart", str(out))
    return out


def public(path):
    return f"{PUBLIC_URL}/media/{path.name}"


def roku(host, path, post=False):
    request = urllib.request.Request(
        f"http://{host}:8060/{path}", data=b"" if post else None)
    with urllib.request.urlopen(request, timeout=8) as response:
        return response.read().decode(errors="replace")


def read_volume(host):
    """Return (volume, muted) as the TV reports them."""
    block = re.search(r"<global>(.*?)</global>", roku(host, "query/audio-device"), re.S)[1]
    return (int(re.search(r"<volume>(\d+)</volume>", block)[1]),
            "<muted>true</muted>" in block)


def set_volume(host, wanted):
    """Roku has no 'set volume', so step up or down until it reads right."""
    for _ in range(120):
        volume = read_volume(host)[0]
        if volume == wanted:
            break
        roku(host, "keypress/VolumeUp" if volume < wanted else "keypress/VolumeDown",
             post=True)
        time.sleep(0.15)
    return read_volume(host)[0]


def raise_volume(host):
    """Turn a quiet or muted TV up for an announcement. Return a ticket to undo it."""
    with volume_lock:
        volume, muted = read_volume(host)
        entry = boosts.get(host)
        if entry is None:  # during back-to-back announcements keep the first level
            entry = {"before": volume, "muted": muted, "ticket": 0}
        if volume < ANNOUNCE_VOLUME:
            set_volume(host, ANNOUNCE_VOLUME)
        if read_volume(host)[1]:
            roku(host, "keypress/VolumeMute", post=True)
        entry["set"] = read_volume(host)[0]
        entry["ticket"] += 1
        boosts[host] = entry
        return entry["ticket"]


def restore_volume(host, ticket):
    with volume_lock:
        entry = boosts.get(host)
        if entry is None or entry["ticket"] != ticket:
            return  # a newer announcement will restore it
        del boosts[host]
        # If someone used the remote meanwhile, leave their choice alone
        if read_volume(host)[0] == entry["set"]:
            set_volume(host, entry["before"])
            if entry["muted"]:
                roku(host, "keypress/VolumeMute", post=True)


def restore_after(host, ticket, seconds):
    """Wait for the clip to finish, or be stopped, then restore the volume."""
    started, end = False, time.time() + seconds + 10
    while time.time() < end:
        time.sleep(1)
        try:
            playing = 'state="play"' in roku(host, "query/media-player")
        except OSError:
            continue
        if playing and not started:
            started, end = True, time.time() + seconds
        elif started and not playing:
            break
    try:
        restore_volume(host, ticket)
    except Exception as error:
        print(f"could not restore volume on {host}: {error!r}")


def targets(name):
    if name == "all":
        return list(TVS)
    if name not in TVS:
        raise Problem(f"Unknown TV '{name}'. Choose one of: {', '.join(TVS)}, all")
    return [name]


def is_idle(host):
    """True when nobody is using the TV: off, home screen, screensaver or a finished clip."""
    if "<power-mode>PowerOn<" not in roku(host, "query/device-info"):
        return True
    player = roku(host, "query/media-player")
    state = re.search(r'<player[^>]*state="(\w+)"', player)
    state = state[1] if state else "close"
    position = re.search(r"<position>(\d+)", player)
    duration = re.search(r"<duration>(\d+)", player)
    finished = bool(position and duration and int(position[1]) >= int(duration[1]) - 500)
    if state in ("play", "pause", "buffer", "startup") and not finished:
        return False
    active = roku(host, "query/active-app")
    if "<screensaver" in active:
        return True
    app = re.search(r'<app(?: id="([^"]*)")?[ >]', active)
    if app and app[1] in (None, "562859"):  # the Roku home screen
        return True
    return bool(app) and app[1] == str(APP_ID)  # our player, with nothing playing


def play(names, url, title, announce_seconds=None, only_if_idle=False):
    fmt = "hls" if urlsplit(url).path.endswith(".m3u8") else "mp4"
    query = urlencode({"u": url, "t": "v", "videoFormat": fmt, "videoName": title},
                      quote_via=quote)
    results = {}
    for name in names:
        host = TVS[name]
        try:
            if f'id="{APP_ID}"' not in roku(host, "query/apps"):
                results[name] = "Media Assistant is not installed on this TV"
                continue
            if only_if_idle and not is_idle(host):
                results[name] = "skipped: TV is in use"
                continue
            try:
                roku(host, "keypress/PowerOn", post=True)
            except OSError:
                pass
            ticket = None
            if announce_seconds and ANNOUNCE_VOLUME:
                try:
                    ticket = raise_volume(host)
                except Exception as error:  # still announce at the current volume
                    print(f"could not raise volume on {host}: {error!r}")
            try:
                roku(host, f"launch/{APP_ID}?{query}", post=True)
            except OSError:
                if ticket:
                    restore_volume(host, ticket)
                raise
            if ticket:
                threading.Thread(target=restore_after, daemon=True,
                                 args=(host, ticket, announce_seconds)).start()
            results[name] = "sent"
        except OSError as error:
            results[name] = f"TV did not answer: {error}"
    return results


def show(body):
    names = targets(body.get("tv", ""))
    seconds = max(5, min(int(body.get("seconds") or 60), 7200))
    kinds = [k for k in ("text", "html", "image", "video", "prompt", "say", "live")
             if body.get(k)]
    if len(kinds) != 1:
        raise Problem("Send exactly one of: text, html, image, video, prompt, say, live")
    kind, value = kinds[0], str(body[kinds[0]])
    if kind == "live":  # one shared stream; TVs that take it are remembered so it can stop later
        stream = start_live(value, body.get("seconds"))
        results = play(names, stream.url, body.get("title") or f"Screen Hub {value}", None,
                       bool(body.get("only_if_idle")))
        live_join(stream, [name for name, result in results.items() if result == "sent"])
        return results
    announce = None  # set for spoken messages, which get a volume boost
    if kind == "text":
        url = public(still_to_video(text_card(value[:3000]), seconds))
    elif kind == "html":
        url = public(still_to_video(html_card(value[:100_000]), seconds))
    elif kind == "say":
        repeat = max(1, min(int(body.get("repeat") or 3), 20))
        clip, announce = spoken_card(value[:600], repeat)
        url = public(clip)
    elif kind == "prompt":
        url = public(still_to_video(generate_image(value[:2000]), seconds))
    elif kind == "image" and value.startswith("mqtt:"):
        url = public(still_to_video(Image.open(io.BytesIO(snapshot(value[5:])[0])), seconds))
    elif kind == "image":
        url = public(still_to_video(fetch_image(value), seconds))
    elif urlsplit(check_url(value)).path.lower().endswith((".mp4", ".m3u8")):
        url = value
    else:
        url = public(transcode(value, "http,https,tcp,tls,crypto"))
    return play(names, url, body.get("title") or f"Screen Hub {kind}", announce,
                bool(body.get("only_if_idle")))


# ---------------------------------------------------------------- Live streams (the bus card)
#
# `{"live": "bus"}` keeps ONE HLS stream per live card. The TVs are pointed at it once; a renderer thread
# redraws the picture behind it whenever the data changes and ffmpeg repeats the last frame, so nothing is
# re-sent to a TV while it updates. It stops when no TV needs it, or after LIVE_MAX_MINUTES.

LIVE_TOPICS = [t for t in os.environ.get("LIVE_TOPICS", "").split(",") if t]  # MQTT topics the live cards read
LIVE_SIZE = tuple(int(n) for n in os.environ.get("LIVE_SIZE", "1280x720").split("x"))
LIVE_SCALE = LIVE_SIZE[0] / 1280
LIVE_FPS = max(1, min(int(os.environ.get("LIVE_FPS", "2")), 10))
LIVE_MAX = int(os.environ.get("LIVE_MAX_MINUTES", "40")) * 60
LIVE_DIR = MEDIA / "live"
# Cameras that can be a live stream too: name -> (RTSP address, user, password). The login stays out of
# the address in the manifest; a camera without one is left alone.
CAMERAS = {"garage": tuple(os.environ.get(f"GARAGE_CAMERA{part}", "") for part in ("", "_USER", "_PASSWORD"))}
TILE_DIR = MEDIA / "tiles"
TILE_URL = os.environ.get("TILE_URL", "https://tile.openstreetmap.org/{z}/{x}/{y}.png")
TILE_AGENT = "ScreenHub/1.0 (+https://github.com/milagrofrost/screen-hub; home TV card)"
SPEED_UNITS = {"mps": 1.0, "mph": 0.44704, "kmh": 0.277778, "knots": 0.514444}
BUS_SPEED_UNIT = os.environ.get("BUS_SPEED_UNIT", "mph")  # what `speed` in bus/mine means (only a fallback is built on it)
BUS_GONE = 15 * 60  # no position for this long: "not on the map yet"
BUS_LATE = 3 * 60   # no new position for this long: warn
PARKED_SECONDS = 150  # not moving for this long, and no ETA: the card says "parked"
LEVELS = (16, 15, 14, 13, 12, 11)  # map zoom levels, closest first (15 and 14 are fetched ahead of time)
# The planned bus route arrives over MQTT (bus/route). Only when that is missing, a routing service (OSRM API)
# can draw the road instead: once per bus position, never per frame. It is sent the bus's and the stop's
# coordinates, so it is off unless ROUTE_URL is set.
ROUTE_FRESH = 180  # seconds a bus/route message stays usable
ETA_FRESH = 300    # the same for bus/eta
ROUTE_URL = os.environ.get("ROUTE_URL", "").rstrip("/")  # empty (the default): nothing leaves the house
ROUTE_AGENT = "ScreenHub/1.0 (+https://github.com/milagrofrost/screen-hub; home TV card)"
streams, streams_lock = {}, threading.Lock()


def haversine(a, b):
    """Metres between two (lat, lon) points."""
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    h = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(b[1] - a[1]) / 2) ** 2)
    return 12742000 * math.asin(math.sqrt(h))


def bearing(a, b):
    p1, p2, dl = math.radians(a[0]), math.radians(b[0]), math.radians(b[1] - a[1])
    return math.degrees(math.atan2(math.sin(dl) * math.cos(p2),
                                   math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl))) % 360


def world_px(lat, lon, z):
    """Position on the whole-world map at zoom z (256 px tiles, Web Mercator)."""
    n = 256 * 2 ** z
    s = math.sin(math.radians(max(-85.05, min(85.05, lat))))
    return (lon + 180) / 360 * n, (0.5 - math.log((1 + s) / (1 - s)) / (4 * math.pi)) * n


def parse_time(text):
    try:
        moment = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).timestamp()


def clock(moment):
    return datetime.fromtimestamp(moment).strftime("%I:%M %p").lstrip("0")


def ago(seconds):
    seconds = max(0, int(seconds))
    if seconds < 15:
        return "just now"
    if seconds < 60:
        return f"{seconds // 10 * 10} s ago"
    return f"{seconds // 60} min ago"


def far(metres):
    if metres < 160:
        return f"{round(metres * 3.281 / 10) * 10} ft"
    return f"{metres / 1609.34:.1f} mi"


class Bus:
    """What MQTT says about the bus: its recent positions, the stop and, if published, an ETA."""

    def __init__(self):
        self.lock = threading.Lock()
        self.trail, self.eta, self.number = [], None, ""
        self.route, self.routing, self.route_try = None, False, 0  # the road to the stop, as last fetched (ROUTE_URL)
        self.planned = None  # the planned bus route from bus/route
        self.stop = None  # (lat, lon): from bus/stop (retained) or BUS_STOP (a Secret), never committed
        self.set_stop(os.environ.get("BUS_STOP", ""))

    def set_stop(self, value):
        try:
            if isinstance(value, str):
                value = value.split(",")
                lat, lon = float(value[0]), float(value[1])
            else:
                lat, lon = float(value["lat"]), float(value["lon"])
            if -90 <= lat <= 90 and -180 <= lon <= 180:
                self.stop = (lat, lon)
        except (ValueError, KeyError, TypeError, IndexError):
            pass

    def update(self, topic, raw, now=None, background=True):
        """Take one MQTT message. Bad messages are ignored."""
        now, fresh = now or time.time(), False
        try:
            data = json.loads(raw)
            with self.lock:
                if topic == "bus/stop":
                    self.set_stop(data)
                elif topic == "bus/eta":
                    self.eta = {"min": float(data["minutes"]), "arrives": str(data.get("arrives", "")),
                                "state": str(data.get("state") or "driving"), "t": message_time(data, now)}
                elif topic == "bus/route":
                    coords = [(float(a), float(b)) for a, b in data["coords"][:5000]]
                    if len(coords) < 2:
                        raise ValueError("a route needs two points")
                    step = max(1, len(coords) // 600)  # about 600 points is plenty to draw
                    self.planned = {"coords": coords[::step] + ([coords[-1]] if (len(coords) - 1) % step else []),
                                    "dist": float(data["dist_m"]), "dur": float(data.get("dur_s") or 0),
                                    "t": message_time(data, now), "kind": "bus route"}
                elif topic == "bus/mine":
                    when = parse_time(data.get("time")) or now
                    point = {"lat": float(data["lat"]), "lon": float(data["lon"]), "t": when,
                             "speed": data.get("speed"), "heading": data.get("heading"),
                             "dist": data.get("distance_m")}
                    self.number = str(data.get("bus") or self.number)[:12]
                    if not (self.trail and self.trail[-1]["t"] == when):  # a retained message comes again on reconnect
                        self.trail = [p for p in self.trail if p["t"] > when - 2700][-120:] + [point]
                        fresh = True
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            print(f"live: ignored a message on {topic}: {error!r}", flush=True)
            return
        if fresh and background and ROUTE_URL:  # one request per bus update, off the MQTT thread
            threading.Thread(target=self.fetch_route, args=(5,), daemon=True).start()

    def fetch_route(self, wait=0):
        """Ask the routing service for the road from the bus's latest position to the stop, unless a planned
        route has arrived (after `wait` seconds, so bus/route can follow bus/mine). On any failure the card
        keeps drawing the trail. Returns True if a route was stored."""
        time.sleep(wait)
        with self.lock:
            if self.planned and time.time() - self.planned["t"] < ROUTE_FRESH:
                return False
            if not (ROUTE_URL and self.stop and self.trail) or self.routing or time.time() - self.route_try < 20:
                return False
            self.routing, self.route_try = True, time.time()
            last, stop = self.trail[-1], self.stop
        try:
            url = (f"{ROUTE_URL}/route/v1/driving/{last['lon']:.6f},{last['lat']:.6f};{stop[1]:.6f},{stop[0]:.6f}"
                   "?overview=full&geometries=geojson")
            request = urllib.request.Request(url, headers={"User-Agent": ROUTE_AGENT})
            with urllib.request.urlopen(request, timeout=6) as response:
                data = json.loads(response.read(2 << 20))
            found = data["routes"][0]
            line = [(lat, lon) for lon, lat in found["geometry"]["coordinates"][:5000]]
            route = {"coords": [(last["lat"], last["lon"])] + line + [stop], "dist": float(found["distance"]),
                     "dur": float(found["duration"]), "t": last["t"], "from": (last["lat"], last["lon"]), "kind": "road"}
        except (OSError, ValueError, KeyError, IndexError, TypeError) as error:
            print(f"live: no route this time: {error!r}", flush=True)
            route = None
        with self.lock:
            self.routing = False
            if route:
                self.route = route
        return bool(route)

    def distance(self, point):
        if isinstance(point["dist"], (int, float)):
            return float(point["dist"])
        return haversine(self.stop, (point["lat"], point["lon"])) if self.stop else None

    def status(self, now):
        """Everything the card shows: state (none, waiting, coming, here, passed), distance, age, ETA."""
        with self.lock:
            trail, eta, stop, number, route, planned = (list(self.trail), self.eta, self.stop, self.number,
                                                        self.route, self.planned)
        info = {"state": "none", "stop": stop, "trail": trail, "number": number, "bus": None,
                "distance": None, "age": None, "minutes": None, "arrives": None, "est": False,
                "route": None, "route_dist": None, "route_kind": None, "parked": False}
        eta_seconds = None
        if eta and now - eta["t"] < ETA_FRESH:  # a published ETA (from the timetable and the bus), counted down
            eta_seconds = max(0, eta["min"] * 60 - (now - eta["t"]))
            at = re.fullmatch(r"(\d{1,2}):(\d\d)", eta["arrives"].strip())
            info["arrives"] = (clock(datetime.now().replace(hour=int(at[1]) % 24, minute=int(at[2])).timestamp())
                               if at else (eta["arrives"] or clock(now + eta_seconds)))
            info["minutes"] = int(eta_seconds // 60 + (eta_seconds % 60 >= 30))
        else:
            eta = None
        live = bool(trail) and now - trail[-1]["t"] <= BUS_GONE
        if live:
            last = trail[-1]
            info.update(bus=last, age=max(0, now - last["t"]), state="coming")
        if eta and eta["state"] == "waiting":  # the run has not started: the time is the timetable's
            info["state"] = "waiting"
            return info
        if not live:
            info["state"] = "here" if eta and eta["state"] == "at_stop" else "none"
            info["minutes"] = info["arrives"] = None
            return info
        dists = [self.distance(p) for p in trail]
        d = dists[-1]
        known = [x for x in dists if x is not None]
        info["distance"] = d
        if planned and now - planned["t"] < ROUTE_FRESH:  # the planned route, from the bus's position
            info.update(route=planned, route_dist=planned["dist"], route_kind="bus route")
            route = planned
        elif route and last["t"] - 150 <= route["t"] <= last["t"]:  # a fetched road from this or the previous position
            left = max(0.0, route["dist"] - (0 if route["t"] == last["t"] else
                                             haversine(route["from"], (last["lat"], last["lon"]))))
            info.update(route=route, route_dist=left, route_kind="road")
            route = dict(route, dur=route["dur"] * left / max(route["dist"], 1), dist=left)
        else:
            route = None
        if d is not None and known and min(known) < 250 and d > min(known) + 150:
            info["state"] = "passed"  # it came close, then moved away
            info["minutes"] = info["arrives"] = None
        elif (eta and eta["state"] == "at_stop") or (d is not None and d < 80):
            info["state"] = "here"
        elif eta is None and d is not None:
            seconds = self.estimate(trail, dists, d, route)
            info["est"] = seconds is not None
            if seconds is not None:
                seconds = max(0, seconds - info["age"])
                info["minutes"] = int(seconds // 60 + (seconds % 60 >= 30))
                info["arrives"] = clock(now + seconds)
        if info["state"] == "coming" and info["minutes"] is None and self.parked(trail):
            info["parked"] = True  # sitting still with no ETA (the depot, before its run): not "on its way"
        return info

    @staticmethod
    def parked(trail):
        """Not moving: fixes spanning at least 90 s (within the last PARKED_SECONDS), every one reporting speed 0 and all within 40 m of the last."""
        last = trail[-1]
        recent = [p for p in trail if last["t"] - p["t"] <= PARKED_SECONDS]
        if len(recent) < 2 or last["t"] - recent[0]["t"] < 90:
            return False
        return all(p["speed"] == 0 and haversine((p["lat"], p["lon"]), (last["lat"], last["lon"])) < 40 for p in recent)

    @staticmethod
    def estimate(trail, dists, d, route=None):
        """Seconds to the stop. With a route: the road distance at the bus's recent pace, kept between 0.7x and
        3x the router's drive time. Without: how fast the bus closed in over the last 5 minutes, else `speed`."""
        if route:
            recent = [p for p in trail if p["t"] >= trail[-1]["t"] - 300]
            span = recent[-1]["t"] - recent[0]["t"]
            moved = sum(haversine((a["lat"], a["lon"]), (b["lat"], b["lon"])) for a, b in zip(recent, recent[1:]))
            pace = moved / span if span >= 60 and moved / span > 1 else None
            seconds = route["dist"] / pace if pace else route["dur"] * 1.3  # a bus is slower than a car
            return min(max(seconds, route["dur"] * 0.7), route["dur"] * 3 + 60)
        pairs = [(p["t"], x) for p, x in zip(trail, dists) if x is not None and p["t"] >= trail[-1]["t"] - 300]
        if len(pairs) >= 2 and pairs[-1][0] - pairs[0][0] >= 60:
            rate = (pairs[0][1] - pairs[-1][1]) / (pairs[-1][0] - pairs[0][0])
            if rate > 0.5:
                return d / rate
        speed = trail[-1]["speed"]
        if isinstance(speed, (int, float)) and speed * SPEED_UNITS.get(BUS_SPEED_UNIT, 0.44704) > 1:
            return d / (speed * SPEED_UNITS.get(BUS_SPEED_UNIT, 0.44704))
        return None


BUS = Bus()


def message_time(data, now):
    """When a message was made: its epoch `time` if it has one (a retained message can be old), else now."""
    when = data.get("time")
    return min(float(when), now) if isinstance(when, (int, float)) and when > 1e9 else now


def live_message(topic, raw):
    """Called by mqtt_listen for every message on a LIVE_TOPICS topic."""
    BUS.update(topic, raw)


class Tiles:
    """OpenStreetMap tiles around the stop, stitched once per zoom level. Tiles are kept on disk and fetched
    one at a time, politely, never per frame; with no tiles the card is drawn on a plain background."""

    def __init__(self):
        self.lock = threading.Lock()
        self.done, self.busy, self.retry_at = {}, set(), 0

    def tile(self, z, x, y):
        path = TILE_DIR / f"{z}-{x}-{y}.png"
        try:
            if time.time() - path.stat().st_mtime < 7 * 86400:
                return Image.open(path).convert("RGB")
        except OSError:
            pass
        request = urllib.request.Request(TILE_URL.format(z=z, x=x, y=y), headers={"User-Agent": TILE_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=8) as response:
                data = response.read(1 << 20)
            image = Image.open(io.BytesIO(data)).convert("RGB")
        except (OSError, ValueError):
            return None
        TILE_DIR.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        time.sleep(0.15)
        return image

    def build(self, bx, by, z):
        """Stitch the tiles around world pixel (bx, by), a multiple of 256: room for a view moved up to 128 px."""
        x0, x1 = math.floor((bx - 780) / 256), math.floor((bx + 780) / 256)
        y0, y1 = math.floor((by - 400) / 256), math.floor((by + 600) / 256)
        canvas = Image.new("RGB", ((x1 - x0 + 1) * 256, (y1 - y0 + 1) * 256), (28, 36, 52))
        got = total = 0
        for ty in range(y0, y1 + 1):
            for tx in range(x0, x1 + 1):
                if 0 <= ty < 2 ** z:
                    total += 1
                    if image := self.tile(z, tx % 2 ** z, ty):
                        canvas.paste(image, ((tx - x0) * 256, (ty - y0) * 256))
                        got += 1
        if got < total * 0.8:  # most tiles failed: draw without a map, and try again later
            self.retry_at = time.time() + 300
            return None
        # Dim it a little so the markers and the white text stand out on a TV
        canvas = ImageEnhance.Brightness(ImageEnhance.Color(canvas).enhance(0.75)).enhance(0.72)
        return canvas, x0 * 256, y0 * 256

    def get(self, cx, cy, z, wait=False):
        """(image, left, top) of a map at zoom z that covers the view centred on world pixel (cx, cy), or None
        while it is not ready (it is then fetched in the background; the older maps are kept to reuse)."""
        need = (cx - 640, cy - 260, cx + 640, cy + 460)
        with self.lock:
            for found in self.done.get(z, []):
                image, left, top = found
                if left <= need[0] and top <= need[1] and left + image.width >= need[2] and top + image.height >= need[3]:
                    return found
            key = (z, round(cx / 256), round(cy / 256))
            if time.time() < self.retry_at or key in self.busy:
                return None
            self.busy.add(key)
        if not wait:
            threading.Thread(target=self._fetch, args=(key, z), daemon=True).start()
            return None
        return self._fetch(key, z)

    def _fetch(self, key, z):
        try:
            result = self.build(key[1] * 256, key[2] * 256, z)
        except Exception as error:
            print(f"live: map failed: {error!r}", flush=True)
            result = None
        with self.lock:
            self.busy.discard(key)
            if result:
                self.done[z] = ([result] + self.done.get(z, []))[:2]  # two per zoom keeps memory small
        return result


TILES = Tiles()


def bus_lines(info):
    """(big line, small line, late) for the bottom of the card."""
    late = info["age"] is not None and info["age"] > BUS_LATE
    where = f"Bus {info['number']}" if info["number"] else "The bus"
    if info["state"] == "none":
        return ("Bus not on the map yet",
                "Waiting for the bus to report" + ("" if info["stop"] else " - stop location not set"), False)
    if info["state"] == "waiting":
        due = "Due now" if info["minutes"] < 1 else f"Due {info['arrives']} - in {info['minutes']} min"
        return due, f"{where} has not started its run - timetable time", False
    parts = ([f"{far(info['route_dist'])} {'by bus route' if info['route_kind'] == 'bus route' else 'by road'}"]
             if info["route_dist"] is not None else
             [] if info["distance"] is None else [f"{far(info['distance'])} from your stop"])
    if info["age"] is not None:
        parts.append("no update for " + ago(info["age"]).replace(" ago", "") if late else "updated " + ago(info["age"]))
    if info["state"] == "passed":
        return "Bus has passed", " - ".join([where] + parts), late
    if info["state"] == "here":
        return "Bus is at your stop", " - ".join([where] + parts), late
    if info["minutes"] is None and info.get("parked"):
        return f"{where} is parked", " - ".join(["Not moving"] + parts), late
    if info["minutes"] is None:
        return f"{where} is on its way", " - ".join(parts), late
    if info["minutes"] < 1:
        return "Arriving now", " - ".join([where] + parts), late
    big = f"Arrives {info['arrives']} - {info['minutes']} min"
    return big + (" est." if info["est"] else ""), " - ".join([where] + parts), late


def choose_view(info, tiles, wait):
    """Pick the closest zoom at which the stop, the bus and the whole route are in view, centred on all of
    them. Return (z, cx, cy, map, offscreen); offscreen means even the widest map was too small."""
    stop, bus = info["stop"], info["bus"]
    if not stop:
        z, (cx, cy) = 15, (world_px(bus["lat"], bus["lon"], 15) if bus else (0, 0))
        return z, cx, cy, None, False
    options = []
    for z in LEVELS:
        points = [world_px(*stop, z)] + ([world_px(bus["lat"], bus["lon"], z)] if bus else [])
        if info["route"]:
            line = info["route"]["coords"]
            points += [world_px(*line[i], z) for i in range(0, len(line), max(1, len(line) // 120))]
        xs, ys = [p[0] for p in points], [p[1] for p in points]
        cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
        if max(xs) - min(xs) <= 1140 and max(ys) - min(ys) <= 380:  # the map part of the card is 1280x520
            options.append((z, cx, cy))
    offscreen = not options
    if offscreen:
        options = [(LEVELS[-1], *world_px(*stop, LEVELS[-1]))]
    for z, cx, cy in options:
        if found := tiles.get(cx, cy, z, wait):
            return z, cx, cy, found, offscreen
    return *options[0], None, offscreen


def label(draw, xy, text, size, fill="white", anchor="mm"):
    draw.text(xy, text, font=ImageFont.load_default(size=max(8, round(size * LIVE_SCALE))), fill=fill,
              anchor=anchor, stroke_width=max(1, round(3 * LIVE_SCALE)), stroke_fill=(10, 14, 22))


def bus_frame(bus, tiles, now, wait=False, last_key=None):
    """Draw the bus card (laid out at 1280x720, drawn at LIVE_SIZE). Returns (key, picture or None if
    nothing on it changed since last_key)."""
    info = bus.status(now)
    big, small, late = bus_lines(info)
    here, stop = info["bus"], info["stop"]
    z, cx, cy, found, offscreen = choose_view(info, tiles, wait)
    key = (big, small, here and here["t"], z, found is not None, info["route"] and info["route"]["t"])
    if key == last_key:
        return key, None
    S = LIVE_SCALE

    def at(lat, lon):
        wx, wy = world_px(lat, lon, z)
        return (wx - cx + 640) * S, (wy - cy + 260) * S

    if found:
        canvas, left, top = found
        box = (round(cx - 640 - left), round(cy - 260 - top))
        base = canvas.crop((box[0], box[1], box[0] + 1280, box[1] + 720))
        image = base.resize(LIVE_SIZE, Image.LANCZOS) if S != 1 else base
    else:
        image = Image.new("RGB", LIVE_SIZE, (22, 30, 46))
        grid = ImageDraw.Draw(image)
        for k in range(-8, 16):  # a faint grid, so movement is visible without a map
            gx, gy = ((k * 100 - cx % 100) + 640) * S, ((k * 100 - cy % 100) + 260) * S
            grid.line((gx, 0, gx, LIVE_SIZE[1]), fill=(32, 42, 62), width=2)
            grid.line((0, gy, LIVE_SIZE[0], gy), fill=(32, 42, 62), width=2)
    draw = ImageDraw.Draw(image)

    if info["route"]:  # the road to the stop: white casing, then blue
        line = [at(*pt) for pt in info["route"]["coords"]]
        draw.line(line, fill="white", width=round(14 * S), joint="curve")
        draw.line(line, fill=(40, 120, 255), width=round(9 * S), joint="curve")
    trail = [p for p in info["trail"] if p["t"] > now - 1500]
    for i in range(1, len(trail)):  # older parts fade
        shade = 90 + 150 * i // len(trail)
        draw.line((*at(trail[i - 1]["lat"], trail[i - 1]["lon"]), *at(trail[i]["lat"], trail[i]["lon"])),
                  fill=(shade, round(shade * 0.78), 30), width=round(7 * S))
    if stop:
        x, y = at(*stop)
        r = 20 * S
        draw.ellipse((x - r, y - r, x + r, y + r), fill=(224, 52, 52), outline="white", width=round(4 * S))
        draw.ellipse((x - r / 3, y - r / 3, x + r / 3, y + r / 3), fill="white")
        below = not here or at(here["lat"], here["lon"])[1] < y  # keep the two labels apart
        label(draw, (x, y + (46 if below else -46) * S), "YOUR STOP", 26)
    if here:
        passed = info["state"] == "passed"
        colour = (160, 160, 170) if passed else (255, 200, 0)
        x, y = at(here["lat"], here["lon"])
        inside = 40 * S <= x <= LIVE_SIZE[0] - 40 * S and 40 * S <= y <= 520 * S - 40 * S
        heading = here["heading"] if isinstance(here["heading"], (int, float)) else (
            bearing((trail[-2]["lat"], trail[-2]["lon"]), (here["lat"], here["lon"])) if len(trail) > 1 else None)
        if inside:
            r = 22 * S
            if heading is not None:
                h = math.radians(heading)
                ux, uy = math.sin(h), -math.cos(h)
                tip, back = (x + ux * 50 * S, y + uy * 50 * S), 14 * S
                draw.polygon([tip, (x - uy * back - ux * 0, y + ux * back), (x + uy * back, y - ux * back)],
                             fill=colour, outline=(20, 20, 20))
            draw.ellipse((x - r, y - r, x + r, y + r), fill=colour, outline=(20, 20, 20), width=round(4 * S))
            above = not stop or y < at(*stop)[1]
            label(draw, (x, y + (-52 if above else 52) * S), info["number"] and f"BUS {info['number']}" or "BUS", 26)
        elif stop:  # off the map: an arrow at the edge, pointing the way it is
            sx, sy = at(*stop)
            dx, dy = x - sx, y - sy
            norm = math.hypot(dx, dy) or 1
            ux, uy = dx / norm, dy / norm
            t = min(520 * S / abs(ux) if ux else 1e9, 150 * S / abs(uy) if uy else 1e9)
            px, py = 640 * S + ux * t, 260 * S + uy * t
            side = 26 * S
            draw.polygon([(px + ux * side, py + uy * side), (px - ux * side - uy * side * 0.8, py - uy * side + ux * side * 0.8),
                          (px - ux * side + uy * side * 0.8, py - uy * side - ux * side * 0.8)], fill=colour, outline=(20, 20, 20))
            label(draw, (px - 90 * S, py), "BUS", 26)

    overlay = Image.new("RGBA", LIVE_SIZE, (0, 0, 0, 0))
    ImageDraw.Draw(overlay).rectangle((0, 520 * S, LIVE_SIZE[0], LIVE_SIZE[1]), fill=(12, 18, 30, 235))
    image = Image.alpha_composite(image.convert("RGBA"), overlay).convert("RGB")
    draw = ImageDraw.Draw(image)
    for size in range(84, 28, -4):  # the big line, as large as fits
        font = ImageFont.load_default(size=round(size * S))
        if draw.textlength(big, font=font) <= 1180 * S:
            break
    draw.text((640 * S, 590 * S), big, font=font, fill="white", anchor="mm", stroke_width=round(S), stroke_fill="white")
    draw.text((640 * S, 665 * S), small, font=ImageFont.load_default(size=round(34 * S)),
              fill=(255, 205, 110) if late else (170, 190, 220), anchor="mm")
    if found:  # the map's licence requires this
        note = "\u00a9 OpenStreetMap contributors"
        font = ImageFont.load_default(size=round(15 * S))
        w = draw.textlength(note, font=font)
        draw.rectangle((LIVE_SIZE[0] - w - 14 * S, 497 * S, LIVE_SIZE[0], 520 * S), fill=(235, 235, 235))
        draw.text((LIVE_SIZE[0] - 7 * S, 508.5 * S), note, font=font, fill=(40, 40, 40), anchor="rm")
    return key, image


def jpeg(image):
    out = io.BytesIO()
    image.save(out, "JPEG", quality=88)
    return out.getvalue()


def live_preview(body):
    """The live card as a picture. With `sample` ({"stop", "bus", "points", "eta", "planned", "now", "tiles"}) it draws made-up
    data instead of what MQTT said, so it can be tried with no bus and no TV."""
    if body["live"] != "bus":
        raise Problem("Unknown live card")
    sample = body.get("sample")
    if not sample:
        return bus_frame(BUS, TILES, time.time(), wait=True)[1]
    now = parse_time(sample.get("now")) or time.time()
    bus = Bus()
    bus.stop = None
    bus.set_stop(sample.get("stop") or "")
    for point in sample.get("points", []):
        bus.update("bus/mine", json.dumps({"bus": sample.get("bus", "12"), **point}), now, background=False)
    if sample.get("planned"):  # a bus/route message: {"coords": [[lat, lon], ...], "dist_m": metres, "dur_s": seconds}
        bus.update("bus/route", json.dumps(sample["planned"]), now)
    if sample.get("route") and bus.trail:  # a made-up road: {"coords": [[lat, lon], ...], "dist": m, "dur": s}
        given = sample["route"]
        bus.route = {"coords": [tuple(c) for c in given["coords"]], "dist": float(given["dist"]), "dur": float(given["dur"]),
                     "t": bus.trail[-1]["t"], "from": (bus.trail[-1]["lat"], bus.trail[-1]["lon"])}
    elif sample.get("routing", True):
        bus.fetch_route()
    if sample.get("eta"):
        bus.update("bus/eta", json.dumps(sample["eta"]), now)
    tiles = TILES if sample.get("tiles", True) else Tiles()
    if not sample.get("tiles", True):
        tiles.retry_at = float("inf")
    return bus_frame(bus, tiles, now, wait=True)[1]


LIVE_CARDS = {"bus": lambda last_key: bus_frame(BUS, TILES, time.time(), last_key=last_key)}


class LiveStream:
    """One running HLS stream: a renderer thread, an ffmpeg writer and a watcher."""

    def __init__(self, name, seconds):
        self.name, self.tvs, self.joined = name, set(), {}
        self.dir = LIVE_DIR / name
        self.url = f"{PUBLIC_URL}/live/{name}/index.m3u8"
        self.created = time.time()
        self.deadline = self.created + seconds
        self.frame, self.stopped, self.proc = None, threading.Event(), None
        self.lock = threading.Lock()

    def start(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        for old in self.dir.iterdir():
            old.unlink(missing_ok=True)
        key, image = LIVE_CARDS[self.name](None)
        self.frame = jpeg(image)
        for work in (self.render, self.feed, self.watch):
            threading.Thread(target=work, daemon=True).start()

    def ffmpeg_command(self):
        return ["ffmpeg", "-y", "-loglevel", "warning",
                "-f", "image2pipe", "-framerate", str(LIVE_FPS), "-c:v", "mjpeg", "-i", "-",
                "-re", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",  # Roku wants an audio track
                "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency", "-crf", "22",
                "-pix_fmt", "yuv420p", "-g", str(LIVE_FPS * 2), "-sc_threshold", "0",
                "-c:a", "aac", "-b:a", "32k", "-ac", "2",
                "-f", "hls", "-hls_time", "2", "-hls_list_size", "6", "-hls_allow_cache", "0",
                "-hls_flags", "delete_segments+omit_endlist", "-hls_start_number_source", "epoch",
                "-hls_segment_filename", str(self.dir / "seg%d.ts"), str(self.dir / "index.m3u8")]

    def render(self):
        """Draw a new frame whenever what is on the card changes (checked every 2 s)."""
        last = None
        while not self.stopped.wait(2):
            try:
                last, image = LIVE_CARDS[self.name](last)
                if image:
                    self.frame = jpeg(image)
            except Exception as error:
                print(f"live {self.name}: could not draw: {error!r}", flush=True)

    def feed(self):
        """Pipe the current frame to ffmpeg LIVE_FPS times a second; start ffmpeg again if it dies."""
        failures, step = 0, 1 / LIVE_FPS
        while not self.stopped.is_set() and failures < 4:
            with (LIVE_DIR / f"{self.name}.log").open("wb") as log:
                self.proc = subprocess.Popen(self.ffmpeg_command(), stdin=subprocess.PIPE, stderr=log)
            started, due = time.time(), time.time()
            try:
                while not self.stopped.is_set():
                    self.proc.stdin.write(self.frame)
                    self.proc.stdin.flush()
                    due += step
                    self.stopped.wait(max(0, due - time.time()))
            except OSError:
                pass
            finally:
                self.proc.kill()
                self.proc.wait()
            if self.stopped.is_set():
                break
            failures = failures + 1 if time.time() - started < 60 else 0
            print(f"live {self.name}: ffmpeg stopped, starting it again", flush=True)
            time.sleep(2)
        if not self.stopped.is_set():
            print(f"live {self.name}: ffmpeg keeps failing, giving up", flush=True)
            stop_live(self)

    def watch(self):
        """End the stream at its deadline, and let go of TVs that left it (Home, another app)."""
        misses = {}
        while not self.stopped.wait(20):
            if time.time() > self.deadline:
                print(f"live {self.name}: time is up", flush=True)
                stop_live(self)
                return
            for name in list(self.tvs):
                if time.time() - self.joined.get(name, 0) < 90:
                    continue
                try:
                    active = roku(TVS[name], "query/active-app")
                except OSError:
                    continue
                misses[name] = 0 if f'id="{APP_ID}"' in active else misses.get(name, 0) + 1
                if misses[name] >= 3:  # three looks in a row, a minute: the TV is showing something else
                    self.tvs.discard(name)
                    misses.pop(name)
            if not self.tvs and time.time() - self.created > 90:  # TVs join a moment after it starts
                stop_live(self)
                return

    def ready(self, timeout=30):
        """Wait until the playlist has a few segments, so the TV can start at once."""
        end = time.time() + timeout
        while time.time() < end:
            try:
                if (self.dir / "index.m3u8").read_text().count("#EXTINF") >= 3:
                    return True
            except OSError:
                pass
            time.sleep(0.5)
        return False


class CameraStream(LiveStream):
    """A camera as a live stream, filling the screen. ffmpeg reads the camera itself, so there is
    nothing to draw."""

    def start(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        for old in self.dir.iterdir():
            old.unlink(missing_ok=True)
        for work in (self.feed, self.watch):
            threading.Thread(target=work, daemon=True).start()

    def ffmpeg_command(self):
        address, user, password = CAMERAS[self.name]
        scheme, rest = address.split("://", 1)
        source = f"{scheme}://{quote(user, safe='')}:{quote(password, safe='')}@{rest}"
        return ["ffmpeg", "-y", "-loglevel", "warning",
                "-rtsp_transport", "tcp", "-timeout", "15000000", "-i", source,
                "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",  # the camera's sound is not sent
                "-map", "0:v:0", "-map", "1:a:0", "-shortest",
                "-vf", "scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:-1:-1",
                "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency", "-crf", "23",
                "-pix_fmt", "yuv420p", "-force_key_frames", "expr:gte(t,n_forced*2)",
                "-c:a", "aac", "-b:a", "32k", "-ac", "2",
                "-f", "hls", "-hls_time", "2", "-hls_list_size", "6", "-hls_allow_cache", "0",
                "-hls_flags", "delete_segments+omit_endlist", "-hls_start_number_source", "epoch",
                "-hls_segment_filename", str(self.dir / "seg%d.ts"), str(self.dir / "index.m3u8")]

    def feed(self):
        """Run ffmpeg; start it again if it stops (the camera restarted, or Wi-Fi dropped)."""
        failures = 0
        while not self.stopped.is_set() and failures < 4:
            started = time.time()
            with (LIVE_DIR / f"{self.name}.log").open("wb") as log:
                self.proc = subprocess.Popen(self.ffmpeg_command(), stdin=subprocess.DEVNULL, stderr=log)
            while self.proc.poll() is None and not self.stopped.wait(1):
                pass
            self.proc.kill()
            self.proc.wait()
            if self.stopped.is_set():
                break
            failures = failures + 1 if time.time() - started < 60 else 0
            print(f"live {self.name}: ffmpeg stopped, starting it again", flush=True)
            time.sleep(2)
        if not self.stopped.is_set():
            print(f"live {self.name}: ffmpeg keeps failing, giving up", flush=True)
            stop_live(self)


def start_live(name, seconds=None):
    """The running stream of this card, started if needed. Wait until a TV can play it."""
    if name in CAMERAS:
        if not all(CAMERAS[name]):
            raise Problem(f"The {name} camera is not set up: it needs its address, user and password")
        kind = CameraStream
    elif name not in LIVE_CARDS:
        raise Problem(f"Unknown live card '{name}'. Choose one of: {', '.join([*LIVE_CARDS, *CAMERAS])}")
    elif not LIVE_TOPICS:
        raise Problem("Live cards need LIVE_TOPICS (and MQTT_HOST) in the hub's settings")
    else:
        kind = LiveStream
    seconds = min(int(seconds or LIVE_MAX), LIVE_MAX)
    with streams_lock:
        stream = streams.get(name)
        if not stream:
            stream = streams[name] = kind(name, seconds)
            stream.start()
    if not stream.ready():
        stop_live(stream)
        raise Problem("The live stream did not start (ffmpeg wrote no segments)")
    return stream


def stop_live(stream):
    with streams_lock:
        if streams.get(stream.name) is stream:
            del streams[stream.name]
    stream.stopped.set()
    proc = stream.proc
    if proc:
        proc.kill()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            pass
    time.sleep(0.3)
    for old in stream.dir.glob("*"):
        old.unlink(missing_ok=True)


def live_join(stream, names):
    for other in list(streams.values()):  # a TV shows one stream: stopping the old one must not send it Home
        if other is not stream and other.tvs & set(names):
            other.tvs -= set(names)
            if not other.tvs:
                stop_live(other)
    for name in names:
        stream.tvs.add(name)
        stream.joined[name] = time.time()
    if not stream.tvs:
        stop_live(stream)  # no TV took it


def live_leave(names):
    """These TVs are done with live streams; stop the streams nobody watches."""
    for stream in list(streams.values()):
        stream.tvs -= set(names)
        if not stream.tvs:
            stop_live(stream)


class Handler(BaseHTTPRequestHandler):
    def reply(self, code, data, content_type="application/json"):
        if not isinstance(data, bytes):
            data = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def log_message(self, *args):
        if not self.path.startswith("/live/"):  # a TV asks for the playlist every 2 s
            super().log_message(*args)

    def send_media(self, name):
        if not re.fullmatch(r"[0-9a-f]{32}\.mp4", name):
            return self.reply(404, {"error": "not found"})
        self.send_file(MEDIA / name, "video/mp4")

    def send_live(self, rest):
        match = re.fullmatch(r"([a-z0-9_-]+)/(index\.m3u8|seg\d+\.ts)", rest)
        if not match or match[1] not in [*LIVE_CARDS, *CAMERAS]:
            return self.reply(404, {"error": "not found"})
        playlist = match[2].endswith(".m3u8")
        self.send_file(LIVE_DIR / match[1] / match[2],
                       "application/vnd.apple.mpegurl" if playlist else "video/mp2t",
                       "no-store" if playlist else "max-age=60")

    def send_file(self, path, content_type, cache=None):
        if not path.is_file():
            return self.reply(404, {"error": "not found"})
        try:  # a live segment can be deleted while it is being read
            size = path.stat().st_size
        except OSError:
            return self.reply(404, {"error": "not found"})
        start, end, code = 0, size - 1, 200
        match = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
        if match:
            start, code = int(match[1]), 206
            if match[2]:
                end = min(int(match[2]), end)
            if start > end:
                return self.reply(416, {"error": "bad range"})
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        if cache:
            self.send_header("Cache-Control", cache)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            file = path.open("rb")
        except OSError:
            return
        with file:
            file.seek(start)
            left = end - start + 1
            while left and (chunk := file.read(min(left, 1 << 16))):
                self.wfile.write(chunk)
                left -= len(chunk)

    def do_GET(self):
        path = urlsplit(self.path).path
        try:
            if path == "/":
                self.reply(200, PAGE, "text/html; charset=utf-8")
            elif path == "/health":
                self.reply(200, {"ok": True})
            elif path == "/api/tvs":
                self.reply(200, list(TVS))
            elif path.startswith("/media/"):
                self.send_media(path.removeprefix("/media/"))
            elif path.startswith("/live/"):
                self.send_live(path.removeprefix("/live/"))
            else:
                self.reply(404, {"error": "not found"})
        except (BrokenPipeError, ConnectionResetError):
            pass

    do_HEAD = do_GET

    def do_POST(self):
        url = urlsplit(self.path)
        try:
            length = int(self.headers.get("Content-Length") or 0)
            clean()
            if url.path == "/api/upload":
                self.reply(200, self.upload(parse_qs(url.query), length))
                return
            # Requiring JSON stops other websites from posting here via a browser
            if "application/json" not in self.headers.get("Content-Type", ""):
                raise Problem("Send JSON with Content-Type: application/json")
            if length > 100_000:
                raise Problem("Request too large")
            body = json.loads(self.rfile.read(length) or b"{}")
            if url.path == "/api/preview":
                card = io.BytesIO()
                if body.get("live"):
                    live_preview(body).save(card, "PNG")
                elif body.get("html"):
                    html_card(str(body["html"])[:100_000]).save(card, "PNG")
                else:
                    text_card(str(body.get("text", ""))[:3000]).save(card, "PNG")
                self.reply(200, card.getvalue(), "image/png")
            elif url.path == "/api/show":
                self.reply(200, show(body))
            elif url.path == "/api/stop":
                results = {}
                names = targets(body["tv"]) if body.get("tv") else []
                if body.get("live"):  # stop a live card: Home on the TVs that took it
                    stream = streams.get(str(body["live"]))
                    names = sorted(set(names) | (stream.tvs if stream else set()))
                    if not names and not stream:
                        raise Problem(f"Nothing live is running as '{body['live']}'")
                    if stream:
                        stop_live(stream)
                elif not names:
                    raise Problem("Send tv or live")
                for name in names:
                    roku(TVS[name], "keypress/Home", post=True)
                    results[name] = "stopped"
                live_leave(names)
                self.reply(200, results)
            else:
                self.reply(404, {"error": "not found"})
        except Problem as error:
            self.reply(400, {"error": str(error)})
        except Exception as error:  # report it instead of dropping the connection
            self.log_error("request failed: %r", error)
            self.reply(500, {"error": str(error)})

    def upload(self, query, length):
        if self.headers.get("X-Screen-Hub") != "1":
            raise Problem("Uploads need the header X-Screen-Hub: 1")
        if not 0 < length <= MAX_UPLOAD:
            raise Problem("Upload a file of up to 500 MB")
        kind = query.get("kind", [""])[0]
        names = targets(query.get("tv", [""])[0])
        seconds = max(5, min(int(query.get("seconds", ["60"])[0]), 3600))
        if kind not in ("image", "video"):
            raise Problem("kind must be image or video")
        source = new_file(".upload")
        try:
            with source.open("wb") as file:
                left = length
                while left:
                    chunk = self.rfile.read(min(left, 1 << 20))
                    if not chunk:
                        raise Problem("Upload was cut off")
                    file.write(chunk)
                    left -= len(chunk)
            if kind == "image":
                with Image.open(source) as image:
                    out = still_to_video(image, seconds)
            else:
                out = transcode(str(source), "file")
        finally:
            source.unlink(missing_ok=True)
        return play(names, public(out), f"Screen Hub {kind}")


if __name__ == "__main__":
    MEDIA.mkdir(parents=True, exist_ok=True)
    if LIVE_TOPICS and BUS.stop:
        for level in LEVELS[1:3]:  # draw the map of the stop now, so the first morning has it
            TILES.get(*world_px(*BUS.stop, level), level)
    if MQTT_HOST and (MQTT_IMAGE_TOPICS or LIVE_TOPICS):
        threading.Thread(target=mqtt_listen, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
