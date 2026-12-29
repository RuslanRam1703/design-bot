"""Чтение/запись data/*.json для админ-режима (см. ТЗ, раздел 8).

Данные читаются с диска при каждом вызове и перезаписываются атомарно
(временный файл + os.replace) — правки админа в Telegram сразу видны и
боту, и Mini App, без пересборки и повторного деплоя.

Проверка прав: bot/handlers/admin.py уже гасит доступ на уровне роутера
(router.message.filter/router.callback_query.filter — не пропускает вообще
никого, кроме DESIGNER_CHAT_ID, дальше вызова хендлера). Но это не
единственный рубеж: каждая мутирующая функция здесь ТОЖЕ требует
actor_chat_id и сверяет его с DESIGNER_CHAT_ID сама, независимо от того,
кто и как её вызвал — так что даже при ошибке в фильтре роутера или
будущем добавлении нового пути вызова (например, другого хендлера,
который забудут защитить) запись в данные без прав физически невозможна.

ASYNC + LOCKING MODEL (P1-1/P2-6/P2-7, production-hardening аудит, второй
design review — см. историю). Все публичные функции — async def:
`_upstash_command()` остаётся ПОЛНОСТЬЮ синхронной (urllib, без изменений в
request/timeout/logging/exception semantics) — единственная async-граница
это `await asyncio.to_thread(_upstash_command, ...)` внутри `_read`/`_write`,
не переписывание самого HTTP-вызова.

Locking — per-key, НЕ единый global lock (отклонён во втором review: он бы
без необходимости сериализовал операции на РАЗНЫХ файлах — например,
четыре параллельных fetch() публичных JSON Mini App при каждом открытии
страницы, см. Block 2A). Ровно один `asyncio.Lock` на каждый DATA_FILENAMES
ключ, три уровня:

  Tier 0 — single-key read-only: БЕЗ лока вообще. Upstash GET одного ключа
    атомарен сам по себе (Redis SET — atomic replace, никогда нет
    "частично записанного" значения) — без follow-up записи никакого
    lost-update нет.
  Tier 1 — single-key read-modify-write: один `async with _lock(filename):`
    на ВСЮ функцию, от первого read до последнего write. Держать лок только
    вокруг _write() недостаточно — гонка двух конкурентных `add_lead()` за
    один и тот же `next_id` требует держать лок от read до write включительно.
  Tier 2 — multi-key (delete_service, content_readiness_summary,
    export_backup_bytes, import_backup_bytes): ВСЕ нужные локи приобретаются
    ДО первого storage I/O, строго в каноническом порядке DATA_FILENAMES
    (см. _LOCK_ORDER) — это стандартный lock-ordering приём против deadlock:
    если каждая multi-key операция берёт локи в одном и том же порядке,
    цикл в графе ожидания невозможен по построению. `_StorageLock` сам
    сортирует переданные имена по этому порядку — порядок в вызове на
    конкретном call site не важен, гарантия обеспечена централизованно.

Backup (export/import) держит все 6 локов на всю операцию — это то же
самое, что и global lock, но ТОЛЬКО на время backup, а не всегда: остальные
~45 tier-0/tier-1 функций им не платят.
"""

import asyncio
import copy
import hashlib
import math
import contextvars
import io
import json
import logging
import mimetypes
import os
import re
import tempfile
import uuid
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from bot import config, r2_storage

logger = logging.getLogger(__name__)

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
IMG_PORTFOLIO_DIR = Path(__file__).resolve().parent.parent / "webapp" / "img" / "portfolio"
IMG_ABOUT_DIR = Path(__file__).resolve().parent.parent / "webapp" / "img" / "about"

class NotDesignerError(PermissionError):
    """Попытка вызвать мутирующую функцию content_store не от имени DESIGNER_CHAT_ID."""


class UpstashKeyMissingError(RuntimeError):
    """DATA_FILENAMES-ключ отсутствует в Upstash, хотя MARKER_KEY уже
    подтверждает, что хранилище было полностью инициализировано раньше —
    значит ключ не "ещё не создан", а ПРОПАЛ (ручная ошибка в Upstash
    console, credentials указывают не на ту базу, потеря данных на стороне
    Redis). Реседить его локальным seed'ом здесь нельзя — это тихо
    потеряло бы production-данные (см. production-hardening аудит, P0-1)."""

    def __init__(self, filename: str):
        super().__init__(f"Upstash-ключ {filename!r} отсутствует, хотя storage уже был инициализирован ранее (marker присутствует)")
        self.filename = filename


def _require_designer(actor_chat_id: int | str) -> None:
    if not config.DESIGNER_CHAT_ID or str(actor_chat_id) != config.DESIGNER_CHAT_ID:
        raise NotDesignerError(f"chat_id={actor_chat_id!r} не совпадает с DESIGNER_CHAT_ID")


# ---- Хранилище data/*.json: локальные файлы, либо Upstash Redis (REST) ----
# На бесплатном Render (и большинстве бесплатных PaaS) файловая система
# эфемерна — любые правки, сделанные во время работы инстанса (заявки,
# правки через /admin), пропадают на следующем restart/redeploy. Если
# заданы UPSTASH_REDIS_REST_URL/TOKEN — каждый файл хранится как один
# JSON-блоб под ключом-именем файла в Redis, переживает любой redeploy.
# Без них — поведение как раньше, обычные локальные файлы (не нужен
# Upstash-аккаунт для локальной разработки).

MARKER_KEY = "design_assistant:storage_initialized"

DATA_FILENAMES = ("portfolio.json", "pricing.json", "faq.json", "about.json", "ui_config.json", "leads.json")

# Канонический порядок приобретения per-key locks — единственный источник
# истины для lock ordering (см. докстринг модуля). ЛЮБАЯ multi-key операция
# обязана брать локи через _lock(...) ниже, не напрямую через _locks[...] —
# _lock() сам сортирует по этому порядку, так что порядок аргументов на
# конкретном call site не может случайно нарушить инвариант.
_LOCK_ORDER: tuple[str, ...] = DATA_FILENAMES
_locks: dict[str, asyncio.Lock] = {name: asyncio.Lock() for name in _LOCK_ORDER}



_LOCK_TTL_MS = 120_000
_LOCK_WAIT_SECONDS = 25
_LOCK_NAMESPACE = "design_assistant:lock:"
_active_redis_tokens = contextvars.ContextVar("storage_redis_tokens", default={})
_RELEASE_LOCK_LUA = "if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) else return 0 end"
_RENEW_LOCK_LUA = "if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('PEXPIRE', KEYS[1], ARGV[2]) else return 0 end"
_FENCED_WRITE_LUA = "if redis.call('GET', KEYS[1]) == ARGV[1] then redis.call('SET', KEYS[2], ARGV[2]); return 1 else return 0 end"


class StorageLeaseLostError(RuntimeError):
    """Refuse stale Redis writes after losing a distributed lease."""


class StorageLockTimeoutError(TimeoutError):
    """An existing Redis writer holds the key too long."""


class _StorageLock:
    """Canonical local locks plus Redis per-key leases for multi-instance safety.

    Acquires locks in DATA_FILENAMES order; fenced writes check ownership
    *atomically* inside Redis. TTL permits recovery after process failure.
    """

    __slots__ = ("_filenames", "_local", "_remote", "_ctx", "_heartbeat")

    def __init__(self, *filenames: str):
        self._filenames = tuple(sorted(set(filenames), key=_LOCK_ORDER.index))
        self._local = []
        self._remote = {}
        self._ctx = None
        self._heartbeat = None

    async def __aenter__(self):
        try:
            for name in self._filenames:
                await _locks[name].acquire()
                self._local.append(name)
            if _upstash_enabled():
                loop = asyncio.get_running_loop()
                for name in self._filenames:
                    token = uuid.uuid4().hex
                    deadline = loop.time() + _LOCK_WAIT_SECONDS
                    while True:
                        result = await asyncio.to_thread(
                            _upstash_command, "SET", _LOCK_NAMESPACE + name,
                            token, "NX", "PX", _LOCK_TTL_MS,
                        )
                        if result == "OK":
                            self._remote[name] = token
                            break
                        if loop.time() >= deadline:
                            raise StorageLockTimeoutError("Redis lock busy: " + name)
                        await asyncio.sleep(0.1)
                self._ctx = _active_redis_tokens.set({**_active_redis_tokens.get(), **self._remote})
                self._heartbeat = asyncio.create_task(self._renew())
            return self
        except BaseException:
            await self._cleanup()
            raise

    async def _renew(self):
        while True:
            await asyncio.sleep(15)
            for name, token in self._remote.items():
                try:
                    result = await asyncio.to_thread(
                        _upstash_command, "EVAL", _RENEW_LOCK_LUA, 1,
                        _LOCK_NAMESPACE + name, token, _LOCK_TTL_MS,
                    )
                    if result != 1:
                        logger.error("Redis lease lost: %s", name)
                        return
                except Exception:
                    # Any eventual write is still guarded by the Lua fence.
                    logger.exception("Redis lease renewal failed for %s", name)

    async def _cleanup(self):
        if self._heartbeat is not None:
            self._heartbeat.cancel()
            try:
                await self._heartbeat
            except asyncio.CancelledError:
                pass
            self._heartbeat = None
        if self._ctx is not None:
            _active_redis_tokens.reset(self._ctx)
            self._ctx = None
        for name, token in reversed(list(self._remote.items())):
            try:
                await asyncio.to_thread(
                    _upstash_command, "EVAL", _RELEASE_LOCK_LUA, 1,
                    _LOCK_NAMESPACE + name, token,
                )
            except Exception:
                logger.exception("Redis lease release failed: %s", name)
        self._remote.clear()
        for name in reversed(self._local):
            _locks[name].release()
        self._local.clear()

    async def __aexit__(self, exc_type, exc, tb):
        await self._cleanup()
        return False


def _lock(*filenames: str) -> _StorageLock:
    return _StorageLock(*filenames)


def _upstash_enabled() -> bool:
    return bool(config.UPSTASH_REDIS_REST_URL and config.UPSTASH_REDIS_REST_TOKEN)


def is_redis_backed() -> bool:
    """Публичная обёртка над _upstash_enabled() — True, если data/*.json
    хранятся в Upstash Redis и переживают redeploy автоматически, False —
    обычные локальные файлы (эфемерны на бесплатном Render). Используется
    admin.py для формулировки бэкап-меню (Product Readiness batch,
    2026-08-22) — не отдельный источник истины, просто читает тот же
    признак, что и остальной модуль."""
    return _upstash_enabled()


