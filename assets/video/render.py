"""Render the demo video, its poster and its thumbnail, or single frames, from index.html.

    uv run --no-project --with playwright --with imageio-ffmpeg python assets/video/render.py
    ... render.py --stills                        # only the poster and the thumbnail
    ... render.py --at 12.5 40 --out frames/      # single frames, to check a change

It needs Google Chrome. The page has no clock of its own: seek(t) draws the moment t, so the
video is the same on every computer. Frames that do not change are drawn once.
"""

from __future__ import annotations

import argparse
import asyncio
import shutil
import subprocess
import tempfile
from pathlib import Path

import imageio_ffmpeg
from playwright.async_api import Browser, Page, async_playwright

HERE = Path(__file__).resolve().parent
SITE = HERE.parents[1] / "site"
FPS = 30
WORKERS = 6
POSTER_AT = 2.5
THUMBNAIL_AT = 18
THUMBNAIL = """text => document.body.insertAdjacentHTML("beforeend",
  `<div style="position:absolute;inset:0;background:rgba(0,0,0,.45)"></div>
   <svg style="position:absolute;left:848px;top:408px" width="224" height="224" viewBox="0 0 100 100">
     <circle cx="50" cy="50" r="50" fill="#ebebeb"/><path d="M36 26v48l42-24z" fill="#0a0a0c"/></svg>
   <div style="position:absolute;right:120px;bottom:30px;padding:16px 32px;border-radius:99px;
     background:#ebebeb;color:#0a0a0c;font-size:38px;font-weight:700">${text}</div>`)"""


async def open_page(browser: Browser) -> Page:
    page = await browser.new_page(viewport={"width": 1920, "height": 1080})
    await page.goto((HERE / "index.html").as_uri())
    await page.evaluate("ready")
    return page


async def draw(page: Page, t: float, path: Path) -> None:
    await page.evaluate("t => seek(t)", t)
    await page.screenshot(path=path, type="png")


async def render(args: argparse.Namespace) -> None:
    async with async_playwright() as p:
        browser = await p.chromium.launch(channel="chrome")
        first = await open_page(browser)
        if args.at:
            out = Path(args.out or ".")
            out.mkdir(parents=True, exist_ok=True)
            for t in args.at:
                await draw(first, t, out / f"at-{t:06.2f}.png")
            await browser.close()
            return
        seconds = await first.evaluate("duration")
        if args.stills:
            await stills(first, seconds)
            await browser.close()
            return
        total = round(seconds * FPS)
        # What a frame looks like is fully described by its state, so equal states are one image.
        states = await first.evaluate(
            "([n, fps]) => Array.from({length: n}, (_, i) => seek(i / fps))", [total, FPS]
        )
        with tempfile.TemporaryDirectory() as tmp:
            frames = Path(tmp)
            unique = {}
            for i, state in enumerate(states):
                unique.setdefault(state, i)
            queue = sorted(unique.values())
            pages = [first, *[await open_page(browser) for _ in range(WORKERS - 1)]]

            async def work(page: Page, mine: list[int]) -> None:
                for i in mine:
                    await draw(page, i / FPS, frames / f"u{i}.png")

            await asyncio.gather(
                *[work(page, queue[n :: len(pages)]) for n, page in enumerate(pages)]
            )
            for i, state in enumerate(states):
                (frames / f"f{i:05}.png").symlink_to(frames / f"u{unique[state]}.png")
            print(f"{total} frames, {len(queue)} drawn")
            encode(frames, Path(args.out or SITE / "demo.mp4"))
            if not args.out:
                await stills(first, seconds)
        await browser.close()


async def stills(page: Page, seconds: float) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        image = Path(tmp) / "still.png"
        await draw(page, POSTER_AT, image)
        ffmpeg("-i", str(image), "-vf", "scale=1280:-1", "-q:v", "3", str(SITE / "demo-poster.jpg"))
        minutes, rest = divmod(round(seconds), 60)
        await page.evaluate(THUMBNAIL, f"Watch the demo · {minutes}:{rest:02}")
        await draw(page, THUMBNAIL_AT, image)
        thumbnail = HERE.parent / "demo-thumbnail.jpg"
        ffmpeg("-i", str(image), "-vf", "scale=1280:-1", "-q:v", "3", str(thumbnail))


def ffmpeg(*args: str) -> None:
    subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error", "-y", *args], check=True)


def encode(frames: Path, out: Path) -> None:
    part = frames / "out.mp4"
    ffmpeg(
        *("-framerate", str(FPS), "-i", str(frames / "f%05d.png")),
        *("-c:v", "libx264", "-preset", "slow", "-crf", "20", "-tune", "animation"),
        # Tag the colours, or players guess and the blues shift.
        *("-vf", "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p"),
        *("-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709"),
        *("-movflags", "+faststart", str(part)),
    )
    shutil.copyfile(part, out)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--at", type=float, nargs="+", metavar="SECONDS")
    parser.add_argument("--stills", action="store_true", help="Only the poster and the thumbnail")
    parser.add_argument("--out", help="A video file, or a folder with --at. Default: site/")
    asyncio.run(render(parser.parse_args()))
