import logging

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message, InlineKeyboardButton, InlineKeyboardMarkup

from bot import config, content_store, flow, texts
from bot import client_materials_archive
from bot.keyboards import client_menu_settings, configured_client_home_keyboard, main_menu_confirm_keyboard, webapp_open_keyboard

router = Router(name="start")
recovery_router = Router(name="navigation_recovery")
logger = logging.getLogger(__name__)


async def cmd_start(message: Message, state: FSMContext, *, nav_fresh: bool = False) -> None:
    # NAV anchor (persistent reply-клавиатура) и TRANSIENT-экран — теперь
    # разделены (см. bot/flow.py, UX-аудит про исчезающую клавиатуру после
    # FAQ/admin). /start не отправляет WELCOME отдельным сообщением — он
    # либо создаёт NAV anchor с этим текстом (первое взаимодействие в
    # чате), либо просто редактирует уже существующий обратно в WELCOME.
    if nav_fresh:
        # Recovery just sent a message with a reply keyboard. Telegram cannot
        # edit that carrier via editMessageText, and treating the error as a
        # missing anchor creates a duplicate welcome. Clean only the old flow.
        await flow.main_menu_cleanup(message, state)
    else:
        await flow.reset_nav_screen(message, state)
    # NAV anchor keeps the persistent reply keyboard; this separate
    # TRANSIENT screen contains the native inline entry points.
    await flow.open_flow(message, state, texts.CLIENT_HOME, await configured_client_home_keyboard())


@recovery_router.message(Command("menu"))
@recovery_router.message(CommandStart())
async def recover_menu(message: Message, state: FSMContext) -> None:
    # Explicit recovery takes precedence over every FSM text handler.
    await flow.refresh_nav_keyboard(message, state)
    await cmd_start(message, state, nav_fresh=True)


@router.message(Command("id"))
async def cmd_id(message: Message) -> None:
    # Не через flow.open_root — Markdown-форматирование (`chat_id` в
    # обратных кавычках) не проходит через универсальный open_root, который
    # не принимает parse_mode; расширять ради одной команды не стали
    # (см. Part 17 ТЗ — не переписывать без необходимости). RULE 1
    # (удаление триггера) применяем отдельно, best-effort.
    await flow.delete_trigger(message)
    await message.answer(texts.MY_ID_TEMPLATE.format(chat_id=message.chat.id), parse_mode="Markdown")


@router.message(Command("portfolio"))
async def cmd_portfolio(message: Message, state: FSMContext) -> None:
    # NAV anchor (persistent-клавиатура) гарантируется автоматически внутри
    # flow.open_root/open_flow (см. bot/flow.py::ensure_nav_anchor) —
    # отдельно заботиться о ней здесь не нужно.
    if (await client_menu_settings()).get("portfolio") is False:
        await flow.open_root(message, state, "Этот раздел сейчас скрыт.", await configured_client_home_keyboard())
        return
    await flow.open_root(message, state, "Открыть портфолио:", webapp_open_keyboard(config.miniapp_url(), "portfolio", "📁 Открыть портфолио"))


@router.message(Command("about"))
async def cmd_about(message: Message, state: FSMContext) -> None:
    if (await client_menu_settings()).get("about") is False:
        await flow.open_root(message, state, "Этот раздел сейчас скрыт.", await configured_client_home_keyboard())
        return
    await flow.open_root(message, state, "Открыть «Обо мне»:", webapp_open_keyboard(config.miniapp_url(), "about", "👤 Открыть «Обо мне»"))


