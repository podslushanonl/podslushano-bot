"""Editorial batch delivery for explicitly configured Telegram channels.
No payment changes, separate bot, new server or public storage of editorial copy.
"""
from __future__ import annotations
import asyncio
import base64
import binascii
import hashlib
import io
import json
import logging
import os
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit
from types import SimpleNamespace
from aiohttp import ClientSession, ClientTimeout, FormData

from aiogram import F, Router
from aiogram.exceptions import TelegramRetryAfter, TelegramBadRequest
from sqlalchemy import select
from database.db import get_session
from database.models import Meta
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, Message, LinkPreviewOptions
import config
from utils.deals_bridge import wp_call
from utils.site_api import _meta_set

log = logging.getLogger(__name__)
router = Router(name="deals_editorial")
_lock = asyncio.Lock()
MAX_BYTES = 950000
MAX_POSTS = 15

async def authorized_channels():
    """Allow the private bridge target and one explicitly configured public channel."""
    settings = await wp_call("bridge-secret")
    candidates = [str((settings or {}).get("chat", "")),
                  os.getenv("EDITORIAL_PUBLIC_CHANNEL_ID", "").strip()]
    return {cid for cid in candidates if re.fullmatch(r"-100\d{7,15}", cid)}

def receipt_prefix(channel_id=None):
    # Retain legacy private receipts and isolate public deduplication/edits/pins.
    public = os.getenv("EDITORIAL_PUBLIC_CHANNEL_ID", "").strip()
    if public and str(channel_id) == public:
        return f"channel_editorial:{public}:"
    return "deals_editorial:"

def parse_batch(raw):
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_BYTES:
        raise ValueError("invalid batch length")
    obj = json.loads(raw)
    if not isinstance(obj, dict) or not re.fullmatch(r"-100\d{7,15}", str(obj.get("channel_id", ""))):
        raise ValueError("invalid channel")
    posts = obj.get("posts")
    if not isinstance(posts, list) or not 1 <= len(posts) <= MAX_POSTS:
        raise ValueError("invalid post count")
    ids = set()
    for p in posts:
        if not isinstance(p, dict) or not re.fullmatch(r"[a-z0-9_-]{3,64}", str(p.get("id", ""))) or p["id"] in ids:
            raise ValueError("invalid post id")
        ids.add(p["id"])
        if not isinstance(p.get("html"), str) or not 1 <= len(p["html"]) <= 3800:
            raise ValueError("invalid text")
        if "rich_html" in p:
            if (not isinstance(p["rich_html"], str) or not 1 <= len(p["rich_html"]) <= 16000
                    or "photo_url" in p):
                raise ValueError("invalid rich text")
        media = p.get("rich_media")
        if media is not None:
            if not p.get("rich_html") or not isinstance(media, list) or not 1 <= len(media) <= 10:
                raise ValueError("invalid rich media")
            seen_media = set()
            for item in media:
                if (not isinstance(item, dict)
                        or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", str(item.get("id", "")))
                        or item["id"] in seen_media
                        or item.get("mime_type") not in {"image/jpeg", "image/png", "image/webp"}
                        or not isinstance(item.get("base64"), str)):
                    raise ValueError("invalid rich media item")
                seen_media.add(item["id"])
                try:
                    data = base64.b64decode(item["base64"], validate=True)
                except (ValueError, binascii.Error):
                    raise ValueError("invalid rich media bytes") from None
                if not 1 <= len(data) <= 500000:
                    raise ValueError("invalid rich media length")
                if "tg://photo?id=" + item["id"] not in p["rich_html"]:
                    raise ValueError("unreferenced rich media")
        if not isinstance(p.get("buttons"), list) or not 1 <= len(p["buttons"]) <= 4:
            raise ValueError("invalid buttons")
        for button in p["buttons"]:
            if not isinstance(button, dict) or not isinstance(button.get("label"), str) or not 1 <= len(button["label"]) <= 60:
                raise ValueError("invalid label")
            url = button.get("url")
            if not isinstance(url, str) or len(url)>1500:
                raise ValueError("invalid URL")
            u = urlsplit(url)
            if u.scheme != "https" or not u.hostname or u.username or u.password:
                raise ValueError("invalid URL")
        photo = p.get("photo_url")
        if photo is not None:
            if not isinstance(photo, str) or len(photo) > 2000 or len(p["html"]) > 1000:
                raise ValueError("invalid photo post")
            u = urlsplit(photo)
            if u.scheme != "https" or not u.hostname or u.username or u.password or u.port not in (None, 443):
                raise ValueError("invalid photo URL")
        until = datetime.fromisoformat(p["publish_before"])
        if until.tzinfo is None:
            raise ValueError("timezone required")
    return obj

