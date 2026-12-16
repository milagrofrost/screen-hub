"""Screen Hub: send video, pictures and text to Roku TVs through Media Assistant."""

import base64
import io
import json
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from PIL import Image, ImageDraw, ImageFont, ImageOps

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
        if time.time() - path.stat().st_mtime > 6 * 3600:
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
    """Keep the latest message of each topic in MQTT_IMAGE_TOPICS (retained ones arrive at once).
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
                subs = struct.pack(">H", 1) + b"".join(enc(topic) + b"\x00" for topic in MQTT_IMAGE_TOPICS)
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
                            snapshots[topic] = body[at + (2 if (first >> 1) & 3 else 0):]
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
    for size in range(64, 17, -4):
        image = render_html(HTML_PAGE.replace("__SIZE__", str(size)).replace("__BODY__", body))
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
    kinds = [k for k in ("text", "html", "image", "video", "prompt", "say")
             if body.get(k)]
    if len(kinds) != 1:
        raise Problem("Send exactly one of: text, image, video, prompt, say")
    kind, value = kinds[0], str(body[kinds[0]])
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

    def send_media(self, name):
        path = MEDIA / name
        if not re.fullmatch(r"[0-9a-f]{32}\.mp4", name) or not path.is_file():
            return self.reply(404, {"error": "not found"})
        size = path.stat().st_size
        start, end, code = 0, size - 1, 200
        match = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
        if match:
            start, code = int(match[1]), 206
            if match[2]:
                end = min(int(match[2]), end)
            if start > end:
                return self.reply(416, {"error": "bad range"})
        self.send_response(code)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if self.command == "HEAD":
            return
        with path.open("rb") as file:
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
                if body.get("html"):
                    html_card(str(body["html"])[:100_000]).save(card, "PNG")
                else:
                    text_card(str(body.get("text", ""))[:3000]).save(card, "PNG")
                self.reply(200, card.getvalue(), "image/png")
            elif url.path == "/api/show":
                self.reply(200, show(body))
            elif url.path == "/api/stop":
                results = {}
                for name in targets(body.get("tv", "")):
                    roku(TVS[name], "keypress/Home", post=True)
                    results[name] = "stopped"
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
    if MQTT_HOST and MQTT_IMAGE_TOPICS:
        threading.Thread(target=mqtt_listen, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