@router.message(Command("brief"))
async def cmd_brief(message: Message, state: FSMContext) -> None:
    if (await client_menu_settings()).get("brief") is False:
        await flow.open_root(message, state, "Этот раздел сейчас скрыт.", await configured_client_home_keyboard())
        return
    await flow.open_root(message, state, "Открыть заявку:", webapp_open_keyboard(config.miniapp_url(), "brief", "✍️ Оставить заявку"))


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    # Раньше проверялось FSM-состояние BriefStates.awaiting_tz_file — теперь
    # "жду файл" хранится persistent в самой заявке (см.
    # content_store.find_lead_awaiting_file/mark_tz_file_received,
    # bot/handlers/webapp.py::handle_tz_file), переживает рестарт бота.
    # /cancel здесь просто снимает флаг ожидания — заявка остаётся как есть.
    awaiting_lead = await content_store.find_lead_awaiting_file(message.from_user.id)
    if awaiting_lead is not None:
        await content_store.mark_tz_file_received(awaiting_lead["id"])
        text = "Хорошо, отменил ожидание файла."
    else:
        text = "Отменять было нечего."
    # reply_markup=None — TRANSIENT-экран не несёт persistent-клавиатуру,
    # её уже обеспечивает NAV anchor (см. bot/flow.py).
    await flow.open_root(message, state, text, None)


@router.message(F.text == texts.OPEN_APP_BUTTON)
async def open_app_button(message: Message, state: FSMContext) -> None:
    # "🚀 Открыть приложение" — этой кнопки больше нет в main_reply_keyboard
    # (прямой запуск теперь через Telegram Menu Button, см. bot/main.py::
    # _setup_menu_button), но handler оставлен: у части клиентов может быть
    # закэширована старая reply-клавиатура ДО этого деплоя — если такая
    # кнопка всё же придёт текстом, она по-прежнему должна работать, а не
    # тихо проваливаться в fallback_text.
    await flow.open_root(
        message, state,
        "Открыть приложение:",
        webapp_open_keyboard(config.miniapp_url(), "portfolio", texts.OPEN_APP_BUTTON),
    )


async def main_menu_or_confirm(message: Message, state: FSMContext) -> None:
    """Общая логика "⌂ Главное меню" для клиента (этот router) и владельца
    (bot/handlers/admin.py::admin_main_menu_button — тот же текст кнопки,
    но зарегистрирован отдельно и РАНО в admin.py, до AdminStates.*, F.text
    мастеров, иначе они проглотили бы текст кнопки как обычный ввод — см.
    bot/keyboards.py::main_reply_keyboard).

    Нет активного bot/FSM-состояния — терять нечего, просто сбрасываем
    TRANSIENT-экран и триггер (см. flow.main_menu_cleanup) — БЕЗ WELCOME:
    "Главное меню" не /start, NAV anchor уже существует и его не нужно
    трогать. Есть — показываем подтверждение (inline, без отдельного
    долгоживущего state под саму confirmation, см.
    bot/keyboards.py::main_menu_confirm_keyboard)."""
    if await state.get_state() is None:
        # Keep the designer's existing /admin navigation behaviour intact.
        if config.DESIGNER_CHAT_ID and str(message.chat.id) == str(config.DESIGNER_CHAT_ID):
            await flow.main_menu_cleanup(message, state)
        else:
            await flow.open_root(message, state, texts.CLIENT_HOME, await configured_client_home_keyboard())
        return
    await flow.delete_trigger(message)
    # NAV anchor не затронут этим экраном — освежать нечего (см. bot/flow.py).
    await message.answer(texts.MAIN_MENU_CONFIRM_TEXT, reply_markup=main_menu_confirm_keyboard())


@router.message(F.text == texts.MAIN_MENU_BUTTON)
async def main_menu_button(message: Message, state: FSMContext) -> None:
    await main_menu_or_confirm(message, state)


@router.callback_query(F.data == "mainmenu:confirm")
async def main_menu_confirm(callback: CallbackQuery, state: FSMContext) -> None:
    # callback.message — то самое confirmation-сообщение; main_menu_cleanup
    # сам удалит его как "триггер" (RULE 1). NAV anchor не трогаем — это
    # "Главное меню", не /start (см. bot/flow.py::main_menu_cleanup).
    await flow.main_menu_cleanup(callback.message, state)
    if not (config.DESIGNER_CHAT_ID and str(callback.message.chat.id) == str(config.DESIGNER_CHAT_ID)):
        await flow.open_flow(callback.message, state, texts.CLIENT_HOME, await configured_client_home_keyboard())
    await callback.answer()