async def release_claim(pid, channel_id=None):
    async with get_session() as session:
        row = await session.get(Meta, receipt_prefix(channel_id) + pid)
        if row and (row.value == "claimed" or row.value.startswith("claimed:")):
            await session.delete(row)
            await session.commit()

def post_digest(post):
    return hashlib.sha256(json.dumps(post, ensure_ascii=False, sort_keys=True,
        separators=(",", ":")).encode()).hexdigest()

def receipt(pid, value):
    parts = (value or "").split(":")
    if parts[0] == "sent" and len(parts) == 3:
        return {"id": pid, "state": "sent", "message_id": int(parts[1])}
    return {"id": pid, "state": "delivery_unknown"}

async def read_receipts(prefix, channel_id=None):
    namespace = receipt_prefix(channel_id)
    async with get_session() as session:
        rows = (await session.scalars(select(Meta).where(
            Meta.key.startswith(namespace + prefix)).limit(100))).all()
        return [receipt(row.key.removeprefix(namespace), row.value) for row in rows]

async def verify_existing_posts(posts, channel_id=None):
    # Reject changed content under an existing id before sending any part of a batch.
    async with get_session() as session:
        for post in posts:
            row = await session.get(Meta, receipt_prefix(channel_id) + post["id"])
            if row and ":" in row.value and row.value.rsplit(":", 1)[-1] != post_digest(post):
                raise ValueError("post id already belongs to different content")

async def record_sent(pid, digest, message_id, channel_id=None):
    async with get_session() as session:
        row = await session.get(Meta, receipt_prefix(channel_id) + pid)
        if row is None:
            raise RuntimeError("publication claim missing")
        # Under 100 characters, compatible with the existing Meta value column.
        row.value = f"sent:{message_id}:{digest}"
        await session.commit()

async def deliver(bot, cid, post, silent):
    markup = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=x["label"], url=x["url"])] for x in post["buttons"]
    ])
    for attempt in range(3):
        try:
            if post.get("rich_html"):
                # Rich messages retain long explainers and native tables in one
                # publication. Use the API directly for older installed SDKs.
                rich_message = {"html": post["rich_html"]}
                payload = {"chat_id": int(cid), "rich_message": rich_message,
                           "reply_markup": markup.model_dump(exclude_none=True),
                           "disable_notification": silent}
                request_data = {"json": payload}
                if post.get("rich_media"):
                    rich_message["media"] = [
                        {"id": item["id"], "media": {"type": "photo", "media": "attach://" + item["id"]}}
                        for item in post["rich_media"]
                    ]
                    form = FormData()
                    for name, value in payload.items():
                        form.add_field(name, json.dumps(value, ensure_ascii=False))
                    for item in post["rich_media"]:
                        suffix = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}[item["mime_type"]]
                        form.add_field(item["id"], base64.b64decode(item["base64"], validate=True),
                                       filename=item["id"] + suffix, content_type=item["mime_type"])
                    request_data = {"data": form}
                async with ClientSession(timeout=ClientTimeout(total=90)) as session:
                    async with session.post("https://api.telegram.org/bot" + bot.token + "/sendRichMessage",
                                            **request_data) as response:
                        result = await response.json()
                if not result.get("ok"):
                    if result.get("error_code") == 429:
                        delay = result.get("parameters", {}).get("retry_after", 60)
                        if attempt < 2 and delay <= 30:
                            await asyncio.sleep(delay + 1)
                            continue
                    # A definitive API rejection can release the publication
                    # claim; timeouts keep it for manual receipt reconciliation.
                    raise TelegramBadRequest(method=None, message=str(result.get("description", "rich message rejected")))
                sent = result.get("result", {})
                if not isinstance(sent.get("message_id"), int) or not sent.get("rich_message"):
                    raise RuntimeError("rich message acknowledgement missing")
                return SimpleNamespace(message_id=sent["message_id"])
            if post.get("photo_url"):
                return await bot.send_photo(int(cid), photo=post["photo_url"],
                    caption=post["html"], parse_mode="HTML", reply_markup=markup,
                    disable_notification=silent)
            return await bot.send_message(int(cid), post["html"], parse_mode="HTML",
                reply_markup=markup, link_preview_options=LinkPreviewOptions(is_disabled=True),
                disable_notification=silent)
        except TelegramRetryAfter as exc:
            if attempt == 2 or exc.retry_after > 30:
                raise
            await asyncio.sleep(exc.retry_after + 1)
            if datetime.fromisoformat(post["publish_before"]) <= datetime.now(timezone.utc):
                raise

