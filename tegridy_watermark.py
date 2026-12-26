"""Private admin watermark composer. Does not write to any forum topic."""
from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import re
from datetime import date, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw, ImageFont, ImageOps

log = logging.getLogger("tegridy-watermark")
ASSETS = Path(__file__).resolve().parent / "deploy-assets"
TEMPLATE = ASSETS / "tegridy-watermark.png"
AVATAR = ASSETS / "backup-avatar.jpg"
MAX_INPUT = 20 * 1024 * 1024
MAX_PIXELS = 16_000_000
MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
INSTRUCTIONS = (
    "Tegridy GB — Watermark\n\n"
    "Send one clean photo or image file in this private chat. "
    "The bot uses the Telegram sender and date automatically when available. "
    "If you are uploading on someone else's behalf, use this caption to specify the original attribution:\n"
    "@GMagic88 2026-12-24\n\n"
    "You will receive a new image file with one solid center seal and four faded corner seals. "
    "Original photos stay untouched. No group posts or deletions. "
    "Use an unwatermarked original for best results. /cancelwatermark cancels."
)


def parse_attribution(caption: str) -> tuple[str, str]:
    match = re.fullmatch(r"\s*(@[A-Za-z0-9_]{1,32})\s+(\d{4}-\d{2}-\d{2})\s*", caption or "")
    if not match:
        raise ValueError("Caption must contain @username YYYY-MM-DD (or send the photo again).")
    username, raw_date = match.groups()
    try:
        day = date.fromisoformat(raw_date)
    except ValueError:
        raise ValueError("Invalid calendar date. Use YYYY-MM-DD.") from None
    return username, f"{day.day:02d} {MONTHS[day.month - 1]} {day.year:04d}"


async def get_attribution(msg):
    caption = (msg.message or "").strip()
    if re.fullmatch(r"@[A-Za-z0-9_]{1,32}\s+\d{4}-\d{2}-\d{2}", caption):
        return parse_attribution(caption)
    if caption.startswith("@") and re.search(r"\d{4}-\d{2}-\d{2}", caption):
        raise ValueError("Invalid attribution. Use @username YYYY-MM-DD.")
    original = msg.forward
    if original:
        if not getattr(original, "sender_id", None):
            raise ValueError("The original sender is hidden. Provide @username YYYY-MM-DD in the caption.")
        author = await original.get_sender()
        when = original.date
    else:
        author = await msg.get_sender()
        when = msg.date
    username = getattr(author, "username", None)
    if not username or not when:
        raise ValueError("Original username/date unavailable. Provide @username YYYY-MM-DD in the caption.")
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    day = when.astimezone(ZoneInfo("America/Panama")).date()
    return parse_attribution(f"@{username} {day.isoformat()}")


def draw_field(stamp, value: str, x: float, y: float) -> None:
    draw = ImageDraw.Draw(stamp)
    size = int(stamp.width * .039)
    while size >= 10:
        font = ImageFont.load_default(size=size)
        if draw.textlength(value, font=font) <= stamp.width * .46:
            break
        size -= 1
    draw.text((stamp.width*x, stamp.height*y), value, font=font,
              fill=(255,255,255,255), anchor="mm")


def compose(raw: bytes, username: str, formatted_date: str) -> bytes:
    """Apply the approved static PNG, with real text and no generative edits."""
    if len(raw) > MAX_INPUT:
        raise ValueError("Image exceeds 20 MB.")
    with Image.open(io.BytesIO(raw)) as source:
        if source.format not in {"JPEG", "PNG", "WEBP"}:
            raise ValueError("Use a JPEG, PNG or WebP still image.")
        if source.width * source.height > MAX_PIXELS:
            raise ValueError("Image exceeds 16 megapixels.")
        if getattr(source, "is_animated", False):
            raise ValueError("Animated images are not supported.")
        canvas = ImageOps.exif_transpose(source).convert("RGBA")
    w, h = canvas.size
    if min(w,h) < 300:
        raise ValueError("Image must be at least 300 pixels on each side.")
    with Image.open(TEMPLATE) as asset:
        plain = asset.convert("RGBA")
    center = plain.copy()
    draw_field(center, username, .5, .520)
    draw_field(center, formatted_date, .5, .621)
    # Size relative to the shorter edge so landscape images remain usable.
    short = min(w,h)
    diameter = round(short * .33)
    corner_size = round(short * .18)
    margin = round(short * .012)
    small = plain.resize((corner_size,corner_size),Image.Resampling.LANCZOS)
    small.putalpha(small.getchannel("A").point(lambda a: round(a*.18)))
    for x,y in ((margin,margin),(w-margin-corner_size,margin),
                (margin,h-margin-corner_size),(w-margin-corner_size,h-margin-corner_size)):
        canvas.alpha_composite(small,(x,y))
    middle = center.resize((diameter,diameter),Image.Resampling.LANCZOS)
    canvas.alpha_composite(middle,((w-diameter)//2,(h-diameter)//2))
    out = io.BytesIO()
    canvas.save(out, format="PNG", compress_level=2)
    return out.getvalue()


async def send_watermarked(event, client):
    """Only called after the private admin menu has explicitly armed this action."""
    msg = event.message
    if not (msg.photo or (msg.document and getattr(msg.document, "mime_type", "") in
                          {"image/jpeg", "image/png", "image/webp"})):
        raise ValueError("Send a JPEG, PNG or WebP photo with the required caption.")
    username, formatted = await get_attribution(msg)
    if getattr(msg, "noforwards", False):
        raise ValueError("Protected content cannot be downloaded.")
    size = getattr(msg.file, "size", 0) or 0
    if size > MAX_INPUT:
        raise ValueError("Image exceeds 20 MB.")
    raw = await client.download_media(msg, file=bytes)
    if not raw:
        raise ValueError("Could not download the image.")
    result = await asyncio.to_thread(compose, raw, username, formatted)
    stream = io.BytesIO(result)
    stream.name = "tegridy-watermarked.png"
    await client.send_file(event.chat_id, stream, force_document=True,
                           caption="Watermarked image · original attribution preserved")


async def ensure_avatar(client, me, db):
    """One-time explicit branding rollout; never touch the dedicated user account."""
    from telethon.tl.functions.photos import UploadProfilePhotoRequest
    from tegridy_state import settings, set_setting

    if not getattr(me, "bot", False) or (me.username or "").lower() != "tegridybackup_bot":
        log.warning("Backup avatar skipped: unexpected bot identity")
        return
    digest = hashlib.sha256(AVATAR.read_bytes()).hexdigest()
    key = "branding_avatar_sha256"
    if settings(db,key,"") == digest:
        log.info("Tegridy GB profile photo already applied")
        return
    try:
        uploaded = await asyncio.wait_for(client.upload_file(str(AVATAR)), timeout=40)
        updated = await asyncio.wait_for(client(UploadProfilePhotoRequest(file=uploaded)), timeout=40)
        if not getattr(updated,"photo",None):
            raise RuntimeError("Telegram did not return an updated photo")
        set_setting(db,key,digest)
        log.info("Tegridy GB profile photo updated successfully")
    except Exception:
        log.exception("Tegridy GB profile photo update failed; retry on restart")
