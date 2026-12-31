#!/usr/bin/env python3
# From the repo root on macOS, install Pillow in an external venv and run:
# python3 -m venv /tmp/fuel-demo-env && /tmp/fuel-demo-env/bin/pip install Pillow
# /tmp/fuel-demo-env/bin/python scripts/make_demo.py
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT))
import fuel

FFMPEG = "/opt/homebrew/bin/ffmpeg"
SIZE = (1280, 720)
FPS = 30
START = 1.5
NOW = datetime(2026, 6, 8, 10, tzinfo=timezone.utc)
FONTS = Path("/System/Library/Fonts")
regular = ImageFont.truetype(str(FONTS / "Menlo.ttc"), 17)
bold = ImageFont.truetype(str(FONTS / "Menlo.ttc"), 17, index=1)
symbols = ImageFont.truetype(str(FONTS / "Apple Symbols.ttf"), 20)
cell = regular.getlength("M")
colors = {"0": "#dae3ee", "1": "#f3f6fb", "2": "#a5b3c5",
          "31": "#ff837f", "32": "#74deb0", "33": "#f4c775"}
ansi = re.compile(r"\x1b\[(\d+)m")


class DemoClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz)


def sample(label, left, **duration):
    return fuel.window(label, 100 - left, NOW + timedelta(**duration))


agents = [
    (1.02, dict(name="Claude Code", plan="Max", windows=[
        sample("session", 86, hours=3, minutes=12), sample("week (all models)", 64, days=4, hours=6)])),
    (2.58, dict(name="Codex", plan="plus", windows=[
        sample("session", 42, hours=2, minutes=18), sample("week", 78, days=5, hours=3)])),
    (4.08, dict(name="Antigravity", windows=[
        sample("session", 18, minutes=47), sample("week", 36, days=2, hours=8)])),
    (5.82, dict(name="Grok", plan="Pro", windows=[sample("month", 72, days=12, hours=4)])),
]


def chrome():
    image = Image.new("RGB", SIZE)
    d = ImageDraw.Draw(image)
    for y in range(720):
        t = y / 719
        d.line((0, y, 1280, y), fill=(int(37-17*t), int(53-24*t), int(69-28*t)))
    d.rounded_rectangle((27, 44, 1253, 695), 20, fill="#15212c")
    d.rounded_rectangle((26, 34, 1254, 683), 18, fill="#202934", outline="#485564")
    d.rectangle((27, 83, 1253, 661), fill="#111820")
    d.rounded_rectangle((27, 641, 1253, 682), 17, fill="#111820")
    d.line((27, 82, 1253, 82), fill="#35404e")
    for x, color in zip((57, 80, 103), ("#fc817a", "#f5ca71", "#79cf99")):
        d.ellipse((x-6, 52, x+6, 64), fill=color)
    d.text((640, 58), "fuel", font=regular, anchor="mm", fill="#bec9d5")
    return image


def line(draw, y, value):
    x = 62
    style = "0"
    for i, part in enumerate(ansi.split(value)):
        if i % 2:
            style = part
            continue
        for run in re.findall("[" + fuel.SPINNER + "]|[^" + fuel.SPINNER + "]+", part):
            font = symbols if run[0] in fuel.SPINNER else bold if style == "1" else regular
            draw.text((round(x), y), run, font=font, anchor="ls", fill=colors[style])
            x += len(run) * cell
    if x > 1225 or y > 659:
        raise ValueError("Terminal content exceeds padding")


def frame(base, seconds):
    image = base.copy()
    draw = ImageDraw.Draw(image)
    typed = sum(seconds >= tick for tick in (.45, .64, .81, .98))
    line(draw, 132, "\x1b[32m$\x1b[0m " + "fuel"[:typed])
    if seconds < START:
        x = round(62 + (2 + typed) * cell)
        draw.rectangle((x, 119, x + 2, 134), fill=colors["0"])
        return image

    tick = int((seconds - START + 1e-8) / fuel.FRAME_SECS) * fuel.FRAME_SECS
    y = 181
    for arrival, result in agents:
        if tick + 1e-8 < arrival:
            spin = fuel.SPINNER[int(tick * 12) % len(fuel.SPINNER)]
            block = f"\x1b[1m{result['name']}\x1b[0m  \x1b[2m{spin} checking... {int(tick)}s\x1b[0m"
        else:
            progress = min(1, max(0, (tick - arrival) / fuel.FILL_SECS))
            block = fuel.render_agent(result, True, 1 - (1 - progress)**3)
        for row in block.splitlines():
            line(draw, y, row)
            y += 33
        y += 33
    return image


def main():
    for font, chars in ((regular, "█░"), (symbols, fuel.SPINNER)):
        masks = [bytes(font.getmask(c)) for c in chars + "\uffff"]
        if not all(any(m) for m in masks[:-1]) or len(set(masks)) != len(masks):
            raise RuntimeError("Missing bar or spinner glyph")
    os.environ["TZ"] = "UTC"
    time.tzset()
    fuel.datetime = DemoClock
    assets = ROOT / "assets"
    assets.mkdir(exist_ok=True)
    mp4 = assets / "demo.mp4"
    common = [FFMPEG, "-v", "error", "-y"]
    base = chrome()
    with subprocess.Popen(common + ["-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "1280x720",
                          "-r", str(FPS), "-i", "-", "-an", "-c:v", "libx264", "-crf", "16",
                          "-pix_fmt", "yuv420p", "-movflags", "+faststart", mp4],
                          stdin=subprocess.PIPE) as encoder:
        for n in range(300):
            encoder.stdin.write(frame(base, n / FPS).tobytes())
        encoder.stdin.close()
        if encoder.wait():
            raise RuntimeError("Video encoding failed")
    filters = ("fps=15,scale=800:-1:flags=lanczos,split[a][b];"
               "[a]palettegen[p];[b][p]paletteuse=dither=bayer")
    subprocess.run(common + ["-i", mp4, "-vf", filters, "-loop", "0", assets / "demo.gif"], check=True)


if __name__ == "__main__":
    main()