@router.callback_query(F.data == "mainmenu:decline")
async def main_menu_decline(callback: CallbackQuery, state: FSMContext) -> None:
    # Ничего не сбрасываем — только убираем сам вопрос; экран/состояние,
    # которые были ДО "Главное меню", остаются как есть.
    try:
        await callback.message.delete()
    except TelegramAPIError:
        pass
    await callback.answer()


def _client_identity_line(message: Message) -> str:
    user = message.from_user
    name = " ".join(filter(None, [user.first_name, user.last_name])) or "не указано"
    contact = f"@{user.username}" if user.username else f"id {user.id}"
    return f"Клиент: {name} ({contact})"


# Presentation-only защита от Telegram-лимита на длину исходящего сообщения
# (4096 символов) — тот же принцип, что и bot/lead.py::_MAX_DETAIL_LENGTH/
# _clamp_to_telegram_limit (запас под сам маркер обрезки), но не та же
# функция: там обрезаются целыми СТРОКАМИ с конца списка (подходит для
# карточки заявки с множеством коротких строк), здесь единственное поле
# переменной длины — сам текст клиента, поэтому обрезается только оно,
# заголовок/идентичность/список активных заявок всегда сохраняются целиком.
_MAX_RELAY_LENGTH = 4000

# Реальный жёсткий лимит Telegram на исходящее текстовое сообщение.
_TELEGRAM_HARD_LIMIT = 4096


def _clamp_relay_client_text(header_lines: list[str], client_text: str) -> str:
    header_len = len("\n".join(header_lines)) + 1  # +1 — перевод строки перед текстом клиента
    available = max(_MAX_RELAY_LENGTH - header_len, 0)
    if len(client_text) <= available:
        return client_text
    if available == 0:
        # Патологический случай (Stage C Batch 1 review) — самому header'у
        # уже некуда деться, добавлять маркер "…" здесь означало бы вернуть
        # непустую строку без единого символа текста клиента под ней, что
        # раньше и приводило к превышению бюджета (header_len + маркер).
        # Пустая строка честно отражает "текста клиента здесь не поместилось".
        return ""
    marker = "…"
    return client_text[: available - len(marker)] + marker


def _enforce_telegram_hard_limit(text: str) -> str:
    """Последний, безусловный рубеж (Stage C Batch 1, fix после review) —
    _clamp_relay_client_text ограничивает только текст клиента и рассчитан
    на header в разумных пределах; сам header (номер заявки, identity,
    список активных заявок) сознательно не обрезается там, чтобы не терять
    контекст в обычном случае. Но если header патологически большой
    (например, у одного клиента сотни активных заявок — ничем в этом файле
    не ограничено), даже пустой текст клиента не спасает: собранное
    сообщение всё равно может быть длиннее реального лимита Telegram.
    Эта функция — safety net поверх уже полностью собранной строки,
    применяется последней, прямо перед отправкой."""
    if len(text) <= _TELEGRAM_HARD_LIMIT:
        return text
    marker = "…"
    return text[: _TELEGRAM_HARD_LIMIT - len(marker)] + marker


# Зарегистрирован ПЕРЕД fallback_text ниже, тем же catch-all F.text — в
# рамках одного router первый совпавший хендлер побеждает (см. bot/main.py:
# роутеры пробуются по порядку, а внутри router — тоже по порядку
# регистрации), поэтому через обычный dispatch fallback_text для клиентов
# больше не достижим вообще. Единственный оставшийся вызов fallback_text —
# явный прямой вызов ниже, только для сообщений из DESIGNER_CHAT_ID (сбой
# самого relay обрабатывается отдельно, своим текстом, см. except ниже, а
# не падением в generic fallback).

