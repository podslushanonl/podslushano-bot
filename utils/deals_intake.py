"""Signed intake for the existing editorial publisher; no bot-token export.

Only the public verification key is installed on Railway. Signing authority is
limited to editorial delivery to explicitly configured channels.
It expires at the configured pilot boundary. Payment routes are not involved.
"""
import asyncio
import hashlib
import html
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from aiohttp import web
from aiohttp import ClientSession, ClientTimeout
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from utils.deals_editorial import (
    MAX_BYTES, parse_batch, publish_batch, read_receipts, verify_existing_posts,
    _lock as PUBLISH_LOCK, authorized_channels,
)

log = logging.getLogger(__name__)
TZ = ZoneInfo("Europe/Amsterdam")
BASE = "/api/deals/editorial"
TASKS = web.AppKey("deals_editorial_tasks", set)


def signing_message(timestamp, method, path, body):
    return f"v1\n{timestamp}\n{method}\n{path}\n{hashlib.sha256(body).hexdigest()}".encode()


def authorize(request, body):
    key = os.getenv("DEALS_EDITORIAL_PUBLIC_KEY", "")
    until = os.getenv("DEALS_EDITORIAL_ACTIVE_UNTIL", "")
    try:
        expiry = datetime.fromisoformat(until)
        if expiry.tzinfo is None or expiry <= datetime.now(timezone.utc):
            raise ValueError()
        stamp = request.headers.get("X-Editorial-Timestamp", "")
        signature = request.headers.get("X-Editorial-Signature", "")
        if not re.fullmatch(r"\d{10}", stamp) or abs(time.time() - int(stamp)) > 300:
            raise ValueError()
        if not re.fullmatch(r"[a-f0-9]{128}", signature):
            raise ValueError()
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(key)).verify(
            bytes.fromhex(signature), signing_message(stamp, request.method, request.path, body))
    except (ValueError, TypeError, InvalidSignature):
        raise web.HTTPUnauthorized()


def validate_current(batch):
    now = datetime.now(TZ)
    checked = datetime.fromisoformat(batch.get("checked_at", ""))
    if checked.tzinfo is None or not -60 <= now.timestamp() - checked.timestamp() <= 3600:
        raise ValueError("research must be checked within the last hour")
    if len(batch["posts"]) > 6:
        raise ValueError("maximum six posts per release")
    day = now.date().isoformat()
    for post in batch["posts"]:
        if not post["id"].startswith(day + "-"):
            raise ValueError("only current Amsterdam date accepted")
        end = datetime.fromisoformat(post["publish_before"])
        if end <= now or end.astimezone(TZ).date() != now.date():
            raise ValueError("post expiry must be later on the current Amsterdam date")
    if not isinstance(batch.get("silent", True), bool):
        raise ValueError("silent must be boolean")


async def target_status(bot, batch=None):
    # Same allowlist and Telegram permissions as the document publisher.
    from utils.deals_bridge import wp_call
    settings = await wp_call("bridge-secret")
    cid = str((settings or {}).get("chat", ""))
    if batch is not None:
        cid = str(batch.get("channel_id", ""))
    if cid not in await authorized_channels():
        raise ValueError("configured channel unavailable")
    chat = await bot.get_chat(int(cid))
    member = await bot.get_chat_member(int(cid), bot.id)
    if chat.type != "channel" or getattr(member, "can_post_messages", False) is not True:
        raise ValueError("channel posting permission missing")
    pinned = getattr(chat, "pinned_message", None)
    return {"can_post": True, "photo_supported": True, "chat_id": cid,
            "feedback_supported": True,
            "pinned_message_id": getattr(pinned, "message_id", None)}


async def status(request):
    authorize(request, b"")
    try:
        selected = request.query.get("channel_id")
        target = await target_status(request.app["bot"],
            {"channel_id": selected} if selected is not None else None)
    except Exception:
        return web.json_response({"ok": False, "error": "target preflight unavailable"}, status=503)
    day = datetime.now(TZ).date().isoformat()
    return web.json_response({"ok": True, **target, "date": day,
        "recent": await read_receipts(day + "-", target["chat_id"])})


