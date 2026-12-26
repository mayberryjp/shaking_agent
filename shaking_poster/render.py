import io
import json
import logging
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from PIL import Image, ImageChops, ImageDraw, ImageFont
from playwright.sync_api import sync_playwright

from .report import LABELS, event_url, verify_snapshot

log = logging.getLogger("shaking_poster")


def _font(size: int) -> ImageFont.FreeTypeFont:
    for path in (
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "C:\\Windows\\Fonts\\meiryo.ttc",
        "C:\\Windows\\Fonts\\arial.ttf",
    ):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    raise RuntimeError("A Unicode font is required (install Noto Sans CJK)")


def _fit(draw: ImageDraw.ImageDraw, text: object, font: ImageFont.FreeTypeFont, width: int) -> str:
    text = " ".join(str(text).split())
    while text and draw.textlength(text, font=font) > width:
        text = text[:-1]
    return text


def create_gif(frames: list[Image.Image], event: dict[str, Any], observed: dict[str, int]) -> bytes:
    regular, small, title = _font(16), _font(14), _font(22)
    result = []
    ordered = sorted(observed.items(), key=lambda entry: (-entry[1], entry[0]))
    for image in frames:
        canvas = Image.new("RGB", (1100, 700), "#f5f3ed")
        image.thumbnail((620, 550), Image.Resampling.LANCZOS)
        canvas.paste(image, (10, 90))
        draw = ImageDraw.Draw(canvas)
        draw.text((20, 15), "YURE  |  JAPAN EARTHQUAKE", font=title, fill="#23362f")
        draw.text((640, 55), "EARTHQUAKE SUMMARY", font=title, fill="#23362f")
        location = event.get("location_ja") or event.get("location") or "Unknown location"
        draw.text((640, 92), _fit(draw, location, regular, 440), font=regular, fill="#23362f")
        date = datetime.fromisoformat(event["occurred_at"].replace("Z", "+00:00")).astimezone(
            ZoneInfo("Asia/Tokyo")
        )
        draw.text((640, 116), date.strftime("%Y-%m-%d %H:%M JST"), font=regular, fill="#23362f")
        magnitude = event.get("magnitude")
        maximum = LABELS.get(max(observed.values(), default=0), "unknown")
        draw.text(
            (640, 140),
            f"M {magnitude if magnitude is not None else 'unknown'}  |  Maximum JMA {maximum}",
            font=regular,
            fill="#23362f",
        )
        draw.text(
            (640, 173), f"AFFECTED PREFECTURES ({len(ordered)})", font=regular, fill="#23362f"
        )
        for index, (name, intensity) in enumerate(ordered):
            x = 640 + (index // 24) * 220
            y = 201 + (index % 24) * 19
            draw.text((x, y), f"{name}: {LABELS[intensity]}", font=small, fill="#23362f")
        draw.text(
            (20, 672),
            "JMA intensity 5 and 6 are approximate; lower/upper levels unavailable.",
            font=small,
            fill="#4a5b53",
        )
        result.append(canvas.quantize(colors=128, method=Image.Quantize.MEDIANCUT))
    if not result:
        raise ValueError("No map frames were captured")
    output = io.BytesIO()
    result[0].save(
        output,
        format="GIF",
        save_all=True,
        append_images=result[1:],
        duration=150,
        loop=0,
        optimize=True,
        disposal=2,
    )
    data = output.getvalue()
    if len(data) > 15_000_000:
        raise ValueError("GIF exceeds X's 15 MB limit")
    return data


def render(
    base: str, eid: str, report: dict[str, Any]
) -> tuple[bytes, dict[str, Any], dict[str, int]]:
    url = event_url(base, eid)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page(
                viewport={"width": 1500, "height": 1000},
                device_scale_factor=1,
                reduced_motion="no-preference",
            )
            response = page.goto(url, wait_until="domcontentloaded", timeout=30000)
            if response is None or not response.ok:
                raise ValueError(
                    f"Yure event page returned {response.status if response else 'no response'}"
                )
            stage = page.locator(".map-stage")
            stage.wait_for(state="visible", timeout=30000)
            log.info("capture_waiting_for_verified_map event_id=%s", eid)
            page.wait_for_function(
                """eid => {
                    const map = document.querySelector('.map-stage');
                    return map && map.dataset.eventId === eid && map.dataset.eventSnapshot &&
                        map.classList.contains('is-previewing') &&
                        !map.classList.contains('motion-off') &&
                        map.querySelectorAll('path.prefecture').length >= 47 &&
                        !map.querySelector('.map-error');
                }""",
                arg=eid,
                timeout=30000,
            )
            raw = stage.get_attribute("data-event-snapshot")
            if raw is None:
                raise ValueError("Yure event snapshot is missing")
            snapshot = json.loads(raw)
            event, observed = verify_snapshot(snapshot, report, eid)
            if stage.locator("path.prefecture.shaking").count() != len(observed):
                raise ValueError("Yure map does not show the snapshot's observed prefectures")
            log.info("capture_verified_map event_id=%s prefectures=%d", eid, len(observed))
            frames = []
            for _ in range(24):
                if (
                    stage.get_attribute("data-event-id") != eid
                    or stage.get_attribute("data-event-snapshot") != raw
                ):
                    raise ValueError("Yure event changed during capture")
                png = stage.screenshot(animations="allow", timeout=30000)
                frames.append(Image.open(io.BytesIO(png)).convert("RGB"))
                time.sleep(0.15)
            if (
                stage.get_attribute("data-event-id") != eid
                or stage.get_attribute("data-event-snapshot") != raw
            ):
                raise ValueError("Yure event changed during capture")
            if not any(ImageChops.difference(frames[0], frame).getbbox() for frame in frames[1:]):
                raise ValueError("Yure map did not animate during capture")
            return create_gif(frames, event, observed), event, observed
        finally:
            browser.close()
