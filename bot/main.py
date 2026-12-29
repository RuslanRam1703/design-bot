import asyncio
import contextlib
import hashlib
import hmac
import logging
import os

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import (
    Update,
    BotCommand,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    MenuButtonWebApp,
    WebAppInfo,
)
from aiohttp import web

from bot import config, content_store, texts
from bot.handlers import archive_setup, admin, admin_access, admin_projects, client_intake, faq, portfolio_channel, start, webapp
from bot.webserver import create_app
from bot.fsm_storage import create_fsm_storage, update_scope
from bot.archive_smoke import run_archive_smoke
from bot.notifications import retry_designer_notifications
from bot.gateway import GatewayConfig, ReplayGuard, register

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)

# /portfolio, /about, /brief намеренно НЕ входят в видимый список — они
# полностью покрыты навигацией внутри Mini App (webapp/js/app.js::
# TAB_SCREENS), куда теперь ведёт прямой запуск через Menu Button (см.
# _setup_menu_button ниже). Handlers команд остаются рабочими как legacy/
# deep-link — см. bot/handlers/start.py::cmd_portfolio/cmd_about/cmd_brief,
# просто больше не рекламируются в командном меню.
CLIENT_COMMANDS = [
    BotCommand(command="start", description="Начать / приветствие"),
    BotCommand(command="menu", description="Восстановить кнопки и главное меню"),
    BotCommand(command="faq", description="Частые вопросы"),
]

ADMIN_EXTRA_COMMANDS = [
    BotCommand(command="admin", description="Админ-меню: кейсы, FAQ, «Обо мне»"),
]


async def _setup_bot_commands(bot: Bot) -> None:
    # scope="default" — все клиенты. scope=chat(DESIGNER_CHAT_ID) — только
    # у дизайнера, Telegram отдаёт приоритет более специфичному scope для
    # конкретного чата, так что админ-команды больше никому не видны.
    await bot.set_my_commands(CLIENT_COMMANDS, scope=BotCommandScopeDefault())
    if config.DESIGNER_CHAT_ID:
        try:
            await bot.set_my_commands(
                CLIENT_COMMANDS + ADMIN_EXTRA_COMMANDS,
                scope=BotCommandScopeChat(chat_id=int(config.DESIGNER_CHAT_ID)),
            )
        except (ValueError, TypeError):
            logger.exception("DESIGNER_CHAT_ID=%r не похож на числовой chat_id — расширенное меню не задано", config.DESIGNER_CHAT_ID)


async def _setup_menu_button(bot: Bot) -> None:
    # Системное Menu Telegram (иконка рядом с полем ввода) — прямой запуск
    # Mini App (MenuButtonWebApp), корень WEBAPP_URL (без /portfolio и т.п.
    # — портфолио/about/заказ/"Мои заявки" теперь только навигация ВНУТРИ
    # уже открытого Mini App, см. webapp/js/app.js::TAB_SCREENS). Один тап
    # сразу открывает Mini App, без промежуточного сообщения-кнопки.
    #
    # MenuButtonWebApp и MenuButtonCommands взаимоисключающие — Telegram
    # хранит только одно значение за бота, поэтому список команд
    # (CLIENT_COMMANDS выше) сокращён до /start, /faq: то, что раньше было
    # только в командах (/portfolio, /about, /brief), теперь полностью
    # доступно через сам Mini App — ничего не становится недостижимым.
    # Вызов явный при каждом старте: предыдущее значение само не откатится.
    #
    # Постоянная reply-клавиатура (bot/keyboards.py::main_reply_keyboard)
    # больше не содержит отдельной кнопки-триггера запуска — она дублировала
    # бы эту же кнопку. Inline "🚀 Открыть приложение" в уже отправленных
    # сообщениях и legacy-команды /portfolio, /about, /brief остаются
    # рабочими как fallback/contextual launch (см. bot/handlers/start.py).
    await bot.set_chat_menu_button(
        menu_button=MenuButtonWebApp(text="Открыть приложение", web_app=WebAppInfo(url=config.miniapp_url()))
    )


async def _setup_bot_description(bot: Bot) -> None:
    # setMyDescription/setMyShortDescription (Bot API) — то, что пользователь
    # видит ДО первого /start (профиль бота, экран с системной кнопкой
    # "Запустить" — её саму мы не задаём, это Telegram). Держим в коде
    # (bot/texts.py::BOT_DESCRIPTION/BOT_SHORT_DESCRIPTION), а не только в
    # BotFather, по тому же принципу, что и CLIENT_COMMANDS/menu_button
    # выше — версионируется вместе с кодом, не полагается на то, что кто-то
    # не забудет продублировать это вручную в BotFather после деплоя.
    await bot.set_my_short_description(short_description=texts.BOT_SHORT_DESCRIPTION)
    await bot.set_my_description(description=texts.BOT_DESCRIPTION)


