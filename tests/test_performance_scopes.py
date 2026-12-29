"""Performance regressions: no stale FSM data and atomic readiness read."""
import asyncio
import json
import unittest
from unittest.mock import patch, AsyncMock
from aiogram.fsm.storage.base import StorageKey
from bot import content_store
from bot.fsm_storage import UpstashFSMStorage, update_scope


class ScopedFSMTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_read_durable_writes_and_fresh_next_update(self):
        db = {}
        calls = []
        def redis(*args):
            calls.append(args[0])
            if args[0] == "GET":
                return db.get(args[1])
            if args[0] == "SET":
                db[args[1]] = args[2]
                return "OK"
            if args[0] == "DEL":
                return int(db.pop(args[1], None) is not None)
            raise AssertionError(args)
        storage = UpstashFSMStorage()
        key = StorageKey(bot_id=1, chat_id=2, user_id=2)
        with patch("bot.content_store._upstash_command", side_effect=redis):
            with update_scope(storage):
                self.assertIsNone(await storage.get_state(key))
                await storage.set_data(key, {"nested":{"value":1}})
                data = await storage.get_data(key)
                data["nested"]["value"] = 99
                self.assertEqual((await storage.get_data(key))["nested"]["value"], 1)
                await storage.set_state(key, "draft")
                self.assertEqual(await storage.get_state(key), "draft")
                self.assertEqual(calls, ["GET", "SET", "SET"])
            db[storage._key(key)] = json.dumps({"state": "external", "data": {}})
            with update_scope(storage):
                self.assertEqual(await storage.get_state(key), "external")
            self.assertEqual(calls[-1], "GET")

    async def test_failed_write_refreshes_snapshot_and_scopes_are_isolated(self):
        db = {"state":"old"}
        calls = []
        def redis(*args):
            calls.append(args[0])
            if args[0] == "GET": return json.dumps(db)
            if args[0] == "SET":
                db.clear(); db.update(json.loads(args[2]))
                raise ConnectionError("ambiguous response")
            raise AssertionError(args)
        storage = UpstashFSMStorage()
        key = StorageKey(bot_id=1, chat_id=2, user_id=2)
        with patch("bot.content_store._upstash_command", side_effect=redis):
            with update_scope(storage):
                self.assertEqual(await storage.get_state(key), "old")
                with self.assertRaises(ConnectionError):
                    await storage.set_state(key, "new")
                self.assertEqual(await storage.get_state(key), "new")
                # A child task must not consume the parent cache.
                self.assertEqual(await asyncio.create_task(storage.get_state(key)), "new")
            self.assertEqual(calls, ["GET", "SET", "GET", "GET"])


class ReadinessSnapshotTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_atomic_read_instead_of_nine_redis_commands(self):
        values = [None, None, None, json.dumps({"cases":[{"cover":"placeholder.jpg"}]}),
                  json.dumps({"needs_review_fields":["name"]}), json.dumps({"faq":[{"needs_review":True}]})]
        with patch.object(content_store, "_upstash_enabled", return_value=True), patch.object(
            content_store, "_upstash_command", return_value=values
        ) as command:
            self.assertEqual(await content_store.content_readiness_summary(),
                             {"placeholder_cases":1,"about_pending_fields":1,"faq_pending":1})
            command.assert_called_once_with("MGET", "design_assistant:lock:portfolio.json",
                "design_assistant:lock:about.json", "design_assistant:lock:faq.json",
                "portfolio.json", "about.json", "faq.json")

    async def test_active_writer_uses_existing_locked_path(self):
        class Lock:
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
        for snapshot in (["writer",None,None,"{}", "{}", "{}"], [None,None,None,None,"{}","{}"]):
            with patch.object(content_store, "_upstash_enabled", return_value=True), patch.object(
                content_store, "_upstash_command", return_value=snapshot
            ), patch.object(content_store, "_lock", return_value=Lock()) as lock, patch.object(
                content_store, "list_cases", new=AsyncMock(return_value=[])
            ), patch.object(content_store, "get_about", new=AsyncMock(return_value={})
            ), patch.object(content_store, "list_faq", new=AsyncMock(return_value=[])):
                self.assertEqual(await content_store.content_readiness_summary(),
                    {"placeholder_cases":0,"about_pending_fields":0,"faq_pending":0})
                lock.assert_called_once_with("portfolio.json","about.json","faq.json")