async def ingest(request):
    if request.content_length and request.content_length > MAX_BYTES:
        raise web.HTTPRequestEntityTooLarge(max_size=MAX_BYTES, actual_size=request.content_length)
    body = bytearray()
    async for chunk in request.content.iter_chunked(4096):
        body.extend(chunk)
        if len(body) > MAX_BYTES:
            raise web.HTTPRequestEntityTooLarge(max_size=MAX_BYTES, actual_size=len(body))
    body = bytes(body)
    authorize(request, body)
    try:
        batch = parse_batch(body.decode("utf-8"))
        validate_current(batch)
        if not isinstance(batch.get("dry_run", False), bool):
            raise ValueError("dry_run must be boolean")
        await verify_existing_posts(batch["posts"], batch["channel_id"])
    except (ValueError, TypeError, KeyError, UnicodeError):
        return web.json_response({"ok": False, "error": "invalid or conflicting batch"}, status=400)
    try:
        await target_status(request.app["bot"], batch)
    except Exception:
        return web.json_response({"ok": False, "error": "target preflight unavailable"}, status=503)
    if batch.get("dry_run") is True:
        return web.json_response({"ok": True, "state": "validated_not_sent", "count": len(batch["posts"])})
    # Keep delivery alive if the HTTP client disconnects. Receipts distinguish an
    # acknowledged Telegram send from an ambiguous network result on retries.
    task = asyncio.create_task(publish_batch(request.app["bot"], batch))
    request.app[TASKS].add(task)
    task.add_done_callback(request.app[TASKS].discard)
    try:
        result = await asyncio.shield(task)
    except Exception:
        log.warning("deals intake: batch incomplete; inspect receipts before retry")
        return web.json_response({"ok": False, "state": "review_receipts"}, status=503)
    ids = {post["id"] for post in batch["posts"]}
    receipts = [r for r in await read_receipts(datetime.now(TZ).date().isoformat() + "-", batch["channel_id"]) if r["id"] in ids]
    complete = len(receipts) == len(ids) and all(r["state"] == "sent" for r in receipts)
    return web.json_response({"ok": complete, **result, "receipts": receipts}, status=200 if complete else 207)


async def cleanup(app):
    pending = list(app[TASKS])
    if pending:
        await asyncio.wait(pending, timeout=5)


