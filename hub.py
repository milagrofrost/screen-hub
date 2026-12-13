"""Screen Hub: send video, pictures and text to Roku TVs through Media Assistant."""

import base64
import io
import json
import os
import re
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
SIZE = (1280, 720)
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
           "-t", str(seconds), "-c:v", "libx264", "-preset", "veryfast",
           "-tune", "stillimage", "-pix_fmt", "yuv420p", "-c:a", "aac",
           "-shortest", "-movflags", "+faststart", str(out))
    png.unlink()
    return out


def wrap(draw, text, font, width):
    lines = []
    for paragraph in text.splitlines():
        line = ""
        for word in paragraph.split():
            trial = f"{line} {word}".strip()
            if line and draw.textlength(trial, font=font) > width:
                lines.append(line)
                line = word
            else:
                line = trial
        lines.append(line)
    return lines


def text_card(text):
    """Draw text as large as fits on a 720p card."""
    image = Image.new("RGB", SIZE, (18, 24, 38))
    draw = ImageDraw.Draw(image)
    width, height = SIZE[0] - 140, SIZE[1] - 100
    for size in range(150, 23, -6):
        font = ImageFont.load_default(size=size)
        block = "\n".join(wrap(draw, text, font, width))
        box = draw.multiline_textbbox((0, 0), block, font=font, align="center")
        if box[2] - box[0] <= width and box[3] - box[1] <= height:
            break
    else:
        raise Problem("That is too much text for one screen")
    draw.multiline_text((SIZE[0] / 2, SIZE[1] / 2), block, font=font,
                        fill="white", anchor="mm", align="center")
    return image


def fetch_image(url):
    with urllib.request.urlopen(check_url(url), timeout=60) as response:
        data = response.read(MAX_IMAGE + 1)
    if len(data) > MAX_IMAGE:
        raise Problem("That picture is over 30 MB")
    return Image.open(io.BytesIO(data))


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
                     "input": text, "response_format": "mp3"},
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


def play(names, url, title, announce_seconds=None):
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
    seconds = max(5, min(int(body.get("seconds") or 60), 3600))
    kinds = [k for k in ("text", "image", "video", "prompt", "say")
             if body.get(k)]
    if len(kinds) != 1:
        raise Problem("Send exactly one of: text, image, video, prompt, say")
    kind, value = kinds[0], str(body[kinds[0]])
    announce = None  # set for spoken messages, which get a volume boost
    if kind == "text":
        url = public(still_to_video(text_card(value[:1000]), seconds))
    elif kind == "say":
        repeat = max(1, min(int(body.get("repeat") or 3), 20))
        clip, announce = spoken_card(value[:600], repeat)
        url = public(clip)
    elif kind == "prompt":
        url = public(still_to_video(generate_image(value[:2000]), seconds))
    elif kind == "image":
        url = public(still_to_video(fetch_image(value), seconds))
    elif urlsplit(check_url(value)).path.lower().endswith((".mp4", ".m3u8")):
        url = value
    else:
        url = public(transcode(value, "http,https,tcp,tls,crypto"))
    return play(names, url, body.get("title") or f"Screen Hub {kind}", announce)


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
            if url.path == "/api/show":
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
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