def _upstash_command(*args: Any) -> Any:
    # Централизованное логирование сбоев (P2, production-hardening аудит):
    # это единственная точка, через которую проходят ВСЕ GET/SET (обычные
    # _read/_write, ensure_storage_initialized, backup) — логируем здесь
    # ОДИН раз на уровне WARNING и пробрасываем исходное исключение без
    # изменений (fail-loud не меняется). Логируем ТОЛЬКО args[0] (команда)
    # и args[1] (ключ/filename) — НИКОГДА args[2] (для SET это полное
    # содержимое файла: для leads.json — реальные контакты/payload
    # клиентов) и никогда сам токен (он есть только в headers запроса,
    # в лог не попадает).
    #
    # Остаётся ПОЛНОСТЬЮ синхронной (P1-1 design review, часть "ASYNC
    # STORAGE LAYER"): единственный async boundary — await asyncio.to_thread
    # вокруг ВЫЗОВА этой функции (см. _read/_write/ensure_storage_initialized
    # ниже), не переписывание её внутренней urllib-реализации. Никакого
    # module-level mutable state здесь нет (request собирается заново на
    # каждый вызов, ничего не переиспользуется между вызовами) — вызывать её
    # из worker-треда asyncio.to_thread безопасно без дополнительных мер.
    command = args[0]
    key = args[3] if command == "EVAL" and len(args) > 3 else (args[1] if len(args) > 1 else None)
    req = urllib.request.Request(
        config.UPSTASH_REDIS_REST_URL,
        data=json.dumps(list(args)).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {config.UPSTASH_REDIS_REST_TOKEN}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except Exception:
        logger.warning("Upstash %s failed: %s", command, key)
        raise
    if body.get("error"):
        logger.warning("Upstash %s failed: %s", command, key)
        raise RuntimeError(f"Upstash error on {command}: {body['error']}")
    return body.get("result")


def _read_local(filename: str) -> Any:
    with open(DATA_DIR / filename, "r", encoding="utf-8") as f:
        return json.load(f)


def _write_local(filename: str, data: Any) -> None:
    path = DATA_DIR / filename
    fd, tmp_path = tempfile.mkstemp(dir=DATA_DIR, prefix=f".{filename}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


async def _read(filename: str) -> Any:
    if not _upstash_enabled():
        return _read_local(filename)
    raw = await asyncio.to_thread(_upstash_command, "GET", filename)
    if raw is None:
        if await asyncio.to_thread(_upstash_command, "GET", MARKER_KEY) is not None:
            # MARKER_KEY есть — значит хранилище уже было полностью
            # инициализировано раньше (см. ensure_storage_initialized), а
            # значит "ключа нет" здесь означает не "ещё не создан", а
            # ПРОПАЛ. Реседить его локальным seed'ом нельзя — это тихо
            # потеряло бы production-данные (P0-1). Fail loud вместо этого.
            logger.error("Upstash key missing: %s", filename)
            raise UpstashKeyMissingError(filename)
        # MARKER_KEY ещё нет — редкая гонка с ещё не завершившимся
        # ensure_storage_initialized (например, самый первый запрос успел
        # прийти раньше вызова на старте) — это тот же случай первичной
        # инициализации, что и в ensure_storage_initialized, безопасно
        # досеять именно этот файл.
        data = _read_local(filename)
        inserted = await asyncio.to_thread(
            _upstash_command, "SET", filename, json.dumps(data, ensure_ascii=False), "NX",
        )
        if inserted != "OK":
            # Another instance won the concurrent first-seed race: use its
            # authoritative value instead of returning the stale local seed.
            current = await asyncio.to_thread(_upstash_command, "GET", filename)
            if current is None:
                raise UpstashKeyMissingError(filename)
            return json.loads(current)
        return data
    return json.loads(raw)


async def _write(filename: str, data: Any) -> None:
    if not _upstash_enabled():
        _write_local(filename, data)
        return
    serialized = json.dumps(data, ensure_ascii=False)
    token = _active_redis_tokens.get().get(filename)
    if token is not None:
        ok = await asyncio.to_thread(
            _upstash_command, "EVAL", _FENCED_WRITE_LUA, 2,
            _LOCK_NAMESPACE + filename, filename, token, serialized,
        )
        if ok != 1:
            raise StorageLeaseLostError("Refusing stale write for " + filename)
    else:
        # Startup seeding and low-level diagnostics use the unguarded API.
        # All normal production read-modify-write paths use _lock(filename).
        await asyncio.to_thread(_upstash_command, "SET", filename, serialized)




async def read_async(filename: str) -> Any:
    """Публичная точка входа для webserver.py::handle_public_data (Block
    2A) — теперь просто тонкий alias для _read, которая сама уже async и
    сама уже не блокирует event loop (P1-1 миграция). Единственный
    вызывающий код — handle_public_data; больше нигде использовать не
    нужно, публичный async-доступ ко ВСЕМ функциям хранилища теперь есть
    напрямую."""
    return await _read(filename)


async def ensure_storage_initialized() -> None:
    """Вызывается один раз при старте процесса (bot/main.py::main), ДО
    начала обработки апдейтов/HTTP-запросов. Eager batch-сид всех
    DATA_FILENAMES под единым persistent MARKER_KEY — решает гонку, которую
    давал бы ленивый per-file сид (как раньше в _read): разные файлы иначе
    получали бы свой "первый" GET в разные, непредсказуемые моменты (при
    первом реальном обращении к каждому конкретно), и общий marker,
    выставленный по самому первому из них, ошибочно принимал бы ещё не
    читанные файлы за "пропавшие" вместо "ещё не досеянные".

    MARKER_KEY выставляется СТРОГО последним шагом, только если весь цикл
    (проверка всех 6 ключей + досев отсутствующих) прошёл без единой
    ошибки — иначе при сбое (сеть, SET) можно было бы получить marker,
    который лжёт о том, что инициализация завершена, хотя часть файлов так
    и не появилась в Redis.

    Ни один уже существующий в Redis ключ не перезаписывается (SET —
    только если GET вернул None) — на уже работающей production-базе, где
    все 6 ключей реальны, это делает вызов идемпотентным no-op'ом,
    добавляющим только сам marker (безопасная миграция для уже
    задеплоенных инстансов, см. production-hardening аудит, P0-1).

    Без per-key locks: выполняется до site.start()/dp.start_polling(),
    когда конкурентного трафика ещё физически нет — блокировать здесь
    нечего от чего защищать (P1-1 design review)."""
    if not _upstash_enabled():
        return
    logger.info("Storage: startup initialization started")
    try:
        if await asyncio.to_thread(_upstash_command, "GET", MARKER_KEY) is not None:
            logger.info("Storage: marker already present, skipping seed")
            return
        seeded = []
        for filename in DATA_FILENAMES:
            if await asyncio.to_thread(_upstash_command, "GET", filename) is None:
                data = _read_local(filename)
                await asyncio.to_thread(_upstash_command, "SET", filename, json.dumps(data, ensure_ascii=False), "NX")
                seeded.append(filename)
        await asyncio.to_thread(_upstash_command, "SET", MARKER_KEY, datetime.now(timezone.utc).isoformat())
    except Exception:
        logger.exception("Upstash initialization failed")
        raise
    logger.info("Storage: initialization completed, seeded=%s", seeded)


# ---- Кейсы портфолио (чтение — без ограничений, пишет только в Mini App/бота) ----

async def list_cases() -> list[dict]:
    return (await _read("portfolio.json"))["cases"]


async def list_portfolio_types() -> list[dict]:
    return (await _read("portfolio.json"))["types"]


def _next_case_id(cases: list[dict]) -> str:
    nums = []
    for c in cases:
        if c["id"].startswith("case_"):
            try:
                nums.append(int(c["id"].split("_", 1)[1]))
            except ValueError:
                pass
    return f"case_{max(nums, default=0) + 1}"


async def ensure_gallery_demo_case() -> None:
    """One owner-requested demo addition; never overwrite edits or resurrect removal."""
    async with _lock("portfolio.json"):
        data = await _read("portfolio.json")
        if data.get("gallery_demo_seeded_v1"):
            return
        if not any(case.get("id") == "gallery_demo" for case in data["cases"]):
            images = [f"img/gallery-demo/{name}.svg" for name in ("wide", "portrait", "long")]
            types = data.get("types", [])
            category = next((t["id"] for t in types if t["id"] == "landing"), types[0]["id"] if types else None)
            data["cases"].append({
                "id": "gallery_demo", "title": "Тестовая галерея — 3 формата",
                "type": category, "status": "published", "cover": images[0], "images": images,
                "task": "Демонстрационный кейс: горизонтальное изображение, постер и длинный макет. Проверьте превью, свайпы, увеличение и возврат.",
                "solution": "Это тестовые материалы, а не реальная работа из портфолио.",
                "result": "", "related_service": None,
            })
        data["gallery_demo_seeded_v1"] = True
        await _write("portfolio.json", data)


async def remove_production_demo_portfolio() -> None:
    """Remove only known sample cases, without touching owner content or media."""
    marker = "production_demo_portfolio_removed_v1"
    if (await _read("portfolio.json")).get(marker):
        return
    async with _lock("portfolio.json"):
        data = await _read("portfolio.json")
        if data.get(marker):
            return
        stock = {case["id"]: case for case in _read_local("portfolio.json")["cases"]}
        demo_ids = {"demo_pack_gallery", "gallery_demo", *("demo_pack_" + case_id for case_id in stock)}
        removed = {
            case["id"] for case in data["cases"]
            if case["id"] in demo_ids or (
                (sample := stock.get(case["id"])) is not None
                and case.get("title") == sample["title"] and case.get("cover") == sample["cover"]
            )
        }
        data["cases"] = [case for case in data["cases"] if case["id"] not in removed]
        if data.get("start_case_id") in removed:
            data.pop("start_case_id")
        if not any(_case_uses_type(case, "demo_pack") for case in data["cases"]):
            data["types"] = [
                kind for kind in data.get("types", [])
                if not (kind["id"] == "demo_pack" and kind.get("label") == "Демо")
            ]
        data[marker] = True
        await _write("portfolio.json", data)
        logger.info("Production demo cleanup removed %s portfolio cases", len(removed))


async def next_case_id() -> str:
    """Suggest an ID for the wizard; uniqueness is enforced when saving."""
    return _next_case_id(await list_cases())


class ExistingTelegramCaseError(ValueError):
    def __init__(self, case: dict):
        super().__init__("Пост уже привязан к кейсу.")
        self.case = case


def _telegram_case_sources(case: dict) -> set[str]:
    from bot.telegram_media import normalize_post_url

    values = [case.get("source_post_url"), *case.get("source_post_aliases", [])]
    for version in (case, case.get("_editor", {}).get("working", {})):
        if version.get("source_type") == "telegram_post":
            values.append(version.get("external_url"))
    return {url.lower() for value in values if value and (url := normalize_post_url(value))}


async def add_case(actor_chat_id: int | str, *, case_id: str, title: str, type_id: str, cover: str, task: str, related_service: str | None, source: dict | None = None) -> dict:
    _require_designer(actor_chat_id)
    async with _lock("portfolio.json"):
        data = await _read("portfolio.json")
        source = source or {}
        sources = _telegram_case_sources(source)
        if sources:
            for existing in data["cases"]:
                if sources & _telegram_case_sources(existing):
                    raise ExistingTelegramCaseError(existing)
        # A second wizard/import may have saved since next_case_id().
        # Allocate under the same storage lock as the actual write.
        if any(item["id"] == case_id for item in data["cases"]):
            case_id = _next_case_id(data["cases"])
        case = {
            "id": case_id,
            "title": title,
            "status": "draft",
            "type": type_id,
            "cover": cover,
            "images": [cover],
            "task": task,
            "solution": "",
            "result": "",
            "related_service": related_service,
            **{key: source[key] for key in ("source_type", "source_ref", "external_url") if key in source},
        }
        if sources:
            case["source_post_url"] = next(iter(sources))
        data["cases"].append(case)
        await _write("portfolio.json", data)
        return case



async def upsert_channel_case(
    *, channel_username: str, message_id: int, title: str, cover: str,
    media_group_id: str | None = None, images: list[str] | None = None,
    caption: str | None = None,
) -> tuple[dict, bool]:
    """One moderated draft per post/album; imports never erase curated fields."""
    channel_username = channel_username.lower()
    post_url = f"https://t.me/{channel_username}/{message_id}"
    group_key = f"{channel_username}:{media_group_id}" if media_group_id else None
    gallery = list(dict.fromkeys(images or [cover]))
    async with _lock("portfolio.json"):
        data = await _read("portfolio.json")
        for case in data["cases"]:
            if (group_key and case.get("source_group_key") == group_key) or post_url in _telegram_case_sources(case):
                if not case.get("source_post_url") or (group_key and post_url not in case.get("source_post_aliases", [])):
                    case.setdefault("source_post_url", post_url)
                    if group_key:
                        case["source_group_key"] = group_key
                        aliases = case.setdefault("source_post_aliases", [])
                        if post_url not in aliases:
                            aliases.append(post_url)
                    if "source_cover" not in case or case.get("status", "published") != "draft":
                        await _write("portfolio.json", data)
                        return case, False
                if "source_cover" not in case:
                    return case, False
                if case.get("status", "published") != "draft":
                    return case, False
                old_cover = case.get("source_cover", case.get("cover"))
                old_images = case.get("source_images", [old_cover])
                # Only replace imported defaults. The designer's edits win.
                if case.get("cover") == old_cover:
                    case["cover"] = cover
                if case.get("images") == old_images:
                    case["images"] = gallery
                if caption:
                    if case.get("title") == case.get("source_title"):
                        case["title"] = title
                    if case.get("task") == case.get("source_caption", "Демонстрационная публикация из Telegram-канала."):
                        case["task"] = caption
                    case["source_title"] = title
                    case["source_caption"] = caption
                case["source_cover"] = cover
                case["source_images"] = gallery
                if group_key:
                    case["source_group_key"] = group_key
                    # Canonical source stays on the first post, even if updates arrive out of order.
                    previous_id = int(case["source_post_url"].rsplit("/", 1)[1])
                    case["source_post_url"] = f"https://t.me/{channel_username}/{min(previous_id, message_id)}"
                await _write("portfolio.json", data)
                return case, False
        case_id = f"tg_{channel_username}_{message_id}"
        case = {
            "id": case_id, "title": title, "type": None, "featured": False,
            "status": "draft", "cover": cover, "images": gallery,
            "task": caption or "Демонстрационная публикация из Telegram-канала.",
            "solution": "", "result": "", "related_service": None,
            "source_post_url": post_url, "source_title": title,
            "source_cover": cover, "source_images": gallery,
            "source_caption": caption or "Демонстрационная публикация из Telegram-канала.",
        }
        if group_key:
            case["source_group_key"] = group_key
            case["source_post_aliases"] = [post_url]
        data["cases"].append(case)
        await _write("portfolio.json", data)
        return case, True

PORTFOLIO_STATUSES = frozenset({"draft", "published", "unpublished", "rejected", "trashed"})


async def set_portfolio_start_case(actor_chat_id: int | str, case_id: str) -> bool:
    _require_designer(actor_chat_id)
    async with _lock("portfolio.json"):
        data = await _read("portfolio.json")
        case = _find_case(data, case_id)
        if case is None or case.get("status", "published") != "published":
            return False
        data["start_case_id"] = case_id
        await _write("portfolio.json", data)
        return True


async def set_case_status(actor_chat_id: int | str, case_id: str, status: str) -> bool:
    """Change visibility without destroying case data or associated images."""
    _require_designer(actor_chat_id)
    if status not in PORTFOLIO_STATUSES:
        raise ValueError("Invalid portfolio status")
    async with _lock("portfolio.json"):
        data = await _read("portfolio.json")
        case = _find_case(data, case_id)
        if case is None:
            return False
        current = case.get("status", "published")
        revision = case.get("_editor")
        can_rebase = revision and revision["base"] == editor_digest(_without_editor(case))
        if status == "trashed" and current != "trashed":
            case["status_before_trash"] = current
        elif current == "trashed" and status != "trashed":
            case.pop("status_before_trash", None)
        case["status"] = status
        if can_rebase:
            revision["base"] = editor_digest(_without_editor(case))
            revision["working"]["status"] = status
        if status != "published" and data.get("start_case_id") == case_id:
            data.pop("start_case_id")
        await _write("portfolio.json", data)
        return True


async def restore_trashed_case(actor_chat_id: int | str, case_id: str) -> bool:
    """Restore a trashed case to its previous visibility state."""
    _require_designer(actor_chat_id)
    async with _lock("portfolio.json"):
        data = await _read("portfolio.json")
        case = _find_case(data, case_id)
        if case is None or case.get("status") != "trashed":
            return False
        revision = case.get("_editor")
        can_rebase = revision and revision["base"] == editor_digest(_without_editor(case))
        previous = case.pop("status_before_trash", "draft")
        case["status"] = previous if previous in PORTFOLIO_STATUSES - {"trashed"} else "draft"
        if can_rebase:
            revision["base"] = editor_digest(_without_editor(case))
            revision["working"]["status"] = case["status"]
        await _write("portfolio.json", data)
        return True


async def update_case(actor_chat_id: int | str, case_id: str, stage: bool = False, **fields: Any) -> bool:
    """"cover" через это поле — быстрый путь "загрузить новую обложку":
    новое фото ДОБАВЛЯЕТСЯ в галерею (images) и становится cover, но не
    стирает остальные изображения кейса — за полным управлением галереей
    (добавить/удалить/переставить/назначить обложку без загрузки) см.
    add_case_image / remove_case_image / reorder_case_image / set_case_cover.

    Batch 3 — при замене cover через это поле старый cover (если он
    отличается от нового и был R2-объектом) удаляется из R2 ПОСЛЕ успешной
    записи portfolio.json, вне lock'а (тот же принцип, что и в
    import_backup_bytes Phase 3 — изображения не часть Upstash-транзакции,
    их удаление best-effort и не должно продлевать критическую секцию).
    Иначе каждая повторная загрузка обложки (уникальный ключ на файл, см.
    r2_storage.generate_object_key) оставляла бы предыдущий объект сиротой."""
    _require_designer(actor_chat_id)
    old_cover: str | None = None
    found = False
    async with _lock("portfolio.json"):
        data = await _read("portfolio.json")
        for c in data["cases"]:
            if c["id"] == case_id:
                c = _editable_case(data, case_id, start=stage)
                found = True
                if "cover" in fields and fields["cover"] != c.get("cover"):
                    old_cover = c.get("cover")
                # Replacing the cover keeps the previous image in the gallery.
                # Keep its archive reference too, so cleanup cannot break that image.
                if c.get("cover") and c.get("source_ref") and "source_ref" in fields:
                    c.setdefault("image_refs", {})[c["cover"]] = c["source_ref"]
                c.update(fields)
                if "cover" in fields:
                    images = c.setdefault("images", [])
                    if fields["cover"] not in images:
                        images.append(fields["cover"])
                await _write("portfolio.json", data)
                break
    if old_cover:
        await _delete_unused_image(old_cover)
    return found


def _find_case(data: dict, case_id: str) -> dict | None:
    return next((c for c in data["cases"] if c["id"] == case_id), None)


async def add_case_image(
    actor_chat_id: int | str,
    case_id: str,
    image_path: str,
    *,
    set_as_cover: bool = False,
    archive_ref: str | None = None,
    stage: bool = False,
) -> bool:
    """archive_ref — ссылка на архивное сообщение, из которого получен
    image_path (см. bot/media_archive.py::build_source_ref). Хранится в
    case["image_refs"] — отдельном необязательном словаре
    {image_path: archive_ref}, а НЕ в самом images[]: тот остаётся списком
    строк, каким его читают Mini App, backup и все остальные операции.

    Почему словарь, а не второй список параллельно images[]: порядок
    галереи меняется reorder_case_image, и параллельный список пришлось бы
    переставлять синхронно — любой пропущенный случай молча привязал бы
    ссылку не к той картинке. Ключ по самому image_path такой синхронизации
    не требует вовсе.

    Почему не source_ref: то поле описывает ИСТОЧНИК ОБЛОЖКИ (upload /
    behance / telegram_post) и остаётся cover-only. Галерейная картинка
    обложкой не является.

    Кейсы без archive_ref (демо-картинки, старые данные) поля image_refs не
    получают вообще — оно появляется только тогда, когда действительно есть
    что в нём хранить."""
    _require_designer(actor_chat_id)
    async with _lock("portfolio.json"):
        data = await _read("portfolio.json")
        case = _editable_case(data, case_id, start=stage)
        if case is None:
            return False
        images = case.setdefault("images", [])
        if image_path not in images:
            images.append(image_path)
        if archive_ref:
            case.setdefault("image_refs", {})[image_path] = archive_ref
        if set_as_cover or not case.get("cover"):
            case["cover"] = image_path
        await _write("portfolio.json", data)
        return True


def case_image_ref(case: dict | None, image_path: str) -> str | None:
    """Архивная ссылка галерейной картинки, если она архивная.

    Единая точка чтения image_refs: хендлеры удаления должны узнать ссылку
    ДО того, как картинка исчезнет из portfolio.json (тот же порядок, что и
    у cover-обложки в cases_delete_do). Отсутствие поля, чужой тип и
    неархивные значения одинаково дают None — старые кейсы и легаси-пути
    проходят здесь без единой проверки на стороне вызывающего."""
    if not isinstance(case, dict):
        return None
    refs = case.get("image_refs")
    if not isinstance(refs, dict):
        return None
    ref = refs.get(image_path)
    return ref if isinstance(ref, str) and ref else None


def case_gallery_refs(case: dict | None) -> list[str]:
    """Все архивные ссылки галереи кейса — для уборки при удалении кейса."""
    if not isinstance(case, dict):
        return []
    refs = case.get("image_refs")
    if not isinstance(refs, dict):
        return []
    return [v for v in refs.values() if isinstance(v, str) and v]


async def remove_case_image(actor_chat_id: int | str, case_id: str, image_path: str, *, stage: bool = False) -> bool:
    """Если удаляемое изображение было обложкой — обложка автоматически
    переходит на первое оставшееся; если изображений не осталось вовсе —
    cover становится None (Mini App показывает пустое состояние, не
    сломанную картинку — см. renderCase()).

    Batch 3 — удаляемое изображение удаляется из R2 ПОСЛЕ успешной записи
    portfolio.json, вне lock'а (см. update_case выше — тот же принцип).
    r2_storage.delete_image сам не трогает legacy-локальные (демо SVG) пути."""
    _require_designer(actor_chat_id)
    async with _lock("portfolio.json"):
        data = await _read("portfolio.json")
        case = _editable_case(data, case_id, start=stage)
        if case is None or image_path not in case.get("images", []):
            return False
        case["images"] = [i for i in case["images"] if i != image_path]
        # Ссылка на архивное сообщение уходит вместе с картинкой: иначе в
        # image_refs копились бы записи про уже несуществующие изображения.
        # Само сообщение удаляет вызывающий хендлер — он единственный, у
        # кого есть bot (см. case_image_delete_do).
        refs = case.get("image_refs")
        if isinstance(refs, dict):
            refs.pop(image_path, None)
            if not refs:
                case.pop("image_refs", None)
        if case.get("cover") == image_path:
            case["cover"] = case["images"][0] if case["images"] else None
        await _write("portfolio.json", data)
    await _delete_unused_image(image_path)
    return True


async def reorder_case_image(actor_chat_id: int | str, case_id: str, image_path: str, direction: str, *, stage: bool = False) -> bool:
    """direction: "up" (раньше в галерее) | "down" (позже)."""
    _require_designer(actor_chat_id)
    async with _lock("portfolio.json"):
        data = await _read("portfolio.json")
        case = _editable_case(data, case_id, start=stage)
        if case is None or image_path not in case.get("images", []):
            return False
        images = case["images"]
        i = images.index(image_path)
        j = i - 1 if direction == "up" else i + 1
        if j < 0 or j >= len(images):
            return False
        images[i], images[j] = images[j], images[i]
        await _write("portfolio.json", data)
        return True


async def set_case_cover(actor_chat_id: int | str, case_id: str, image_path: str, *, stage: bool = False) -> bool:
    _require_designer(actor_chat_id)
    async with _lock("portfolio.json"):
        data = await _read("portfolio.json")
        case = _editable_case(data, case_id, start=stage)
        if case is None or image_path not in case.get("images", []):
            return False
        case["cover"] = image_path
        await _write("portfolio.json", data)
        return True


async def update_case_category(actor_chat_id: int | str, case_id: str, new_type_id: str, *, stage: bool = False) -> bool:
    """Меняет категорию существующего кейса — раньше это было возможно
    только при создании. related_service подставляется из дефолта НОВОЙ
    категории только если у кейса он либо не задан, либо совпадал с
    дефолтом СТАРОЙ категории (то есть ранее не был выбран вручную) —
    осознанно выбранная связь с услугой при смене категории не стирается."""
    _require_designer(actor_chat_id)
    async with _lock("portfolio.json"):
        data = await _read("portfolio.json")
        case = _editable_case(data, case_id, start=stage)
        if case is None:
            return False
        old_type_id = case.get("type")
        old_default = next((t.get("related_service") for t in data["types"] if t["id"] == old_type_id), None)
        new_default = next((t.get("related_service") for t in data["types"] if t["id"] == new_type_id), None)
        if not case.get("related_service") or case.get("related_service") == old_default:
            case["related_service"] = new_default
        case["type"] = new_type_id
        await _write("portfolio.json", data)
        return True


# ---- Разделы содержимого кейса (sections) ----
# Гибкая структура вместо жёстких task/solution/result — разные типы
# кейсов (лендинг/брендинг/UX-UI/графика) описываются по-разному. Кейсы без
# sections (пока не мигрированы) продолжают рендериться по task/solution/
# result как раньше — см. backward-compatible рендер в webapp/js/app.js.

async def add_case_section(actor_chat_id: int | str, case_id: str, *, section_type: str, title: str, content: str = "", images: list[str] | None = None, stage: bool = False) -> bool:
    _require_designer(actor_chat_id)
    async with _lock("portfolio.json"):
        data = await _read("portfolio.json")
        case = _editable_case(data, case_id, start=stage)
        if case is None:
            return False
        section: dict[str, Any] = {"type": section_type, "title": title}
        if section_type == "gallery":
            section["images"] = images or []
        else:
            section["content"] = content
        case.setdefault("sections", []).append(section)
        await _write("portfolio.json", data)
        return True


async def update_case_section(actor_chat_id: int | str, case_id: str, index: int, stage: bool = False, **fields: Any) -> bool:
    _require_designer(actor_chat_id)
    async with _lock("portfolio.json"):
        data = await _read("portfolio.json")
        case = _editable_case(data, case_id, start=stage)
        if case is None:
            return False
        sections = case.get("sections", [])
        if not (0 <= index < len(sections)):
            return False
        sections[index].update(fields)
        await _write("portfolio.json", data)
        return True


async def add_case_section_image(
    actor_chat_id: int | str,
    case_id: str,
    index: int,
    image_path: str,
    *,
    archive_ref: str | None = None,
    stage: bool = False,
) -> bool:
    """Добавляет изображение в gallery-секцию и запоминает его архивную
    ссылку — ровно тем же механизмом, что и верхнеуровневая галерея.

    Ссылка кладётся в тот же case["image_refs"], а не в отдельный словарь
    внутри секции: ключ там — сам путь картинки, а пути уникальны в
    пределах кейса, поэтому один словарь корректно обслуживает и галерею,
    и секции. Побочная выгода — удаление кейса уже убирает архивные
    сообщения через case_gallery_refs(), и секционные картинки попадают
    туда автоматически, без второго места для уборки.

    Раньше этот путь шёл через save_case_photo -> локальный диск Render:
    R2 в production не сконфигурирован, а диск там эфемерный, поэтому
    картинка исчезала при следующем деплое, оставляя в sections[].images
    ссылку на несуществующий файл."""
    _require_designer(actor_chat_id)
    async with _lock("portfolio.json"):
        data = await _read("portfolio.json")
        case = _editable_case(data, case_id, start=stage)
        if case is None:
            return False
        sections = case.get("sections", [])
        if not (0 <= index < len(sections)):
            return False
        images = sections[index].setdefault("images", [])
        if image_path not in images:
            images.append(image_path)
        if archive_ref:
            case.setdefault("image_refs", {})[image_path] = archive_ref
        await _write("portfolio.json", data)
        return True


async def remove_case_section_image(actor_chat_id: int | str, case_id: str, index: int, img_index: int, *, stage: bool = False) -> bool:
    """Batch 3 — удаление ОДНОГО изображения из gallery-секции, с R2-cleanup
    (тот же принцип, что и remove_case_image для верхнеуровневой галереи).
    Раньше это делалось напрямую через update_case_section(images=remaining)
    в bot/handlers/admin.py::case_section_remove_image — что убирало ссылку
    из JSON, но никогда не удаляло сам файл; вынесено сюда отдельной
    функцией, т.к. update_case_section — общий **fields-сеттер (title/
    content и т.п.), ему не место знать про R2."""
    _require_designer(actor_chat_id)
    removed_path: str | None = None
    async with _lock("portfolio.json"):
        data = await _read("portfolio.json")
        case = _editable_case(data, case_id, start=stage)
        if case is None:
            return False
        sections = case.get("sections", [])
        if not (0 <= index < len(sections)):
            return False
        images = sections[index].get("images", [])
        if not (0 <= img_index < len(images)):
            return False
        removed_path = images[img_index]
        sections[index]["images"] = [img for i, img in enumerate(images) if i != img_index]
        # Архивная ссылка уходит вместе с картинкой (см. add_case_section_image).
        # Само сообщение удаляет вызывающий хендлер — у него есть bot.
        refs = case.get("image_refs")
        if isinstance(refs, dict):
            refs.pop(removed_path, None)
            if not refs:
                case.pop("image_refs", None)
        await _write("portfolio.json", data)
    if removed_path:
        await _delete_unused_image(removed_path)
    return True


async def delete_case_section(actor_chat_id: int | str, case_id: str, index: int, *, stage: bool = False) -> bool:
    """Batch 3 — если удаляемая секция была gallery-типа, её images (см.
    add_case_section) удаляются из R2 после успешной записи (тот же
    принцип, что и в delete_case выше)."""
    _require_designer(actor_chat_id)
    removed_images: list[str] = []
    async with _lock("portfolio.json"):
        data = await _read("portfolio.json")
        case = _editable_case(data, case_id, start=stage)
        if case is None:
            return False
        sections = case.get("sections", [])
        if not (0 <= index < len(sections)):
            return False
        removed_images = sections[index].get("images", [])
        del sections[index]
        await _write("portfolio.json", data)
    for path in removed_images:
        await _delete_unused_image(path)
    return True


async def reorder_case_section(actor_chat_id: int | str, case_id: str, index: int, direction: str, *, stage: bool = False) -> bool:
    _require_designer(actor_chat_id)
    async with _lock("portfolio.json"):
        data = await _read("portfolio.json")
        case = _editable_case(data, case_id, start=stage)
        if case is None:
            return False
        sections = case.get("sections", [])
        j = index - 1 if direction == "up" else index + 1
        if not (0 <= index < len(sections)) or not (0 <= j < len(sections)):
            return False
        sections[index], sections[j] = sections[j], sections[index]
        await _write("portfolio.json", data)
        return True


async def delete_case(actor_chat_id: int | str, case_id: str, *, only_trashed: bool = False) -> bool:
    """Batch 3 — удаляет из R2 ВСЕ изображения кейса: и верхнеуровневую
    галерею (case["images"], всегда включает cover — см. add_case/
    update_case/add_case_image), и images каждой gallery-секции (отдельный,
    независимый список — см. add_case_section/update_case_section). Сбор
    путей и запись portfolio.json — под lock'ом; сами R2-удаления — после,
    best-effort (тот же принцип, что и в update_case/remove_case_image)."""
    _require_designer(actor_chat_id)
    image_paths: list[str] = []
    async with _lock("portfolio.json"):
        data = await _read("portfolio.json")
        case = _find_case(data, case_id)
        if case is None or (only_trashed and case.get("status") != "trashed"):
            return False
        image_paths.extend(case.get("images", []))
        for section in case.get("sections", []):
            image_paths.extend(section.get("images", []))
        working = case.get("_editor", {}).get("working", {})
        image_paths.extend(working.get("images", []))
        for section in working.get("sections", []):
            image_paths.extend(section.get("images", []))
        data["cases"] = [c for c in data["cases"] if c["id"] != case_id]
        if data.get("start_case_id") == case_id:
            data.pop("start_case_id")
        await _write("portfolio.json", data)
    for path in set(image_paths):
        await _delete_unused_image(path)
    return True


async def save_case_photo(actor_chat_id: int | str, bot: Any, file_id: str, case_id: str) -> str:
    """case_id приходит из admin callback data (см. cases_edit_picked в
    handlers/admin.py) без проверки, что такой кейс вообще существует —
    Path(...).name берёт только последний компонент пути, тем же паттерном,
    что уже используется для zip-slip защиты в import_backup_bytes: обычный
    "case_N"/"case_N_<hex>" не меняется, а "../../x" или абсолютный путь не
    может вывести запись за пределы IMG_PORTFOLIO_DIR (Product Readiness
    audit, Batch 3).

    Batch 3 (persistent media): если R2 сконфигурирован — загружаем байты в
    R2 (уникальный ключ на каждый вызов, см. r2_storage.generate_object_key)
    и возвращаем ПОЛНЫЙ публичный URL; неудача R2-загрузки (R2UploadError)
    НАМЕРЕННО не перехватывается здесь и долетает до вызывающего
    admin-хендлера как есть — никакого тихого fallback на локальный диск,
    когда R2 сконфигурирован (Batch 3 product decision: иначе portfolio.json
    указывал бы на файл, реально существующий только на эфемерном диске
    Render — ложный success). Если R2 НЕ сконфигурирован (локальная
    разработка) — прежнее поведение: запись на локальный диск, без изменений."""
    _require_designer(actor_chat_id)
    file = await bot.get_file(file_id)
    ext = Path(file.file_path).suffix or ".jpg"
    if r2_storage.is_configured():
        buf = await bot.download_file(file.file_path)
        content_type = mimetypes.guess_type(f"x{ext}")[0] or "application/octet-stream"
        key = r2_storage.generate_object_key("portfolio", Path(case_id).name, ext)
        return await r2_storage.upload_image(key, buf.read(), content_type)
    safe_case_id = Path(case_id).name
    filename = f"{safe_case_id}{ext}"
    dest = IMG_PORTFOLIO_DIR / filename
    await bot.download_file(file.file_path, destination=dest)
    return f"img/portfolio/{filename}"


# ---- FAQ ----

async def list_faq() -> list[dict]:
    return (await _read("faq.json"))["faq"]


async def add_faq(actor_chat_id: int | str, question: str, answer: str) -> dict:
    _require_designer(actor_chat_id)
    async with _lock("faq.json"):
        data = await _read("faq.json")
        new_id = max((i["id"] for i in data["faq"]), default=0) + 1
        item = {"id": new_id, "question": question, "type": "static", "answer": answer, "needs_review": False}
        data["faq"].append(item)
        await _write("faq.json", data)
        return item


async def update_faq(actor_chat_id: int | str, faq_id: int, **fields: Any) -> bool:
    _require_designer(actor_chat_id)
    async with _lock("faq.json"):
        data = await _read("faq.json")
        for item in data["faq"]:
            if item["id"] == faq_id:
                item.update(fields)
                item["needs_review"] = False
                await _write("faq.json", data)
                return True
        return False


async def delete_faq(actor_chat_id: int | str, faq_id: int) -> bool:
    _require_designer(actor_chat_id)
    async with _lock("faq.json"):
        data = await _read("faq.json")
        before = len(data["faq"])
        data["faq"] = [i for i in data["faq"] if i["id"] != faq_id]
        if len(data["faq"]) == before:
            return False
        await _write("faq.json", data)
        return True


# ---- Обо мне ----

async def get_about() -> dict:
    return await _read("about.json")


ABOUT_EDITABLE_FIELDS = frozenset({
    "name", "tagline", "location", "experience_years", "experience_text", "approach",
    "specialization", "skills", "tools", "avatar", "experience",
})


async def update_about_field(actor_chat_id: int | str, field: str, value: Any) -> bool:
    """Batch 3 — при замене "avatar" старое значение (если это был R2-объект)
    удаляется после успешной записи (тот же принцип, что и update_case для
    cover — уникальный ключ на каждую загрузку, см. save_about_photo, иначе
    каждая новая аватарка оставляла бы предыдущую сиротой в R2)."""
    _require_designer(actor_chat_id)
    old_avatar: str | None = None
    async with _lock("about.json"):
        data = await _read("about.json")
        if field not in data and field not in ABOUT_EDITABLE_FIELDS:
            return False
        if field == "avatar" and value != data.get("avatar"):
            old_avatar = data.get("avatar")
        data[field] = value
        data["needs_review_fields"] = [f for f in data.get("needs_review_fields", []) if f != field]
        await _write("about.json", data)
    if old_avatar:
        await r2_storage.delete_image(old_avatar)
    return True


async def set_about_avatar(actor_chat_id: int | str, url: str, archive_ref: str | None = None) -> str | None:
    """Аватар «Обо мне» + архивная ссылка на него. Возвращает ПРЕЖНЮЮ
    архивную ссылку, чтобы вызывающий хендлер убрал осиротевшее сообщение.

    Отдельная функция, а не update_about_field("avatar_ref", ...): тот
    сеттер по контракту отказывается писать поле, которого ещё нет в
    about.json (`if field not in data: return False`), а avatar_ref у
    существующих данных отсутствует. Плюс avatar и ссылка на него обязаны
    меняться одной записью — иначе при сбое между двумя вызовами ссылка
    указывала бы не на ту картинку.

    avatar_ref — необязательное поле: у демо-плейсхолдера и старых данных
    его нет, и это штатное состояние (см. case["image_refs"])."""
    _require_designer(actor_chat_id)
    async with _lock("about.json"):
        data = await _read("about.json")
        old_ref = data.get("avatar_ref")
        data["avatar"] = url
        if archive_ref:
            data["avatar_ref"] = archive_ref
        else:
            data.pop("avatar_ref", None)
        data["needs_review_fields"] = [f for f in data.get("needs_review_fields", []) if f != "avatar"]
        await _write("about.json", data)
    return old_ref if isinstance(old_ref, str) and old_ref else None


async def add_about_experience(actor_chat_id: int | str, *, role: str, company: str, period: str, description: str = "") -> bool:
    _require_designer(actor_chat_id)
    async with _lock("about.json"):
        data = await _read("about.json")
        data.setdefault("experience", []).append({"role": role, "company": company, "period": period, "description": description})
        await _write("about.json", data)
        return True


async def update_about_experience(actor_chat_id: int | str, index: int, **fields: Any) -> bool:
    _require_designer(actor_chat_id)
    async with _lock("about.json"):
        data = await _read("about.json")
        entries = data.get("experience", [])
        if not (0 <= index < len(entries)):
            return False
        entries[index].update(fields)
        await _write("about.json", data)
        return True


async def delete_about_experience(actor_chat_id: int | str, index: int) -> bool:
    _require_designer(actor_chat_id)
    async with _lock("about.json"):
        data = await _read("about.json")
        entries = data.get("experience", [])
        if not (0 <= index < len(entries)):
            return False
        del entries[index]
        await _write("about.json", data)
        return True


async def save_about_photo(actor_chat_id: int | str, bot: Any, file_id: str) -> str:
    """Batch 3 (persistent media) — тот же принцип, что и save_case_photo:
    R2 сконфигурирован -> загружаем туда, ошибка (R2UploadError) долетает до
    вызывающего кода как есть, без тихого fallback на локальный диск. R2 не
    сконфигурирован (локальная разработка) -> прежнее поведение."""
    _require_designer(actor_chat_id)
    file = await bot.get_file(file_id)
    ext = Path(file.file_path).suffix or ".jpg"
    if r2_storage.is_configured():
        buf = await bot.download_file(file.file_path)
        content_type = mimetypes.guess_type(f"x{ext}")[0] or "application/octet-stream"
        key = r2_storage.generate_object_key("about", "avatar", ext)
        return await r2_storage.upload_image(key, buf.read(), content_type)
    filename = f"avatar{ext}"
    dest = IMG_ABOUT_DIR / filename
    await bot.download_file(file.file_path, destination=dest)
    return f"img/about/{filename}"


# ---- Услуги калькулятора ----

async def list_services(*, live: bool = False) -> list[dict]:
    data = await _read("pricing.json")
    return (data if live else _pricing_working(data))["services"]


async def get_service(service_id: str) -> dict | None:
    return next((s for s in await list_services() if s["id"] == service_id), None)


async def next_service_id() -> str:
    """Встроенные услуги (LEND, SITE...) имеют смысловые id — для новых,
    добавленных админом, генерируем нейтральный SVC_N, чтобы не гадать с
    транслитерацией названия."""
    stored = await _read("pricing.json")
    data = _pricing_working(stored)
    nums = []
    for s in data["services"]:
        if s["id"].startswith("SVC_"):
            try:
                nums.append(int(s["id"].split("_", 1)[1]))
            except ValueError:
                pass
    return f"SVC_{max(nums, default=0) + 1}"


async def add_service(actor_chat_id: int | str, *, service_id: str, name: str, base_price: float, term_min: float, term_max: float, includes: str, stage: bool = False) -> dict:
    _require_designer(actor_chat_id)
    async with _lock("pricing.json"):
        stored = await _read("pricing.json")
        data = _pricing_working(stored, start=stage)
        service = {
            "id": service_id,
            "name": name,
            "base_price": base_price,
            "term_min": term_min,
            "term_max": term_max,
            "includes": includes,
        }
        data["services"].append(service)
        await _write("pricing.json", stored)
        return service


async def update_service(actor_chat_id: int | str, service_id: str, stage: bool = False, **fields: Any) -> bool:
    _require_designer(actor_chat_id)
    async with _lock("pricing.json"):
        stored = await _read("pricing.json")
        data = _pricing_working(stored, start=stage)
        for s in data["services"]:
            if s["id"] == service_id:
                s.update(fields)
                await _write("pricing.json", stored)
                return True
        return False


async def delete_service(actor_chat_id: int | str, service_id: str, *, stage: bool = False) -> bool:
    """Удаляет услугу вместе с её опциями. Кейсы портфолио и категории
    портфолио, ссылавшиеся на неё через related_service, не удаляются —
    просто теряют автоподстановку услуги (related_service -> None), и там,
    и там: иначе после удаления услуги в data остался бы related_service,
    указывающий на несуществующую услугу — referential integrity.

    Multi-key (Tier 2, P1-1/P2-7 design review): pricing.json И
    portfolio.json — оба лока приобретаются ДО первого чтения, в
    каноническом порядке (portfolio раньше pricing в _LOCK_ORDER), хотя
    сама бизнес-логика по-прежнему обрабатывает pricing.json первым —
    порядок приобретения locks и порядок I/O намеренно разные (см. докстринг
    модуля): конкурентный reader не может увидеть состояние "услуга уже
    удалена из pricing.json, но related_service в portfolio.json ещё не
    обнулён"."""
    _require_designer(actor_chat_id)
    async with _lock("portfolio.json", "pricing.json"):
        stored = await _read("pricing.json")
        data = _pricing_working(stored, start=stage)
        before = len(data["services"])
        data["services"] = [s for s in data["services"] if s["id"] != service_id]
        if len(data["services"]) == before:
            return False
        data["options"] = [o for o in data["options"] if o["service_id"] != service_id]
        for g in data.get("groups", []):
            g["service_ids"] = [sid for sid in g["service_ids"] if sid != service_id]
        await _write("pricing.json", stored)

        if "_editor" in stored:
            return True
        portfolio = await _read("portfolio.json")
        changed = False
        for c in portfolio["cases"]:
            if c.get("related_service") == service_id:
                c["related_service"] = None
                changed = True
        for t in portfolio["types"]:
            if t.get("related_service") == service_id:
                t["related_service"] = None
                changed = True
        if changed:
            await _write("portfolio.json", portfolio)
        return True


# ---- Опции услуг ----

async def list_options(service_id: str) -> list[dict]:
    return [o for o in _pricing_working(await _read("pricing.json"))["options"] if o["service_id"] == service_id]


async def next_option_id(service_id: str) -> str:
    stored = await _read("pricing.json")
    data = _pricing_working(stored)
    nums = []
    prefix = f"{service_id}_"
    for o in data["options"]:
        if o["id"].startswith(prefix):
            try:
                nums.append(int(o["id"][len(prefix):]))
            except ValueError:
                pass
    return f"{prefix}{max(nums, default=0) + 1}"


async def add_option(actor_chat_id: int | str, *, option_id: str, service_id: str, name: str, price: float, days: float, multipliable: bool, stage: bool = False) -> dict:
    _require_designer(actor_chat_id)
    async with _lock("pricing.json"):
        stored = await _read("pricing.json")
        data = _pricing_working(stored, start=stage)
        option = {
            "service_id": service_id,
            "id": option_id,
            "name": name,
            "price": price,
            "days": days,
            "multipliable": multipliable,
        }
        data["options"].append(option)
        await _write("pricing.json", stored)
        return option


async def update_option(actor_chat_id: int | str, option_id: str, stage: bool = False, **fields: Any) -> bool:
    _require_designer(actor_chat_id)
    async with _lock("pricing.json"):
        stored = await _read("pricing.json")
        data = _pricing_working(stored, start=stage)
        for o in data["options"]:
            if o["id"] == option_id:
                o.update(fields)
                await _write("pricing.json", stored)
                return True
        return False


async def delete_option(actor_chat_id: int | str, option_id: str, *, stage: bool = False) -> bool:
    _require_designer(actor_chat_id)
    async with _lock("pricing.json"):
        stored = await _read("pricing.json")
        data = _pricing_working(stored, start=stage)
        before = len(data["options"])
        data["options"] = [o for o in data["options"] if o["id"] != option_id]
        if len(data["options"]) == before:
            return False
        await _write("pricing.json", stored)
        return True


# ---- Коэффициенты и округление вилки ----

async def get_pricing_rules() -> dict:
    stored = await _read("pricing.json")
    data = _pricing_working(stored)
    return {"coefficients": data["coefficients"], "rounding": data["rounding"]}


async def update_coefficient(actor_chat_id: int | str, key: str, multiplier: float, *, stage: bool = False) -> bool:
    _require_designer(actor_chat_id)
    async with _lock("pricing.json"):
        stored = await _read("pricing.json")
        data = _pricing_working(stored, start=stage)
        if key not in data["coefficients"]:
            return False
        data["coefficients"][key]["multiplier"] = multiplier
        await _write("pricing.json", stored)
        return True


async def update_rounding(actor_chat_id: int | str, field: str, value: float, *, stage: bool = False) -> bool:
    _require_designer(actor_chat_id)
    async with _lock("pricing.json"):
        stored = await _read("pricing.json")
        data = _pricing_working(stored, start=stage)
        if field not in data["rounding"]:
            return False
        data["rounding"][field] = value
        await _write("pricing.json", stored)
        return True


# ---- Категории портфолио ----

async def default_related_service_for_type(type_id: str) -> str | None:
    """Дефолтная услуга для новых кейсов в категории — читается из
    data/portfolio.json -> types[].related_service (задаётся в /admin ->
    Категории портфолио -> Похожая услуга). Раньше бралась из захардкоженного
    словаря TYPE_TO_SERVICE и не работала для категорий, добавленных через
    /admin -> Категории портфолио -> Добавить, у которых просто не было
    записи в этом словаре."""
    for t in await list_portfolio_types():
        if t["id"] == type_id:
            return t.get("related_service")
    return None


async def update_portfolio_type_related_service(actor_chat_id: int | str, type_id: str, related_service: str | None) -> bool:
    _require_designer(actor_chat_id)
    async with _lock("portfolio.json"):
        data = await _read("portfolio.json")
        for t in data["types"]:
            if t["id"] == type_id:
                t["related_service"] = related_service
                await _write("portfolio.json", data)
                return True
        return False


def _validate_category_label(types: list[dict], label: str, *, current_id: str | None = None) -> str:
    label = " ".join(label.split())
    if not 1 <= len(label) <= 60:
        raise ValueError("Введите название категории от 1 до 60 символов.")
    if any(t["id"] != current_id and " ".join(t["label"].split()).casefold() == label.casefold() for t in types):
        raise ValueError("Категория с таким названием уже есть.")
    return label


def _next_portfolio_type_id(data: dict) -> str:
    nums = []
    for t in data["types"]:
        if t["id"].startswith("cat_"):
            try:
                nums.append(int(t["id"].split("_", 1)[1]))
            except ValueError:
                pass
    return f"cat_{max(nums, default=0) + 1}"


async def add_portfolio_type(actor_chat_id: int | str, *, label: str, type_id: str | None = None) -> dict:
    _require_designer(actor_chat_id)
    async with _lock("portfolio.json"):
        data = await _read("portfolio.json")
        label = _validate_category_label(data["types"], label)
        type_id = type_id or _next_portfolio_type_id(data)
        if any(t["id"] == type_id for t in data["types"]):
            raise ValueError("Категория с таким идентификатором уже есть.")
        type_entry = {"id": type_id, "label": label, "related_service": None}
        data["types"].append(type_entry)
        await _write("portfolio.json", data)
        return type_entry


async def rename_portfolio_type(actor_chat_id: int | str, type_id: str, new_label: str) -> bool:
    """Меняем только подпись, не id — иначе "type" во всех кейсах, которые
    уже используют эту категорию, перестанет на неё указывать."""
    _require_designer(actor_chat_id)
    async with _lock("portfolio.json"):
        data = await _read("portfolio.json")
        for t in data["types"]:
            if t["id"] == type_id:
                t["label"] = _validate_category_label(data["types"], new_label, current_id=type_id)
                await _write("portfolio.json", data)
                return True
        return False


def _case_uses_type(case: dict, type_id: str) -> bool:
    return case.get("type") == type_id or case.get("_editor", {}).get("working", {}).get("type") == type_id


async def count_cases_with_type(type_id: str) -> int:
    return sum(1 for c in await list_cases() if _case_uses_type(c, type_id))


async def delete_portfolio_type(actor_chat_id: int | str, type_id: str) -> bool:
    """Keep categories referenced by live, trashed or staged cases.

    Check references and remove the category under the same storage lock.
    """
    _require_designer(actor_chat_id)
    async with _lock("portfolio.json"):
        data = await _read("portfolio.json")
        if any(_case_uses_type(c, type_id) for c in data["cases"]):
            return False
        before = len(data["types"])
        data["types"] = [t for t in data["types"] if t["id"] != type_id]
        if len(data["types"]) == before:
            return False
        await _write("portfolio.json", data)
        return True


# ---- Видимость экранов (меню бота / таб-бар Mini App) ----

async def get_ui_config() -> dict:
    return await _read("ui_config.json")


APPEARANCE_DEFAULTS = {
    "brand_name": "Design Assistant",
    "brand_caption": "Дизайн · Сайты · Интерфейсы",
    "hero_title": "Дизайн для вашего следующего проекта.",
    "hero_description": "Интерфейсы, сайты и визуальные системы. Посмотрите работы и соберите предварительную оценку.",
    "hero_button": "Обсудить проект",
    "hero_visible": True,
}
APPEARANCE_LIMITS = {"brand_name": 40, "brand_caption": 80, "hero_title": 120,
                     "hero_description": 300, "hero_button": 32}


async def appearance_settings(*, draft: bool = False) -> dict:
    data = await get_ui_config()
    values = data.get("_appearance_draft") if draft else None
    return {**APPEARANCE_DEFAULTS, **(values if values is not None else data.get("appearance", {}))}


async def stage_appearance(actor_chat_id: int | str, key: str, value) -> None:
    _require_designer(actor_chat_id)
    if key == "hero_visible":
        if not isinstance(value, bool):
            raise ValueError("Нужно выбрать показать или скрыть.")
    elif key not in APPEARANCE_LIMITS or not isinstance(value, str) or not value.strip() or len(value.strip()) > APPEARANCE_LIMITS[key]:
        raise ValueError("Проверьте длину текста: пустое значение недопустимо.")
    else:
        value = value.strip()
    async with _lock("ui_config.json"):
        data = await _read("ui_config.json")
        working = {**APPEARANCE_DEFAULTS, **data.get("_appearance_draft", data.get("appearance", {}))}
        working[key] = value
        data["_appearance_draft"] = working
        await _write("ui_config.json", data)


async def finish_appearance(actor_chat_id: int | str, *, apply: bool, expected_digest: str) -> bool:
    _require_designer(actor_chat_id)
    async with _lock("ui_config.json"):
        data = await _read("ui_config.json")
        current = {**APPEARANCE_DEFAULTS, **data.get("_appearance_draft", data.get("appearance", {}))}
        if editor_digest(current)[:24] != expected_digest:
            raise ValueError("Оформление изменилось. Откройте предпросмотр заново.")
        draft = data.pop("_appearance_draft", None)
        if draft is None:
            return False
        if apply:
            data["appearance"] = draft
        await _write("ui_config.json", data)
        return True


async def set_menu_item_enabled(actor_chat_id: int | str, key: str, enabled: bool) -> bool:
    _require_designer(actor_chat_id)
    async with _lock("ui_config.json"):
        data = await _read("ui_config.json")
        if key not in data["menu"]:
            return False
        data["menu"][key] = enabled
        await _write("ui_config.json", data)
        return True


# ---- Готовность контента к показу реальным клиентам ----

# Обложки затравочных demo-кейсов называются img/portfolio/demo_case_N.svg
# (см. data/portfolio.json) — этот паттерн НЕ содержит подстроку "placeholder",
# поэтому старая общая проверка ниже их не ловила (Product Readiness audit,
# 2026-08-22). save_case_photo() всегда пишет реальные обложки как
# img/portfolio/{case_id}{ext}, а next_case_id() всегда генерирует "case_N" —
# значит паттерн demo_case_N никогда не встретится у настоящей загруженной
# обложки, проверка узкая и не даёт ложных срабатываний.
_DEMO_CASE_COVER_RE = re.compile(r"(?:^|/)demo_case_\d+\.\w+$")


async def content_readiness_summary() -> dict:
    """Сводка незавершённого клиент-facing контента — кейсы с обложкой-
    заглушкой, незаполненные поля "Обо мне", вопросы FAQ без финального
    ответа. Используется в /admin (см. handlers/admin.py), чтобы дизайнер
    не пропустил, что часть контента ещё не готова к показу клиентам —
    сами данные (needs_review / needs_review_fields / путь заглушки) уже
    существовали, но нигде не были собраны в одну сводку.

    Multi-key read-only: on Redis, use one atomic MGET of data and all
    three lease keys. When a writer holds a lease, fall back to the
    original locked snapshot so backup restore cannot produce mixed state."""
    if _upstash_enabled():
        names = ("portfolio.json", "about.json", "faq.json")
        # Redis MGET is atomic. All writers/restore hold fenced per-key
        # leases. A snapshot with no leases cannot be a mid-restore mix.
        # If any writer is active or a data key is missing, use the existing
        # locked path, retaining its missing-key/failure semantics.
        raw = await asyncio.to_thread(
            _upstash_command, "MGET", *(_LOCK_NAMESPACE + n for n in names), *names
        )
        if isinstance(raw, list) and len(raw) == 6 and all(v is None for v in raw[:3]) and all(v is not None for v in raw[3:]):
            portfolio, about, faq = (json.loads(v) for v in raw[3:])
            return _readiness_counts(portfolio["cases"], about, faq["faq"])
    async with _lock("portfolio.json", "about.json", "faq.json"):
        return _readiness_counts(await list_cases(), await get_about(), await list_faq())


def _readiness_counts(cases, about, faq) -> dict:
    return {
        "placeholder_cases": sum(
            1 for c in cases
            if "placeholder" in (c.get("cover") or "") or _DEMO_CASE_COVER_RE.search(c.get("cover") or "")
        ),
        "about_pending_fields": len(about.get("needs_review_fields", [])),
        "faq_pending": sum(1 for i in faq if i.get("needs_review")),
    }


# ---- Заявки (leads) ----
# Простое JSON-хранилище — не CRM и не БД: заявки по-прежнему в первую
# очередь приходят дизайнеру сообщением в чат (bot/lead.py), это хранилище
# добавляет только отдельный список/статусы в /admin поверх того же потока,
# без нового канала передачи данных.

LEAD_STATUSES = ("NEW", "VIEWED", "IN_PROGRESS", "WAITING_CLIENT", "DONE", "CANCELLED")

# "ACTIVE" — НЕ business-статус (не входит в LEAD_STATUSES, никогда не
# пишется в lead["status"], в LEAD_STATUSES-валидацию update_lead_status не
# участвует) — это чисто технический alias для list_leads(status=...),
# означающий "не завершено" (см. UX-аудит "Заявки как рабочая очередь",
# default view /admin -> Заявки). Единственное место, которое его понимает
# — сам list_leads() ниже.
ACTIVE_LEAD_STATUSES = ("NEW", "VIEWED", "IN_PROGRESS", "WAITING_CLIENT")

# DONE/CANCELLED — терминальные состояния для КЛИЕНТСКИХ write-путей (Batch 2:
# Closed lead lifecycle). Дизайнер по-прежнему может вручную вернуть заявку в
# любой статус через тот же update_lead_status (см. ниже) — это единственный
# способ "открыть" заявку заново, никакой отдельной reopen-логики не нужно:
# все проверки ниже читают lead["status"] в момент запроса, а не какой-то
# отдельный "закрыт когда-то" флаг.
TERMINAL_LEAD_STATUSES = ("DONE", "CANCELLED")


class LeadNotFoundError(Exception):
    """supplement/материал для несуществующего lead_id."""


class NotLeadOwnerError(Exception):
    """lead_id существует, но telegram.user_id (из validate_init_data) не
    совпадает с telegram.user_id заявки — попытка дополнить чужую заявку."""


class LeadClosedError(Exception):
    """lead_id существует и принадлежит клиенту, но заявка уже в терминальном
    статусе (DONE/CANCELLED) — клиентские write-пути (supplement, draft_id-
    апсерт брифа) для неё намеренно заблокированы (Batch 2 product decision:
    hard-block, без auto-reopen). lead_id — для логов/сообщения об ошибке."""

    def __init__(self, lead_id: int):
        super().__init__(lead_id)
        self.lead_id = lead_id


async def _read_leads() -> list[dict]:
    try:
        return (await _read("leads.json"))["leads"]
    except FileNotFoundError:
        return []


async def _write_leads(leads: list[dict]) -> None:
    # Both leads and owner-only projects live under one existing Redis key.
    # Preserve project ledger on ALL legacy lead writes (and restores).
    # Callers already hold _lock("leads.json"); the same fenced write
    # protects both arrays from multi-instance lost updates.
    try:
        document = await _read("leads.json")
    except FileNotFoundError:
        document = {}
    document["lead_id_highwater"] = max([document.get("lead_id_highwater", 0)] + [l["id"] for l in document.get("leads", [])] + [l["id"] for l in leads])
    document["leads"] = leads
    await _write("leads.json", document)


def _clear_other_awaiting(leads: list[dict], user_id: int, keep_lead_id: int) -> None:
    """Гарантирует, что в любой момент у ОДНОГО клиента максимум одна
    заявка помечена awaiting_tz_file=True. Раньше find_lead_awaiting_file
    выбирал "самую свежую" среди нескольких ожидающих заявок (max по id) —
    если у клиента параллельно две заявки ждут файл, входящий документ мог
    уйти не туда (см. аудит). Вместо угадывания в момент получения файла —
    не допускаем самого состояния неоднозначности: постановка новой заявки
    в ожидание файла всегда снимает ожидание со всех остальных заявок
    этого же клиента.

    Синхронная (P1-1 design review): чистая мутация уже прочитанного в
    памяти списка leads, никакого I/O — вызывается изнутри уже
    приобретённого leads.json lock в add_lead/add_lead_supplement, не берёт
    лок сама (не re-entrant-проблема, т.к. вообще не лочит)."""
    for l in leads:
        if l["id"] != keep_lead_id and l.get("telegram", {}).get("user_id") == user_id and l.get("awaiting_tz_file"):
            l["awaiting_tz_file"] = False
            l["awaiting_tz_file_source"] = None


async def add_lead(payload: dict, telegram: dict, calc_summary: dict | None = None, draft_id: str | None = None) -> dict:
    """Вызывается и из bot/webserver.py::handle_create_lead (основной путь,
    authenticated HTTP), и из bot/handlers/webapp.py::handle_webapp_data
    (legacy sendData() — оставлен как fallback) — не требует
    _require_designer, потому что это действие клиента, не дизайнера.
    draft_id (необязательный, из localStorage-черновика Mini App)
    используется для upsert: повторная отправка ТОГО ЖЕ ещё не изменённого
    черновика (например, из-за дублирующегося клика — см. аудит про
    submit idempotency) обновляет существующую заявку вместо создания
    дубликата — НЕ путать с supplement-режимом (add_lead_supplement ниже):
    draft_id живёt в localStorage клиента ДО первого успешного submit,
    supplement адресуется по lead_id уже ПОСЛЕ того, как заявка создана и
    localStorage-черновик очищен.

    Возвращаемый dict — это КОПИЯ сохранённой заявки с добавленным
    служебным ключом "created" (True — новая заявка, False — обновление
    существующей по draft_id). Ключ добавлен только в возвращаемое
    значение и не персистится (см. handle_create_lead — уведомлять
    владельца нужно только при реальном создании, не при каждом
    повторном/дублирующемся submit одного и того же черновика).

    awaiting_tz_file — persistent (переживает restart/redeploy через тот же
    Upstash-слой, что и вся заявка) замена FSM-состоянию
    BriefStates.awaiting_tz_file: раньше "жду файл от этого клиента"
    хранилось только в памяти процесса и терялось при рестарте; теперь это
    поле самой заявки, проверяется в handle_tz_file по telegram.user_id —
    см. find_lead_awaiting_file/mark_tz_file_received/record_lead_material
    ниже. awaiting_tz_file_source запоминает, каким действием клиент начал
    ждать файл ("new" — при создании заявки, "supplement" — из дополнения),
    чтобы materials[].source был точным, а не предположением.

    Tier 1 (P1-1 design review): весь read-modify-write под ОДНИМ
    приобретением leads.json lock, от _read_leads() до _write_leads()
    включительно — без этого два конкурентных add_lead() с РАЗНЫМИ
    draft_id могли бы оба вычислить один и тот же next_id из одного и того
    же устаревшего списка и потерять одну из двух заявок (lost update)."""
    async with _lock("leads.json"):
        leads = await _read_leads()
        awaiting_tz_file = bool(payload.get("attach_tz"))
        if draft_id:
            existing = next((l for l in leads if l.get("draft_id") == draft_id), None)
            if existing is not None:
                # draft_id — обычная строка из localStorage клиента, ничем не
                # подписана. Без этой проверки чужой (совпавший или подобранный)
                # draft_id тихо перезаписал бы payload/identity уже существующей
                # заявки (см. production-аудит, P1-2) — тот же класс ошибки, что
                # add_lead_supplement ниже уже ловит по lead_id; здесь то же самое
                # для draft_id-апсерта. Ничего не меняем и не пишем при коллизии.
                if existing.get("telegram", {}).get("user_id") != telegram.get("user_id"):
                    raise NotLeadOwnerError(existing["id"])
                if existing["status"] in TERMINAL_LEAD_STATUSES:
                    # Batch 2: тот же stale-draft_id сценарий, что и у
                    # add_lead_supplement ниже — клиент повторно шлёт (уже не
                    # актуальный) черновик на заявку, которую дизайнер успел
                    # закрыть. upsert в закрытую заявку не делаем — ничего не
                    # меняем и не пишем, вызывающий код (bot/webserver.py)
                    # покажет клиенту понятную ошибку вместо тихой перезаписи.
                    raise LeadClosedError(existing["id"])
                changed = existing.get("payload") != payload or existing.get("calc_summary") != calc_summary
                if changed:
                    previous = existing.get("designer_notification") or {}
                    existing["designer_notification"] = {
                        "revision": previous.get("revision", 0) + 1,
                        "state": "pending", "attempts": 0, "retry_after": None,
                    }
                existing.update(
                    payload=payload,
                    telegram=telegram,
                    calc_summary=calc_summary,
                    awaiting_tz_file=awaiting_tz_file,
                    awaiting_tz_file_source=("new" if awaiting_tz_file else None),
                    updated_at=datetime.now(timezone.utc).isoformat(),
                )
                if awaiting_tz_file:
                    _clear_other_awaiting(leads, telegram["user_id"], existing["id"])
                await _write_leads(leads)
                return {**existing, "created": False, "changed": changed}

        try:
            document = await _read("leads.json")
        except FileNotFoundError:
            document = {}
        next_id = max([document.get("lead_id_highwater", 0)] + [l["id"] for l in leads]) + 1
        lead = {
            "id": next_id,
            "draft_id": draft_id,
            "status": "NEW",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": None,
            "telegram": telegram,
            "payload": payload,
            "calc_summary": calc_summary,
            "designer_notification": {"revision": 1, "state": "pending", "attempts": 0, "retry_after": None},
            "awaiting_tz_file": awaiting_tz_file,
            "awaiting_tz_file_source": "new" if awaiting_tz_file else None,
            "supplements": [],
            "materials": [],
        }
        leads.append(lead)
        if awaiting_tz_file:
            _clear_other_awaiting(leads, telegram["user_id"], lead["id"])
        await _write_leads(leads)
        return {**lead, "created": True}


def _notification_record(lead: dict, supplement_id: int | None):
    if supplement_id is None:
        return lead.get("designer_notification")
    supplement = next((s for s in lead.get("supplements", []) if s["id"] == supplement_id), None)
    return supplement.get("designer_notification") if supplement else None


async def claim_designer_notification(lead_id: int, revision: int, supplement_id: int | None = None) -> dict | None:
    """Atomic claim across instances; "sending" leases expire after crashes."""
    async with _lock("leads.json"):
        leads = await _read_leads()
        lead = next((item for item in leads if item["id"] == lead_id), None)
        notice = _notification_record(lead, supplement_id) if lead else None
        if not notice or notice.get("revision") != revision or notice["state"] == "sent":
            return None
        now = datetime.now(timezone.utc)
        now_text = now.isoformat()
        if notice["state"] == "sending" and (notice.get("claim_until") or "") > now_text:
            return None
        if notice["state"] == "failed" and (notice.get("retry_after") or "") > now_text:
            return None
        notice["state"] = "sending"
        notice["claim_token"] = uuid.uuid4().hex
        notice["claim_until"] = (now + timedelta(seconds=120)).isoformat()
        await _write_leads(leads)
        return lead


async def finish_designer_notification(
    lead_id: int, revision: int, claim_token: str, state: str, supplement_id: int | None = None,
) -> bool:
    if state not in ("sent", "failed"):
        raise ValueError("Invalid notification status")
    async with _lock("leads.json"):
        leads = await _read_leads()
        lead = next((item for item in leads if item["id"] == lead_id), None)
        notice = _notification_record(lead, supplement_id) if lead else None
        if not notice or notice.get("revision") != revision or notice.get("claim_token") != claim_token:
            return False
        notice["attempts"] = notice.get("attempts", 0) + 1
        notice["state"] = state
        notice.pop("claim_token", None)
        notice.pop("claim_until", None)
        if state == "failed":
            delay = min(3600, 60 * 2 ** min(notice["attempts"] - 1, 6))
            notice["retry_after"] = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()
        else:
            notice["retry_after"] = None
        await _write_leads(leads)
        return True


async def pending_designer_notifications(limit: int = 20) -> list[tuple[dict, int | None]]:
    """Retry failed deliveries after backoff and crashed claims after expiry."""
    now = datetime.now(timezone.utc).isoformat()

    def due(notice):
        if not notice:
            return False
        state = notice.get("state")
        if state == "pending":
            return True
        if state == "failed":
            return not notice.get("retry_after") or notice["retry_after"] <= now
        if state == "sending":
            return not notice.get("claim_until") or notice["claim_until"] <= now
        return False

    pending = []
    for lead in await _read_leads():
        if due(lead.get("designer_notification")):
            pending.append((lead, None))
        for supplement in lead.get("supplements", []):
            if due(supplement.get("designer_notification")):
                pending.append((lead, supplement["id"]))
        if len(pending) >= limit:
            break
    return pending[:limit]


async def add_lead_supplement(
    lead_id: int, telegram: dict, fields: dict, wants_file: bool = False,
    *, request_id: str | None = None,
) -> tuple[dict, int]:
    """Дополнение к уже существующей заявке — НЕ трогает lead["payload"]
    (исходные ответы Order Builder остаются как есть), только добавляет
    append-only запись в lead["supplements"]. lead_id — единственный и
    достаточный идентификатор режима дополнения: в отличие от draft_id
    (который существует только в localStorage клиента ДО первого submit),
    lead_id уже известен клиенту из "Мои заявки" и однозначно указывает на
    конкретную, уже существующую заявку.

    Владение проверяется здесь, а не только на уровне HTTP-хендлера — тот
    же telegram.user_id, что уже сохранён на заявке (сам он туда попал из
    validate_init_data при создании), должен совпадать с текущим
    провалидированным user_id. LeadNotFoundError/NotLeadOwnerError — на
    хендлере превращаются в 404 (унифицированный ответ, см. production-
    аудит P2-11), тело чужой заявки клиенту не видно.

    Tier 1: весь read-modify-write под одним leads.json lock."""
    async with _lock("leads.json"):
        leads = await _read_leads()
        lead = next((l for l in leads if l["id"] == lead_id), None)
        if lead is None:
            raise LeadNotFoundError(lead_id)
        if lead.get("telegram", {}).get("user_id") != telegram.get("user_id"):
            raise NotLeadOwnerError(lead_id)
        if request_id:
            for supplement in lead.get("supplements", []):
                if supplement.get("request_id") == request_id:
                    return {**lead, "_supplement_replayed": True}, supplement["id"]
        if lead["status"] in TERMINAL_LEAD_STATUSES:
            # Batch 2 product decision: DONE/CANCELLED — терминальные для
            # клиента, hard-block без auto-reopen. Дизайнер вручную меняет
            # статус обратно (update_lead_status) — это единственный путь
            # снова разрешить supplement, отдельная reopen-логика не нужна.
            raise LeadClosedError(lead_id)

        supplements = lead.setdefault("supplements", [])
        next_supplement_id = max((s["id"] for s in supplements), default=0) + 1
        supplements.append({
            "id": next_supplement_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "fields": fields,
            **({"request_id": request_id} if request_id else {}),
            "designer_notification": {"revision": 1, "state": "pending", "attempts": 0, "retry_after": None},
        })
        lead["updated_at"] = datetime.now(timezone.utc).isoformat()
        if wants_file:
            lead["awaiting_tz_file"] = True
            lead["awaiting_tz_file_source"] = "supplement"
            _clear_other_awaiting(leads, telegram["user_id"], lead_id)
        await _write_leads(leads)
        return lead, next_supplement_id


async def record_lead_material(lead_id: int, file_id: str, file_unique_id: str, kind: str, source: str,
                               *, expected_user_id: int | None = None,
                               source_message_id: int | None = None) -> bool:
    """Сохраняет метаданные присланного клиентом файла (document/photo) НА
    заявке — раньше файл только пересылался владельцу через message.forward()
    и нигде не сохранялся, связь "файл ↔ заявка" существовала лишь на
    момент исполнения handle_tz_file и тут же терялась (см. аудит). Сам
    файл по-прежнему не скачивается и не хранится нами — только Telegram
    file_id/file_unique_id, этого достаточно, чтобы позже получить файл
    заново через Bot API (getFile), без Google Drive/S3 на этом этапе."""
    async with _lock("leads.json"):
        leads = await _read_leads()
        lead = next((l for l in leads if l["id"] == lead_id), None)
        if lead is None:
            return False
        if lead["status"] in TERMINAL_LEAD_STATUSES:
            # Batch 2 — последний рубеж на случай гонки (find_lead_awaiting_file
            # прочитан, пока заявка ещё была активна, а закрылась уже к моменту
            # этой записи): материал на закрытую заявку не сохраняем. Основной
            # путь блокировки — сам find_lead_awaiting_file ниже, эта проверка
            # его не заменяет, а подстраховывает.
            return False
        # The HTTP Mini App can move the attachment request to a different
        # lead while a Telegram worker is processing the previous snapshot.
        # Revalidate ownership and the waiting state inside the write lock.
        if expected_user_id is not None:
            if (lead.get("telegram", {}).get("user_id") != expected_user_id
                    or not lead.get("awaiting_tz_file")
                    or (lead.get("awaiting_tz_file_source") or "new") != source):
                return False
            if source_message_id is not None and any(
                l.get("telegram", {}).get("user_id") == expected_user_id
                and any(m.get("source_message_id") == source_message_id for m in l.get("materials", []))
                for l in leads
            ):
                return False
        materials = lead.setdefault("materials", [])
        materials.append({
            **({"source_message_id": source_message_id} if source_message_id is not None else {}),
            "file_id": file_id,
            "file_unique_id": file_unique_id,
            "kind": kind,
            "source": source,
            "received_at": datetime.now(timezone.utc).isoformat(),
        })
        lead["awaiting_tz_file"] = False
        lead["awaiting_tz_file_source"] = None
        lead["updated_at"] = datetime.now(timezone.utc).isoformat()
        await _write_leads(leads)
        return True


async def find_recorded_material(user_id: int, message_id: int) -> dict | None:
    """Identify a repeat delivery of a Telegram message; no cross-user lookup."""
    return next((
        lead for lead in await _read_leads()
        if lead.get("telegram", {}).get("user_id") == user_id
        and any(m.get("source_message_id") == message_id for m in lead.get("materials", []))
    ), None)


async def find_lead_awaiting_file(user_id: int) -> dict | None:
    """Для handle_tz_file (bot/handlers/webapp.py) — связывает присланный в
    чат документ/фото с правильной заявкой ТОЛЬКО по проверенному
    Telegram user_id (см. message.from_user.id — всегда надёжен, не
    initData, но тот же принцип "не доверять чужому id"). add_lead/
    add_lead_supplement поддерживают инвариант "максимум одна заявка этого
    клиента одновременно ждёт файл" (см. _clear_other_awaiting) — поэтому
    здесь больше НЕТ угадывания "самой свежей" среди нескольких кандидатов
    (см. аудит): при соблюдённом инварианте кандидат всего один, max()
    остаётся только защитой на случай уже существующих в хранилище данных,
    сохранённых до этого исправления.

    Статус DONE/CANCELLED исключён явно (Batch 2) — не только для заявок,
    закрытых ПОСЛЕ этого исправления (у них awaiting_tz_file уже снят самим
    update_lead_status), но и для уже существующих в data/leads.json закрытых
    заявок, у которых этот флаг мог остаться true с более раннего момента —
    без этой проверки здесь такая устаревшая запись по-прежнему находилась бы
    и файл клиента продолжал бы восприниматься как ожидаемый.

    Tier 0 — pure read, без lock (см. докстринг модуля)."""
    leads = [
        l for l in await _read_leads()
        if l.get("telegram", {}).get("user_id") == user_id
        and l.get("awaiting_tz_file")
        and l.get("status") not in TERMINAL_LEAD_STATUSES
    ]
    return max(leads, key=lambda l: l["id"], default=None)


async def mark_tz_file_received(lead_id: int) -> bool:
    """Снять ожидание файла БЕЗ записи материала — используется только для
    "Отменить" (bot/handlers/start.py::cmd_cancel). Получение реального
    файла идёт через record_lead_material (выше), которая сама снимает
    awaiting_tz_file — эта функция для него не нужна."""
    async with _lock("leads.json"):
        leads = await _read_leads()
        lead = next((l for l in leads if l["id"] == lead_id), None)
        if lead is None:
            return False
        lead["awaiting_tz_file"] = False
        lead["awaiting_tz_file_source"] = None
        lead["updated_at"] = datetime.now(timezone.utc).isoformat()
        await _write_leads(leads)
        return True


async def list_leads(status: str | None = None) -> list[dict]:
    """Для /admin -> Заявки. status="ACTIVE" — см. ACTIVE_LEAD_STATUSES
    выше (не персистентный статус, чисто фильтр по НЕ-завершённым).

    Сортировка — updated_at DESC, фолбэк created_at, тай-брейк id DESC:
    тот же принцип, что уже используется в list_leads_by_user() ниже (для
    клиентского "Мои заявки") — недавняя активность (смена статуса,
    supplement, материал, ответ дизайнера, теперь и просто открытие
    карточки владельцем) должна поднимать заявку наверх рабочей очереди,
    а не оставлять её на месте по порядку создания (см. UX-аудит "Заявки
    как рабочая очередь").

    Tier 0 — pure read, без lock."""
    leads = await _read_leads()
    if status == "ACTIVE":
        leads = [l for l in leads if l.get("status") in ACTIVE_LEAD_STATUSES]
    elif status and status != "ALL":
        leads = [l for l in leads if l.get("status") == status]
    return sorted(leads, key=lambda l: (l.get("updated_at") or l["created_at"], l["id"]), reverse=True)


async def list_leads_by_user(user_id: int) -> list[dict]:
    """Для клиентского "Мои заявки" — user_id должен быть уже проверен через
    bot.telegram_auth.validate_init_data ДО вызова этой функции, здесь
    доверие к нему не проверяется повторно (это ответственность вызывающего
    HTTP-хендлера, не хранилища).

    Сортировка: updated_at DESC, при равенстве — id DESC (см. UX-аудит про
    "Мои заявки" — заявка с недавней активностью дизайнера — статус,
    supplement, owner_message, материал — должна подниматься выше, а не
    оставаться на месте по порядку создания). updated_at — None у ещё ни
    разу не менявшихся заявок (см. add_lead) — в этом случае единственная
    известная точка активности это сам момент создания, поэтому используем
    created_at как фолбэк. ISO 8601-строки (везде datetime.now(timezone.utc)
    .isoformat(), один и тот же формат) сравниваются лексикографически
    корректно — парсинг в datetime не нужен. list_leads() (для /admin)
    сортировку не меняет — это отдельная функция, здесь не затронута.

    Tier 0 — pure read, без lock."""
    leads = [l for l in await _read_leads() if l.get("telegram", {}).get("user_id") == user_id]
    return sorted(leads, key=lambda l: (l.get("updated_at") or l["created_at"], l["id"]), reverse=True)


async def get_lead(lead_id: int) -> dict | None:
    return next((l for l in await _read_leads() if l["id"] == lead_id), None)


async def update_lead_status(actor_chat_id: int | str, lead_id: int, status: str) -> bool:
    _require_designer(actor_chat_id)
    if status not in LEAD_STATUSES:
        return False
    async with _lock("leads.json"):
        leads = await _read_leads()
        lead = next((l for l in leads if l["id"] == lead_id), None)
        if lead is None:
            return False
        lead["status"] = status
        if status in TERMINAL_LEAD_STATUSES:
            # Batch 2 — закрытие снимает "ожидание файла" сразу же: без этого
            # find_lead_awaiting_file/record_lead_material оставались бы
            # единственной линией защиты, а сам факт "заявка ждёт файл" на
            # закрытой заявке продолжал бы висеть неопределённо долго.
            lead["awaiting_tz_file"] = False
            lead["awaiting_tz_file_source"] = None
        lead["updated_at"] = datetime.now(timezone.utc).isoformat()
        await _write_leads(leads)
        return True


async def save_pending_client_message(user_id: int, message_id: int, kind: str, text: str | None, *, media: dict | None = None) -> None:
    """Keep ambiguous inbound content in the existing persistent document."""
    if message_id <= 0 or kind not in {"text", "media"}:
        raise ValueError("Invalid pending client message")
    async with _lock("leads.json"):
        document = await _read("leads.json")
        pending = document.setdefault("pending_client_messages", [])
        if any(item["user_id"] == user_id and item["telegram_message_id"] == message_id for item in pending):
            return
        pending.append({"user_id": user_id, "telegram_message_id": message_id,
                        "kind": kind, "text": text, "media": media, "received_at": datetime.now(timezone.utc).isoformat()})
        await _write("leads.json", document)


async def bind_pending_client_message(user_id: int, lead_id: int, message_id: int) -> dict | None:
    """Only an actually received message can be bound, once, to its owner's lead."""
    async with _lock("leads.json"):
        document = await _read("leads.json")
        source = next((item for item in document.get("pending_client_messages", [])
                       if item["user_id"] == user_id and item["telegram_message_id"] == message_id), None)
        lead = next((item for item in document["leads"] if item["id"] == lead_id
                     and str(item.get("telegram", {}).get("user_id")) == str(user_id)
                     and item["status"] in ACTIVE_LEAD_STATUSES), None)
        if source is None or lead is None:
            return None
        if source.get("lead_id") is not None:
            return dict(source, already_bound=True) if source["lead_id"] == lead_id else None
        # Guard against a single-lead message being attached elsewhere by a replay.
        for item in document["leads"]:
            if str(item.get("telegram", {}).get("user_id")) == str(user_id) and any(
                m.get("telegram_message_id") == message_id for m in item.get("client_messages", [])
            ):
                return None
        messages = lead.setdefault("client_messages", [])
        messages.append({key: source[key] for key in ("telegram_message_id", "kind", "text", "received_at")})
        if source.get("media"):
            messages[-1]["media"] = source["media"]
        messages[-1]["id"] = max((m.get("id", 0) for m in messages), default=0) + 1
        lead["updated_at"] = datetime.now(timezone.utc).isoformat()
        source["lead_id"] = lead_id
        await _write("leads.json", document)
        return dict(source, already_bound=False)


async def add_client_message(user_id: int, lead_id: int, message_id: int, kind: str, text: str | None = None, *, media: dict | None = None) -> dict | None:
    """Persist inbound client activity with ownership checks and message-ID deduplication.

    The original Telegram media remains in Telegram; only a reference and
    optional caption/text are stored. Repeated callback delivery is idempotent.
    """
    if not isinstance(message_id, int) or message_id <= 0 or kind not in {"text", "media"}:
        return None
    async with _lock("leads.json"):
        leads = await _read_leads()
        lead = next((item for item in leads if item["id"] == lead_id
                     and str(item.get("telegram", {}).get("user_id")) == str(user_id)), None)
        if lead is None or lead["status"] not in ACTIVE_LEAD_STATUSES:
            return None
        messages = lead.setdefault("client_messages", [])
        if any(item.get("telegram_message_id") == message_id for item in messages):
            return lead
        messages.append({
            "id": max((item["id"] for item in messages), default=0) + 1,
            "telegram_message_id": message_id,
            "kind": kind,
            "text": text,
            "received_at": datetime.now(timezone.utc).isoformat(),
        })
        if media:
            messages[-1]["media"] = media
        lead["updated_at"] = datetime.now(timezone.utc).isoformat()
        await _write_leads(leads)
        return lead


async def add_owner_message(actor_chat_id: int | str, lead_id: int, text: str, delivery_status: str) -> dict | None:
    """Ответ дизайнера клиенту (bot/handlers/admin.py::lead_reply_send) —
    append-only, тот же паттерн, что и add_lead_supplement/record_lead_material
    выше: не трогает payload/supplements/materials, отдельный независимый
    поток на lead. delivery_status ("sent"/"failed") приходит от вызывающего
    кода уже готовым — на момент вызова этой функции попытка отправки через
    Bot API уже сделана, здесь только сохраняем факт и её результат, чтобы
    ответ не терялся из истории заявки даже если Telegram-доставка не удалась
    (клиент заблокировал бота и т.п.)."""
    _require_designer(actor_chat_id)
    async with _lock("leads.json"):
        leads = await _read_leads()
        lead = next((l for l in leads if l["id"] == lead_id), None)
        if lead is None:
            return None
        messages = lead.setdefault("owner_messages", [])
        next_id = max((m["id"] for m in messages), default=0) + 1
        messages.append({
            "id": next_id,
            "text": text,
            "sent_at": datetime.now(timezone.utc).isoformat(),
            "delivery_status": delivery_status,
        })
        lead["updated_at"] = datetime.now(timezone.utc).isoformat()
        await _write_leads(leads)
        return lead


async def prepare_archive_copy(lead_id: int, source_chat_id: int, message_id: int, archive_chat_id: int,
                               *, retry: bool = False, manual: bool = False) -> dict | None:
    """Persist a fenced copy claim. Uncertain attempts are never automatically repeated."""
    async with _lock("leads.json"):
        leads = await _read_leads()
        lead = next((l for l in leads if l["id"] == lead_id and
                     str(l.get("telegram", {}).get("user_id")) == str(source_chat_id)), None)
        if lead is None or message_id <= 0:
            return None
        key = f"{archive_chat_id}:{source_chat_id}:{message_id}"
        copies = lead.setdefault("archive_deliveries", [])
        record = next((c for c in copies if c["key"] == key), None)
        now = datetime.now(timezone.utc).isoformat()
        if record:
            if (record["state"] != "failed" or not retry or
                (not manual and (record["attempts"] >= 5 or record.get("retry_after", "") > now))):
                return dict(record, claimed=False)
        else:
            record = {"key": key, "source_chat_id": source_chat_id, "message_id": message_id,
                      "archive_chat_id": archive_chat_id, "attempts": 0}
            copies.append(record)
        record.update(state="sending", attempts=record["attempts"] + 1, updated_at=now,
                      claim_token=uuid.uuid4().hex)
        await _write_leads(leads)
        return dict(record, claimed=True)


async def finish_archive_copy(lead_id: int, key: str, claim_token: str, state: str) -> None:
    if state not in {"sent", "failed", "unknown"}:
        raise ValueError("Invalid archive delivery status")
    async with _lock("leads.json"):
        leads = await _read_leads()
        lead = next(l for l in leads if l["id"] == lead_id)
        record = next(c for c in lead["archive_deliveries"] if c["key"] == key)
        if record.get("claim_token") != claim_token or record.get("state") != "sending":
            raise StorageLeaseLostError("Stale archive delivery result")
        now = datetime.now(timezone.utc)
        record.update(state=state, updated_at=now.isoformat())
        record["retry_after"] = (now + timedelta(seconds=min(3600, 60 * 2 ** min(record["attempts"] - 1, 6)))).isoformat()
        await _write_leads(leads)


async def pending_archive_copies(*, lead_id: int | None = None, manual: bool = False, limit: int = 20) -> list[tuple[int, dict]]:
    now = datetime.now(timezone.utc).isoformat()
    result = []
    for lead in await _read_leads():
        if lead_id is not None and lead["id"] != lead_id:
            continue
        for record in lead.get("archive_deliveries", []):
            if record["state"] == "failed" and (manual or (record["attempts"] < 5 and record.get("retry_after", "") <= now)):
                result.append((lead["id"], dict(record)))
                if len(result) >= limit:
                    return result
    return result


async def prepare_owner_reply(actor_chat_id: int | str, lead_id: int, source_key: str, text: str) -> dict | None:
    """Persist intent before Telegram I/O. A source update can send at most once.

    Search across leads so a replay cannot target a newly selected FSM lead.
    In-flight intents never expire into an automatic retry: Bot API has no
    idempotency key, so a crash may mean Telegram accepted the message.
    """
    _require_designer(actor_chat_id)
    async with _lock("leads.json"):
        leads = await _read_leads()
        if any(m.get("source_key") == source_key for lead in leads
               for m in lead.get("owner_messages", [])):
            return None
        lead = next((l for l in leads if l["id"] == lead_id), None)
        if lead is None or not lead.get("telegram", {}).get("user_id"):
            return None
        messages = lead.setdefault("owner_messages", [])
        entry = {
            "id": max((m["id"] for m in messages), default=0) + 1,
            "source_key": source_key,
            "recipient_id": lead["telegram"]["user_id"],
            "text": text,
            "sent_at": datetime.now(timezone.utc).isoformat(),
            "delivery_status": "sending",
        }
        messages.append(entry)
        lead["updated_at"] = entry["sent_at"]
        await _write_leads(leads)
        return dict(entry)


async def finish_owner_reply(actor_chat_id: int | str, lead_id: int, source_key: str, status: str) -> None:
    _require_designer(actor_chat_id)
    if status not in {"sent", "failed", "unknown"}:
        raise ValueError("Invalid reply delivery status")
    async with _lock("leads.json"):
        leads = await _read_leads()
        lead = next((l for l in leads if l["id"] == lead_id), None)
        if lead is None:
            raise LookupError("Reply lead missing")
        entry = next(m for m in lead["owner_messages"] if m.get("source_key") == source_key)
        entry["delivery_status"] = status
        lead["updated_at"] = datetime.now(timezone.utc).isoformat()
        await _write_leads(leads)


async def delete_lead(actor_chat_id: int | str, lead_id: int) -> bool:
    _require_designer(actor_chat_id)
    async with _lock("leads.json"):
        leads = await _read_leads()
        before = len(leads)
        leads = [l for l in leads if l["id"] != lead_id]
        if len(leads) == before:
            return False
        # Never silently erase a commercial project's accounting history.
        document = await _read("leads.json")
        if any(p.get("lead_id") == lead_id for p in document.get("projects", [])):
            return False
        await _write_leads(leads)
        return True


# ---- Бэкап (экспорт/восстановление через .zip в Telegram) ----
# На бесплатном Render нет персистентного диска (см. render.yaml/README) —
# без внешнего сервиса единственный бесплатный способ пережить redeploy:
# дизайнер вручную выгружает .zip себе в Telegram (Telegram сам сохраняет
# присланный документ у получателя) и загружает его обратно после деплоя.
# Покрывает и data/*.json, и загруженные фото — то, что Upstash-режим
# выше не покрывает вовсе.

# Минимальная structural-валидация бэкапа (P1-1, production-hardening
# аудит) — только то, что остальной код content_store уже безусловно
# предполагает (прямая индексация data["key"] без .get, см. list_cases/
# list_faq/list_services/_read_leads/get_ui_config и т.п. выше). Намеренно
# НЕ бизнес-валидация — лишняя строгость сделала бы старый легитимный
# бэкап "несовместимым". about.json нигде не индексируется по
# фиксированному обязательному ключу (только произвольный field через
# data.get(...)/data[field]) — для него достаточно проверки "это object".
_REQUIRED_SHAPE: dict[str, dict[str, type]] = {
    "portfolio.json": {"cases": list, "types": list},
    "pricing.json": {"services": list, "options": list, "coefficients": dict, "rounding": dict},
    "faq.json": {"faq": list},
    "ui_config.json": {"menu": dict},
    "leads.json": {"leads": list},
}

_MISSING = object()  # sentinel для snapshot: ключа не было и до restore (P0-1) — откатывать нечего


class BackupExportError(RuntimeError):
    """export_backup_bytes не смог прочитать один или несколько
    DATA_FILENAMES (обычно UpstashKeyMissingError после P0-1) — экспорт НЕ
    формируется частично: явная ошибка лучше, чем ZIP без, например,
    leads.json, который могли бы принять за полноценный бэкап
    (P1-1, production-hardening аудит)."""

    def __init__(self, missing_filenames: list[str]):
        self.missing_filenames = missing_filenames
        super().__init__(f"Резервная копия невозможна: отсутствуют данные {', '.join(missing_filenames)}")


class BackupValidationError(ValueError):
    """Post-parse валидация (JSON parse ИЛИ minimal shape) не прошла для
    файла из архива restore — поднимается ДО единой записи (Phase 0).
    Означает, что ВЕСЬ restore отменяется целиком (all-or-nothing) —
    тихий skip одного битого файла с восстановлением остальных больше не
    допускается (P1-1, production-hardening аудит)."""

    def __init__(self, filename: str, reason: str, found_filenames: list[str]):
        super().__init__(f"{filename}: {reason}")
        self.filename = filename
        self.reason = reason
        self.found_filenames = found_filenames


class BackupSnapshotError(RuntimeError):
    """Phase 1 (снапшот текущих значений перед записью) во время restore
    упал НЕ из-за UpstashKeyMissingError (та сохраняет свою существующую
    _MISSING-семантику ниже) — а из-за какой-то другой ошибки чтения (сеть,
    Upstash-side error-ответ, повреждённый JSON уже хранящегося значения).
    Restore отменяется целиком ДО первой записи — Phase 2 не начинается
    вовсе (P2-6, production-hardening аудит, второй design review)."""

    def __init__(self, filename: str):
        self.filename = filename
        super().__init__(f"Резервная копия не восстановлена: не удалось прочитать текущее значение {filename!r} перед записью (снапшот) — изменения не применены")


class BackupRestoreFailedError(RuntimeError):
    """Запись JSON-файла (Phase 2) во время restore упала уже ПОСЛЕ
    успешной Phase 0 (валидация) и Phase 1 (снапшот) — попытка отката уже
    записанных файлов к снапшоту сделана; rollback_failed непустой значит,
    что и сам откат не полностью удался, и часть production-данных могла
    остаться в промежуточном состоянии — нужна ручная проверка
    (P1-1, production-hardening аудит)."""

    def __init__(self, failed_filename: str, rolled_back: list[str], rollback_failed: list[str]):
        self.failed_filename = failed_filename
        self.rolled_back = rolled_back
        self.rollback_failed = rollback_failed
        if rollback_failed:
            msg = f"restore прерван на {failed_filename!r}, ОТКАТ НЕ УДАЛСЯ для: {rollback_failed}"
        else:
            msg = f"restore прерван на {failed_filename!r}, откат выполнен успешно для: {rolled_back}"
        super().__init__(msg)


@dataclass
class BackupImportResult:
    restored_json: list[str]
    missing_json: list[str]
    restored_images: list[str]
    failed_images: list[str]


def _validate_shape(filename: str, data: Any) -> str | None:
    """Возвращает текст причины, если структура не проходит минимальную
    проверку, иначе None. См. _REQUIRED_SHAPE — намеренно не проверяет
    ничего сверх уже существующих допущений остального кода."""
    if not isinstance(data, dict):
        return "верхний уровень должен быть object (dict)"
    for key, expected_type in _REQUIRED_SHAPE.get(filename, {}).items():
        if key not in data:
            return f"отсутствует обязательный ключ {key!r}"
        if not isinstance(data[key], expected_type):
            return f"ключ {key!r} должен быть {expected_type.__name__}"
    return None


def _write_image_atomic(dest: Path, content: bytes) -> None:
    """Тот же паттерн, что и _write_local для JSON (temp-файл + os.replace)
    — обрыв записи не оставляет старое фото заменённым наполовину
    испорченными байтами: старый файл не трогается, пока новый полностью
    не готов (P1-1, production-hardening аудит). Локальный диск, не сеть —
    остаётся синхронной (P1-1 design review, "internal helpers... могут
    остаться sync, если они не делают network I/O напрямую"), вызывается
    вне locks (см. import_backup_bytes Phase 3)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(content)
        os.replace(tmp_path, dest)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


async def export_backup_bytes() -> bytes:
    """Multi-key (Tier 2): держит все 6 locks ТОЛЬКО на время чтения всех
    DATA_FILENAMES в память (см. P2-7 design review) — сборка самого .zip
    (CPU/диск, не Upstash) намеренно происходит уже ПОСЛЕ освобождения
    locks: данные уже полностью и консистентно собраны в `collected`,
    удерживать locks дольше не даёт никакой дополнительной гарантии, только
    без нужды продлевает окно блокировки для остальных операций."""
    missing: list[str] = []
    collected: dict[str, Any] = {}
    async with _lock(*DATA_FILENAMES):
        for name in DATA_FILENAMES:
            try:
                collected[name] = await _read(name)
            except (FileNotFoundError, UpstashKeyMissingError):
                missing.append(name)
    if missing:
        raise BackupExportError(missing)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in collected.items():
            zf.writestr(f"data/{name}", json.dumps(data, ensure_ascii=False, indent=2))
        for img_dir, prefix in ((IMG_PORTFOLIO_DIR, "img/portfolio"), (IMG_ABOUT_DIR, "img/about")):
            if not img_dir.exists():
                continue
            for f in sorted(img_dir.iterdir()):
                if f.is_file():
                    zf.write(f, f"{prefix}/{f.name}")
    return buf.getvalue()


async def import_backup_bytes(actor_chat_id: int | str, zip_bytes: bytes) -> BackupImportResult:
    """Восстанавливает data/*.json и фото из .zip, созданного export_backup_bytes.

    Phase 0 — архив читается и полностью валидируется (parse + minimal
    shape) ДО единой записи; любая ошибка отменяет ВЕСЬ restore. Никакого
    storage I/O, никаких locks.
    Phase 1 — снапшот текущих значений файлов, которые будут перезаписаны
    (тоже только чтение). UpstashKeyMissingError -> _MISSING (нечего
    откатывать, как и раньше). Любая ДРУГАЯ ошибка чтения -> BackupSnapshotError,
    restore отменяется целиком, Phase 2 не начинается (P2-6).
    Phase 2 — сама запись JSON; при ошибке уже записанные файлы
    откатываются к снапшоту (best-effort, без тяжёлой transaction-
    инфраструктуры — Upstash REST не поддерживает multi-key транзакции).
    Phase 1 и Phase 2 выполняются ПОД ОДНИМ приобретением ВСЕХ 6 locks
    (Tier 2, P2-7 design review) — единственный способ гарантировать, что
    ни один content_store reader/writer внутри процесса не увидит restore
    "наполовину": другой вызов либо выполняется целиком до этого restore,
    либо целиком после.
    Phase 3 — изображения, ПОСЛЕ освобождения locks: локальные файлы, не
    часть content_store/Upstash-консистентности, между собой не
    транзакционны (по решению аудита — не изображать транзакционность там,
    где её нет), ошибка одного файла не трогает остальные и не откатывает
    уже восстановленный JSON.

    Имена файлов в архиве берутся только по basename (без пути) и данные —
    только по белому списку DATA_FILENAMES, чтобы вредоносный/повреждённый
    .zip не мог записать что-то за пределами ожидаемых файлов (zip-slip)."""
    _require_designer(actor_chat_id)

    # ---- Phase 0a: прочитать и классифицировать архив целиком — без
    # парсинга JSON и без единой записи.
    raw_json: dict[str, bytes] = {}
    image_entries: list[tuple[str, Path, bytes]] = []
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            name = info.filename
            if name.startswith("data/") and name.endswith(".json"):
                filename = name[len("data/"):]
                if filename not in DATA_FILENAMES:
                    continue
                raw_json[filename] = zf.read(info)
            elif name.startswith("img/portfolio/"):
                image_entries.append((name, IMG_PORTFOLIO_DIR / Path(name).name, zf.read(info)))
            elif name.startswith("img/about/"):
                image_entries.append((name, IMG_ABOUT_DIR / Path(name).name, zf.read(info)))
            # прочие записи в архиве — вне whitelist'а, безопасно игнорируются

    found_json_filenames = list(raw_json.keys())

    # ---- Phase 0b: parse + shape-валидация ВСЕХ найденных JSON — любая
    # ошибка отменяет ВЕСЬ restore целиком, ни одной записи ещё не было.
    json_plan: dict[str, Any] = {}
    for filename, content in raw_json.items():
        try:
            data = json.loads(content.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            raise BackupValidationError(filename, f"повреждённый JSON ({e})", found_json_filenames) from e
        shape_error = _validate_shape(filename, data)
        if shape_error:
            raise BackupValidationError(filename, shape_error, found_json_filenames)
        json_plan[filename] = data

    missing_json = [f for f in DATA_FILENAMES if f not in json_plan]

    # ---- Phase 1 + Phase 2 (+ rollback) — под всеми 6 locks, приобретёнными
    # ДО первого storage I/O (см. докстринг функции выше).
    async with _lock(*DATA_FILENAMES):
        # ---- Phase 1: снапшот
        snapshot: dict[str, Any] = {}
        for filename in json_plan:
            try:
                snapshot[filename] = await _read(filename)
            except UpstashKeyMissingError:
                snapshot[filename] = _MISSING
            except Exception as e:
                logger.exception("Storage: backup snapshot failed for %s — restore aborted before any write", filename)
                raise BackupSnapshotError(filename) from e

        # A legacy archive with leads but no "projects" would otherwise
        # silently erase commercial accounting records. Reject it while a
        # ledger exists. Old archives remain restorable before any project
        # is created; archives made by this version include the ledger.
        previous_leads = snapshot.get("leads.json")
        incoming_leads = json_plan.get("leads.json")
        if (
            isinstance(previous_leads, dict)
            and previous_leads.get("projects")
            and isinstance(incoming_leads, dict)
            and "projects" not in incoming_leads
        ):
            raise BackupValidationError(
                "leads.json",
                "старый бэкап не содержит проекты и финансовую историю; восстановление отменено",
                found_json_filenames,
            )

        # Legacy archives without current access controls cannot silently
        # unblock users. Restore requires the active blocklist if nonempty.
        if (
            isinstance(previous_leads, dict)
            and isinstance(incoming_leads, dict)
            and any((previous_leads.get("access_control") or {}).get(k) for k in
                    ("blocked_ids", "watch_usernames"))
            and "access_control" not in incoming_leads
        ):
            raise BackupValidationError(
                "leads.json",
                "старый бэкап не содержит список заблокированных пользователей",
                found_json_filenames,
            )

        # Restoring an older backup must not recycle IDs still present in Telegram topics.
        if isinstance(previous_leads, dict) and isinstance(incoming_leads, dict):
            previous_max = max([previous_leads.get("lead_id_highwater", 0)] + [l["id"] for l in previous_leads.get("leads", [])])
            incoming_max = max([incoming_leads.get("lead_id_highwater", 0)] + [l["id"] for l in incoming_leads.get("leads", [])])
            if previous_max > incoming_max:
                incoming_leads["lead_id_highwater"] = previous_max

        # ---- Phase 2: запись JSON. Ошибка -> откат уже записанных к снапшоту.
        written: list[str] = []
        failed_filename: str | None = None
        write_error: Exception | None = None
        for filename, data in json_plan.items():
            try:
                await _write(filename, data)
                written.append(filename)
            except Exception as e:
                failed_filename = filename
                write_error = e
                break

        if write_error is not None:
            rolled_back: list[str] = []
            rollback_failed: list[str] = []
            for filename in written:
                if snapshot.get(filename) is _MISSING:
                    continue
                try:
                    await _write(filename, snapshot[filename])
                    rolled_back.append(filename)
                except Exception:
                    logger.exception("Storage: backup rollback FAILED for %s — требуется ручная проверка данных", filename)
                    rollback_failed.append(filename)
            if rollback_failed:
                logger.error("Storage: backup restore aborted on %s, ROLLBACK INCOMPLETE for: %s", failed_filename, rollback_failed)
            else:
                logger.error("Storage: backup restore aborted on %s, rollback succeeded for: %s", failed_filename, rolled_back)
            raise BackupRestoreFailedError(failed_filename, rolled_back, rollback_failed) from write_error

    # ---- Phase 3: изображения — ПОСЛЕ освобождения locks, только после
    # успешного завершения Phase 2 целиком.
    restored_images: list[str] = []
    failed_images: list[str] = []
    for name, dest, content in image_entries:
        try:
            _write_image_atomic(dest, content)
            restored_images.append(name)
        except Exception:
            logger.exception("Storage: backup image restore failed for %s (JSON restore already succeeded)", name)
            failed_images.append(name)

    return BackupImportResult(
        restored_json=list(json_plan.keys()),
        missing_json=missing_json,
        restored_images=restored_images,
        failed_images=failed_images,
    )


# ---- Owner review / explicit publication. Stored alongside existing data. ----
def _without_editor(value: dict) -> dict:
    return {k: copy.deepcopy(v) for k, v in value.items() if k != "_editor"}


def editor_digest(value: dict) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _editable_case(data: dict, case_id: str, *, start: bool = False) -> dict | None:
    case = _find_case(data, case_id)
    if case and start and case.get("status", "published") == "published" and "_editor" not in case:
        live = _without_editor(case)
        case["_editor"] = {"base": editor_digest(live), "working": live}
    return case.get("_editor", {}).get("working", case) if case else None


def _pricing_working(data: dict, *, start: bool = False) -> dict:
    if start and "_editor" not in data:
        live = _without_editor(data)
        data["_editor"] = {"base": editor_digest(live), "working": live}
    return data.get("_editor", {}).get("working", data)


async def begin_case_edit(actor_chat_id: int | str, case_id: str) -> bool:
    _require_designer(actor_chat_id)
    async with _lock("portfolio.json"):
        data = await _read("portfolio.json")
        case = _find_case(data, case_id)
        if case is None or case.get("status") == "trashed":
            return False
        if case.get("status", "published") == "published" and "_editor" not in case:
            live = _without_editor(case)
            case["_editor"] = {"base": editor_digest(live), "working": live}
            await _write("portfolio.json", data)
        return True


async def save_case_gallery(
    actor_chat_id: int | str, case_id: str, revision: str, order: list[int], cover: str | None,
) -> dict | None:
    """Reorder existing media and set the cover in one draft write."""
    _require_designer(actor_chat_id)
    async with _lock("portfolio.json"):
        data = await _read("portfolio.json")
        live = _find_case(data, case_id)
        if live is None or live.get("status") == "trashed":
            return None
        working = _editable_case(data, case_id)
        if editor_digest(working) != revision:
            raise ValueError("Кейс изменился. Откройте предпросмотр заново.")
        images = working.get("images", [])
        if len(set(order)) != len(order) or any(index < 0 or index >= len(images) for index in order):
            raise ValueError("Состав галереи изменился. Откройте предпросмотр заново.")
        remaining = [images[index] for index in order]
        original_cover = working.get("cover")
        if cover is not None and cover not in remaining and (cover != original_cover or cover in images):
            raise ValueError("Выберите обложку из оставшихся кадров.")
        working = _editable_case(data, case_id, start=True)
        working["images"] = remaining
        working["cover"] = cover
        if cover != original_cover and str(working.get("source_ref", "")).startswith("archive:"):
            if original_cover:
                working.setdefault("image_refs", {}).setdefault(original_cover, working["source_ref"])
            working["source_ref"] = None
        retained_images = set(remaining)
        retained_images.add(cover)
        for section in working.get("sections", []):
            retained_images.update(section.get("images", []))
        if "image_refs" in working:
            working["image_refs"] = {path: ref for path, ref in working["image_refs"].items() if path in retained_images}
        await _write("portfolio.json", data)
        return _without_editor(working)


async def get_case_edit(actor_chat_id: int | str, case_id: str) -> dict | None:
    _require_designer(actor_chat_id)
    return _editable_case(await _read("portfolio.json"), case_id)


async def begin_pricing_edit(actor_chat_id: int | str) -> None:
    _require_designer(actor_chat_id)
    async with _lock("pricing.json"):
        data = await _read("pricing.json")
        if "_editor" not in data:
            live = _without_editor(data)
            data["_editor"] = {"base": editor_digest(live), "working": live}
            await _write("pricing.json", data)


async def get_pricing_edit(actor_chat_id: int | str) -> dict:
    _require_designer(actor_chat_id)
    return _pricing_working(await _read("pricing.json"))


def validate_pricing(pricing: dict) -> None:
    """Reject invalid staged input before any live write or preview calculation."""
    def number(v, positive=False):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0 or (positive and v == 0):
            raise ValueError("Цены и сроки должны быть конечными неотрицательными числами; коэффициенты и шаг округления — больше нуля.")
    ids = set()
    for service in pricing["services"]:
        if not service.get("name", "").strip() or service["id"] in ids:
            raise ValueError("Проверьте названия и уникальность услуг.")
        ids.add(service["id"])
        for key in ("base_price", "term_min", "term_max"): number(service[key])
        if service["term_min"] > service["term_max"]:
            raise ValueError("Минимальный срок не может быть больше максимального.")
    option_ids = set()
    for option in pricing["options"]:
        if option["service_id"] not in ids or option["id"] in option_ids:
            raise ValueError("Проверьте привязку и уникальность опций.")
        option_ids.add(option["id"])
        number(option["price"]); number(option["days"])
    for coefficient in pricing["coefficients"].values(): number(coefficient["multiplier"], True)
    rounding = pricing["rounding"]
    for key in ("price_from_factor", "price_to_factor", "round_to"): number(rounding[key], True)
    if rounding["price_from_factor"] > rounding["price_to_factor"]:
        raise ValueError("Нижняя граница цены не может быть больше верхней.")
    # Finite inputs can still overflow when combined; check every service.
    from bot.calculator import calculate
    for service in pricing["services"]:
        selected = [{"id": o["id"], "qty": 1} for o in pricing["options"] if o["service_id"] == service["id"]]
        try:
            result = calculate(pricing, service["id"], selected, True, True)
            if not all(math.isfinite(v) for v in (result.exact_price, result.price_from, result.price_to, result.term_from, result.term_to)):
                raise OverflowError
        except (OverflowError, ValueError):
            raise ValueError("Значения прайса слишком велики для расчёта. Уменьшите цены, сроки или коэффициенты.") from None



async def finish_case_edit(actor_chat_id: int | str, case_id: str, expected: str, *, publish: bool) -> bool:
    _require_designer(actor_chat_id)
    async with _lock("portfolio.json", "pricing.json"):
        data = await _read("portfolio.json")
        case = _find_case(data, case_id)
        if not case or case.get("status") == "trashed": return False
        working = case.get("_editor", {}).get("working", case)
        if editor_digest(working) != expected:
            raise ValueError("Кейс изменился после просмотра. Откройте предпросмотр ещё раз.")
        if publish:
            revision = case.get("_editor")
            if revision and revision["base"] != editor_digest(_without_editor(case)):
                raise ValueError("Опубликованная версия изменилась. Отмените черновые правки и начните заново.")
            pricing = await _read("pricing.json")
            if working.get("related_service") and working["related_service"] not in {s["id"] for s in pricing["services"]}:
                raise ValueError("Связанная услуга ещё не опубликована или удалена. Измените связь с услугой.")
            if not working.get("title", "").strip() or working.get("type") not in {t["id"] for t in data.get("types", [])}:
                raise ValueError("Перед публикацией задайте название и категорию.")
            replacement = _without_editor(working)
            replacement["status"] = "published"
            case.clear(); case.update(replacement)
        else:
            if "_editor" not in case:
                return False
            case.pop("_editor", None)
        await _write("portfolio.json", data)
        return True


async def finish_pricing_edit(actor_chat_id: int | str, expected: str, *, publish: bool) -> bool:
    _require_designer(actor_chat_id)
    async with _lock("portfolio.json", "pricing.json"):
        data = await _read("pricing.json")
        revision = data.get("_editor")
        if not revision: return False
        working = revision["working"]
        if editor_digest(working) != expected:
            raise ValueError("Прайс изменился после проверки. Проверьте расчёт ещё раз.")
        if publish:
            if revision["base"] != editor_digest(_without_editor(data)):
                raise ValueError("Действующий прайс изменился. Отмените черновик и начните заново.")
            validate_pricing(working)
            # References to removed services are harmless: public CTA falls back to manual choice.
            # Keep portfolio data intact; no multi-key partial write or hidden draft replacement.
            await _write("pricing.json", _without_editor(working))
        else:
            data.pop("_editor", None)
            await _write("pricing.json", data)
        return True


def _contains_value(value: Any, needle: str) -> bool:
    if isinstance(value, dict):
        return needle in value or any(_contains_value(v, needle) for v in value.values())
    if isinstance(value, list): return any(_contains_value(v, needle) for v in value)
    return value == needle


async def editor_media_retained(value: str) -> bool:
    """Retain references in live cases and drafts, including after a concurrent discard."""
    data = await _read("portfolio.json")
    return any(_contains_value(c, value) for c in data["cases"])


async def _delete_unused_image(path: str) -> None:
    if not await editor_media_retained(path):
        await r2_storage.delete_image(path)


async def stage_simple_pricing(actor_chat_id: int | str) -> None:
    _require_designer(actor_chat_id)
    async with _lock("pricing.json"):
        stored = await _read("pricing.json")
        working = _pricing_working(stored, start=True)
        for rule in working["coefficients"].values():
            rule["multiplier"] = 1
        working["rounding"] = {"price_from_factor": 1, "price_to_factor": 1, "round_to": 1}
        await _write("pricing.json", stored)