async def edit_buttons(request):
    # Only URL keyboards of posts with an acknowledged send receipt may change.
    # The request cannot choose a Telegram message id, bot method or other chat.
    body = bytearray()
    async for chunk in request.content.iter_chunked(4096):
        body.extend(chunk)
        if len(body) > MAX_BYTES:
            raise web.HTTPRequestEntityTooLarge(max_size=MAX_BYTES, actual_size=len(body))
    body = bytes(body)
    authorize(request, body)
    try:
        payload = json.loads(body)
        updates = payload["updates"]
        if not isinstance(updates, list) or not 1 <= len(updates) <= 6:
            raise ValueError()
        checked = datetime.fromisoformat(payload["checked_at"])
        if checked.tzinfo is None or not -60 <= time.time() - checked.timestamp() <= 3600:
            raise ValueError()
        # Reuse the existing URL, label and unique-id validation. These dummy
        # texts are never delivered: this route only calls edit_reply_markup.
        parse_batch(json.dumps({"channel_id": payload["channel_id"], "posts": [
            {"id": item["id"], "buttons": item["buttons"], "html": "keyboard edit",
             "publish_before": checked.isoformat()} for item in updates]}))
        if not isinstance(payload.get("dry_run", False), bool):
            raise ValueError()
    except (ValueError, TypeError, KeyError, UnicodeError):
        return web.json_response({"ok": False, "error": "invalid button correction"}, status=400)
    try:
        target = await target_status(request.app["bot"], payload)
    except Exception:
        return web.json_response({"ok": False, "error": "target preflight unavailable"}, status=503)
    async with PUBLISH_LOCK:
        receipts = {}
        for item in updates:
            found = [r for r in await read_receipts(item["id"], target["chat_id"]) if r["id"] == item["id"]]
            if not found or found[0]["state"] != "sent":
                return web.json_response({"ok": False, "error": "confirmed post receipt required"}, status=409)
            receipts[item["id"]] = found[0]
        if payload.get("dry_run"):
            return web.json_response({"ok": True, "state": "validated_not_edited", "count": len(updates)})
        results = []
        for item in updates:
            receipt = receipts[item["id"]]
            markup = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=b["label"], url=b["url"])] for b in item["buttons"]])
            try:
                message = await request.app["bot"].edit_message_reply_markup(
                    chat_id=int(target["chat_id"]), message_id=receipt["message_id"], reply_markup=markup)
                confirmed = [{"label": b.text, "url": b.url} for row in message.reply_markup.inline_keyboard for b in row]
                if confirmed != item["buttons"]:
                    raise ValueError("keyboard acknowledgement mismatch")
            except TelegramBadRequest as exc:
                if "message is not modified" not in exc.message.lower():
                    results.append({**receipt, "state": "edit_rejected"})
                    continue
                confirmed = item["buttons"]
            except Exception:
                results.append({**receipt, "state": "edit_unknown"})
                continue
            results.append({**receipt, "state": "buttons_updated", "buttons": confirmed})
            log.info("deals editorial buttons updated %s message_id=%s", item["id"], receipt["message_id"])
        complete = all(r["state"] == "buttons_updated" for r in results)
        return web.json_response({"ok": complete, "edited": sum(r["state"] == "buttons_updated" for r in results),
            "results": results}, status=200 if complete else 207)


async def pin_post(request):
    """Pin only an acknowledged editorial post in the configured channel."""
    body = bytearray()
    async for chunk in request.content.iter_chunked(4096):
        body.extend(chunk)
        if len(body) > MAX_BYTES:
            raise web.HTTPRequestEntityTooLarge(max_size=MAX_BYTES, actual_size=len(body))
    body = bytes(body)
    authorize(request, body)
    try:
        payload = json.loads(body)
        pid = payload["id"]
        if not isinstance(pid, str) or not re.fullmatch(r"[a-z0-9_-]{3,64}", pid):
            raise ValueError()
        if not isinstance(payload.get("dry_run", False), bool):
            raise ValueError()
    except (ValueError, TypeError, KeyError, UnicodeError):
        return web.json_response({"ok": False, "error": "invalid pin request"}, status=400)
    try:
        target = await target_status(request.app["bot"], payload)
    except Exception:
        return web.json_response({"ok": False, "error": "target preflight unavailable"}, status=503)
    async with PUBLISH_LOCK:
        found = [r for r in await read_receipts(pid, target["chat_id"]) if r["id"] == pid and r["state"] == "sent"]
        if not found:
            return web.json_response({"ok": False, "error": "confirmed post receipt required"}, status=409)
        receipt = found[0]
        if payload.get("dry_run"):
            return web.json_response({"ok": True, **receipt, "state": "validated_not_pinned"})
        try:
            await request.app["bot"].pin_chat_message(chat_id=int(target["chat_id"]),
                message_id=receipt["message_id"], disable_notification=True)
        except Exception:
            return web.json_response({"ok": False, "state": "pin_unconfirmed"}, status=502)
        return web.json_response({"ok": True, **receipt, "state": "pinned"})