def _lead_choice_keyboard(leads, source_message_id, kind="text"):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"Заявка #{lead['id']}",
            callback_data=(f"clientleadroute:{source_message_id}:{lead['id']}:media" if kind == "media" else f"clientleadroute:{source_message_id}:{lead['id']}"))]
        for lead in leads[:20]
    ])


@router.callback_query(F.data.startswith("clientleadroute:"))
async def route_client_message_to_lead(callback: CallbackQuery) -> None:
    try:
        parts = callback.data.split(":")
        _, source_id, lead_id = parts[:3]
        kind = parts[3] if len(parts) == 4 else "text"
        if kind not in {"text", "media"}:
            raise ValueError("invalid kind")
        source_id, lead_id = int(source_id), int(lead_id)
        if source_id <= 0 or callback.message.chat.type != "private":
            raise ValueError("invalid source")
    except (ValueError, AttributeError):
        await callback.answer("Не удалось определить сообщение.", show_alert=True)
        return
    leads = await content_store.list_leads_by_user(callback.from_user.id)
    if not any(int(item["id"]) == lead_id and item["status"] in content_store.ACTIVE_LEAD_STATUSES for item in leads):
        await callback.answer("Заявка недоступна.", show_alert=True)
        return
    try:
        bound = await content_store.bind_pending_client_message(callback.from_user.id, lead_id, source_id)
    except Exception:
        logger.exception("Could not bind pending client message")
        await callback.answer("Не удалось сохранить сообщение. Попробуйте позже.", show_alert=True)
        return
    if bound is None:
        await callback.answer("Сообщение недоступно или уже прикреплено к другой заявке.", show_alert=True)
        return
    if bound["already_bound"]:
        await callback.answer("Сообщение уже прикреплено к этой заявке.")
        return
    source = type("ClientArchiveSource", (), {})()
    source.bot, source.chat, source.message_id = callback.bot, callback.message.chat, source_id
    archived = await client_materials_archive.archive_lead_material(source, lead_id)
    await callback.message.edit_text(f"Сообщение прикреплено к заявке #{lead_id}.")
    await callback.answer("Сохранено в заявке" if not archived else "Сохранено в заявке и архиве")


