"""Authenticated Telegram delivery, with durable replay suppression.

Cloudflare holds encrypted updates; Redis stores only update identifiers and
short-lived claims, never message payloads. Telegram delivery is at-least-once:
a process crash between external side effects and marking completion can still
cause a retry, so business handlers retain their existing idempotency guards.
"""
import asyncio
import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from urllib.parse import urlsplit

from bot import content_store

CLAIM_TTL = 180
DONE_TTL = 7 * 86400
_CLAIM = """
local value = redis.call('GET', KEYS[1])
if value == 'done' then return 2 end
if value then return 0 end
redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2])
return 1
"""
_FINISH = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
redis.call('SET', KEYS[1], 'done', 'EX', ARGV[2])
return 1
"""
_RELEASE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""


@dataclass(frozen=True)
class GatewayConfig:
    url: str
    telegram_secret: str
    forward_hash: str
    previous_url: str = ""

    def __post_init__(self):
        if not self.url:
            return
        parts = urlsplit(self.url)
        if (parts.scheme != "https" or not parts.hostname or parts.username
                or parts.password or parts.query or parts.fragment
                or parts.path != "/telegram"):
            raise ValueError("Invalid gateway URL")
        if not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", self.telegram_secret):
            raise ValueError("Invalid gateway ingress secret")
        if not re.fullmatch(r"[a-f0-9]{64}", self.forward_hash):
            raise ValueError("Invalid gateway forward hash")

    def authorizes(self, supplied: str) -> bool:
        if not self.url or not re.fullmatch(r"Bearer [A-Za-z0-9_-]{43,128}", supplied):
            return False
        digest = hashlib.sha256(supplied[7:].encode("ascii")).hexdigest()
        return hmac.compare_digest(digest, self.forward_hash)


async def register(bot, dispatcher, gateway, direct_url, direct_secret, logger):
    """Do not overwrite a foreign webhook or reset Telegram's retry state."""
    expected = gateway.url or direct_url
    info = await bot.get_webhook_info()
    allowed = dispatcher.resolve_used_update_types()
    if info.url == expected and set(info.allowed_updates or []) == set(allowed):
        logger.info("Telegram webhook already registered; pending=%d", info.pending_update_count)
        return
    if info.url and info.url not in {expected, direct_url, gateway.previous_url}:
        raise RuntimeError("Unexpected existing webhook; refusing to overwrite")
    await bot.set_webhook(
        url=expected,
        secret_token=gateway.telegram_secret if gateway.url else direct_secret,
        drop_pending_updates=False,
        allowed_updates=allowed,
    )
    verified = await bot.get_webhook_info()
    if verified.url != expected:
        raise RuntimeError("Telegram webhook registration did not match")
    logger.info("Telegram webhook registered; pending=%d", verified.pending_update_count)


class ReplayGuard:
    def __init__(self, bot_id: int, persistent: bool):
        self.prefix = f"design-bot:telegram-delivery:v1:{bot_id}:"
        self.persistent = persistent
        self._local = {}
        self._finished = {}

    async def _command(self, *args):
        return await asyncio.to_thread(content_store._upstash_command, *args)

    async def process(self, update_id, dispatch):
        key = self.prefix + str(update_id)
        now = asyncio.get_running_loop().time()
        self._local = {k:v for k,v in self._local.items() if v[1] > now}
        self._finished = {k:v for k,v in self._finished.items() if v[1] > now}
        if key in self._finished:
            # A previous dispatch completed but the Redis completion write
            # failed. Retry that write, never run handlers again in this process.
            token, _ = self._finished[key]
            if self.persistent:
                result = await self._command("EVAL", _FINISH, 1, key, token, DONE_TTL)
                if result != 1 and await self._command("GET", key) != "done":
                    return False
            del self._finished[key]
            return True

        token = secrets.token_hex(16)
        if self.persistent:
            claim = await self._command("EVAL", _CLAIM, 1, key, token, CLAIM_TTL)
            if claim == 2:
                return True
            if claim != 1:
                return False
        else:
            if key in self._local:
                return self._local[key][0] == "done"
            self._local[key] = (token, now + CLAIM_TTL)
        try:
            await asyncio.wait_for(dispatch(), timeout=100)
        except BaseException:
            if self.persistent:
                await self._command("EVAL", _RELEASE, 1, key, token)
            else:
                self._local.pop(key, None)
            raise
        if not self.persistent:
            self._local[key] = ("done", now + DONE_TTL)
            return True
        self._finished[key] = (token, now + CLAIM_TTL)
        result = await self._command("EVAL", _FINISH, 1, key, token, DONE_TTL)
        if result != 1:
            return False
        del self._finished[key]
        return True