async def edit_rich_photo(request):
    """Combine a confirmed editorial post with a photo without truncating text.

    No arbitrary message IDs or Bot API methods are accepted. Optional duplicate
    removal happens only after Telegram acknowledges the replacement content.
    """
    body = bytearray()
    async for chunk in request.content.iter_chunked(4096):
        body.extend(chunk)
        if len(body) > MAX_BYTES:
            raise web.HTTPRequestEntityTooLarge(max_size=MAX_BYTES, actual_size=len(body))
    body = bytes(body)
    authorize(request, body)
    try:
        payload = json.loads(body)
        post = payload["posts"][0]
        if len(payload["posts"]) != 1:
            raise ValueError()
        # Validate text, HTTPS media, dates and keyboard independently of the
        # legacy sendPhoto caption limit; this route sends a rich message.
        photo = post["photo_url"]
        from urllib.parse import urlsplit
        url = urlsplit(photo)
        if (url.scheme != "https" or not url.hostname or url.username or url.password
                or url.port not in (None, 443) or len(photo) > 2000):
            raise ValueError()
        plain = {**post}
        plain.pop("photo_url")
        parse_batch(json.dumps({**payload, "posts": [plain]}))
        validate_current(payload)
        duplicate = payload.get("remove_duplicate_id")
        if duplicate is not None and (not isinstance(duplicate, str)
                or duplicate == post["id"] or not duplicate.startswith(datetime.now(TZ).date().isoformat() + "-")
                or not re.fullmatch(r"[a-z0-9_-]{3,64}", duplicate)):
            raise ValueError()
        if not isinstance(payload.get("dry_run", False), bool):
            raise ValueError()
    except (ValueError, TypeError, KeyError, IndexError, UnicodeError):
        return web.json_response({"ok": False, "error": "invalid photo correction"}, status=400)
    try:
        target = await target_status(request.app["bot"], payload)
    except Exception:
        return web.json_response({"ok": False, "error": "target preflight unavailable"}, status=503)
    async with PUBLISH_LOCK:
        confirmed = {}
        for pid in [post["id"]] + ([duplicate] if duplicate else []):
            found = [r for r in await read_receipts(pid, target["chat_id"])
                     if r["id"] == pid and r["state"] == "sent"]
            if not found:
                return web.json_response({"ok": False, "error": "confirmed post receipt required"}, status=409)
            confirmed[pid] = found[0]["message_id"]
        if payload.get("dry_run"):
            return web.json_response({"ok": True, "state": "validated_not_edited"})
        # Call the documented Bot API directly because installed SDK releases
        # may predate InputRichMessage. Never export the bot token.
        rich_html = '<img src="' + html.escape(photo, quote=True) + '"/>\n'
        rich_html += "\n".join("<p>" + p.replace("\n", "<br>") + "</p>"
                               if not p.startswith("<blockquote") else p
                               for p in post["html"].split("\n\n"))
        data = {"chat_id": int(target["chat_id"]), "message_id": confirmed[post["id"]],
                "rich_message": {"html": rich_html},
                "reply_markup": {"inline_keyboard": [[{"text": b["label"], "url": b["url"]}]
                                                      for b in post["buttons"]]}}
        try:
            async with ClientSession(timeout=ClientTimeout(total=90)) as session:
                async with session.post("https://api.telegram.org/bot" + request.app["bot"].token
                                        + "/editMessageText", json=data) as response:
                    result = await response.json()
            if not result.get("ok") or not result.get("result", {}).get("rich_message"):
                return web.json_response({"ok": False, "state": "rich_edit_rejected",
                    "description": str(result.get("description", "rich message acknowledgement missing"))[:250]}, status=502)
        except Exception:
            return web.json_response({"ok": False, "state": "rich_edit_unconfirmed"}, status=502)
        removed = False
        if duplicate:
            try:
                removed = bool(await request.app["bot"].delete_message(
                    chat_id=int(target["chat_id"]), message_id=confirmed[duplicate]))
            except TelegramBadRequest as exc:
                removed = "message to delete not found" in exc.message.lower()
            except Exception:
                pass
        return web.json_response({"ok": True, "state": "rich_photo_updated",
            "message_id": confirmed[post["id"]], "duplicate_removed": removed})


def install_routes(app):
    app[TASKS] = set()
    app.router.add_get(BASE + "/status", status)
    app.router.add_post(BASE, ingest)
    app.router.add_post(BASE + "/buttons", edit_buttons)
    app.router.add_post(BASE + "/pin", pin_post)
    app.router.add_post(BASE + "/rich-photo", edit_rich_photo)
    app.on_shutdown.append(cleanup)

