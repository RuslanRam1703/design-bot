import hashlib
import logging
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot.gateway import GatewayConfig, ReplayGuard, register, _CLAIM, _FINISH, _RELEASE


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.raw = "f" * 43
        self.config = GatewayConfig("https://design.example/telegram", "s"*43,
                                    hashlib.sha256(self.raw.encode()).hexdigest())
        self.direct = "https://example.com/telegram/webhook"
        self.dp = SimpleNamespace(resolve_used_update_types=lambda: ["message","callback_query","channel_post","edited_channel_post"])
        self.log = logging.getLogger("test")

    def test_auth_strict(self):
        self.assertTrue(self.config.authorizes("Bearer "+self.raw))
        self.assertFalse(self.config.authorizes("Bearer "+"x"*43))
        self.assertFalse(self.config.authorizes(self.raw))
        self.assertFalse(self.config.authorizes("Bearer "+"é"*43))
        self.assertFalse(GatewayConfig("", "", "").authorizes("Bearer "+self.raw))

    def test_invalid_config(self):
        with self.assertRaises(ValueError):
            GatewayConfig("http://x/telegram", "a"*43, "a"*64)
        with self.assertRaises(ValueError):
            GatewayConfig("https://x/telegram?x=1", "a"*43, "a"*64)
        with self.assertRaises(ValueError):
            GatewayConfig("https://x/telegram", "a", "a"*64)

    def info(self,url, allowed=None):
        return SimpleNamespace(url=url,allowed_updates=allowed or self.dp.resolve_used_update_types(),pending_update_count=2)

    async def test_switch_and_keep_pending(self):
        bot = AsyncMock()
        bot.get_webhook_info.side_effect = [self.info(self.direct), self.info(self.config.url)]
        await register(bot,self.dp,self.config,self.direct,"legacy",self.log)
        bot.set_webhook.assert_awaited_once_with(url=self.config.url,secret_token=self.config.telegram_secret,
            drop_pending_updates=False,allowed_updates=self.dp.resolve_used_update_types())

    async def test_cold_restart_preserves_webhook(self):
        bot=AsyncMock()
        bot.get_webhook_info.return_value=self.info(self.config.url)
        await register(bot,self.dp,self.config,self.direct,"legacy",self.log)
        bot.set_webhook.assert_not_awaited()

    async def test_foreign_webhook_refused_and_rollback(self):
        bot=AsyncMock()
        bot.get_webhook_info.return_value=self.info("https://unrelated.invalid/x")
        with self.assertRaises(RuntimeError):
            await register(bot,self.dp,self.config,self.direct,"legacy",self.log)
        bot.set_webhook.assert_not_awaited()
        bot.get_webhook_info.side_effect=[self.info(self.config.url),self.info(self.direct)]
        await register(bot,self.dp,GatewayConfig("","","",self.config.url),self.direct,"legacy",self.log)
        self.assertEqual(bot.set_webhook.await_args.kwargs["url"],self.direct)

    async def test_durable_duplicate_update(self):
        db={}
        async def redis(verb, script, n=None, key=None, token=None, ttl=None):
            if verb == "GET": return db.get(script)
            if script == _CLAIM:
                if db.get(key)=="done": return 2
                if key in db: return 0
                db[key]=token;return 1
            if script == _FINISH:
                if db.get(key)!=token:return 0
                db[key]="done";return 1
            if script == _RELEASE:
                if db.get(key)==token:del db[key];return 1
                return 0
        guard=ReplayGuard(123,True); guard._command=redis
        dispatch=AsyncMock()
        self.assertTrue(await guard.process(10,dispatch))
        restarted=ReplayGuard(123,True);restarted._command=redis
        self.assertTrue(await restarted.process(10,dispatch))
        dispatch.assert_awaited_once()
        bad=AsyncMock(side_effect=RuntimeError("test"))
        with self.assertRaises(RuntimeError): await guard.process(11,bad)
        self.assertTrue(await restarted.process(11,dispatch))
        self.assertEqual(dispatch.await_count,2)

    async def test_done_write_retry_not_redispatch(self):
        guard=ReplayGuard(123,True)
        guard._command=AsyncMock(side_effect=[1,RuntimeError("storage unavailable"),1])
        dispatch=AsyncMock()
        with self.assertRaises(RuntimeError): await guard.process(10,dispatch)
        self.assertTrue(await guard.process(10,dispatch))
        dispatch.assert_awaited_once()

    async def test_busy_retries(self):
        guard=ReplayGuard(123,True);guard._command=AsyncMock(return_value=0)
        dispatch=AsyncMock()
        self.assertFalse(await guard.process(10,dispatch))
        dispatch.assert_not_awaited()