@router.message(F.text)
async def relay_client_text_to_designer(message: Message, state: FSMContext) -> None:
    """Свободный текст клиента -> рабочий чат дизайнера (Stage B) — раньше
    любой нераспознанный текст уходил в fallback_text и не доходил до
    дизайнера вообще (см. Stage A аудит). DESIGNER_CHAT_ID исключён явно
    (str(...) == config.DESIGNER_CHAT_ID, тот же паттерн, что и
    content_store._require_designer) — иначе собственная идле-переписка
    дизайнера со своим ботом вне admin FSM (нет активного AdminStates —
    admin.router её не перехватывает и она долетает досюда) relay'илась бы
    дизайнеру же, что бессмысленно; для этого случая — прежнее поведение
    (fallback_text).

    Активная заявка определяется через content_store.ACTIVE_LEAD_STATUSES
    (NEW/VIEWED/IN_PROGRESS/WAITING_CLIENT) — DONE/CANCELLED намеренно не
    считаются: сообщение по давно закрытой заявке не должно молча к ней
    прикрепляться (см. Stage B ТЗ). Ровно одна активная заявка -> сообщение
    привязывается к ней явно; ноль или несколько -> "Общее обращение" (бот
    сознательно не угадывает, к какой из нескольких заявок относится текст
    — это решает дизайнер сам, ему показан список номеров).

    Без parse_mode (обычный текст, не HTML) — текст клиента подставляется
    как есть, без escape: HTML-режим здесь означал бы риск сломать
    отправку, если в тексте клиента случайно окажутся "<"/">" (Telegram
    попытался бы распарсить их как теги и отверг бы сообщение целиком)."""
    if not config.DESIGNER_CHAT_ID or str(message.chat.id) == config.DESIGNER_CHAT_ID:
        await fallback_text(message, state)
        return

    active_leads = [
        lead for lead in await content_store.list_leads_by_user(message.from_user.id)
        if lead["status"] in content_store.ACTIVE_LEAD_STATUSES
    ]
    history_saved = True
    if getattr(message, "message_id", None):
        try:
            if len(active_leads) == 1:
                await content_store.add_client_message(
                    message.from_user.id, active_leads[0]["id"], message.message_id,
                    "text", message.text,
                )
            elif len(active_leads) > 1:
                await content_store.save_pending_client_message(
                    message.from_user.id, message.message_id, "text", message.text,
                )
        except Exception:
            history_saved = False
            logger.exception("Could not persist inbound client message")
    identity_line = _client_identity_line(message)

    if len(active_leads) == 1:
        lines = [f"💬 Сообщение по заявке #{active_leads[0]['id']}", "", identity_line]
    else:
        lines = ["💬 Общее обращение", "", identity_line]
        if active_leads:
            lead_ids = ", ".join(f"#{lead['id']}" for lead in active_leads)
            lines.append(f"Активные заявки: {lead_ids}")
    header_lines = lines + ["", "Текст клиента:"]
    lines = header_lines + [_clamp_relay_client_text(header_lines, message.text)]
    text = _enforce_telegram_hard_limit("\n".join(lines))

    try:
        await message.bot.send_message(chat_id=config.DESIGNER_CHAT_ID, text=text, parse_mode=None)
    except Exception:
        logger.exception("Не удалось передать сообщение клиента дизайнеру (user_id=%s)", message.from_user.id)
        await message.answer("Не получилось отправить сообщение дизайнеру. Попробуйте ещё раз чуть позже.")
        return

    # A single active lead has an unambiguous archive destination. Keep the
    # existing designer DM relay as the primary delivery path; archive is
    # best-effort and must not misroute messages when multiple leads exist.
    if len(active_leads) == 1:
        await client_materials_archive.archive_lead_material(message, active_leads[0]["id"])
    if not history_saved:
        await message.answer("Сообщение передано дизайнеру, но сохранить историю не удалось. Попробуйте позже.")
        return
    if len(active_leads) > 1 and getattr(message.chat, "type", "private") == "private" and getattr(message, "message_id", None) is not None:
        await message.answer(
            "Сообщение отправлено дизайнеру. К какой заявке его прикрепить?",
            reply_markup=_lead_choice_keyboard(active_leads, message.message_id),
        )
    else:
        await message.answer("Сообщение отправлено дизайнеру ✅")


def _message_media_ref(message) -> dict:
    for kind in ("document", "video", "animation", "photo"):
        item = getattr(message, kind, None)
        if kind == "photo" and item:
            item = item[-1]
        file_id = getattr(item, "file_id", None)
        if isinstance(file_id, str) and file_id:
            return {"media": {"kind": kind, "file_id": file_id,
                              "file_unique_id": getattr(item, "file_unique_id", None)}}
    return {}