async def publish_batch(bot, batch):
    # Allow only the private bridge channel and the configured public channel.
    async with _lock:
        cid = str(batch["channel_id"])
        if cid not in await authorized_channels():
            raise ValueError("channel configuration mismatch")
        await verify_existing_posts(batch["posts"], cid)
        chat = await bot.get_chat(int(cid))
        me = await bot.get_chat_member(int(cid), bot.id)
        if chat.type != "channel" or getattr(me, "can_post_messages", False) is not True:
            raise ValueError("channel posting permission missing")
        stats = {"sent": 0, "skipped": 0, "failed": 0}
        for post in batch["posts"]:
            pid = post["id"]
            if datetime.fromisoformat(post["publish_before"]) <= datetime.now(timezone.utc):
                stats["skipped"] += 1
                log.info("deals editorial skipped expired %s", pid)
                continue
            # Claim first, to avoid duplicate public posts on restart or network timeout.
            digest = post_digest(post)
            if not await _meta_set(receipt_prefix(cid) + pid, "claimed:" + digest):
                stats["skipped"] += 1
                continue
            try:
                msg = await deliver(bot, cid, post, bool(batch.get("silent", True)))
                await record_sent(pid, digest, msg.message_id, cid)
                stats["sent"] += 1
                log.info("deals editorial published %s message_id=%s", pid, msg.message_id)
            except (TelegramRetryAfter, TelegramBadRequest) as e:
                await release_claim(pid, cid)
                stats["failed"] += 1
                log.warning("deals editorial rejected %s (%s)", pid, type(e).__name__)
            except Exception as e:
                stats["failed"] += 1
                # Do not retry an ambiguous delivery. An administrator may review logs.
                log.warning("deals editorial delivery failed %s (%s)", pid, type(e).__name__)
            await asyncio.sleep(0.5)
        return stats

async def publish_startup_batch(bot):
    raw = os.getenv("DEALS_EDITORIAL_BATCH", "")
    if not raw:
        return
    try:
        batch = parse_batch(raw)
        # No effect on startup or payment processing. Only retry target preflight.
        for attempt in range(3):
            try:
                stats = await publish_batch(bot, batch)
                log.info("deals editorial batch result sent=%d skipped=%d failed=%d",
                         stats["sent"], stats["skipped"], stats["failed"])
                return
            except Exception as exc:
                log.warning("deals editorial preflight failed (%s)", type(exc).__name__)
                if attempt < 2:
                    await asyncio.sleep(15)
    except Exception as exc:
        log.warning("deals editorial batch rejected (%s)", type(exc).__name__)

@router.message(F.chat.type == "private", F.document, F.caption == "/deals_publish")
async def admin_upload(message: Message):
    # Existing configured admin IDs only; caption is an explicit publication action.
    if not message.from_user or message.from_user.id not in config.ADMIN_IDS:
        return
    if not message.document or (message.document.file_size or 0) > MAX_BYTES:
        await message.answer("Файл слишком большой.", parse_mode=None)
        return
    try:
        dest = io.BytesIO()
        await message.bot.download(message.document, destination=dest)
        batch = parse_batch(dest.getvalue().decode("utf-8"))
        stats = await publish_batch(message.bot, batch)
        await message.answer(
            f"Выгодно в NL: опубликовано {stats['sent']}; пропущено {stats['skipped']}; ошибок {stats['failed']}.",
            parse_mode=None)
    except Exception:
        await message.answer("Пакет не опубликован: проверьте формат и права канала.", parse_mode=None)