async def main() -> None:
    bot = Bot(token=config.BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    # events_isolation=SimpleEventIsolation() — штатный aiogram-механизм,
    # сериализует обработку апдейтов per StorageKey (per чат). Без него
    # default — DisabledEventIsolation (no-op lock) + polling по умолчанию
    # обрабатывает каждый update как независимый asyncio.Task
    # (Dispatcher._polling(handle_as_tasks=True)) — два быстрых подряд
    # нажатия одной кнопки в одном чате могли выполняться параллельно и
    # обе гонки проходили check "nav anchor отсутствует" до того, как
    # первая успевала записать результат (см. UX-аудит: race condition,
    # приводивший к дублированию NAV anchor при повторных "Главное меню").
    dp = Dispatcher(storage=create_fsm_storage(), events_isolation=SimpleEventIsolation())

    # admin — первым: /admin не должен перехватываться catch-all из start.
    # webapp — тоже раньше faq/start, т.к. должен первым перехватывать
    # web_app_data и ответы в состоянии "ждём файл ТЗ".
    from bot.access_control import AccessMiddleware, ChatScopeMiddleware
    dp.message.outer_middleware(ChatScopeMiddleware())
    dp.callback_query.outer_middleware(ChatScopeMiddleware())
    dp.message.outer_middleware(AccessMiddleware())
    dp.callback_query.outer_middleware(AccessMiddleware())
    dp.include_router(start.recovery_router)
    dp.include_router(archive_setup.router)
    dp.include_router(portfolio_channel.router)
    dp.include_router(admin_access.router)
    dp.include_router(admin_projects.router)
    dp.include_router(admin.router)
    dp.include_router(webapp.router)
    dp.include_router(client_intake.router)
    dp.include_router(faq.router)
    dp.include_router(start.router)  # start — последним: содержит catch-all для текста

    # До webserver.start()/polling — чтобы ни один HTTP-запрос Mini App и ни
    # один апдейт от Telegram не мог попасть на ещё не проинициализированное
    # хранилище (см. production-hardening аудит, P0-1). При выключенном
    # Upstash — no-op (см. ensure_storage_initialized).
    await content_store.ensure_storage_initialized()
    if content_store.is_redis_backed():
        await content_store.remove_production_demo_portfolio()

    app = create_app(bot)
    webhook_secret = hashlib.sha256(config.BOT_TOKEN.encode("utf-8")).hexdigest()
    gateway = GatewayConfig(
        url=os.getenv("GATEWAY_WEBHOOK_URL", "").strip(),
        telegram_secret=os.getenv("GATEWAY_TELEGRAM_SECRET", ""),
        forward_hash=os.getenv("GATEWAY_FORWARD_HASH", ""),
        previous_url=os.getenv("WEBHOOK_PREVIOUS_URL", ""),
    )
    if gateway.url and not content_store.is_redis_backed():
        raise RuntimeError("Persistent storage required for gateway replay protection")
    guard = ReplayGuard(bot.id, content_store.is_redis_backed())
    ready = False

    async def process_update(request: web.Request) -> web.Response:
        if not ready:
            return web.Response(status=503)
        try:
            payload = await request.json()
            update = Update.model_validate(payload, context={"bot": bot})
            if update.update_id < 0:
                return web.Response(status=400)
        except (ValueError, TypeError):
            logger.warning("Invalid Telegram webhook payload")
            return web.Response(status=400)
        try:
            async def dispatch():
                with update_scope(dp.storage):
                    await dp.feed_update(bot, update)
            if not await guard.process(update.update_id, dispatch):
                return web.Response(status=503)
        except Exception as exc:
            # Exception messages can contain client data or Telegram URLs.
            logger.warning("Telegram delivery failed (%s)", type(exc).__name__)
            return web.Response(status=503)
        return web.json_response({"ok": True})

    async def telegram_webhook(request: web.Request) -> web.Response:
        supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not supplied.isascii() or not hmac.compare_digest(supplied, webhook_secret):
            return web.Response(status=403)
        # Keep the authenticated old route during cutover and rollback.
        return await process_update(request)

    async def telegram_gateway(request: web.Request) -> web.Response:
        if not gateway.authorizes(request.headers.get("Authorization", "")):
            return web.Response(status=403)
        return await process_update(request)

    async def gateway_health(request: web.Request) -> web.Response:
        if not gateway.authorizes(request.headers.get("Authorization", "")):
            return web.Response(status=403)
        return web.json_response({"telegram": "connected" if ready else "starting"},
                                 status=200 if ready else 503,
                                 headers={"Cache-Control": "no-store"})

    app.router.add_post("/telegram/webhook", telegram_webhook)
    app.router.add_post("/telegram/gateway", telegram_gateway)
    app.router.add_get("/telegram/gateway-health", gateway_health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=config.PORT)
    await site.start()
    logger.info("Mini App сервер запущен: http://0.0.0.0:%s (снаружи — %s)", config.PORT, config.WEBAPP_URL)

    # Bind first, then register without resetting the existing webhook on
    # every wake-up. Retry transient Telegram setup failures in place.
    delay = 1
    while True:
        try:
            await register(bot, dp, gateway, config.WEBAPP_URL + "/telegram/webhook",
                           webhook_secret, logger)
            ready = True
            logger.info("Telegram: connected")
            break
        except Exception as exc:
            logger.warning("Telegram startup retry (%s)", type(exc).__name__)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)
    # Commands/description are not critical to accepting Telegram updates.
    for setup in (_setup_bot_commands, _setup_menu_button, _setup_bot_description):
        try:
            await setup(bot)
        except Exception as exc:
            logger.warning("Telegram menu setup failed (%s)", type(exc).__name__)
    await run_archive_smoke(bot)
    # Render may suspend this web service. Telegram retries updates when it wakes.
    # Do not delete webhook on shutdown: there must be no polling dependency.
    delivery_task = asyncio.create_task(retry_designer_notifications(bot))
    try:
        await asyncio.Event().wait()
    finally:
        delivery_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await delivery_task
        await runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
