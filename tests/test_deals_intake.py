"""Signed HTTP intake and durable send receipts, isolated from production state."""
import asyncio
import importlib.util
import json
import os
import tempfile
import time
import types
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from sqlalchemy import String
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Meta(Base):
    __tablename__ = "meta"
    key: Mapped[str] = mapped_column(String(255), primary_key=True)
    value: Mapped[str] = mapped_column(String(100))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class DealsIntakeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = create_async_engine("sqlite+aiosqlite:///" + self.tmp.name + "/state.db")
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.session = async_sessionmaker(self.engine, expire_on_commit=False)

        async def meta_set(key, value):
            async with self.session() as session:
                session.add(Meta(key=key, value=value[:100]))
                try:
                    await session.commit()
                    return True
                except IntegrityError:
                    await session.rollback()
                    return False

        self.cid = "-1001234567890"
        self.wp = AsyncMock(return_value={"chat": self.cid})
        modules = {
            "config": types.SimpleNamespace(ADMIN_IDS=[]),
            "database.db": types.SimpleNamespace(get_session=self.session),
            "database.models": types.SimpleNamespace(Meta=Meta),
            "utils.deals_bridge": types.SimpleNamespace(wp_call=self.wp),
            "utils.site_api": types.SimpleNamespace(_meta_set=meta_set),
        }
        root = Path(__file__).resolve().parents[1]
        with patch.dict("sys.modules", modules):
            self.editorial = load("editorial_intake_test", root / "utils/deals_editorial.py")
            modules["utils.deals_editorial"] = self.editorial
            with patch.dict("sys.modules", modules):
                self.intake = load("deals_intake_test", root / "utils/deals_intake.py")
        # target_status imports the bridge lazily, so retain its stub for this test.
        self.module_patch = patch.dict("sys.modules", {"utils.deals_bridge": modules["utils.deals_bridge"]})
        self.module_patch.start()
        self.bot = AsyncMock()
        self.bot.id = 42
        self.bot.get_chat.return_value = types.SimpleNamespace(type="channel")
        self.bot.get_chat_member.return_value = types.SimpleNamespace(can_post_messages=True)
        self.bot.send_message.return_value = types.SimpleNamespace(message_id=101)
        self.bot.send_photo.return_value = types.SimpleNamespace(message_id=102)
        self.key = Ed25519PrivateKey.generate()
        self.env = patch.dict(os.environ, {
            "DEALS_EDITORIAL_PUBLIC_KEY": self.key.public_key().public_bytes_raw().hex(),
            "DEALS_EDITORIAL_ACTIVE_UNTIL": (datetime.now(ZoneInfo("UTC")) + timedelta(days=1)).isoformat(),
        })
        self.env.start()
        app = web.Application()
        app["bot"] = self.bot
        self.intake.install_routes(app)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        now = datetime.now(ZoneInfo("Europe/Amsterdam"))
        self.batch = {"channel_id": self.cid, "silent": True, "checked_at": now.isoformat(), "posts": [{
            "id": now.date().isoformat() + "-real-offer", "html": "<b>Verified offer</b>",
            "buttons": [{"label": "Offer", "url": "https://example.com/offer"}],
            "publish_before": now.replace(hour=23, minute=59, second=59).isoformat(),
        }]}

    async def asyncTearDown(self):
        await self.client.close()
        self.env.stop()
        self.module_patch.stop()
        await self.engine.dispose()
        self.tmp.cleanup()

    def headers(self, method, path, body=b"", stamp=None, key=None):
        stamp = str(int(time.time())) if stamp is None else stamp
        signature = (key or self.key).sign(self.intake.signing_message(stamp, method, path, body)).hex()
        return {"X-Editorial-Timestamp": stamp, "X-Editorial-Signature": signature}

    async def post(self, batch=None, **kw):
        body = json.dumps(batch or self.batch).encode()
        headers = self.headers("POST", self.intake.BASE, body, **kw)
        return await self.client.post(self.intake.BASE, data=body, headers=headers)

    async def test_auth_rejects_unsigned_tampered_expired_and_wrong_key(self):
        response = await self.client.post(self.intake.BASE, json=self.batch)
        self.assertEqual(response.status, 401)
        for opts in [{"stamp": str(int(time.time()) - 301)}, {"key": Ed25519PrivateKey.generate()}]:
            self.assertEqual((await self.post(**opts)).status, 401)
        body = json.dumps(self.batch).encode()
        response = await self.client.post(self.intake.BASE, data=body + b" ",
            headers=self.headers("POST", self.intake.BASE, body))
        self.assertEqual(response.status, 401)
        self.bot.send_message.assert_not_awaited()

    async def test_expired_pilot_fails_closed(self):
        with patch.dict(os.environ, {"DEALS_EDITORIAL_ACTIVE_UNTIL": "2020-01-01T00:00:00+00:00"}):
            self.assertEqual((await self.post()).status, 401)

    async def test_dry_run_and_target_scope(self):
        self.batch["dry_run"] = True
        self.assertEqual((await self.post()).status, 200)
        self.bot.send_message.assert_not_awaited()
        self.batch["channel_id"] = "-1009999999999"
        self.assertEqual((await self.post()).status, 503)
        self.bot.send_message.assert_not_awaited()

    async def test_public_channel_requires_configuration_and_posting_rights(self):
        self.batch.update(channel_id="-1002184399240", dry_run=True)
        self.assertEqual((await self.post()).status, 503)
        with patch.dict(os.environ, {"EDITORIAL_PUBLIC_CHANNEL_ID": self.batch["channel_id"]}):
            result = await (await self.post()).json()
            self.assertEqual(result["state"], "validated_not_sent")
            path = self.intake.BASE + "/status"
            response = await self.client.get(path + "?channel_id=" + self.batch["channel_id"],
                headers=self.headers("GET", path))
            self.assertEqual((await response.json())["chat_id"], self.batch["channel_id"])
            self.bot.get_chat_member.return_value.can_post_messages = False
            self.assertEqual((await self.post()).status, 503)
        self.bot.send_message.assert_not_awaited()
        self.bot.send_photo.assert_not_awaited()

    async def test_public_and_private_receipts_and_conflicts_are_independent(self):
        with patch.dict(os.environ, {"EDITORIAL_PUBLIC_CHANNEL_ID": "-1002184399240"}):
            self.assertTrue((await (await self.post()).json())["ok"])
            self.batch["channel_id"] = "-1002184399240"
            self.batch["posts"][0]["html"] = "<b>Public edition</b>"
            self.bot.send_message.return_value.message_id = 202
            self.assertEqual((await (await self.post()).json())["sent"], 1)
            self.assertEqual((await (await self.post()).json())["skipped"], 1)
            self.assertEqual(self.bot.send_message.await_count, 2)
            pid = self.batch["posts"][0]["id"]
            private = await self.editorial.read_receipts(pid, self.cid)
            public = await self.editorial.read_receipts(pid, self.batch["channel_id"])
            self.assertEqual(private[0]["message_id"], 101)
            self.assertEqual(public[0]["message_id"], 202)
            self.batch["posts"][0]["html"] = "conflict"
            self.assertEqual((await self.post()).status, 400)
            self.batch["channel_id"] = "-1009999999999"
            self.batch["posts"][0]["id"] += "-other"
            self.assertEqual((await self.post()).status, 503)

    async def test_private_receipt_cannot_authorize_public_edits_or_pins(self):
        await self.post()
        with patch.dict(os.environ, {"EDITORIAL_PUBLIC_CHANNEL_ID": "-1002184399240"}):
            payload = {"channel_id": "-1002184399240", "checked_at": self.batch["checked_at"],
                "updates": [{"id": self.batch["posts"][0]["id"],
                    "buttons": self.batch["posts"][0]["buttons"]}], "dry_run": True}
            self.assertEqual((await self.correct(payload)).status, 409)
            pin = {"channel_id": payload["channel_id"], "id": payload["updates"][0]["id"], "dry_run": True}
            body = json.dumps(pin).encode()
            path = self.intake.BASE + "/pin"
            response = await self.client.post(path, data=body, headers=self.headers("POST", path, body))
            self.assertEqual(response.status, 409)
            self.batch["channel_id"] = payload["channel_id"]
            await self.post()
            self.assertEqual((await self.correct(payload)).status, 200)
            response = await self.client.post(path, data=body, headers=self.headers("POST", path, body))
            self.assertEqual((await response.json())["state"], "validated_not_pinned")
        self.bot.edit_message_reply_markup.assert_not_awaited()
        self.bot.pin_chat_message.assert_not_awaited()

    async def test_photo_text_receipts_and_restart_dedup(self):
        photo = dict(self.batch["posts"][0], id=self.batch["posts"][0]["id"] + "-photo",
            photo_url="https://example.com/item.jpg")
        self.batch["posts"].append(photo)
        first = await (await self.post()).json()
        self.assertTrue(first["ok"])
        self.assertEqual(first["sent"], 2)
        self.assertEqual({r["message_id"] for r in first["receipts"]}, {101, 102})
        # Remove the process lock to simulate a fresh worker using the same disk.
        self.editorial._lock = asyncio.Lock()
        second = await (await self.post()).json()
        self.assertTrue(second["ok"])
        self.assertEqual(second["skipped"], 2)
        self.bot.send_message.assert_awaited_once()
        self.bot.send_photo.assert_awaited_once()
        self.assertTrue(self.bot.send_photo.call_args.kwargs["disable_notification"])
        response = await self.client.get(self.intake.BASE + "/status",
            headers=self.headers("GET", self.intake.BASE + "/status"))
        self.assertEqual(len((await response.json())["recent"]), 2)

    async def test_timeout_cannot_duplicate_and_definite_rejection_can_retry(self):
        self.bot.send_message.side_effect = TimeoutError()
        first = await (await self.post()).json()
        self.assertFalse(first["ok"])
        self.assertEqual(first["receipts"][0]["state"], "delivery_unknown")
        self.bot.send_message.side_effect = None
        await self.post()
        self.assertEqual(self.bot.send_message.await_count, 1)
        self.batch["posts"][0]["id"] += "-rejected"
        self.bot.send_message.side_effect = TelegramBadRequest(method=SendMessage(chat_id=1, text="test"), message="rejected")
        self.assertEqual((await (await self.post()).json())["failed"], 1)
        self.bot.send_message.side_effect = None
        self.assertTrue((await (await self.post()).json())["ok"])

    async def test_changed_id_content_and_stale_research_rejected(self):
        await self.post()
        self.batch["posts"][0]["html"] = "changed"
        self.assertEqual((await self.post()).status, 400)
        self.bot.send_message.assert_awaited_once()
        self.batch["checked_at"] = (datetime.now(ZoneInfo("UTC")) - timedelta(hours=2)).isoformat()
        self.assertEqual((await self.post()).status, 400)

    async def test_concurrent_submissions_send_once(self):
        responses = await asyncio.gather(self.post(), self.post())
        results = [await response.json() for response in responses]
        self.assertTrue(all(r["ok"] for r in results))
        self.assertEqual(sum(r["sent"] for r in results), 1)
        self.bot.send_message.assert_awaited_once()

    async def test_wrong_date_and_oversized_body_are_not_sent(self):
        self.batch["posts"][0]["id"] = "2020-01-01-expired"
        self.assertEqual((await self.post()).status, 400)
        response = await self.client.post(self.intake.BASE, data=b"x" * (self.intake.MAX_BYTES + 1))
        self.assertEqual(response.status, 413)
        self.bot.send_message.assert_not_awaited()

    async def correct(self, payload):
        body = json.dumps(payload).encode()
        return await self.client.post(self.intake.BASE + "/buttons", data=body,
            headers=self.headers("POST", self.intake.BASE + "/buttons", body))

    async def test_button_correction_requires_receipt_and_preserves_post(self):
        payload = {"channel_id": self.cid, "checked_at": self.batch["checked_at"], "updates": [{
            "id": self.batch["posts"][0]["id"],
            "buttons": [{"label": "Official catalogue", "url": "https://example.com/catalogue"}]}]}
        self.assertEqual((await self.correct(payload)).status, 409)
        self.bot.edit_message_reply_markup.assert_not_awaited()
        await self.post()
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
        self.bot.edit_message_reply_markup.return_value = types.SimpleNamespace(reply_markup=
            InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Official catalogue", url="https://example.com/catalogue")]]))
        payload["dry_run"] = True
        self.assertEqual((await (await self.correct(payload)).json())["state"], "validated_not_edited")
        self.bot.edit_message_reply_markup.assert_not_awaited()
        payload["dry_run"] = False
        result = await (await self.correct(payload)).json()
        self.assertTrue(result["ok"])
        self.assertEqual(result["edited"], 1)
        self.assertEqual(self.bot.edit_message_reply_markup.call_args.kwargs["message_id"], 101)
        self.assertEqual(self.bot.edit_message_reply_markup.call_args.kwargs["chat_id"], int(self.cid))
        self.bot.send_message.assert_awaited_once()
        self.bot.send_photo.assert_not_awaited()
        payload["channel_id"] = "-1009999999999"
        self.assertEqual((await self.correct(payload)).status, 503)
        self.bot.edit_message_reply_markup.assert_awaited_once()

    async def test_ambiguous_send_cannot_be_edited(self):
        self.bot.send_message.side_effect = TimeoutError()
        await self.post()
        payload = {"channel_id": self.cid, "checked_at": self.batch["checked_at"], "updates": [{
            "id": self.batch["posts"][0]["id"], "buttons": [{"label": "Official", "url": "https://example.com/"}]}]}
        self.assertEqual((await self.correct(payload)).status, 409)
        self.bot.edit_message_reply_markup.assert_not_awaited()


    async def rich_photo(self, payload):
        body = json.dumps(payload).encode()
        path = self.intake.BASE + "/rich-photo"
        return await self.client.post(path, data=body, headers=self.headers("POST", path, body))

    async def test_rich_photo_requires_confirmed_receipts_and_allows_full_text(self):
        payload = json.loads(json.dumps(self.batch))
        payload["posts"][0].update(html="Full story. " * 180, photo_url="https://example.com/photo.jpg")
        payload["dry_run"] = True
        self.assertEqual((await self.rich_photo(payload)).status, 409)
        await self.post()
        self.assertEqual((await (await self.rich_photo(payload)).json())["state"], "validated_not_edited")
        payload["remove_duplicate_id"] = payload["posts"][0]["id"] + "-unknown"
        self.assertEqual((await self.rich_photo(payload)).status, 409)
        self.bot.delete_message.assert_not_awaited()

    async def test_rich_photo_does_not_delete_duplicate_until_media_acknowledged(self):
        await self.post()
        payload = json.loads(json.dumps(self.batch))
        payload["posts"][0]["photo_url"] = "https://example.com/photo.jpg"
        duplicate = payload["posts"][0]["id"] + "-photo"
        await self.editorial._meta_set(self.editorial.receipt_prefix(self.cid) + duplicate, "claimed:x")
        await self.editorial.record_sent(duplicate, "digest", 102, self.cid)
        payload["remove_duplicate_id"] = duplicate
        self.bot.token = "test-token"
        response = MagicMock()
        response.json = AsyncMock(return_value={"ok": False, "description": "rejected"})
        session = MagicMock()
        session.post.return_value.__aenter__ = AsyncMock(return_value=response)
        factory = MagicMock()
        factory.return_value.__aenter__ = AsyncMock(return_value=session)
        with patch.object(self.intake, "ClientSession", factory):
            self.assertEqual((await self.rich_photo(payload)).status, 502)
            self.bot.delete_message.assert_not_awaited()
            response.json.return_value = {"ok": True, "result": {"rich_message": {"blocks": [{}]}}}
            result = await (await self.rich_photo(payload)).json()
            self.assertTrue(result["duplicate_removed"])
            self.assertEqual(result["message_id"], 101)
            self.bot.delete_message.assert_awaited_once_with(chat_id=int(self.cid), message_id=102)

    async def test_pin_only_confirmed_post_in_configured_channel(self):
        async def pin(payload):
            body = json.dumps(payload).encode()
            path = self.intake.BASE + "/pin"
            return await self.client.post(path, data=body, headers=self.headers("POST", path, body))
        payload = {"channel_id": self.cid, "id": self.batch["posts"][0]["id"]}
        self.assertEqual((await pin(payload)).status, 409)
        self.bot.pin_chat_message.assert_not_awaited()
        await self.post()
        payload["dry_run"] = True
        self.assertTrue((await (await pin(payload)).json())["ok"])
        self.bot.pin_chat_message.assert_not_awaited()
        payload["dry_run"] = False
        result = await (await pin(payload)).json()
        self.assertEqual(result["state"], "pinned")
        self.bot.pin_chat_message.assert_awaited_once_with(chat_id=int(self.cid), message_id=101, disable_notification=True)
        payload["channel_id"] = "-1009999999999"
        self.assertEqual((await pin(payload)).status, 503)
        payload["channel_id"] = self.cid
        payload["id"] += "-unknown"
        self.assertEqual((await pin(payload)).status, 409)
        self.bot.pin_chat_message.assert_awaited_once()

    async def test_full_rich_post_is_sent_once_and_receipted(self):
        self.batch["posts"][0]["rich_html"] = "<p>Detailed story</p>" * 240
        self.bot.token = "test-token"
        response = MagicMock()
        response.json = AsyncMock(return_value={"ok": True, "result": {
            "message_id": 303, "rich_message": {"blocks": [{}]}}})
        session = MagicMock()
        session.post.return_value.__aenter__ = AsyncMock(return_value=response)
        factory = MagicMock()
        factory.return_value.__aenter__ = AsyncMock(return_value=session)
        with patch.object(self.editorial, "ClientSession", factory):
            self.assertEqual((await (await self.post()).json())["sent"], 1)
            self.assertEqual((await (await self.post()).json())["skipped"], 1)
            session.post.assert_called_once()
            sent = session.post.call_args.kwargs["json"]
            self.assertEqual(sent["chat_id"], int(self.cid))
            self.assertEqual(sent["rich_message"]["html"], self.batch["posts"][0]["rich_html"])
            self.assertEqual((await self.editorial.read_receipts(self.batch["posts"][0]["id"], self.cid))[0]["message_id"], 303)
        self.bot.send_message.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()