async def relay_client_media_to_designer(message: Message) -> None:
    """Медиа клиента -> рабочий чат дизайнера, когда файл НЕ ожидается ни
    одной заявкой (см. bot/handlers/webapp.py::handle_tz_file).

    Зачем: свободный текст клиента дизайнеру уже доходит (см.
    relay_client_text_to_designer выше), а фото/документ — нет. Файл, у
    которого не оказалось ожидающей заявки, просто исчезал: ни материала,
    ни пересылки, ни ответа клиенту. Человек считал, что отправил.

    Что этот путь НЕ делает, намеренно: не создаёт заявку, не изменяет
    существующую, не пишет материал и не трогает awaiting_tz_file. Файл,
    пришедший ВНЕ ожидания, к заявке автоматически не привязывается — это
    решает дизайнер. Заголовок сообщения устроен так же, как у текстового
    relay: одна активная заявка -> её номер, иначе «общее обращение» со
    списком активных номеров.

    Вызывается напрямую из handle_tz_file, а не отдельным хендлером:
    aiogram останавливает propagation на первом совпавшем фильтре
    ("stops propagation on first match"), а handle_tz_file уже матчит
    document/photo/video/animation — до отдельного хендлера в этом роутере
    обновление просто не дошло бы."""
    if not config.DESIGNER_CHAT_ID or str(message.chat.id) == config.DESIGNER_CHAT_ID:
        return

    active_leads = [
        lead for lead in await content_store.list_leads_by_user(message.from_user.id)
        if lead["status"] in content_store.ACTIVE_LEAD_STATUSES
    ]
    history_saved = True
    if getattr(message, "message_id", None):
        try:
            if len(active_leads) == 1:
                await content_store.add_client_message(
                    message.from_user.id, active_leads[0]["id"], message.message_id,
                    "media", getattr(message, "caption", None), **_message_media_ref(message),
                )
            elif len(active_leads) > 1:
                await content_store.save_pending_client_message(
                    message.from_user.id, message.message_id, "media", getattr(message, "caption", None), **_message_media_ref(message),
                )
        except Exception:
            history_saved = False
            logger.exception("Could not persist inbound client message")
    identity_line = _client_identity_line(message)
    if len(active_leads) == 1:
        lines = [f"📎 Материал по заявке #{active_leads[0]['id']}", "", identity_line]
    else:
        lines = ["📎 Материал (общее обращение)", "", identity_line]
        if active_leads:
            lines.append("Активные заявки: " + ", ".join(f"#{lead['id']}" for lead in active_leads))
    # Явно предупреждаем дизайнера: этот файл НЕ привязан к заявке, в
    # отличие от материалов, полученных в режиме ожидания.
    lines.append("")
    lines.append("Файл прислан вне запроса материалов — к заявке не прикреплён.")

    try:
        await message.bot.send_message(
            chat_id=config.DESIGNER_CHAT_ID, text=_enforce_telegram_hard_limit("\n".join(lines)), parse_mode=None,
        )
        # forward, а не скачивание: файл остаётся у Telegram, ни одного
        # байта через Render — тот же принцип, что и у handle_tz_file.
        await message.forward(chat_id=config.DESIGNER_CHAT_ID)
    except Exception:
        logger.exception("Не удалось передать медиа клиента дизайнеру (user_id=%s)", message.from_user.id)
        await message.answer("Не получилось отправить файл дизайнеру. Попробуйте ещё раз чуть позже.")
        return

    # Only unambiguous incoming media is mirrored to the corresponding
    # archive topic. It remains an informal message, not a lead attachment.
    if len(active_leads) == 1:
        await client_materials_archive.archive_lead_material(message, active_leads[0]["id"])
    if not history_saved:
        await message.answer("Сообщение передано дизайнеру, но сохранить историю не удалось. Попробуйте позже.")
        return
    if len(active_leads) > 1 and getattr(message.chat, "type", "private") == "private" and getattr(message, "message_id", None) is not None:
        await message.answer(
            "Файл отправлен дизайнеру. К какой заявке его прикрепить?",
            reply_markup=_lead_choice_keyboard(active_leads, message.message_id, "media"),
        )
    else:
        await message.answer("Файл отправлен дизайнеру ✅")


# Держим последним в этом роутере (тот же catch-all F.text, что и раньше —
# сохранён ради этой позиции и общего router-порядка, а не потому что
# дальнейший dispatch когда-либо сюда попадёт: relay_client_text_to_designer
# выше матчит тот же F.text и зарегистрирован раньше, поэтому реально вызывается
# только явно, напрямую из него — для сообщений из DESIGNER_CHAT_ID, см. Stage B).
@router.message(F.text)
async def fallback_text(message: Message, state: FSMContext) -> None:
    await flow.open_root(
        message, state,
        "Не совсем поняла 🙂 Воспользуйтесь кнопками ниже.",
        None,
    )
