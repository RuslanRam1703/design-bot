"""Админ-режим для дизайнера (см. ТЗ, раздел 8): добавление/редактирование/
удаление кейсов портфолио и FAQ, редактирование текста "Обо мне" — прямо
из переписки с ботом, без доступа к коду и без пересборки.

Доступ гарантированно только у DESIGNER_CHAT_ID — см. router.message.filter
и router.callback_query.filter ниже (применяются ко всем хендлерам файла) и
дополнительно content_store._require_designer на каждой мутирующей функции.

Навигация двухуровневая: /admin -> раздел (Кейсы / FAQ / Обо мне) ->
действие (Добавить / Редактировать / Удалить). Callback "adminmenu:*"
универсален — используется отовсюду как "назад" к разделу или к корню.
"""

import logging
from io import BytesIO
from urllib.parse import urlencode, urlsplit, urlunsplit, parse_qsl
from html import escape
import math
import zipfile
from datetime import datetime, timezone
from typing import Any, Callable

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State
from aiogram.types import InlineKeyboardButton, WebAppInfo, BufferedInputFile, CallbackQuery, InlineKeyboardMarkup, Message

from bot import admin_keyboards as kb
from bot import access_control, behance, config, content_store, flow, media_archive, telegram_media, texts
from bot import pricing_guidance, owner_maintenance
from bot import lead as lead_format
from bot.handlers.start import main_menu_or_confirm
from bot.states import AdminStates

router = Router(name="admin")
logger = logging.getLogger(__name__)

# Единая формулировка на оба места, где резолвится обложка из Telegram
# (создание и редактирование кейса) — чтобы дизайнер видел одно и то же
# объяснение независимо от пути. Никаких внутренних деталей: ни traceback,
# ни класса исключения, ни HTTP-кодов, ни тем более токенов — причина
# уходит только в логи (см. logger.warning рядом с вызовами).
_TELEGRAM_COVER_ERROR = (
    "Не удалось получить обложку из Telegram 🙁 Проверьте, что это ссылка "
    "на публичный пост с изображением."
)

# Тот же текст, что показывался в ветке создания кейса до вынесения в
# константу — теперь он нужен ещё и ветке с caption (Telegram
# «Поделиться»), и оба места обязаны говорить дизайнеру одно и то же.
_BEHANCE_COVER_ERROR = (
    "Не удалось получить обложку с Behance 🙁 Проверьте, что это ссылка "
    "на публичный проект, и пришлите её ещё раз — либо загрузите фото."
)

# Инвариант источника обложки: external_url осмыслен ТОЛЬКО пока cover —
# это та самая картинка, которую резолвер получил ИЗ этого external_url.
# Как только обложкой становится собственный файл дизайнера, ссылка
# протухает — а "Смотреть подробнее" в Mini App показывается по ОДНОМУ
# лишь наличию external_url (см. webapp/js/app.js renderCase). Не сбросив
# её, мы бы увели клиента на чужой Behance-проект или на Telegram-пост,
# не имеющий отношения к картинке, которую он видит на обложке.
#
# external_url=None, а не удаление ключа: update_case делает c.update(...)
# и удалять поля не умеет, а None уезжает в JSON как null и одинаково
# falsy и в Python, и в JS — то есть кнопка исчезает, а content_store.py
# менять не приходится.
def _uploaded_cover_fields(source_ref: str | None) -> dict[str, str | None]:
    """Поля источника для обложки, загруженной дизайнером напрямую.
    source_ref — ссылка на архивное сообщение (archive:<канал>:<id>) либо
    None, когда архив не сконфигурирован и обложка легла в прежний
    storage."""
    return {"source_type": "upload", "external_url": None, "source_ref": source_ref}


_COVER_UPLOAD_ERROR = "Не удалось загрузить изображение, попробуйте ещё раз 🙁"

# Отдельный текст именно для незаданного MEDIA_ARCHIVE_CHANNEL: "попробуйте
# ещё раз" здесь было бы прямой ложью — повтор не поможет, пока переменная
# окружения не выставлена. Ни имени переменной со значением, ни traceback,
# ни каких-либо секретов; что именно чинить — видно в логах.
_ARCHIVE_NOT_CONFIGURED_ERROR = (
    "Загрузка обложек сейчас недоступна: не настроен канал-архив ⚙️\n\n"
    "Пока можно добавить кейс ссылкой на проект Behance или на публичный "
    "пост в Telegram."
)


def _source_url_from_message(message: Message) -> str | None:
    """Ссылка на внешний источник обложки из сообщения — из caption, если
    сообщение с медиа, иначе из text. None, если поддерживаемой ссылки нет.

    Зачем читать caption: Telegram «Поделиться» доставляет публичный пост
    боту как photo + caption, а НЕ как текст (проверено на реальных
    aiogram-объектах: при наличии caption message.text == None). Раньше
    такое сообщение выигрывал фильтр F.photo, ссылка молча терялась, а
    фотография ещё и переопубликовывалась в архив — то есть кейс со
    ссылкой на чужой пост становился обычным upload'ом. Приоритет отдан
    НАМЕРЕНИЮ (что за работа), а не транспорту (чем её прислали).

    Распознаются ровно те же формы, что и для текстовой ветки — теми же
    валидаторами резолверов. Никакого своего парсинга URL: caption
    целиком должен быть валидной ссылкой, произвольный текст вокруг
    ссылки источником не считается (то же поведение, что и у текстовой
    ветки до этого изменения)."""
    raw = (message.caption or message.text or "").strip()
    if not raw:
        return None
    if behance.is_behance_project_url(raw) or telegram_media.is_telegram_post_url(raw):
        return raw
    return None


async def _cover_from_source_url(url: str) -> tuple[str, dict[str, str | None]]:
    """Внешняя ссылка -> (cover, поля источника). Единственное место, где
    решается, какой резолвер применить — им пользуются и текстовая ветка,
    и ветка с caption, и замена обложки, чтобы routing не разъехался между
    тремя копиями.

    Вызывать только для url, прошедшего _source_url_from_message. Бросает
    исходное исключение резолвера (BehanceResolveError /
    TelegramMediaResolveError) — вызывающий код сам решает, какой текст
    показать дизайнеру.

    Ни архив, ни storage здесь не участвуют: обложка живёт на чужом CDN,
    ни одного байта картинки через Render не проходит."""
    if behance.is_behance_project_url(url):
        cover = await behance.resolve_cover_url(url)
        return cover, {"source_type": "behance", "external_url": url, "source_ref": url}
    normalized = telegram_media.normalize_post_url(url)
    cover = await telegram_media.resolve_cover_url(normalized)
    return cover, {"source_type": "telegram_post", "external_url": normalized, "source_ref": normalized}


async def _cover_from_upload(bot: Any, file_id: str | BufferedInputFile) -> tuple[str, dict[str, str | None]]:
    """Загруженное фото -> (cover_url, поля источника).

    Публикуем фото в публичный архив-канал и берём tokenless CDN-адрес из
    веб-превью поста — так обложка получает browser-loadable URL, не
    раскрывая BOT_TOKEN (см. bot/media_archive.py). Ни одного байта
    картинки через Render при этом не проходит: в архив уходит file_id, а
    не файл.

    Отката на прежний save_case_photo здесь НЕТ сознательно: если
    MEDIA_ARCHIVE_CHANNEL не задан, поднимается
    MediaArchiveNotConfigured, и загрузка обложки честно не выполняется.
    Тихий откат означал бы две одновременно живущие production-
    архитектуры — часть обложек уезжала бы в старое хранилище незаметно
    для дизайнера. Галерея и изображения разделов при этом продолжают
    работать через прежний storage: в архив идут ТОЛЬКО обложки.

    Lifecycle: если после успешного sendPhoto обложку не удалось
    разрезолвить, только что созданное архивное сообщение удаляется здесь
    же — иначе в канале оставался бы мусор, на который никто не
    ссылается. Старое архивное сообщение кейса тут НЕ трогается: его
    удаляет вызывающий код и только ПОСЛЕ успешной записи в
    portfolio.json."""
    message_id, post_url = await media_archive.send_archive_photo(bot, file_id)
    source_ref = media_archive.build_source_ref(message_id)

    # try/finally с флагом, а НЕ except: удалить только что созданное
    # архивное сообщение нужно при ЛЮБОМ незавершении, а не только при
    # TelegramMediaResolveError. Прежний узкий except пропускал
    # TimeoutError, и сообщение оставалось сиротой в канале (проверено в
    # production).
    #
    # Почему finally, а не "except Exception: cleanup; raise":
    # - здесь нет except вообще, поэтому исключение уходит наверх ровно
    #   своим типом и со своим traceback — ничего не проглатывается;
    # - asyncio.CancelledError наследует BaseException, а не Exception,
    #   поэтому except Exception оставил бы сироту при отмене задачи;
    # - удаление привязано к флагу, который ставится строкой ниже
    #   успешного resolve, поэтому после успеха оно невозможно.
    #
    # ВАЖНО: delete_archive_message по контракту best-effort и НИКОГДА не
    # бросает (см. bot/media_archive.py) — иначе исключение из finally
    # подменило бы собой настоящую причину сбоя. Это инвариант, на который
    # здесь опираются; он закреплён отдельным тестом.
    resolved = False
    try:
        cover = await telegram_media.resolve_cover_url(post_url)
        resolved = True
        return cover, _uploaded_cover_fields(source_ref)
    finally:
        if not resolved:
            await media_archive.delete_archive_message(bot, source_ref)

async def _gallery_image_from_upload(bot: Any, file_id: str | BufferedInputFile) -> tuple[str, str]:
    """Загруженное фото галереи -> (cdn_url, archive_ref).

    Тот же путь, что и у обложки (_cover_from_upload выше): фото уходит в
    архив-канал по file_id, а адрес картинки берётся из веб-превью поста —
    tokenless CDN-ссылка, ни одного байта через Render.

    Почему галерея больше НЕ идёт через save_case_photo: R2 в production не
    сконфигурирован, поэтому save_case_photo писал файл на диск Render, а
    он эфемерный (free plan, диск не подключён) — картинка исчезала при
    следующем деплое, оставляя в images[] ссылку на несуществующий файл.
    Обложки эту же проблему уже решили архивом; галерея повторяет решение,
    а не заводит второе.

    Fallback'а на save_case_photo здесь нет сознательно — по той же
    причине, что и у обложек: тихий откат означал бы две одновременно
    живущие архитектуры хранения, часть картинок молча уезжала бы в
    эфемерное хранилище.

    Lifecycle — как у обложки: если после успешного sendPhoto картинку не
    удалось разрезолвить, только что созданное архивное сообщение удаляется
    здесь же, чтобы не оставить сироту в канале. try/finally с флагом, а не
    except: убрать нужно при ЛЮБОМ незавершении, включая CancelledError
    (она наследует BaseException) и TimeoutError."""
    message_id, post_url = await media_archive.send_archive_photo(bot, file_id)
    archive_ref = media_archive.build_source_ref(message_id)
    resolved = False
    try:
        url = await telegram_media.resolve_cover_url(post_url)
        resolved = True
        return url, archive_ref
    finally:
        if not resolved:
            await media_archive.delete_archive_message(bot, archive_ref)


# Куда возвращает универсальная "❌ Отмена" (cancel_keyboard) — по значению
# cancel_to, проставленному в state.data в момент входа в конкретный мастер
# (см. _resolve_cancel). Раньше "Отмена" всегда вела в корень /admin, из-за
# чего на 3-м уровне вложенности (опции услуги) отмена выбрасывала мимо и
# услуги, и раздела "Услуги и цены" — не как "Готово", которое всегда
# возвращает к непосредственному родителю.
CANCEL_TARGETS: dict[str, tuple[str, Callable[[], InlineKeyboardMarkup]]] = {
    "cases": ("Отменено. Кейсы портфолио:", kb.admin_cases_menu_keyboard),
    "faq": ("Отменено. FAQ:", kb.admin_faq_menu_keyboard),
    "pricing": ("Отменено. Услуги и цены:", kb.pricing_menu_keyboard),
    "categories": ("Отменено. Категории портфолио:", kb.categories_menu_keyboard),
    "backup": ("Отменено. Бэкап:", kb.backup_menu_keyboard),
    "root": ("Отменено. Админ-меню:", kb.admin_root_keyboard),
}


async def _resolve_cancel(data: dict) -> tuple[str, InlineKeyboardMarkup, State | None, dict]:
    target = data.get("cancel_to")
    if target == "appearance":
        text, markup = await appearance_panel()
        return text, markup, None, {}
    if target == "options" and data.get("service_id"):
        return (
            "Отменено. Опции этой услуги:",
            kb.options_menu_keyboard(),
            AdminStates.edit_service_field_pick,
            {"service_id": data["service_id"]},
        )
    if target == "sections" and data.get("case_id"):
        case = await content_store.get_case_edit(config.DESIGNER_CHAT_ID, data["case_id"])
        return (
            "Отменено. Разделы кейса:",
            kb.case_sections_menu_keyboard(case.get("sections", []) if case else []),
            AdminStates.case_sections_menu,
            {"case_id": data["case_id"]},
        )
    if target == "images" and data.get("case_id"):
        case = await content_store.get_case_edit(config.DESIGNER_CHAT_ID, data["case_id"])
        return (
            "Отменено. Изображения кейса:",
            kb.case_images_menu_keyboard(case.get("images", []) if case else [], case.get("cover") if case else None),
            AdminStates.case_images_menu,
            {"case_id": data["case_id"]},
        )
    if target == "experience":
        # P1-3, Batch 8: раньше add-мастер записи опыта и вход в сам список
        # использовали cancel_to="root" — отмена теряла список "Опыт
        # работы" целиком и уводила прямо в Админ-меню (та же категория
        # находки, что Batch 7 исправил для заявок).
        entries = (await content_store.get_about()).get("experience", [])
        return "Отменено. Опыт работы:", kb.about_experience_menu_keyboard(entries), AdminStates.about_experience_menu, {}
    if target == "leads" and data.get("lead_id"):
        # P1-3, Batch 7: сохраняет карточку заявки, к которой была открыта
        # отмена (см. lead_reply_start) — та же логика, что sections/images
        # выше, а не общий CANCEL_TARGETS["root"], который её терял.
        lead = await content_store.get_lead(data["lead_id"])
        if lead is None:
            leads = await content_store.list_leads("ALL")
            return "Отменено. Заявка не найдена.\n\nЗаявки:", kb.leads_list_keyboard(leads, "ALL"), AdminStates.leads_list, {}
        return (
            "Отменено.\n\n" + lead_format.format_lead_admin_detail(lead),
            kb.lead_detail_keyboard(lead),
            AdminStates.lead_detail,
            {"lead_id": data["lead_id"]},
        )
    text, kb_builder = CANCEL_TARGETS.get(target, CANCEL_TARGETS["root"])
    return text, kb_builder(), None, {}


def _is_designer_message(message: Message) -> bool:
    return bool(config.DESIGNER_CHAT_ID) and str(message.chat.id) == config.DESIGNER_CHAT_ID


def _is_designer_callback(callback: CallbackQuery) -> bool:
    return bool(config.DESIGNER_CHAT_ID) and str(callback.message.chat.id) == config.DESIGNER_CHAT_ID


router.message.filter(_is_designer_message)
router.callback_query.filter(_is_designer_callback)


def _parse_number(text: str, *, min_value: float = 0) -> float | None:
    """min_value=0 по умолчанию — цены, сроки, коэффициенты и параметры
    округления не имеют смысла отрицательными; опечатка админа не должна
    напрямую попадать в клиент-facing цену (см. UX-аудит, находка F12)."""
    try:
        value = float(text.strip().replace(",", "."))
    except ValueError:
        return None
    if not math.isfinite(value) or value > 1_000_000_000_000 or value < min_value:
        return None
    return value


async def _admin_root_text() -> str:
    """Корень /admin с сводкой контента, ещё не готового к показу клиентам
    (см. UX-аудит, находки F01-F03) — needs_review/заглушки уже
    отслеживались по отдельности, но нигде не были собраны в одну сводку,
    которую дизайнер увидит без необходимости заходить в каждый раздел."""
    summary = await content_store.content_readiness_summary()
    total = summary["placeholder_cases"] + summary["about_pending_fields"] + summary["faq_pending"]
    if total == 0:
        return "Админ-меню:"
    parts = []
    if summary["placeholder_cases"]:
        parts.append(f"{summary['placeholder_cases']} кейс(ов) с фото-заглушкой")
    if summary["about_pending_fields"]:
        parts.append(f"«Обо мне» — {summary['about_pending_fields']} незаполненных полей")
    if summary["faq_pending"]:
        parts.append(f"{summary['faq_pending']} вопрос(ов) FAQ без финального ответа")
    return "Админ-меню:\n\n⚠️ Контент ещё не готов к показу клиентам: " + "; ".join(parts) + "."


@router.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext) -> None:
    await flow.open_root(message, state, await _admin_root_text(), kb.admin_root_keyboard())


@router.message(F.text == texts.ADMIN_BUTTON)
async def admin_button(message: Message, state: FSMContext) -> None:
    # "⚙️ Админ" в reply-клавиатуре (см. bot/keyboards.py::main_reply_keyboard)
    # — просто ярлык на /admin; router уже гарантирует _is_designer_message
    # (см. router.message.filter выше), другая проверка здесь не нужна.
    await cmd_admin(message, state)


@router.callback_query(F.data == "admincancel")
async def admin_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    """Универсальная кнопка "Отмена" на любом шаге, где ждём свободный
    текст/фото — без неё пришлось бы заново набирать /admin. Возвращает к
    разделу, с которого начался конкретный мастер (см. _resolve_cancel),
    а не всегда в корень."""
    await flow.discard_pending_case_upload(callback.bot, state)
    text, markup, next_state, next_data = await _resolve_cancel(await state.get_data())
    await flow.set_data_keep_nav(state, next_data)
    await state.set_state(next_state)
    await callback.message.edit_text(text, reply_markup=markup)
    await callback.answer()


@router.message(StateFilter(AdminStates), Command("cancel"))
async def admin_cancel_command(message: Message, state: FSMContext) -> None:
    """Текстовый /cancel как альтернатива инлайн-кнопке "❌ Отмена" — в
    клиентском флоу (bot/handlers/start.py) /cancel уже работает так,
    админка была единственным местом без него: набранный /cancel просто
    сохранялся как введённые данные (текст вопроса FAQ, название кейса...).

    В отличие от инлайн "❌ Отмена" (admin_cancel — редактирует
    callback.message на месте, orphan структурно невозможен), у текстовой
    команды нет прямой ссылки на предыдущее сообщение бота — сначала
    best-effort чистим то, что реально отслеживается (см.
    flow.cancel_transient и её докстринг про архитектурные границы этого
    best-effort), и только затем показываем новый экран."""
    await flow.discard_pending_case_upload(message.bot, state)
    text, markup, next_state, next_data = await _resolve_cancel(await state.get_data())
    await flow.cancel_transient(message, state)
    await flow.set_data_keep_nav(state, next_data)
    await state.set_state(next_state)
    await message.answer(text, reply_markup=markup)


@router.message(F.text == texts.MAIN_MENU_BUTTON)
async def admin_main_menu_button(message: Message, state: FSMContext) -> None:
    """"⌂ Главное меню" для владельца — та же логика, что у клиента (см.
    bot/handlers/start.py::main_menu_or_confirm), но зарегистрирована
    ЗДЕСЬ и РАНО (сразу после admin_cancel_command, до любого из
    AdminStates.*, F.text мастеров ниже) — иначе, будь владелец, например,
    в середине ввода ответа FAQ (AdminStates.add_faq_answer, F.text без
    доп. фильтра), текст кнопки был бы молча проглочен как введённые данные
    вместо того, чтобы сработать как аварийный выход (тот же принцип, что
    уже обеспечивает надёжность admin_cancel_command выше — регистрация
    раньше мастеров, а не какая-то особая приоритизация от aiogram)."""
    await main_menu_or_confirm(message, state)


# ---- Навигация между разделами (используется как "назад" отовсюду) ----

@router.callback_query(F.data == "adminmenu:root")
async def menu_root(callback: CallbackQuery, state: FSMContext) -> None:
    # flow.step_from_callback вместо raw callback.message.edit_text (P1-3,
    # Batch 1) — reset_state_keep_nav выше стирает _flow_msg_id/_flow_chat_id
    # (сохраняет только NAV-ключи), и raw edit_text ничего не ставило взамен:
    # экран физически корректен (тот же message_id), но TRANSIENT anchor
    # больше на него не указывает. step_from_callback правит именно это —
    # редактирует то же сообщение и заново фиксирует его как текущий экран,
    # чтобы /cancel и "⌂ Главное меню" знали, что удалять.
    await flow.reset_state_keep_nav(state)
    await flow.step_from_callback(callback, state, await _admin_root_text(), kb.admin_root_keyboard())
    await callback.answer()


@router.callback_query(F.data == "adminmenu:content")
async def menu_content(callback: CallbackQuery, state: FSMContext) -> None:
    await flow.reset_state_keep_nav(state)
    await flow.step_from_callback(callback, state, "Контент — что хотите изменить?", kb.admin_content_keyboard())
    await callback.answer()


@router.callback_query(F.data == "adminmenu:settings")
async def menu_settings(callback: CallbackQuery, state: FSMContext) -> None:
    await flow.reset_state_keep_nav(state)
    await flow.step_from_callback(callback, state, "Настройки и данные:", kb.admin_settings_keyboard())
    await callback.answer()


async def show_content_list(callback: CallbackQuery, state: FSMContext, section: str, page: int = 0) -> None:
    await flow.reset_state_keep_nav(state)
    if section == "cases":
        items = [c for c in await content_store.list_cases() if c.get("status") != "trashed"]
        title, prefix, key, menu = "Кейсы портфолио", "adminmoderatecase", "title", kb.admin_cases_menu_keyboard()
    elif section == "categories":
        items = await content_store.list_portfolio_types()
        title, prefix, key, menu = "Категории портфолио", "admincategory", "label", kb.categories_menu_keyboard()
    elif section == "faq":
        items = await content_store.list_faq()
        title, prefix, key, menu = "Вопросы и ответы", "adminfaqopen", "question", kb.admin_faq_menu_keyboard()
    else:
        await content_store.begin_pricing_edit(callback.message.chat.id)
        items = await content_store.list_services()
        title, prefix, key, menu = "Услуги и цены", "adminserviceopen", "name", kb.pricing_menu_keyboard()
    # Entry lists replace redundant edit selectors, while old callbacks remain compatible.
    hidden = {
        "cases": {"admincasesaction:edit", "admincasesaction:moderate", "admincasesaction:delete"},
        "categories": {"admincataction:rename", "admincataction:relservice", "admincataction:delete"},
        "faq": {"adminfaqaction:edit"},
        "pricing": {"adminpriceaction:edit"},
    }
    menu = InlineKeyboardMarkup(inline_keyboard=[
        row for row in menu.inline_keyboard if not any(b.callback_data in hidden[section] for b in row)
    ])
    text = f"{title} — {len(items)}.\n" + ("Выберите запись из списка." if items else "Пока ничего нет. Добавьте первую запись.")
    if section == "pricing":
        text += "\nИзменения прайса видны клиентам только после проверки и применения."
    await flow.step_from_callback(callback, state, text, kb.content_list_keyboard(
        items, section=section, prefix=prefix, label_key=key, menu=menu, page=page))
    await callback.answer()


@router.callback_query(F.data.startswith("adminlist:"))
async def content_list_page(callback: CallbackQuery, state: FSMContext) -> None:
    _, section, page = callback.data.split(":")
    if section not in {"cases", "categories", "faq", "pricing"} or not page.isdigit():
        await callback.answer("Обновите список.")
        return
    await show_content_list(callback, state, section, int(page))


@router.callback_query(F.data == "adminmenu:cases")
async def menu_cases(callback: CallbackQuery, state: FSMContext) -> None:
    await show_content_list(callback, state, "cases")


@router.callback_query(F.data == "adminmenu:faq")
async def menu_faq(callback: CallbackQuery, state: FSMContext) -> None:
    await show_content_list(callback, state, "faq")


@router.callback_query(F.data == "adminmenu:pricing")
async def menu_pricing(callback: CallbackQuery, state: FSMContext) -> None:
    await show_content_list(callback, state, "pricing")


@router.callback_query(F.data == "adminmenu:categories")
async def menu_categories(callback: CallbackQuery, state: FSMContext) -> None:
    await show_content_list(callback, state, "categories")


@router.callback_query(F.data.startswith("admincategory:"))
async def category_card(callback: CallbackQuery, state: FSMContext) -> None:
    category_id = callback.data.split(":", 1)[1]
    category = next((t for t in await content_store.list_portfolio_types() if t["id"] == category_id), None)
    if category is None:
        await menu_categories(callback, state)
        return
    await flow.reset_state_keep_nav(state)
    await state.update_data(cancel_to="categories")
    services = await content_store.list_services(live=True)
    service = next((s["name"] for s in services if s["id"] == category.get("related_service")), "Не выбрана")
    count = await content_store.count_cases_with_type(category_id)
    await flow.step_from_callback(callback, state,
        f"Категория: {escape(category['label'])}\nКейсов, включая корзину и черновики: {count}\nПохожая услуга: {escape(service)}",
        InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=f"{prefix}:{category_id}")]
            for label, prefix in [("Переименовать", "admincategoryrename"), ("Похожая услуга", "admincategoryservice"), ("Удалить категорию", "admincategorydelete")]
        ] + [[InlineKeyboardButton(text="К списку категорий", callback_data="adminmenu:categories")]]))
    await callback.answer()


APPEARANCE_LABELS = {
    "brand_name": "Название в шапке", "brand_caption": "Подпись в шапке",
    "hero_title": "Заголовок баннера", "hero_description": "Описание баннера",
    "hero_button": "Текст кнопки баннера",
}


async def appearance_panel() -> tuple[str, InlineKeyboardMarkup]:
    values = await content_store.appearance_settings(draft=True)
    text = "Оформление Mini App — черновик\n\n" + "\n\n".join(
        f"{label}:\n{escape(str(values[key]))}" for key, label in APPEARANCE_LABELS.items())
    text += "\n\nБаннер: " + ("показан" if values["hero_visible"] else "скрыт")
    text += "\nИзменения видны клиентам только после применения. Название самого бота в Telegram не меняется."
    rows = [[InlineKeyboardButton(text=label, callback_data=f"appearanceedit:{key}")] for key, label in APPEARANCE_LABELS.items()]
    rows += [
        [InlineKeyboardButton(text="Скрыть баннер" if values["hero_visible"] else "Показать баннер", callback_data="appearance:hide" if values["hero_visible"] else "appearance:show")],
        [InlineKeyboardButton(text="Предпросмотр", callback_data="appearance:preview")],
        [InlineKeyboardButton(text="Отменить черновые правки", callback_data="appearance:discardask")],
        [InlineKeyboardButton(text="Видимость разделов", callback_data="adminmenu:nav")],
        [InlineKeyboardButton(text="Назад к настройкам", callback_data="adminmenu:settings")],
    ]
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.startswith("appearance:"))
async def appearance_action(callback: CallbackQuery, state: FSMContext) -> None:
    action = callback.data.split(":")[1]
    await flow.reset_state_keep_nav(state)
    if action in {"hide", "show"}:
        await content_store.stage_appearance(callback.message.chat.id, "hero_visible", action == "show")
    elif action in {"apply", "discard"}:
        digest = callback.data.split(":", 2)[2] if callback.data.count(":") == 2 else ""
        try:
            await content_store.finish_appearance(callback.message.chat.id, apply=action == "apply", expected_digest=digest)
        except ValueError as exc:
            await callback.answer(str(exc), show_alert=True)
            return
    text, markup = await appearance_panel()
    digest = content_store.editor_digest(await content_store.appearance_settings(draft=True))[:24]
    if action == "preview":
        text = "Проверка оформления перед применением\n\n" + text
        url = config.miniapp_url()
        url += ("&" if "?" in url else "?") + "preview_appearance=1"
        markup = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Посмотреть в Mini App", web_app=WebAppInfo(url=url))],
            [InlineKeyboardButton(text="Применить оформление", callback_data=f"appearance:apply:{digest}")],
            [InlineKeyboardButton(text="Вернуться к правкам", callback_data="appearance:root")],
        ])
    elif action == "discardask":
        text = "Отменить черновые правки оформления? Опубликованное оформление сохранится."
        markup = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Отменить правки", callback_data=f"appearance:discard:{digest}")],
            [InlineKeyboardButton(text="Вернуться", callback_data="appearance:root")],
        ])
    elif action == "apply":
        text = "Оформление применено. Переоткройте Mini App.\n\n" + text
    await flow.step_from_callback(callback, state, text, markup)
    await callback.answer()


@router.callback_query(F.data.startswith("appearanceedit:"))
async def appearance_edit(callback: CallbackQuery, state: FSMContext) -> None:
    key = callback.data.split(":")[1]
    if key not in APPEARANCE_LABELS:
        await callback.answer("Поле не найдено.")
        return
    values = await content_store.appearance_settings(draft=True)
    await state.update_data(appearance_key=key, cancel_to="appearance")
    await flow.step_from_callback(callback, state,
        f"{APPEARANCE_LABELS[key]}\nСейчас: {escape(values[key])}\n\nВведите текст, до {content_store.APPEARANCE_LIMITS[key]} символов.",
        kb.cancel_keyboard())
    await state.set_state(AdminStates.appearance_value)
    await callback.answer()


@router.message(AdminStates.appearance_value, F.text)
async def appearance_value(message: Message, state: FSMContext) -> None:
    key = (await state.get_data())["appearance_key"]
    try:
        await content_store.stage_appearance(message.chat.id, key, message.text)
    except ValueError as exc:
        await flow.step_from_text(message, state, str(exc), kb.cancel_keyboard())
        return
    text, markup = await appearance_panel()
    await flow.step_from_text(message, state, "Сохранено в черновик.\n\n" + text, markup)
    await flow.finish_flow(state)


@router.callback_query(F.data == "adminmenu:nav")
async def menu_nav(callback: CallbackQuery, state: FSMContext) -> None:
    await flow.reset_state_keep_nav(state)
    ui_config = await content_store.get_ui_config()
    await flow.step_from_callback(
        callback, state,
        "Меню и навигация — нажмите пункт, чтобы включить/выключить:",
        kb.nav_menu_keyboard(ui_config),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adminnavtoggle:"))
async def nav_toggle(callback: CallbackQuery, state: FSMContext) -> None:
    key = callback.data.split(":", 1)[1]
    current = (await content_store.get_ui_config())["menu"].get(key, True)
    await content_store.set_menu_item_enabled(callback.message.chat.id, key, not current)
    updated = await content_store.get_ui_config()
    await callback.message.edit_text(
        "Меню и навигация — нажмите пункт, чтобы включить/выключить:",
        reply_markup=kb.nav_menu_keyboard(updated),
    )
    await callback.answer()


@router.callback_query(F.data == "adminmenu:about")
async def menu_about(callback: CallbackQuery, state: FSMContext) -> None:
    await flow.reset_state_keep_nav(state)
    about = await content_store.get_about()
    await flow.step_from_callback(
        callback, state,
        "Что изменить в разделе «Обо мне»?",
        kb.about_field_keyboard(about.get("needs_review_fields")),
    )
    await state.set_state(AdminStates.edit_about_field_pick)
    await callback.answer()


# ---- Кейсы: действия ----

@router.callback_query(F.data == "admincasesaction:add")
async def cases_add_start(callback: CallbackQuery, state: FSMContext) -> None:
    types = await content_store.list_portfolio_types()
    if not types:
        await callback.message.edit_text(
            "Сначала создайте категорию портфолио — например, «Сайты» или «Брендинг». Затем добавьте в неё кейс.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Создать категорию", callback_data="admincataction:add")],
                [InlineKeyboardButton(text="Назад", callback_data="adminmenu:cases")],
            ]),
        )
        await callback.answer()
        return
    await callback.message.edit_text("Категория нового кейса:", reply_markup=kb.category_pick_keyboard(types))
    await state.update_data(cancel_to="cases")
    await state.set_state(AdminStates.add_case_category)
    await callback.answer()


@router.callback_query(AdminStates.add_case_category, F.data.startswith("admincat:"))
async def cases_add_category(callback: CallbackQuery, state: FSMContext) -> None:
    type_id = callback.data.split(":", 1)[1]
    await state.update_data(type_id=type_id, cancel_to="categories")
    await callback.message.edit_text("Название кейса (текстом):", reply_markup=kb.cancel_keyboard())
    await state.set_state(AdminStates.add_case_title)
    await callback.answer()


@router.message(AdminStates.add_case_title, F.text)
async def cases_add_title(message: Message, state: FSMContext) -> None:
    # flow.step_from_text вместо message.answer (P1-3, Batch 1) — редактирует
    # тот же flow message вместо отправки нового (RULE 3), чтобы _flow_msg_id
    # не устаревал и /cancel на следующем шаге удалял актуальный prompt, а не
    # осиротевшее "Название кейса". См. bot/flow.py про архитектурную
    # границу primitives.
    case_id = await content_store.next_case_id()
    await state.update_data(title=message.text.strip(), case_id=case_id)
    await flow.step_from_text(
        message, state,
        "Пришлите фото для обложки или ссылку на Behance / публичный пост Telegram. "
        "Из ссылки подтянется обложка. Чтобы импортировать весь фотоальбом, "
        "его можно разместить в подключённом канале портфолио: бот создаст отдельный черновик.",
        kb.cancel_keyboard(),
    )
    await state.set_state(AdminStates.add_case_photo)


@router.message(AdminStates.add_case_photo, F.photo | F.document)
async def cases_add_photo(message: Message, state: FSMContext) -> None:
    data = await state.get_data()

    # Intent-first: если в caption пришла ссылка на Behance-проект или на
    # публичный пост Telegram, это НЕ загрузка файла, а тот же сценарий
    # "кейс по внешней ссылке" — просто доставленный через «Поделиться»
    # (см. _source_url_from_message). Фотография в таком сообщении —
    # превью чужой работы, и переопубликовывать её в наш архив нельзя.
    #
    # Проверка идёт ДО _is_valid_image_upload намеренно: если ссылка
    # распознана, сам вложенный файл не используется вообще, и его
    # mime-type значения не имеет.
    source_url = _source_url_from_message(message)
    if source_url:
        try:
            cover, source_fields = await _cover_from_source_url(source_url)
        except behance.BehanceResolveError as e:
            logger.warning("Behance cover resolve failed (new case, caption): %s", e)
            await flow.step_from_text(message, state, _BEHANCE_COVER_ERROR, kb.cancel_keyboard())
            return
        except telegram_media.TelegramMediaResolveError as e:
            logger.warning("Telegram cover resolve failed (new case, caption): %s", e)
            await flow.step_from_text(message, state, _TELEGRAM_COVER_ERROR, kb.cancel_keyboard())
            return
        except Exception:
            # Тот же точечный except, что и на upload-пути (см. ниже):
            # zlib.error и http.client.IncompleteRead не наследуют OSError,
            # поэтому расширение except'ов в резолверах их не покрывает, а
            # зависший мастер неотличим от неработающего бота. Полный
            # traceback сохраняется — ничего не прячется. Архив на этом
            # пути не задействован, убирать нечего.
            logger.exception("Unexpected source resolve failure (new case, caption)")
            await flow.step_from_text(message, state, _COVER_UPLOAD_ERROR, kb.cancel_keyboard())
            return
        await state.update_data(cover=cover, **source_fields)
        await flow.step_from_text(message, state, "Короткое описание задачи (пара предложений):", kb.cancel_keyboard())
        await state.set_state(AdminStates.add_case_description)
        return

    if not _is_valid_image_upload(message):
        await flow.step_from_text(message, state, "Нужно изображение (фото или файл-картинка) 📎.", kb.cancel_keyboard())
        return
    try:
        cover, source_fields = await _cover_from_upload(message.bot, await _archive_image_input(message))
    except ImageDocumentUploadError as exc:
        await flow.step_from_text(message, state, str(exc), kb.cancel_keyboard())
        return
    except media_archive.MediaArchiveNotConfigured:
        logger.error("MEDIA_ARCHIVE_CHANNEL не задан — загрузка обложки невозможна (case_id=%s)", data["case_id"])
        await flow.step_from_text(message, state, _ARCHIVE_NOT_CONFIGURED_ERROR, kb.cancel_keyboard())
        return
    except (media_archive.MediaArchiveError, telegram_media.TelegramMediaResolveError):
        logger.exception("Cover upload failed for new case (case_id=%s)", data["case_id"])
        await flow.step_from_text(message, state, _COVER_UPLOAD_ERROR, kb.cancel_keyboard())
        return
    except Exception:
        # Широкий except здесь — не "лишь бы бот не падал", а осознанный
        # выбор для ОДНОГО шага мастера. Причины:
        # - zlib.error и http.client.IncompleteRead не наследуют OSError,
        #   поэтому расширение except'ов в telegram_media их не покрывает,
        #   а это всё ещё транспортные, а не программные сбои;
        # - зависший мастер неотличим от «бот умер»: дизайнер не получает
        #   никакого сигнала и не знает, повторять ли отправку;
        # - logger.exception сохраняет полный traceback, поэтому НИЧЕГО не
        #   прячется — настоящая ошибка остаётся видимой в логах.
        # Архивное сообщение к этому моменту уже убрано (см. finally в
        # _cover_from_upload), FSM остаётся на этом же шаге, и повторная
        # отправка фото просто снова входит в этот хендлер.
        logger.exception("Unexpected cover upload failure for new case (case_id=%s)", data["case_id"])
        await flow.step_from_text(message, state, _COVER_UPLOAD_ERROR, kb.cancel_keyboard())
        return
    await state.update_data(cover=cover, **source_fields)
    await flow.step_from_text(message, state, "Короткое описание задачи (пара предложений):", kb.cancel_keyboard())
    await state.set_state(AdminStates.add_case_description)


@router.message(AdminStates.add_case_photo, F.text)
async def cases_add_photo_behance(message: Message, state: FSMContext) -> None:
    """Альтернатива загрузке фото на этом же шаге: ссылка на уже
    опубликованную работу — проект Behance ИЛИ публичный пост Telegram.
    Обложка в обоих случаях берётся с чужого CDN (см. bot/behance.py и
    bot/telegram_media.py) — наш storage backend (save_case_photo/R2) в
    этом пути НЕ участвует вообще, ни одного байта картинки через Render
    не проходит.

    Зарегистрирован СТРОГО между cases_add_photo (F.photo | F.document) и
    catch-all cases_add_photo_wrong: внутри одного router выигрывает первый
    совпавший хендлер, поэтому фото по-прежнему уходит в обычный upload,
    текст — сюда, а всё остальное (стикер/голос) — в прежний fallback.

    Имя функции сохранено историческим (…_behance), хотя ветка теперь и
    Telegram: его переименование потребовало бы править уже проходящие
    Behance-тесты, ничего не меняя по существу.

    Поля источника передаются в хранилище вместе с остальными полями кейса."""
    # Тот же helper, что и у ветки с caption — один источник истины о том,
    # какая ссылка каким резолвером обрабатывается (см.
    # _source_url_from_message / _cover_from_source_url). Поведение самой
    # текстовой ветки при этом не менялось: те же валидаторы, те же
    # сообщения об ошибках, те же поля источника.
    source_url = _source_url_from_message(message)
    if not source_url:
        await flow.step_from_text(
            message, state,
            "Нужно фото 📎, ссылка на проект Behance вида behance.net/gallery/… "
            "или ссылка на публичный пост Telegram вида t.me/канал/123",
            kb.cancel_keyboard(),
        )
        return

    try:
        cover, source_fields = await _cover_from_source_url(source_url)
    except behance.BehanceResolveError as e:
        # Пользователю — понятная формулировка без traceback и внутренних
        # деталей; сама причина уходит только в логи.
        logger.warning("Behance cover resolve failed (new case): %s", e)
        await flow.step_from_text(message, state, _BEHANCE_COVER_ERROR, kb.cancel_keyboard())
        return
    except telegram_media.TelegramMediaResolveError as e:
        logger.warning("Telegram cover resolve failed (new case): %s", e)
        await flow.step_from_text(message, state, _TELEGRAM_COVER_ERROR, kb.cancel_keyboard())
        return
    except Exception:
        # См. тот же except в ветке с caption выше.
        logger.exception("Unexpected source resolve failure (new case, text)")
        await flow.step_from_text(message, state, _COVER_UPLOAD_ERROR, kb.cancel_keyboard())
        return

    # source_ref для внешних источников совпадает с external_url — оба
    # указывают на саму работу; отдельным полем он существует ради
    # upload-кейсов, где ссылки наружу нет, а внутренняя есть. Для
    # Telegram обе величины НОРМАЛИЗОВАНЫ (без ?single и прочих
    # параметров отображения) — см. _cover_from_source_url.
    await state.update_data(cover=cover, **source_fields)
    await flow.step_from_text(message, state, "Короткое описание задачи (пара предложений):", kb.cancel_keyboard())
    await state.set_state(AdminStates.add_case_description)


@router.message(AdminStates.add_case_photo)
async def cases_add_photo_wrong(message: Message, state: FSMContext) -> None:
    await flow.step_from_text(message, state, "Нужно фото 📎.", kb.cancel_keyboard())


@router.message(AdminStates.add_case_description, F.text)
async def cases_add_description(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    related_service = await content_store.default_related_service_for_type(data["type_id"])
    source = {key: data[key] for key in ("external_url", "source_type", "source_ref") if data.get(key)}
    try:
        case = await content_store.add_case(
            message.chat.id,
            case_id=data["case_id"],
            title=data["title"],
            type_id=data["type_id"],
            cover=data["cover"],
            task=message.text.strip(),
            related_service=related_service,
            source=source,
        )
    except content_store.ExistingTelegramCaseError as exc:
        await flow.step_from_text(
            message, state, "Этот пост уже привязан к кейсу. Откройте существующую карточку.",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Открыть кейс", callback_data=f"adminmoderatecase:{exc.case['id']}")],
                [InlineKeyboardButton(text="К списку кейсов", callback_data="adminmenu:cases")],
            ]),
        )
        await flow.finish_flow(state)
        return
    # step_from_text, затем finish_flow, НЕ reset_state_keep_nav (P1-3,
    # Batch 4 — исправляет собственную находку Batch 1): когда edit
    # внутри step_from_text успевает отредактировать существующий anchor
    # (частый случай), он НЕ трогает state.data вообще — значение уже
    # верное. Если следом шёл reset_state_keep_nav (полная замена
    # state.data), он стирал _flow_msg_id заново, хотя физический экран
    # остаётся тем же самым, корректным финальным сообщением — и
    # "⌂ Главное меню" сразу после завершения мастера не находило, что
    # удалять (эмпирически подтверждено). finish_flow — тот же primitive,
    # что уже используется в faq_add_answer — только гасит FSM-состояние,
    # не трогая data, поэтому anchor переживает этот шаг.
    await flow.step_from_text(
        message, state,
        f"Кейс «{escape(case['title'])}» сохранён в черновиках ✅\n\n"
        "Добавьте изображения и описание через «Редактировать». "
        "Когда кейс будет готов, нажмите «Проверить и опубликовать» — после подтверждения он появится в Mini App. "
        "Позже публикацией можно управлять через «Статусы и публикация».",
        kb.case_saved_draft_keyboard(case["id"]),
    )
    await flow.finish_flow(state)


@router.callback_query(F.data == "admincasesaction:trash")
async def cases_trash(callback: CallbackQuery, state: FSMContext) -> None:
    await flow.reset_state_keep_nav(state)
    cases = [c for c in await content_store.list_cases() if c.get("status") == "trashed"]
    rows = [[InlineKeyboardButton(text=c["title"], callback_data=f"admintrashcase:{c['id']}")] for c in cases]
    rows.append([InlineKeyboardButton(text="К кейсам", callback_data="adminmenu:cases")])
    await flow.step_from_callback(callback, state, "Корзина. Выберите кейс для восстановления или окончательного удаления." if cases else "Корзина пуста.", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await callback.answer()


@router.callback_query(F.data.startswith("admintrashcase:"))
async def cases_trash_pick(callback: CallbackQuery) -> None:
    await cases_moderate_pick_for_id(callback, callback.data.split(":", 1)[1])
    await callback.answer()


@router.callback_query(F.data.startswith("adminpurgeask:"))
async def cases_purge_confirm(callback: CallbackQuery) -> None:
    case_id = callback.data.split(":", 1)[1]
    case = next((c for c in await content_store.list_cases() if c["id"] == case_id and c.get("status") == "trashed"), None)
    if not case:
        await callback.answer("Кейс уже восстановлен или удалён", show_alert=True)
        return
    await callback.message.edit_text(f"Удалить кейс «{escape(case['title'])}» навсегда? Восстановить из корзины будет нельзя. Исходная публикация и сообщения Telegram останутся.", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Да, удалить навсегда", callback_data=f"adminpurgedo:{case_id}")],
        [InlineKeyboardButton(text="Отмена", callback_data=f"admintrashcase:{case_id}")],
    ]))
    await callback.answer()


@router.callback_query(F.data.startswith("adminpurgedo:"))
async def cases_purge_do(callback: CallbackQuery) -> None:
    case_id = callback.data.split(":", 1)[1]
    deleted = await content_store.delete_case(callback.message.chat.id, case_id, only_trashed=True)
    await callback.message.edit_text("Кейс удалён навсегда. Если категория больше нигде не используется, её теперь можно удалить." if deleted else "Кейс уже удалён или восстановлен. Удаление не выполнено.", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="К корзине", callback_data="admincasesaction:trash")],
        [InlineKeyboardButton(text="К категориям", callback_data="adminmenu:categories")],
    ]))
    await callback.answer()


# Portfolio moderation: all transitions are reversible and do not delete assets.
_PORTFOLIO_STATUS_LABELS = {
    "draft": "Черновик",
    "published": "Опубликован",
    "unpublished": "Снят с публикации",
    "rejected": "Отклонён",
    "trashed": "Корзина",
}


@router.callback_query(F.data == "admincasesaction:moderate")
async def cases_moderate_start(callback: CallbackQuery, state: FSMContext) -> None:
    await flow.reset_state_keep_nav(state)
    cases = [c for c in await content_store.list_cases() if c.get("status") != "trashed"]
    if not cases:
        await flow.step_from_callback(callback, state, "Кейсов вне корзины пока нет. Удалённые кейсы доступны через «Корзина».", reply_markup=kb.admin_cases_menu_keyboard())
    else:
        await flow.step_from_callback(callback, state,
            "Выбери кейс для управления публикацией:",
            reply_markup=kb.case_pick_keyboard(cases, "adminmoderatecase"),
        )
    await callback.answer()


@router.callback_query(F.data.startswith("adminmoderatecase:"))
async def cases_moderate_pick(callback: CallbackQuery) -> None:
    await cases_moderate_pick_for_id(callback, callback.data.split(":", 1)[1])
    await callback.answer()


@router.callback_query(F.data.startswith("adminrestorecase:"))
async def cases_restore_from_trash(callback: CallbackQuery) -> None:
    case_id = callback.data.split(":", 1)[1]
    restored = await content_store.restore_trashed_case(callback.message.chat.id, case_id)
    if not restored:
        await callback.answer("Кейс не найден в корзине", show_alert=True)
        return
    await callback.answer("Кейс восстановлен")
    await cases_moderate_pick_for_id(callback, case_id)


@router.callback_query(F.data.startswith("adminmoderatecategory:"))
async def cases_moderate_category(callback: CallbackQuery) -> None:
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    case_id = callback.data.split(":", 1)[1]
    case = next((item for item in await content_store.list_cases() if item["id"] == case_id), None)
    if case is None:
        await callback.answer("Кейс не найден", show_alert=True)
        return
    types = await content_store.list_portfolio_types()
    rows = [[InlineKeyboardButton(text=item["label"], callback_data=f"adminmoderatesettype:{case_id}:{item['id']}")] for item in types]
    rows.append([InlineKeyboardButton(text="◀️ Назад", callback_data=f"adminmoderatecase:{case_id}")])
    await callback.message.edit_text("Выбери тип работы:", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await callback.answer()


@router.callback_query(F.data.startswith("adminmoderatesettype:"))
async def cases_moderate_set_category(callback: CallbackQuery) -> None:
    _, case_id, type_id = callback.data.split(":", 2)
    types = {item["id"] for item in await content_store.list_portfolio_types()}
    if type_id not in types:
        await callback.answer("Тип работы не найден", show_alert=True)
        return
    updated = await content_store.update_case_category(callback.message.chat.id, case_id, type_id, stage=True)
    if not updated:
        await callback.answer("Кейс не найден", show_alert=True)
        return
    await callback.answer("Категория сохранена. Правки опубликованного кейса применяются через редактор.", show_alert=True)
    await cases_moderate_pick_for_id(callback, case_id)


@router.callback_query(F.data.startswith("adminsetcasestatus:"))
async def cases_moderate_apply(callback: CallbackQuery, state: FSMContext) -> None:
    _, status, case_id = callback.data.split(":", 2)
    if status not in _PORTFOLIO_STATUS_LABELS:
        await callback.answer("Недопустимый статус", show_alert=True)
        return
    if status == "published":
        if not await content_store.begin_case_edit(callback.message.chat.id, case_id):
            await callback.answer("Кейс недоступен для публикации", show_alert=True)
            return
        await state.update_data(case_id=case_id, cancel_to="cases")
        await _review_screen(callback, state, "case")
        return
    updated = await content_store.set_case_status(callback.message.chat.id, case_id, status)
    if not updated:
        await callback.answer("Кейс не найден", show_alert=True)
        return
    await callback.answer("Статус обновлён")
    await cases_moderate_pick_for_id(callback, case_id)


@router.callback_query(F.data.startswith("adminstartcase:"))
async def cases_set_start_case(callback: CallbackQuery) -> None:
    case_id = callback.data.split(":", 1)[1]
    if not await content_store.set_portfolio_start_case(callback.message.chat.id, case_id):
        await callback.answer("Выберите опубликованный кейс", show_alert=True)
        return
    await callback.answer("Стартовый кейс обновлён")
    await cases_moderate_pick_for_id(callback, case_id)


async def cases_moderate_pick_for_id(callback: CallbackQuery, case_id: str) -> None:
    case = next((item for item in await content_store.list_cases() if item["id"] == case_id), None)
    if case is None:
        await callback.message.edit_text("Кейс уже удалён. Откройте актуальный список.", reply_markup=kb.admin_cases_menu_keyboard())
        return
    current = case.get("status", "published")
    portfolio = await content_store.read_async("portfolio.json") if current == "published" else {}
    is_start_case = portfolio.get("start_case_id") == case_id
    if current == "trashed":
        rows = [
            [InlineKeyboardButton(text="Восстановить", callback_data=f"adminrestorecase:{case_id}")],
            [InlineKeyboardButton(text="Удалить навсегда", callback_data=f"adminpurgeask:{case_id}")],
            [InlineKeyboardButton(text="К корзине", callback_data="admincasesaction:trash")],
        ]
    else:
        rows = [[InlineKeyboardButton(text="Редактировать и проверить", callback_data=f"admincaseedit:{case_id}")]]
        working = case.get("_editor", {}).get("working", case)
        if working.get("images"):
            rows.append([InlineKeyboardButton(
                text="Галерея в Mini App", web_app=WebAppInfo(url=_preview_url(case_id, edit_gallery=True)),
            )])
        rows.append([InlineKeyboardButton(text="Проверить и опубликовать", callback_data=f"adminsetcasestatus:published:{case_id}")])
        if current == "published":
            if not is_start_case:
                rows.append([InlineKeyboardButton(text="Показывать первым", callback_data=f"adminstartcase:{case_id}")])
            rows.append([InlineKeyboardButton(text="Снять с публикации", callback_data=f"adminsetcasestatus:unpublished:{case_id}")])
        rows.extend([
            [InlineKeyboardButton(text="Переместить в корзину", callback_data=f"admincardtrash:{case_id}")],
            [InlineKeyboardButton(text="К списку кейсов", callback_data="admincasesaction:moderate")],
        ])
    source_post = case.get("source_post_url")
    if source_post:
        source_label = "Канал портфолио" if "source_cover" in case else "Публичный пост Telegram · обложка"
        if "source_cover" in case and current != "draft":
            source_label += " · правки в канале не меняют этот кейс"
    else:
        source_label = {
            "telegram_post": "Ссылка на пост Telegram · обложка",
            "behance": "Ссылка на Behance · обложка",
            "upload": "Изображение из чата",
        }.get(case.get("source_type"), "")
    await callback.message.edit_text(
        f"Кейс: {escape(case['title'])}\nСтатус: {_PORTFOLIO_STATUS_LABELS.get(current, current)}" +
        (f"\nИсточник: {source_label}" if source_label else "") +
        ("\nСтартовый кейс портфолио" if is_start_case else "") +
        ("\nЕсть черновые правки. Проверьте и примените их в редакторе." if case.get("_editor") else ""),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@router.callback_query(F.data == "admincasesaction:edit")
async def cases_edit_start(callback: CallbackQuery, state: FSMContext) -> None:
    cases = [c for c in await content_store.list_cases() if c.get("status") != "trashed"]
    if not cases:
        await callback.message.edit_text("Кейсов пока нет.", reply_markup=kb.admin_cases_menu_keyboard())
        await callback.answer()
        return
    await callback.message.edit_text("Какой кейс редактировать?", reply_markup=kb.case_pick_keyboard(cases, "admineditcase"))
    await state.update_data(cancel_to="cases")
    await state.set_state(AdminStates.edit_case_pick)
    await callback.answer()


@router.callback_query(F.data.startswith("admincaseedit:"))
@router.callback_query(AdminStates.edit_case_pick, F.data.startswith("admineditcase:"))
async def cases_edit_picked(callback: CallbackQuery, state: FSMContext) -> None:
    case_id = callback.data.split(":", 1)[1]
    if not await content_store.begin_case_edit(callback.message.chat.id, case_id):
        await callback.answer("Кейс недоступен для редактирования", show_alert=True)
        return
    await state.update_data(case_id=case_id, cancel_to="cases")
    await flow.step_from_callback(callback, state, "Редактирование кейса. Для опубликованного кейса правки сохраняются отдельно. Когда закончите, нажмите «Проверить и опубликовать».", reply_markup=kb.case_field_keyboard())
    await state.set_state(AdminStates.edit_case_field_pick)
    await callback.answer()


@router.callback_query(AdminStates.edit_case_field_pick, F.data.startswith("admineditfield:"))
async def cases_edit_field(callback: CallbackQuery, state: FSMContext) -> None:
    field = callback.data.split(":", 1)[1]
    if field == "done":
        # flow.step_from_callback (P1-3, Batch 4) — тот же паттерн, что
        # Batch 1-3 исправили для menu_*/faq_*/price_*: reset_state_keep_nav
        # стирает anchor, step_from_callback заново фиксирует его на
        # актуальном экране "Кейсы портфолио:".
        await flow.reset_state_keep_nav(state)
        await flow.step_from_callback(callback, state, "Кейсы портфолио:", kb.admin_cases_menu_keyboard())
        await callback.answer()
        return
    await state.update_data(field=field)
    if field == "related_service":
        services = await content_store.list_services(live=True)
        await callback.message.edit_text(
            "С какой услугой связать кейс (для «Хочу похожий проект»)?",
            reply_markup=kb.related_service_pick_keyboard(services, "admincaserelservice"),
        )
        await callback.answer()
        return
    if field == "category":
        types = await content_store.list_portfolio_types()
        await callback.message.edit_text("Новая категория кейса:", reply_markup=kb.change_case_category_keyboard(types))
        await callback.answer()
        return
    if field == "images":
        case_id = (await state.get_data())["case_id"]
        case = await _current_case(case_id)
        await callback.message.edit_text(
            "Изображения кейса — ⭐ отмечает текущую обложку:",
            reply_markup=kb.case_images_menu_keyboard(case.get("images", []) if case else [], case.get("cover") if case else None),
        )
        await state.update_data(cancel_to="images")
        await state.set_state(AdminStates.case_images_menu)
        await callback.answer()
        return
    if field == "sections":
        case_id = (await state.get_data())["case_id"]
        case = await _current_case(case_id)
        await callback.message.edit_text(
            "Разделы кейса:",
            reply_markup=kb.case_sections_menu_keyboard(case.get("sections", []) if case else []),
        )
        await state.update_data(cancel_to="sections")
        await state.set_state(AdminStates.case_sections_menu)
        await callback.answer()
        return
    prompt = "Пришлите новое фото:" if field == "cover" else "Пришлите новый текст:"
    await callback.message.edit_text(prompt, reply_markup=kb.cancel_keyboard())
    await state.set_state(AdminStates.edit_case_value)
    await callback.answer()


@router.callback_query(AdminStates.edit_case_field_pick, F.data.startswith("admincaserelservice:"))
async def cases_edit_related_service(callback: CallbackQuery, state: FSMContext) -> None:
    value = callback.data.split(":", 1)[1]
    data = await state.get_data()
    await content_store.update_case(callback.message.chat.id, data["case_id"], related_service=None if value == "none" else value, stage=True)
    await callback.message.edit_text("Обновлено ✅\n\nЧто ещё изменить?", reply_markup=kb.case_field_keyboard())
    await callback.answer()


@router.callback_query(AdminStates.edit_case_field_pick, F.data.startswith("admincasenewcat:"))
async def cases_edit_category(callback: CallbackQuery, state: FSMContext) -> None:
    new_type_id = callback.data.split(":", 1)[1]
    data = await state.get_data()
    await content_store.update_case_category(callback.message.chat.id, data["case_id"], new_type_id, stage=True)
    await callback.message.edit_text("Обновлено ✅\n\nЧто ещё изменить?", reply_markup=kb.case_field_keyboard())
    await callback.answer()


# ---- Изображения кейса (вложены в редактирование кейса — case_id уже в data) ----

def _is_valid_image_upload(message: Message) -> bool:
    """Batch 3 (finding B3-4) — минимальная content-type проверка на всех
    upload entry points портфолио/about (F.photo | F.document):
    message.photo — всегда настоящее изображение (Telegram сам конвертирует
    любое присланное "как фото" в JPEG), проверять нечего; message.document
    — произвольный файл, mime_type может быть не image/* (например, PDF по
    ошибке) — такой документ не должен молча стать "картинкой" на сайте с
    разбитым <img>."""
    if message.photo:
        return True
    return bool(message.document and message.document.mime_type and message.document.mime_type.startswith("image/"))


class ImageDocumentUploadError(ValueError):
    """Safe, user-actionable rejection before any public archive write."""


_MAX_PHOTO_BYTES = 10_000_000


class _BoundedPhotoBuffer(BytesIO):
    def write(self, data):
        if self.tell() + len(data) > _MAX_PHOTO_BYTES:
            raise ImageDocumentUploadError("Файл слишком большой. Пришлите PNG или JPEG до 10 МБ либо отправьте изображение как фото.")
        return super().write(data)


async def _archive_image_input(message: Message) -> str | BufferedInputFile:
    """Telegram file IDs cannot change media type. Reupload image documents.

    Standard Telegram photos stay zero-copy. Documents are downloaded only
    from Telegram in a bounded in-memory buffer; no download URL or bot token
    is exposed. Verify JPEG/PNG signatures before public photo upload.
    """
    if message.photo:
        return message.photo[-1].file_id
    document = message.document
    if document is None:
        raise ImageDocumentUploadError("Пришлите изображение как фото или файл PNG/JPEG.")
    mime = (document.mime_type or "").lower()
    if mime not in ("image/png", "image/jpeg", "image/jpg"):
        raise ImageDocumentUploadError("Для загрузки файлом используйте PNG или JPEG. Другие форматы можно отправить как фото.")
    size = getattr(document, "file_size", None)
    if type(size) is int and (size <= 0 or size > _MAX_PHOTO_BYTES):
        raise ImageDocumentUploadError("Файл слишком большой или пустой. Пришлите PNG или JPEG до 10 МБ.")
    buf = _BoundedPhotoBuffer()
    try:
        await message.bot.download(document.file_id, destination=buf, timeout=30)
        raw = buf.getvalue()
    finally:
        buf.close()
    if mime == "image/png" and raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return BufferedInputFile(raw, filename="portfolio.png")
    if mime in ("image/jpeg", "image/jpg") and raw.startswith(b"\xff\xd8\xff"):
        return BufferedInputFile(raw, filename="portfolio.jpg")
    raise ImageDocumentUploadError("Содержимое файла не соответствует PNG/JPEG. Проверьте формат изображения.")


async def _current_case(case_id: str) -> dict | None:
    return await content_store.get_case_edit(config.DESIGNER_CHAT_ID, case_id)


async def _current_section(case_id: str, index: int) -> dict | None:
    """P1-3, Batch 6: section_index приходит из state.data, установленный
    на предыдущем экране — если раздел (или сам кейс) был удалён между
    экранами (конкурентная сессия, устаревший callback), прямой доступ
    case["sections"][index] падает с KeyError/IndexError. Единая точка,
    которая вместо этого гарантированно возвращает None."""
    case = await _current_case(case_id)
    sections = case.get("sections", []) if case else []
    return sections[index] if 0 <= index < len(sections) else None


@router.callback_query(AdminStates.case_images_menu, F.data == "admincaseimgaction:add")
async def case_image_add_start(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.message.edit_text("Пришлите фото для добавления в галерею:", reply_markup=kb.cancel_keyboard())
    await state.update_data(cancel_to="images")
    await state.set_state(AdminStates.case_image_add)
    await callback.answer()


@router.message(AdminStates.case_image_add, F.photo | F.document)
async def case_image_add_receive(message: Message, state: FSMContext) -> None:
    if not _is_valid_image_upload(message):
        await flow.step_from_text(message, state, "Нужно изображение (фото или файл-картинка) 📎.", kb.cancel_keyboard())
        return
    data = await state.get_data()
    # Галерея хранится в архив-канале, как и обложки (см.
    # _gallery_image_from_upload). Порядок all-or-nothing: пока картинка не
    # получила CDN-адрес, в кейс не пишется ничего, а созданное архивное
    # сообщение убирается — кейс остаётся ровно таким, каким был, и
    # дизайнер может просто прислать фото ещё раз.
    try:
        path, archive_ref = await _gallery_image_from_upload(message.bot, await _archive_image_input(message))
    except ImageDocumentUploadError as exc:
        await flow.step_from_text(message, state, str(exc), kb.cancel_keyboard())
        return
    except media_archive.MediaArchiveNotConfigured:
        logger.error("MEDIA_ARCHIVE_CHANNEL не задан — загрузка картинки галереи невозможна (case_id=%s)", data["case_id"])
        await flow.step_from_text(message, state, _ARCHIVE_NOT_CONFIGURED_ERROR, kb.cancel_keyboard())
        return
    except (media_archive.MediaArchiveError, telegram_media.TelegramMediaResolveError):
        logger.exception("Gallery image upload failed (case_id=%s)", data["case_id"])
        await flow.step_from_text(message, state, _COVER_UPLOAD_ERROR, kb.cancel_keyboard())
        return
    except Exception:
        # Тот же осознанно широкий except, что и на обложке: zlib.error и
        # http.client.IncompleteRead не наследуют OSError, а зависший мастер
        # неотличим от «бот умер». logger.exception сохраняет traceback,
        # архивное сообщение уже убрано в finally выше.
        logger.exception("Unexpected gallery image upload failure (case_id=%s)", data["case_id"])
        await flow.step_from_text(message, state, _COVER_UPLOAD_ERROR, kb.cancel_keyboard())
        return
    try:
        stored = await content_store.add_case_image(message.chat.id, data["case_id"], path, archive_ref=archive_ref, stage=True)
    except Exception:
        logger.exception("Could not save uploaded gallery image")
        # This helper checks both committed cases and working revisions.
        await media_archive.delete_archive_message(message.bot, archive_ref)
        await flow.step_from_text(message, state, "Не удалось сохранить изображение. Повторите загрузку.", kb.cancel_keyboard())
        return
    if stored is False:
        await media_archive.delete_archive_message(message.bot, archive_ref)
        await flow.step_from_text(message, state, "Кейс больше не доступен. Изображение не добавлено.", kb.cancel_keyboard())
        return
    case = await _current_case(data["case_id"])
    if case is None:
        await media_archive.delete_archive_message(message.bot, archive_ref)
        await flow.step_from_text(message, state, "Кейс больше не доступен.", kb.cancel_keyboard())
        return
    # flow.step_from_text (P1-3, Batch 3) — success-переход в case_images_menu
    # (AdminStates-активное, cancel_to="images" сохраняется) — без него
    # /cancel из case_images_menu удалял бы устаревший "Пришлите фото..."
    # prompt, оставляя этот, актуальный, экран осиротевшим (см. аудит).
    await flow.step_from_text(
        message, state,
        "Добавлено ✅\n\nИзображения кейса:",
        kb.case_images_menu_keyboard(case.get("images", []), case.get("cover")),
    )
    await state.set_state(AdminStates.case_images_menu)


@router.message(AdminStates.case_image_add)
async def case_image_add_wrong(message: Message, state: FSMContext) -> None:
    # flow.step_from_text (P1-3, Batch 2) — та же прогулка через RULE 3,
    # что и Batch 1: без неё эта reprompt-ветка оставляла бы неотслеживаемое
    # сообщение, и /cancel на повторной попытке удалял бы не его.
    await flow.step_from_text(message, state, "Нужно фото 📎.", kb.cancel_keyboard())


@router.callback_query(AdminStates.case_images_menu, F.data.startswith("admincaseimgpick:"))
async def case_image_picked(callback: CallbackQuery, state: FSMContext) -> None:
    index = int(callback.data.split(":", 1)[1])
    data = await state.get_data()
    case = await _current_case(data["case_id"])
    images = case.get("images", []) if case else []
    if not (0 <= index < len(images)):
        await callback.answer("Изображение не найдено", show_alert=True)
        return
    image_path = images[index]
    await state.update_data(image_path=image_path)
    is_cover = case.get("cover") == image_path
    await callback.message.edit_text(
        f"{image_path.split('/')[-1]}{' (обложка)' if is_cover else ''}:",
        reply_markup=kb.case_image_action_keyboard(is_cover),
    )
    await callback.answer()


@router.callback_query(AdminStates.case_images_menu, F.data.startswith("admincaseimgact:"))
async def case_image_action(callback: CallbackQuery, state: FSMContext) -> None:
    action = callback.data.split(":", 1)[1]
    data = await state.get_data()
    case_id, image_path = data["case_id"], data.get("image_path")

    if action == "delete":
        # P1-3, Batch 6: удаление изображения необратимо (как и удаление
        # всего кейса, у которого уже есть confirm-шаг) — раньше срабатывало
        # одним кликом без подтверждения, в отличие от delete_case_confirm.
        name = image_path.split("/")[-1] if image_path else "изображение"
        await callback.message.edit_text(f"Убрать кадр «{escape(name)}» из галереи? У опубликованного кейса изменение вступит в силу после публикации черновика.", reply_markup=kb.confirm_keyboard("admindelcaseimgconfirm"))
        await state.set_state(AdminStates.case_image_pick_delete)
        await callback.answer()
        return

    if action == "cover":
        # Второй путь смены обложки, кроме загрузки нового файла: назначить
        # обложкой картинку, УЖЕ лежащую в галерее кейса. Для внешнего
        # кейса (behance/telegram_post) это тоже уход от резолвнутой
        # картинки — дизайнер мог добавить в галерею свой файл и выбрать
        # его звёздочкой, и тогда external_url так же протухает.
        #
        # Условие "было что сбрасывать И обложка реально меняется": у
        # резолвнутого кейса единственная обложка, согласованная с
        # external_url, — текущая, поэтому любой ДРУГОЙ выбор делает
        # ссылку неверной. Повторный выбор той же самой картинки ничего
        # не меняет и ссылку не трогает.
        case_before = await _current_case(case_id)
        cover_changed = bool(case_before and image_path != case_before.get("cover"))
        stale_external = bool(cover_changed and case_before.get("external_url"))
        old_source_ref = case_before.get("source_ref") if case_before else None

        await content_store.set_case_cover(callback.message.chat.id, case_id, image_path, stage=True)

        if stale_external:
            # source_ref=None, а не "архивная ссылка выбранной картинки".
            # Галерейная картинка теперь тоже лежит в архиве и свою ссылку
            # имеет (case["image_refs"], см. add_case_image), но source_ref
            # описывает ИСТОЧНИК ОБЛОЖКИ — как она попала в кейс: upload,
            # behance, telegram_post. Перенос сюда галерейной ссылки
            # смешал бы два разных смысла в одном поле, а сама ссылка
            # никуда не теряется — она остаётся в image_refs, привязанная
            # к своей картинке.
            await content_store.update_case(
                callback.message.chat.id, case_id, **_uploaded_cover_fields(None),
             stage=True)
        if cover_changed and old_source_ref and old_source_ref != image_path:
            # Прежняя обложка была архивной, а теперь ею стала картинка из
            # галереи — архивное сообщение осиротело. Убираем ПОСЛЕ записи.
            await media_archive.delete_archive_message(callback.bot, old_source_ref)
    elif action in ("up", "down"):
        await content_store.reorder_case_image(callback.message.chat.id, case_id, image_path, action, stage=True)
    # "back" — просто возвращает к списку, ничего не меняя

    case = await _current_case(case_id)
    await callback.message.edit_text(
        "Изображения кейса — ⭐ отмечает текущую обложку:",
        reply_markup=kb.case_images_menu_keyboard(case.get("images", []) if case else [], case.get("cover") if case else None),
    )
    await callback.answer()


@router.callback_query(AdminStates.case_image_pick_delete, F.data.startswith("admindelcaseimgconfirm:"))
async def case_image_delete_do(callback: CallbackQuery, state: FSMContext) -> None:
    answer = callback.data.split(":", 1)[1]
    data = await state.get_data()
    case_id, image_path = data["case_id"], data.get("image_path")
    if answer == "yes" and image_path:
        # Архивную ссылку читаем ДО удаления — после него её в кейсе уже
        # нет (тот же порядок, что и у обложки в cases_delete_do). Сначала
        # запись в portfolio.json, и только потом уборка канала: если
        # удаление сообщения не удастся, дизайнер всё равно увидит
        # выполненное действие, а не наполовину применённое. У неархивных
        # картинок (демо-SVG, старые данные) ссылки нет — тогда
        # delete_archive_message просто ничего не делает.
        image_ref = content_store.case_image_ref(await _current_case(case_id), image_path)
        await content_store.remove_case_image(callback.message.chat.id, case_id, image_path, stage=True)
        await media_archive.delete_archive_message(callback.bot, image_ref)
    case = await _current_case(case_id)
    await callback.message.edit_text(
        "Изображения кейса — ⭐ отмечает текущую обложку:",
        reply_markup=kb.case_images_menu_keyboard(case.get("images", []) if case else [], case.get("cover") if case else None),
    )
    await state.set_state(AdminStates.case_images_menu)
    await callback.answer()


@router.callback_query(AdminStates.case_images_menu, F.data == "admincaseimgaction:done")
async def case_images_done(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.message.edit_text("Что изменить?", reply_markup=kb.case_field_keyboard())
    await state.set_state(AdminStates.edit_case_field_pick)
    await callback.answer()


# ---- Разделы кейса (sections) ----

@router.callback_query(AdminStates.case_sections_menu, F.data == "admincasesecaction:add")
async def case_section_add_start(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.message.edit_text("Тип раздела:", reply_markup=kb.case_section_type_keyboard())
    await state.update_data(cancel_to="sections")
    await state.set_state(AdminStates.case_section_add_type)
    await callback.answer()


@router.callback_query(AdminStates.case_section_add_type, F.data.startswith("admincasesectype:"))
async def case_section_add_type(callback: CallbackQuery, state: FSMContext) -> None:
    section_type = callback.data.split(":", 1)[1]
    await state.update_data(section_type=section_type)
    await callback.message.edit_text("Название раздела:", reply_markup=kb.cancel_keyboard())
    await state.set_state(AdminStates.case_section_add_title)
    await callback.answer()


@router.message(AdminStates.case_section_add_title, F.text)
async def case_section_add_title(message: Message, state: FSMContext) -> None:
    # flow.step_from_text (P1-3, Batch 1) в обеих ветках — gallery
    # завершает сценарий здесь же, non-gallery продолжает в
    # case_section_add_content, которому нужен актуальный _flow_msg_id,
    # а не тот, что оставил бы raw message.answer.
    data = await state.get_data()
    title = message.text.strip()
    if data["section_type"] == "gallery":
        await content_store.add_case_section(message.chat.id, data["case_id"], section_type="gallery", title=title, images=[], stage=True)
        case = await _current_case(data["case_id"])
        await flow.step_from_text(
            message, state,
            "Раздел-галерея добавлен ✅ Добавьте в него изображения через список разделов.\n\nРазделы кейса:",
            kb.case_sections_menu_keyboard(case.get("sections", []) if case else []),
        )
        await state.set_state(AdminStates.case_sections_menu)
        return
    await state.update_data(section_title=title)
    await flow.step_from_text(message, state, "Текст раздела:", kb.cancel_keyboard())
    await state.set_state(AdminStates.case_section_add_content)


@router.message(AdminStates.case_section_add_content, F.text)
async def case_section_add_content(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    await content_store.add_case_section(message.chat.id, data["case_id"], section_type="text", title=data["section_title"], content=message.text.strip(), stage=True)
    case = await _current_case(data["case_id"])
    await flow.step_from_text(message, state, "Раздел добавлен ✅\n\nРазделы кейса:", kb.case_sections_menu_keyboard(case.get("sections", []) if case else []))
    await state.set_state(AdminStates.case_sections_menu)


@router.callback_query(AdminStates.case_sections_menu, F.data.startswith("admincasesecpick:"))
async def case_section_picked(callback: CallbackQuery, state: FSMContext) -> None:
    index = int(callback.data.split(":", 1)[1])
    data = await state.get_data()
    case = await _current_case(data["case_id"])
    sections = case.get("sections", []) if case else []
    if not (0 <= index < len(sections)):
        await callback.answer("Раздел не найден", show_alert=True)
        return
    await state.update_data(section_index=index)
    section = sections[index]
    await callback.message.edit_text(f"«{section['title']}»:", reply_markup=kb.case_section_action_keyboard(section["type"]))
    await state.set_state(AdminStates.case_section_edit_field_pick)
    await callback.answer()


@router.callback_query(AdminStates.case_section_edit_field_pick, F.data.startswith("admincasesecact:"))
async def case_section_action(callback: CallbackQuery, state: FSMContext) -> None:
    action = callback.data.split(":", 1)[1]
    data = await state.get_data()
    case_id, index = data["case_id"], data["section_index"]

    if action == "title":
        await callback.message.edit_text("Новое название раздела:", reply_markup=kb.cancel_keyboard())
        await state.update_data(section_field="title")
        await state.set_state(AdminStates.case_section_edit_value)
        await callback.answer()
        return
    if action == "content":
        await callback.message.edit_text("Новый текст раздела:", reply_markup=kb.cancel_keyboard())
        await state.update_data(section_field="content")
        await state.set_state(AdminStates.case_section_edit_value)
        await callback.answer()
        return
    if action == "addimg":
        await callback.message.edit_text("Пришлите фото для этого раздела:", reply_markup=kb.cancel_keyboard())
        await state.set_state(AdminStates.case_section_edit_value)
        await state.update_data(section_field="addimg")
        await callback.answer()
        return
    if action == "removeimg":
        # _current_section, не case["sections"][index] напрямую (P1-3,
        # Batch 6) — раздел мог быть удалён в другой сессии между
        # экранами; раньше это падало с KeyError/IndexError вместо
        # graceful "не найден".
        section = await _current_section(case_id, index)
        images = section.get("images", []) if section else []
        if not images:
            await callback.answer("Раздел не найден" if section is None else "В разделе пока нет изображений", show_alert=True)
            return
        await callback.message.edit_text("Убрать какое изображение?", reply_markup=kb.section_image_pick_keyboard(images))
        await callback.answer()
        return
    if action == "backimg":
        # P1-3, Batch 6: "◀️ Назад" из экрана "Убрать какое изображение?"
        # раньше уходил на 2 уровня назад (в список разделов) через общую
        # ветку "back" ниже — тот же callback_data admincasesecact:back,
        # что и у "◀️ Назад к разделам" на экране деталей раздела.
        # section_image_pick_keyboard теперь шлёт отдельный admincasesecact:backimg,
        # который возвращает ровно на один уровень — в детали раздела.
        section = await _current_section(case_id, index)
        if section is None:
            case = await _current_case(case_id)
            await callback.message.edit_text("Раздел не найден.\n\nРазделы кейса:", reply_markup=kb.case_sections_menu_keyboard(case.get("sections", []) if case else []))
            await state.set_state(AdminStates.case_sections_menu)
            await callback.answer()
            return
        await callback.message.edit_text(f"«{section['title']}»:", reply_markup=kb.case_section_action_keyboard(section["type"]))
        await callback.answer()
        return
    if action in ("up", "down"):
        await content_store.reorder_case_section(callback.message.chat.id, case_id, index, action, stage=True)
        case = await _current_case(case_id)
        await callback.message.edit_text("Разделы кейса:", reply_markup=kb.case_sections_menu_keyboard(case.get("sections", []) if case else []))
        await state.set_state(AdminStates.case_sections_menu)
        await callback.answer()
        return
    if action == "delete":
        # P1-3, Batch 6: удаление раздела необратимо (как и удаление
        # всего кейса, у которого уже есть confirm-шаг) — раньше срабатывало
        # одним кликом без подтверждения, в отличие от delete_case_confirm.
        section = await _current_section(case_id, index)
        if section is None:
            case = await _current_case(case_id)
            await callback.message.edit_text("Раздел не найден.\n\nРазделы кейса:", reply_markup=kb.case_sections_menu_keyboard(case.get("sections", []) if case else []))
            await state.set_state(AdminStates.case_sections_menu)
            await callback.answer()
            return
        await callback.message.edit_text(f"Удалить раздел «{section['title']}»? Это необратимо.", reply_markup=kb.confirm_keyboard("admindelsecconfirm"))
        await state.set_state(AdminStates.case_section_pick_delete)
        await callback.answer()
        return
    # "back"
    case = await _current_case(case_id)
    await callback.message.edit_text("Разделы кейса:", reply_markup=kb.case_sections_menu_keyboard(case.get("sections", []) if case else []))
    await state.set_state(AdminStates.case_sections_menu)
    await callback.answer()


@router.callback_query(AdminStates.case_section_pick_delete, F.data.startswith("admindelsecconfirm:"))
async def case_section_delete_do(callback: CallbackQuery, state: FSMContext) -> None:
    answer = callback.data.split(":", 1)[1]
    data = await state.get_data()
    case_id, index = data["case_id"], data["section_index"]
    if answer == "yes":
        await content_store.delete_case_section(callback.message.chat.id, case_id, index, stage=True)
        text = "Раздел удалён ✅\n\nРазделы кейса:"
    else:
        text = "Разделы кейса:"
    case = await _current_case(case_id)
    await callback.message.edit_text(text, reply_markup=kb.case_sections_menu_keyboard(case.get("sections", []) if case else []))
    await state.set_state(AdminStates.case_sections_menu)
    await callback.answer()


@router.callback_query(AdminStates.case_section_edit_field_pick, F.data.startswith("admincasesecimgpick:"))
async def case_section_remove_image(callback: CallbackQuery, state: FSMContext) -> None:
    img_index = int(callback.data.split(":", 1)[1])
    data = await state.get_data()
    case_id, index = data["case_id"], data["section_index"]
    # _current_section, не case["sections"][index] напрямую (P1-3, Batch 6)
    # — см. комментарий в case_section_action: раздел мог исчезнуть между
    # экранами, раньше это падало с KeyError/IndexError.
    section = await _current_section(case_id, index)
    if section is None:
        case = await _current_case(case_id)
        await callback.message.edit_text("Раздел не найден.\n\nРазделы кейса:", reply_markup=kb.case_sections_menu_keyboard(case.get("sections", []) if case else []))
        await state.set_state(AdminStates.case_sections_menu)
        await callback.answer()
        return
    images = section.get("images", [])
    if 0 <= img_index < len(images):
        # Архивную ссылку читаем ДО удаления — после него её в кейсе уже
        # нет (тот же порядок, что и в case_image_delete_do). У неархивных
        # картинок (старые данные) ссылки нет — уборка ничего не делает.
        image_ref = content_store.case_image_ref(await _current_case(case_id), images[img_index])
        await content_store.remove_case_section_image(callback.message.chat.id, case_id, index, img_index, stage=True)
        await media_archive.delete_archive_message(callback.bot, image_ref)
        section = await _current_section(case_id, index) or section
    await callback.message.edit_text(f"«{section['title']}»:", reply_markup=kb.case_section_action_keyboard(section["type"]))
    await callback.answer()


@router.message(AdminStates.case_section_edit_value)
async def case_section_edit_value(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    field = data.get("section_field")
    case_id, index = data["case_id"], data["section_index"]

    # Обе reprompt-ветки ниже — flow.step_from_text (P1-3, Batch 2): без
    # него invalid-попытка оставляла бы неотслеживаемое сообщение, и
    # /cancel на следующей попытке удалял бы не его (тот же механизм,
    # что Batch 1 исправил для guaranteed-stale valid-path шагов).
    if field == "addimg":
        if not (message.photo or message.document):
            await flow.step_from_text(message, state, "Нужно фото 📎.", kb.cancel_keyboard())
            return
        if not _is_valid_image_upload(message):
            await flow.step_from_text(message, state, "Нужно изображение (фото или файл-картинка) 📎.", kb.cancel_keyboard())
            return
        # Тот же архивный конвейер, что у обложки и галереи (см.
        # _gallery_image_from_upload): save_case_photo писал на диск Render,
        # а он эфемерный — картинка раздела исчезала при следующем деплое.
        # All-or-nothing: пока нет CDN-адреса, в кейс не пишется ничего.
        try:
            path, archive_ref = await _gallery_image_from_upload(message.bot, await _archive_image_input(message))
        except ImageDocumentUploadError as exc:
            await flow.step_from_text(message, state, str(exc), kb.cancel_keyboard())
            return
        except media_archive.MediaArchiveNotConfigured:
            logger.error("MEDIA_ARCHIVE_CHANNEL не задан — загрузка картинки раздела невозможна (case_id=%s)", case_id)
            await flow.step_from_text(message, state, _ARCHIVE_NOT_CONFIGURED_ERROR, kb.cancel_keyboard())
            return
        except (media_archive.MediaArchiveError, telegram_media.TelegramMediaResolveError):
            logger.exception("Section image upload failed (case_id=%s)", case_id)
            await flow.step_from_text(message, state, _COVER_UPLOAD_ERROR, kb.cancel_keyboard())
            return
        except Exception:
            logger.exception("Unexpected section image upload failure (case_id=%s)", case_id)
            await flow.step_from_text(message, state, _COVER_UPLOAD_ERROR, kb.cancel_keyboard())
            return
        try:
            stored = await content_store.add_case_section_image(message.chat.id, case_id, index, path, archive_ref=archive_ref, stage=True)
        except Exception:
            logger.exception("Could not save uploaded section image")
            await media_archive.delete_archive_message(message.bot, archive_ref)
            await flow.step_from_text(message, state, "Не удалось сохранить изображение. Повторите загрузку.", kb.cancel_keyboard())
            return
        if stored is False:
            await media_archive.delete_archive_message(message.bot, archive_ref)
            await flow.step_from_text(message, state, "Раздел больше не доступен. Изображение не добавлено.", kb.cancel_keyboard())
            return
    else:
        if not message.text:
            await flow.step_from_text(message, state, "Нужен текст.", kb.cancel_keyboard())
            return
        await content_store.update_case_section(message.chat.id, case_id, index, **{field: message.text.strip()}, stage=True)

    # _current_section, не case["sections"][index] напрямую (P1-3, Batch 6)
    # — раздел (или сам кейс) мог быть удалён между показом prompt'а и
    # отправкой текста (конкурентная сессия); раньше это падало с
    # KeyError/IndexError вместо graceful "не найден".
    section = await _current_section(case_id, index)
    if section is None:
        case = await _current_case(case_id)
        await flow.step_from_text(message, state, "Раздел не найден.\n\nРазделы кейса:", kb.case_sections_menu_keyboard(case.get("sections", []) if case else []))
        await state.set_state(AdminStates.case_sections_menu)
        return
    # flow.step_from_text (P1-3, Batch 3) — success-переход в
    # case_section_edit_field_pick (cancel_to="sections" сохраняется).
    await flow.step_from_text(message, state, f"Обновлено ✅\n\n«{section['title']}»:", kb.case_section_action_keyboard(section["type"]))
    await state.set_state(AdminStates.case_section_edit_field_pick)


@router.callback_query(AdminStates.case_sections_menu, F.data == "admincasesecaction:done")
async def case_sections_done(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.message.edit_text("Что изменить?", reply_markup=kb.case_field_keyboard())
    await state.set_state(AdminStates.edit_case_field_pick)
    await callback.answer()


@router.message(AdminStates.edit_case_value)
async def cases_edit_value(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    field = data["field"]
    if field == "cover":
        # Тот же intent-first принцип, что и при создании кейса: замена
        # обложки через Telegram «Поделиться» приходит как photo +
        # caption, и ссылка в caption означает смену ИСТОЧНИКА, а не
        # загрузку файла. Без этой ветки такая замена молча превращала бы
        # кейс в upload и заводила лишнюю копию в архиве.
        source_url = _source_url_from_message(message)
        if source_url:
            old_source_ref = (await _current_case(data["case_id"]) or {}).get("source_ref")
            try:
                cover, source_fields = await _cover_from_source_url(source_url)
            except behance.BehanceResolveError as e:
                logger.warning("Behance cover resolve failed (edit case %s, caption): %s", data["case_id"], e)
                await flow.step_from_text(message, state, _BEHANCE_COVER_ERROR, kb.cancel_keyboard())
                return
            except telegram_media.TelegramMediaResolveError as e:
                logger.warning("Telegram cover resolve failed (edit case %s, caption): %s", data["case_id"], e)
                await flow.step_from_text(message, state, _TELEGRAM_COVER_ERROR, kb.cancel_keyboard())
                return
            except Exception:
                # См. тот же except в cases_add_photo. Кейс остаётся
                # нетронутым: запись идёт строго после успешного резолва.
                logger.exception("Unexpected source resolve failure (edit case %s, caption)", data["case_id"])
                await flow.step_from_text(message, state, _COVER_UPLOAD_ERROR, kb.cancel_keyboard())
                return
            await content_store.update_case(message.chat.id, data["case_id"], cover=cover, **source_fields, stage=True)
            # Прежнее архивное сообщение осиротело — убираем ПОСЛЕ записи
            # (тот же порядок, что и в остальных переходах).
            await media_archive.delete_archive_message(message.bot, old_source_ref)
            await flow.step_from_text(message, state, "Обновлено ✅\n\nЧто ещё изменить?", kb.case_field_keyboard())
            await state.set_state(AdminStates.edit_case_field_pick)
            return

        if not (message.photo or message.document):
            await flow.step_from_text(message, state, "Нужно фото 📎.", kb.cancel_keyboard())
            return
        if not _is_valid_image_upload(message):
            await flow.step_from_text(message, state, "Нужно изображение (фото или файл-картинка) 📎.", kb.cancel_keyboard())
            return
        # Порядок шагов задан Task 6 (lifecycle) и важен именно в таком
        # виде: сперва публикуем НОВОЕ архивное сообщение и резолвим
        # обложку, потом пишем portfolio.json, и только ПОСЛЕ успешной
        # записи убираем СТАРОЕ архивное сообщение. При падении на любом
        # шаге до записи кейс остаётся ровно тем, чем был — старая обложка
        # на месте, старое архивное сообщение не тронуто.
        case_before = await _current_case(data["case_id"])
        old_source_ref = case_before.get("source_ref") if case_before else None
        try:
            value, source_fields = await _cover_from_upload(message.bot, await _archive_image_input(message))
        except ImageDocumentUploadError as exc:
            await flow.step_from_text(message, state, str(exc), kb.cancel_keyboard())
            return
        except media_archive.MediaArchiveNotConfigured:
            logger.error("MEDIA_ARCHIVE_CHANNEL не задан — замена обложки невозможна (case_id=%s)", data["case_id"])
            await flow.step_from_text(message, state, _ARCHIVE_NOT_CONFIGURED_ERROR, kb.cancel_keyboard())
            return
        except (media_archive.MediaArchiveError, telegram_media.TelegramMediaResolveError):
            logger.exception("Cover replacement failed (case_id=%s)", data["case_id"])
            await flow.step_from_text(message, state, _COVER_UPLOAD_ERROR, kb.cancel_keyboard())
            return
        except Exception:
            # См. тот же except в cases_add_photo. Здесь дополнительно
            # важно, что кейс остаётся НЕТРОНУТЫМ: старая обложка, старое
            # archive-сообщение и все поля источника на месте — запись в
            # portfolio.json идёт строго после успешного резолва.
            logger.exception("Unexpected cover replacement failure (case_id=%s)", data["case_id"])
            await flow.step_from_text(message, state, _COVER_UPLOAD_ERROR, kb.cancel_keyboard())
            return
        # Покрывает все переходы разом: behance -> upload,
        # telegram_post -> upload, legacy (без source_type) -> upload и
        # upload -> upload (с заменой archive-ссылки).
        await content_store.update_case(
            message.chat.id, data["case_id"], cover=value, **source_fields,
         stage=True)
        if old_source_ref and old_source_ref != source_fields.get("source_ref"):
            await media_archive.delete_archive_message(message.bot, old_source_ref)
    else:
        if not message.text:
            await flow.step_from_text(message, state, "Нужен текст.", kb.cancel_keyboard())
            return
        value = message.text.strip()
        if field == "external_url" and behance.is_behance_project_url(value):
            # Смена ссылки на Behance-проект заодно обновляет обложку из
            # og:image нового проекта. Старую обложку НЕ удаляем через
            # storage: если она была на Behance CDN — она нам не принадлежит,
            # а если это был обычный загруженный файл, его удаление — забота
            # существующего cover-flow, который здесь не затрагивается.
            try:
                cover = await behance.resolve_cover_url(value)
            except behance.BehanceResolveError as e:
                logger.warning("Behance cover resolve failed (edit case %s): %s", data["case_id"], e)
                await flow.step_from_text(
                    message, state,
                    "Не удалось получить обложку с Behance 🙁 Проверьте, что это ссылка "
                    "на публичный проект, и пришлите её ещё раз.",
                    kb.cancel_keyboard(),
                )
                return
            except Exception:
                logger.exception("Unexpected Behance source failure (edit case %s)", data["case_id"])
                await flow.step_from_text(message, state, _COVER_UPLOAD_ERROR, kb.cancel_keyboard())
                return
            old_source_ref = (await _current_case(data["case_id"]) or {}).get("source_ref")
            await content_store.update_case(
                message.chat.id, data["case_id"],
                external_url=value, cover=cover, source_type="behance", source_ref=value,
             stage=True)
            # upload -> behance: архивное сообщение прежней обложки больше
            # никому не принадлежит. Удаляем ПОСЛЕ записи (Task 6).
            await media_archive.delete_archive_message(message.bot, old_source_ref)
        elif field == "external_url" and telegram_media.is_telegram_post_url(value):
            # Тот же принцип, что и у Behance-ветки выше: смена ссылки на
            # публичный пост Telegram заодно обновляет обложку из og:image
            # этого поста. Старую обложку НЕ удаляем через storage — если
            # она была на чужом CDN, она нам не принадлежит; если это был
            # загруженный файл, его удаление уже делает update_case (см.
            # content_store.update_case, Batch 3), и здесь дублировать
            # эту логику не нужно.
            try:
                cover = await telegram_media.resolve_cover_url(value)
            except telegram_media.TelegramMediaResolveError as e:
                logger.warning("Telegram cover resolve failed (edit case %s): %s", data["case_id"], e)
                await flow.step_from_text(message, state, _TELEGRAM_COVER_ERROR, kb.cancel_keyboard())
                return
            except Exception:
                logger.exception("Unexpected Telegram source failure (edit case %s)", data["case_id"])
                await flow.step_from_text(message, state, _COVER_UPLOAD_ERROR, kb.cancel_keyboard())
                return
            normalized = telegram_media.normalize_post_url(value)
            old_source_ref = (await _current_case(data["case_id"]) or {}).get("source_ref")
            await content_store.update_case(
                message.chat.id, data["case_id"],
                external_url=normalized, cover=cover,
                source_type="telegram_post", source_ref=normalized,
             stage=True)
            await media_archive.delete_archive_message(message.bot, old_source_ref)
        else:
            await content_store.update_case(message.chat.id, data["case_id"], **{field: value}, stage=True)
    # flow.step_from_text (P1-3, Batch 3) — success-переход в
    # edit_case_field_pick (cancel_to="cases" сохраняется).
    await flow.step_from_text(message, state, "Обновлено ✅\n\nЧто ещё изменить?", kb.case_field_keyboard())
    await state.set_state(AdminStates.edit_case_field_pick)


@router.callback_query(F.data == "admincasesaction:delete")
async def cases_delete_start(callback: CallbackQuery, state: FSMContext) -> None:
    cases = await content_store.list_cases()
    cases = [case for case in cases if case.get("status") != "trashed"]
    if not cases:
        await callback.message.edit_text("Нет кейсов для перемещения в корзину.", reply_markup=kb.admin_cases_menu_keyboard())
        await callback.answer()
        return
    await callback.message.edit_text("Какой кейс переместить в корзину?", reply_markup=kb.case_pick_keyboard(cases, "admindelcase"))
    await state.update_data(cancel_to="cases")
    await state.set_state(AdminStates.delete_case_pick)
    await callback.answer()


@router.callback_query(F.data.startswith("admincardtrash:"))
@router.callback_query(AdminStates.delete_case_pick, F.data.startswith("admindelcase:"))
async def cases_delete_confirm(callback: CallbackQuery, state: FSMContext) -> None:
    case_id = callback.data.split(":", 1)[1]
    case = next((c for c in await content_store.list_cases() if c["id"] == case_id), None)
    await state.update_data(case_id=case_id)
    title = case["title"] if case else case_id
    await callback.message.edit_text(f"Переместить кейс «{escape(title)}» в корзину? Его можно будет восстановить.", reply_markup=kb.confirm_keyboard("admindelcaseconfirm"))
    await state.set_state(AdminStates.delete_case_confirm)
    await callback.answer()


@router.callback_query(AdminStates.delete_case_confirm, F.data.startswith("admindelcaseconfirm:"))
async def cases_delete_do(callback: CallbackQuery, state: FSMContext) -> None:
    answer = callback.data.split(":", 1)[1]
    data = await state.get_data()
    if answer == "yes":
        moved = await content_store.set_case_status(callback.message.chat.id, data["case_id"], "trashed")
        text = "Кейс перемещён в корзину. Его можно восстановить или удалить навсегда через «Корзина»." if moved else "Кейс не найден."
    else:
        text = "Отменено."
    # flow.step_from_callback (P1-3, Batch 4) — тот же паттерн, что
    # cases_delete_do's аналоги в faq/price уже исправили.
    await flow.reset_state_keep_nav(state)
    await flow.step_from_callback(callback, state, text, kb.admin_cases_menu_keyboard())
    await callback.answer()


# ---- FAQ: действия ----

@router.callback_query(F.data == "adminfaqaction:add")
async def faq_add_start(callback: CallbackQuery, state: FSMContext) -> None:
    # Продемонстрированный пример RULE 3 (flow.py) — шаги мастера
    # редактируют одно сообщение вместо накопления новых. Остальные
    # текстовые мастера в этом файле пока НЕ переведены (см. отчёт) —
    # это точечный перенос принципа, не массовый рефакторинг.
    await flow.step_from_callback(callback, state, "Текст вопроса:", kb.cancel_keyboard())
    await state.update_data(cancel_to="faq")
    await state.set_state(AdminStates.add_faq_question)
    await callback.answer()


@router.message(AdminStates.add_faq_question, F.text)
async def faq_add_question(message: Message, state: FSMContext) -> None:
    await state.update_data(question=message.text.strip())
    await flow.step_from_text(message, state, "Текст ответа:", kb.cancel_keyboard())
    await state.set_state(AdminStates.add_faq_answer)


@router.message(AdminStates.add_faq_answer, F.text)
async def faq_add_answer(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    item = await content_store.add_faq(message.chat.id, data["question"], message.text.strip())
    await flow.step_from_text(message, state, f"Вопрос №{item['id']} добавлен ✅", kb.admin_faq_menu_keyboard())
    await state.set_state(None)  # не state.clear() — flow хранит id текущего экрана в data для RULE 2


@router.callback_query(F.data == "adminfaqaction:edit")
async def faq_edit_start(callback: CallbackQuery, state: FSMContext) -> None:
    items = await content_store.list_faq()
    await callback.message.edit_text("Какой вопрос редактировать?", reply_markup=kb.faq_pick_keyboard(items, "admineditfaq"))
    await state.update_data(cancel_to="faq")
    await state.set_state(AdminStates.edit_faq_pick)
    await callback.answer()


@router.callback_query(F.data.startswith("adminfaqopen:"))
@router.callback_query(AdminStates.edit_faq_pick, F.data.startswith("admineditfaq:"))
async def faq_edit_picked(callback: CallbackQuery, state: FSMContext) -> None:
    faq_id = int(callback.data.split(":", 1)[1])
    item = next((item for item in await content_store.list_faq() if item["id"] == faq_id), None)
    if item is None:
        await menu_faq(callback, state)
        return
    await state.update_data(faq_id=faq_id, cancel_to="faq")
    await flow.step_from_callback(callback, state, f"Вопрос: {escape(item['question'])[:800]}\n\nЧто изменить?", kb.faq_field_keyboard())
    await state.set_state(AdminStates.edit_faq_field_pick)
    await callback.answer()


@router.callback_query(AdminStates.edit_faq_field_pick, F.data.startswith("admineditfaqfield:"))
async def faq_edit_field(callback: CallbackQuery, state: FSMContext) -> None:
    field = callback.data.split(":", 1)[1]
    if field == "done":
        # flow.step_from_callback (P1-3, Batch 2) — reset_state_keep_nav
        # выше стирает _flow_msg_id/_flow_chat_id (сохраняет только NAV),
        # и raw edit_text ничего не ставило взамен: экран физически
        # корректен (тот же message_id), но TRANSIENT anchor больше на
        # него не указывает — тот же паттерн, что Batch 1 исправил для
        # menu_* section navigation.
        await flow.reset_state_keep_nav(state)
        await menu_faq(callback, state)
        return
    await state.update_data(field=field)
    await callback.message.edit_text("Новый текст:", reply_markup=kb.cancel_keyboard())
    await state.set_state(AdminStates.edit_faq_value)
    await callback.answer()


@router.message(AdminStates.edit_faq_value, F.text)
async def faq_edit_value(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    await content_store.update_faq(message.chat.id, data["faq_id"], **{data["field"]: message.text.strip()})
    # flow.step_from_text (P1-3, Batch 3) — success-переход в
    # edit_faq_field_pick (cancel_to="faq" сохраняется).
    await flow.step_from_text(message, state, "Обновлено ✅\n\nЧто ещё изменить?", kb.faq_field_keyboard())
    await state.set_state(AdminStates.edit_faq_field_pick)


@router.callback_query(F.data == "adminfaqaction:delete")
async def faq_delete_start(callback: CallbackQuery, state: FSMContext) -> None:
    items = await content_store.list_faq()
    await callback.message.edit_text("Какой вопрос удалить?", reply_markup=kb.faq_pick_keyboard(items, "admindelfaq"))
    await state.update_data(cancel_to="faq")
    await state.set_state(AdminStates.delete_faq_pick)
    await callback.answer()


@router.callback_query(AdminStates.delete_faq_pick, F.data.startswith("admindelfaq:"))
async def faq_delete_confirm(callback: CallbackQuery, state: FSMContext) -> None:
    faq_id = int(callback.data.split(":", 1)[1])
    await state.update_data(faq_id=faq_id, cancel_to="faq")
    await callback.message.edit_text(f"Удалить вопрос №{faq_id}? Это необратимо.", reply_markup=kb.confirm_keyboard("admindelfaqconfirm"))
    await state.set_state(AdminStates.delete_faq_confirm)
    await callback.answer()


@router.callback_query(AdminStates.delete_faq_confirm, F.data.startswith("admindelfaqconfirm:"))
async def faq_delete_do(callback: CallbackQuery, state: FSMContext) -> None:
    answer = callback.data.split(":", 1)[1]
    data = await state.get_data()
    if answer == "yes":
        await content_store.delete_faq(callback.message.chat.id, data["faq_id"])
        text = "Вопрос удалён ✅"
    else:
        text = "Отменено."
    # flow.step_from_callback (P1-3, Batch 2) — тот же паттерн, что и
    # faq_edit_field's "done" ветка: reset_state_keep_nav стирает anchor,
    # step_from_callback заново фиксирует его на актуальном FAQ-root экране.
    await flow.reset_state_keep_nav(state)
    await flow.step_from_callback(callback, state, text, kb.admin_faq_menu_keyboard())
    await callback.answer()


# ---- Обо мне: редактирование полей ----

@router.callback_query(AdminStates.edit_about_field_pick, F.data.startswith("admineditabout:"))
async def about_edit_field(callback: CallbackQuery, state: FSMContext) -> None:
    field = callback.data.split(":", 1)[1]
    if field == "done":
        # flow.step_from_callback (P1-3, Batch 4).
        await flow.reset_state_keep_nav(state)
        await flow.step_from_callback(callback, state, "Контент — что хотите изменить?", kb.admin_content_keyboard())
        await callback.answer()
        return
    if field == "experience":
        entries = (await content_store.get_about()).get("experience", [])
        await callback.message.edit_text("Опыт работы:", reply_markup=kb.about_experience_menu_keyboard(entries))
        # cancel_to="experience", не "root" (P1-3, Batch 8) — см. _resolve_cancel.
        await state.update_data(cancel_to="experience")
        await state.set_state(AdminStates.about_experience_menu)
        await callback.answer()
        return
    await state.update_data(field=field)
    if field == "avatar":
        await callback.message.edit_text("Пришлите новое фото профиля:", reply_markup=kb.cancel_keyboard())
        await state.set_state(AdminStates.edit_about_photo)
    elif field in kb.ABOUT_LIST_FIELDS:
        await callback.message.edit_text(f"{kb.ABOUT_LIST_FIELDS[field]}:", reply_markup=kb.cancel_keyboard())
        await state.set_state(AdminStates.edit_about_value)
    else:
        await callback.message.edit_text(f"{kb.ABOUT_TEXT_FIELDS[field]}:", reply_markup=kb.cancel_keyboard())
        await state.set_state(AdminStates.edit_about_value)
    await callback.answer()


@router.callback_query(AdminStates.about_experience_menu, F.data == "adminaboutexpaction:add")
async def about_experience_add_start(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.message.edit_text("Должность / роль:", reply_markup=kb.cancel_keyboard())
    # cancel_to="experience", не "root" (P1-3, Batch 8) — см. _resolve_cancel.
    await state.update_data(cancel_to="experience")
    await state.set_state(AdminStates.about_experience_add_role)
    await callback.answer()


@router.message(AdminStates.about_experience_add_role, F.text)
async def about_experience_add_role(message: Message, state: FSMContext) -> None:
    # flow.step_from_text (P1-3, Batch 1) — не названа явно в scope Batch 1,
    # но без неё _flow_msg_id устаревал бы уже на шаге 1→2 (company), и
    # исправление about_experience_add_company ниже было бы бессмысленным:
    # оно бы редактировало ЭТО сообщение, только если оно и так актуально.
    await state.update_data(exp_role=message.text.strip())
    await flow.step_from_text(message, state, "Компания / проект:", kb.cancel_keyboard())
    await state.set_state(AdminStates.about_experience_add_company)


@router.message(AdminStates.about_experience_add_company, F.text)
async def about_experience_add_company(message: Message, state: FSMContext) -> None:
    await state.update_data(exp_company=message.text.strip())
    await flow.step_from_text(message, state, "Период (например «2019 — настоящее время»):", kb.cancel_keyboard())
    await state.set_state(AdminStates.about_experience_add_period)


@router.message(AdminStates.about_experience_add_period, F.text)
async def about_experience_add_period(message: Message, state: FSMContext) -> None:
    await state.update_data(exp_period=message.text.strip())
    await flow.step_from_text(message, state, "Короткое описание (необязательно — можно отправить «-»):", kb.cancel_keyboard())
    await state.set_state(AdminStates.about_experience_add_description)


@router.message(AdminStates.about_experience_add_description, F.text)
async def about_experience_add_description(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    description = message.text.strip()
    await content_store.add_about_experience(
        message.chat.id,
        role=data["exp_role"],
        company=data["exp_company"],
        period=data["exp_period"],
        description="" if description == "-" else description,
    )
    entries = (await content_store.get_about()).get("experience", [])
    await flow.step_from_text(message, state, "Запись добавлена ✅\n\nОпыт работы:", kb.about_experience_menu_keyboard(entries))
    await state.set_state(AdminStates.about_experience_menu)


@router.callback_query(AdminStates.about_experience_menu, F.data.startswith("adminaboutexppick:"))
async def about_experience_picked(callback: CallbackQuery, state: FSMContext) -> None:
    index = int(callback.data.split(":", 1)[1])
    entries = (await content_store.get_about()).get("experience", [])
    if not (0 <= index < len(entries)):
        await callback.answer("Запись не найдена", show_alert=True)
        return
    await state.update_data(exp_index=index)
    e = entries[index]
    text = f"{e['role']} — {e['company']}\n{e['period']}"
    if e.get("description"):
        text += f"\n\n{e['description']}"
    await callback.message.edit_text(text, reply_markup=kb.about_experience_entry_keyboard())
    await callback.answer()


@router.callback_query(AdminStates.about_experience_menu, F.data.startswith("adminaboutexpentry:"))
async def about_experience_entry_action(callback: CallbackQuery, state: FSMContext) -> None:
    action = callback.data.split(":", 1)[1]
    if action == "delete":
        # P1-3, Batch 8: удаление записи опыта необратимо (как и удаление
        # раздела/изображения кейса, у которых уже есть confirm-шаг —
        # Batch 6) — раньше срабатывало одним кликом без подтверждения.
        # AdminStates.about_experience_pick_delete уже был объявлен в
        # bot/states.py, но ни разу не подключён ни к одному handler'у —
        # тот же паттерн, что Batch 6 нашёл для case_section_pick_delete.
        data = await state.get_data()
        index = data.get("exp_index")
        entries = (await content_store.get_about()).get("experience", [])
        if index is None or not (0 <= index < len(entries)):
            await callback.message.edit_text("Запись не найдена.\n\nОпыт работы:", reply_markup=kb.about_experience_menu_keyboard(entries))
            await state.set_state(AdminStates.about_experience_menu)
            await callback.answer()
            return
        entry = entries[index]
        await callback.message.edit_text(
            f"Удалить запись «{entry['role']} — {entry['company']}»? Это необратимо.",
            reply_markup=kb.confirm_keyboard("admindelexpconfirm"),
        )
        await state.set_state(AdminStates.about_experience_pick_delete)
        await callback.answer()
        return
    entries = (await content_store.get_about()).get("experience", [])
    await callback.message.edit_text("Опыт работы:", reply_markup=kb.about_experience_menu_keyboard(entries))
    await callback.answer()


@router.callback_query(AdminStates.about_experience_pick_delete, F.data.startswith("admindelexpconfirm:"))
async def about_experience_delete_do(callback: CallbackQuery, state: FSMContext) -> None:
    answer = callback.data.split(":", 1)[1]
    data = await state.get_data()
    if answer == "yes":
        await content_store.delete_about_experience(callback.message.chat.id, data["exp_index"])
        text = "Запись удалена ✅\n\nОпыт работы:"
    else:
        text = "Опыт работы:"
    entries = (await content_store.get_about()).get("experience", [])
    await callback.message.edit_text(text, reply_markup=kb.about_experience_menu_keyboard(entries))
    await state.set_state(AdminStates.about_experience_menu)
    await callback.answer()


@router.message(AdminStates.edit_about_photo, F.photo | F.document)
async def about_edit_photo(message: Message, state: FSMContext) -> None:
    if not _is_valid_image_upload(message):
        await flow.step_from_text(message, state, "Нужно изображение (фото или файл-картинка) 📎.", kb.cancel_keyboard())
        return
    # Тот же архивный конвейер, что у обложек, галереи и картинок разделов:
    # save_about_photo писал аватар на эфемерный диск Render, и он исчезал
    # при следующем деплое, оставляя в about.json битый путь.
    try:
        path, archive_ref = await _gallery_image_from_upload(message.bot, await _archive_image_input(message))
    except ImageDocumentUploadError as exc:
        await flow.step_from_text(message, state, str(exc), kb.cancel_keyboard())
        return
    except media_archive.MediaArchiveNotConfigured:
        logger.error("MEDIA_ARCHIVE_CHANNEL не задан — загрузка аватара невозможна")
        await flow.step_from_text(message, state, _ARCHIVE_NOT_CONFIGURED_ERROR, kb.cancel_keyboard())
        return
    except (media_archive.MediaArchiveError, telegram_media.TelegramMediaResolveError):
        logger.exception("About avatar upload failed")
        await flow.step_from_text(message, state, _COVER_UPLOAD_ERROR, kb.cancel_keyboard())
        return
    except Exception:
        logger.exception("Unexpected about avatar upload failure")
        await flow.step_from_text(message, state, _COVER_UPLOAD_ERROR, kb.cancel_keyboard())
        return
    # Прежнее архивное сообщение убираем ПОСЛЕ успешной записи — тот же
    # порядок, что и при замене обложки кейса.
    old_ref = await content_store.set_about_avatar(message.chat.id, path, archive_ref)
    if old_ref and old_ref != archive_ref:
        await media_archive.delete_archive_message(message.bot, old_ref)
    about = await content_store.get_about()
    # flow.step_from_text (P1-3, Batch 3) — success-переход в
    # edit_about_field_pick (AdminStates-активное, /cancel остаётся
    # доступен даже без явного cancel_to — резолвится в "root").
    await flow.step_from_text(
        message, state,
        "Фото обновлено ✅\n\nЧто ещё изменить?",
        kb.about_field_keyboard(about.get("needs_review_fields")),
    )
    await state.set_state(AdminStates.edit_about_field_pick)


@router.message(AdminStates.edit_about_photo)
async def about_edit_photo_wrong(message: Message, state: FSMContext) -> None:
    await flow.step_from_text(message, state, "Нужно фото 📎.", kb.cancel_keyboard())


@router.message(AdminStates.edit_about_value, F.text)
async def about_edit_value(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    field = data["field"]
    if field in kb.ABOUT_LIST_FIELDS:
        values = [v.strip() for v in message.text.split(",") if v.strip()]
        await content_store.update_about_field(message.chat.id, field, values)
    else:
        await content_store.update_about_field(message.chat.id, field, message.text.strip())
    about = await content_store.get_about()
    # flow.step_from_text (P1-3, Batch 3) — success-переход в edit_about_field_pick.
    await flow.step_from_text(
        message, state,
        "Обновлено ✅\n\nЧто ещё изменить?",
        kb.about_field_keyboard(about.get("needs_review_fields")),
    )
    await state.set_state(AdminStates.edit_about_field_pick)


# ---- Добавить услугу ----

@router.callback_query(F.data == "adminpriceaction:add")
async def price_add_start(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.message.edit_text("Название новой услуги:", reply_markup=kb.cancel_keyboard())
    await state.update_data(cancel_to="pricing")
    await state.set_state(AdminStates.add_service_name)
    await callback.answer()


@router.message(AdminStates.add_service_name, F.text)
async def price_add_name(message: Message, state: FSMContext) -> None:
    # flow.step_from_text (P1-3, Batch 1) на каждом шаге, включая
    # invalid-retry ветки ниже — без них retry-сообщение тоже создавало бы
    # новый неотслеживаемый prompt, и /cancel сразу после неудачной
    # попытки по-прежнему удалял бы не тот message.
    await state.update_data(name=message.text.strip())
    await flow.step_from_text(message, state, "Базовая цена, ₽ (число):", kb.cancel_keyboard())
    await state.set_state(AdminStates.add_service_price)


@router.message(AdminStates.add_service_price, F.text)
async def price_add_price(message: Message, state: FSMContext) -> None:
    value = _parse_number(message.text)
    if value is None:
        await flow.step_from_text(message, state, "Нужно число, например 25000. Попробуйте ещё раз:", kb.cancel_keyboard())
        return
    await state.update_data(base_price=value)
    await flow.step_from_text(message, state, "Минимальный срок, дней (число):", kb.cancel_keyboard())
    await state.set_state(AdminStates.add_service_term_min)


@router.message(AdminStates.add_service_term_min, F.text)
async def price_add_term_min(message: Message, state: FSMContext) -> None:
    value = _parse_number(message.text)
    if value is None:
        await flow.step_from_text(message, state, "Нужно число. Попробуйте ещё раз:", kb.cancel_keyboard())
        return
    await state.update_data(term_min=value)
    await flow.step_from_text(message, state, "Максимальный срок, дней (число):", kb.cancel_keyboard())
    await state.set_state(AdminStates.add_service_term_max)


@router.message(AdminStates.add_service_term_max, F.text)
async def price_add_term_max(message: Message, state: FSMContext) -> None:
    value = _parse_number(message.text)
    if value is None:
        await flow.step_from_text(message, state, "Нужно число. Попробуйте ещё раз:", kb.cancel_keyboard())
        return
    await state.update_data(term_max=value)
    await flow.step_from_text(message, state, "Что входит в базовую стоимость (коротко текстом):", kb.cancel_keyboard())
    await state.set_state(AdminStates.add_service_includes)


@router.message(AdminStates.add_service_includes, F.text)
async def price_add_includes(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    service_id = await content_store.next_service_id()
    service = await content_store.add_service(
        message.chat.id,
        service_id=service_id,
        name=data["name"],
        base_price=data["base_price"],
        term_min=data["term_min"],
        term_max=data["term_max"],
        includes=message.text.strip(),
     stage=True)
    # step_from_text, затем finish_flow, НЕ reset_state_keep_nav (P1-3,
    # Batch 4) — см. то же обоснование в cases_add_description выше.
    await flow.step_from_text(
        message, state, f"Услуга «{escape(service['name'])}» добавлена в черновик. Примените прайс, чтобы её увидели клиенты.",
        InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Проверить и применить прайс", callback_data="adminreview:pricing")],
            [InlineKeyboardButton(text="Редактировать эту услугу", callback_data=f"adminserviceopen:{service['id']}")],
            [InlineKeyboardButton(text="К списку услуг", callback_data="adminmenu:pricing")],
        ]),
    )
    await flow.finish_flow(state)


# ---- Редактировать услугу (+ опции внутри) ----

@router.callback_query(F.data == "adminpriceaction:edit")
async def price_edit_start(callback: CallbackQuery, state: FSMContext) -> None:
    services = await content_store.list_services()
    await callback.message.edit_text("Какую услугу редактировать?", reply_markup=kb.service_pick_keyboard(services, "admineditservice"))
    await state.update_data(cancel_to="pricing")
    await state.set_state(AdminStates.edit_service_pick)
    await callback.answer()


@router.callback_query(F.data.startswith("adminserviceopen:"))
@router.callback_query(AdminStates.edit_service_pick, F.data.startswith("admineditservice:"))
async def price_edit_picked(callback: CallbackQuery, state: FSMContext) -> None:
    service_id = callback.data.split(":", 1)[1]
    service = await content_store.get_service(service_id)
    if service is None:
        await menu_pricing(callback, state)
        return
    await state.update_data(service_id=service_id, cancel_to="pricing")
    await flow.step_from_callback(callback, state, f"Услуга: {escape(service['name'])[:800]}\n\nЧто изменить?", kb.service_field_keyboard())
    await state.set_state(AdminStates.edit_service_field_pick)
    await callback.answer()


@router.callback_query(AdminStates.edit_service_field_pick, F.data.startswith("admineditservicefield:"))
async def price_edit_field(callback: CallbackQuery, state: FSMContext) -> None:
    field = callback.data.split(":", 1)[1]
    if field == "done":
        # flow.step_from_callback (P1-3, Batch 3) — reset_state_keep_nav
        # выше стирает _flow_msg_id/_flow_chat_id (сохраняет только NAV),
        # и raw edit_text ничего не ставило взамен: экран физически
        # корректен (тот же message_id), но TRANSIENT anchor больше на
        # него не указывает — тот же паттерн, что Batch 1/2 исправили для
        # menu_* section navigation и faq_edit_field's "done" ветки.
        await flow.reset_state_keep_nav(state)
        await menu_pricing(callback, state)
        return
    if field == "options":
        await callback.message.edit_text("Опции этой услуги:", reply_markup=kb.options_menu_keyboard())
        await callback.answer()
        return
    await state.update_data(field=field)
    service = await content_store.get_service((await state.get_data())["service_id"])
    current = escape(str((service or {}).get(field, "не задано")))
    hint = "\nВведите сумму в рублях: 50000 означает 50 000 ₽. Диапазон и срочность настраиваются отдельно." if field == "base_price" else ""
    await callback.message.edit_text(f"{kb.SERVICE_FIELD_LABELS[field]}\nСейчас: {current}{hint}\n\nВведите новое значение:", reply_markup=kb.cancel_keyboard())
    await state.set_state(AdminStates.edit_service_value)
    await callback.answer()


@router.message(AdminStates.edit_service_value, F.text)
async def price_edit_value(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    field = data["field"]
    if field in ("base_price", "term_min", "term_max"):
        value = _parse_number(message.text)
        if value is None:
            await flow.step_from_text(message, state, "Нужно число. Попробуйте ещё раз:", kb.cancel_keyboard())
            return
        await content_store.update_service(message.chat.id, data["service_id"], **{field: value}, stage=True)
    else:
        await content_store.update_service(message.chat.id, data["service_id"], **{field: message.text.strip()}, stage=True)
    # flow.step_from_text (P1-3, Batch 3) — success-переход в
    # edit_service_field_pick (cancel_to="pricing" сохраняется).
    await flow.step_from_text(message, state, "Обновлено ✅\n\nЧто изменить?", kb.service_field_keyboard())
    await state.set_state(AdminStates.edit_service_field_pick)


# ---- Удалить услугу ----

@router.callback_query(F.data == "adminpriceaction:delete")
async def price_delete_start(callback: CallbackQuery, state: FSMContext) -> None:
    services = await content_store.list_services()
    await callback.message.edit_text("Какую услугу удалить?", reply_markup=kb.service_pick_keyboard(services, "admindelservice"))
    await state.update_data(cancel_to="pricing")
    await state.set_state(AdminStates.delete_service_pick)
    await callback.answer()


@router.callback_query(AdminStates.delete_service_pick, F.data.startswith("admindelservice:"))
async def price_delete_confirm(callback: CallbackQuery, state: FSMContext) -> None:
    service_id = callback.data.split(":", 1)[1]
    service = await content_store.get_service(service_id)
    await state.update_data(service_id=service_id, cancel_to="pricing")
    name = service["name"] if service else service_id
    await callback.message.edit_text(
        f"Удалить услугу «{name}»? Вместе с ней удалятся все её опции. Это необратимо.",
        reply_markup=kb.confirm_keyboard("admindelserviceconfirm"),
    )
    await state.set_state(AdminStates.delete_service_confirm)
    await callback.answer()


@router.callback_query(AdminStates.delete_service_confirm, F.data.startswith("admindelserviceconfirm:"))
async def price_delete_do(callback: CallbackQuery, state: FSMContext) -> None:
    answer = callback.data.split(":", 1)[1]
    data = await state.get_data()
    if answer == "yes":
        await content_store.delete_service(callback.message.chat.id, data["service_id"], stage=True)
        text = "Услуга удалена ✅"
    else:
        text = "Отменено."
    # flow.step_from_callback (P1-3, Batch 3) — тот же паттерн, что и
    # price_edit_field's "done" ветка: reset_state_keep_nav стирает anchor,
    # step_from_callback заново фиксирует его на актуальном pricing-root экране.
    await flow.reset_state_keep_nav(state)
    await flow.step_from_callback(callback, state, text, kb.pricing_menu_keyboard())
    await callback.answer()


@router.callback_query(F.data == "adminpricehelp")
async def price_help(callback: CallbackQuery) -> None:
    await callback.message.edit_text(pricing_guidance.GUIDE, reply_markup=kb.pricing_menu_keyboard())
    await callback.answer()


@router.callback_query(F.data == "adminpricesimple")
async def price_simple(callback: CallbackQuery, state: FSMContext) -> None:
    await content_store.stage_simple_pricing(callback.message.chat.id)
    await callback.message.edit_text("Простой расчёт сохранён в черновик: базовая цена + выбранные опции. Например, база 50 000 ₽ без опций даст 50 000 ₽. Проверьте и примените прайс, чтобы обновить цены для клиентов.", reply_markup=kb.pricing_menu_keyboard())
    await callback.answer()


# ---- Коэффициенты и округление ----

@router.callback_query(F.data == "adminpriceaction:coef")
async def price_coef_start(callback: CallbackQuery, state: FSMContext) -> None:
    rules = await content_store.get_pricing_rules()
    await callback.message.edit_text(pricing_guidance.settings_summary(rules), reply_markup=kb.coefficients_menu_keyboard())
    await state.update_data(cancel_to="pricing")
    await state.set_state(AdminStates.edit_coefficients_pick)
    await callback.answer()


@router.callback_query(AdminStates.edit_coefficients_pick, F.data.startswith("admineditcoef:"))
async def price_coef_pick(callback: CallbackQuery, state: FSMContext) -> None:
    key = callback.data.split(":", 1)[1]
    await state.update_data(kind="coef", key=key, percent_input=True)
    await callback.message.edit_text(f"Новое значение для «{kb.COEFFICIENT_LABELS[key]}» Введите процент надбавки: например 25 означает +25%, 0 — без надбавки. Сложность не выбирается клиентом в Mini App:", reply_markup=kb.cancel_keyboard())
    await state.set_state(AdminStates.edit_coefficients_value)
    await callback.answer()


@router.callback_query(AdminStates.edit_coefficients_pick, F.data.startswith("admineditround:"))
async def price_round_pick(callback: CallbackQuery, state: FSMContext) -> None:
    key = callback.data.split(":", 1)[1]
    await state.update_data(kind="round", key=key, percent_input=True)
    await callback.message.edit_text(f"{kb.ROUNDING_LABELS[key]}. Введите число. Для границ 10 означает 10%, 0 — без изменения; для округления 1 означает точность до рубля:", reply_markup=kb.cancel_keyboard())
    await state.set_state(AdminStates.edit_coefficients_value)
    await callback.answer()


@router.message(AdminStates.edit_coefficients_value, F.text)
async def price_coef_value(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    # round_to используется как делитель в формуле вилки цены (bot/calculator.py
    # и webapp/js/calculator.js) — ноль сломал бы расчёт для всех клиентов сразу.
    min_value = 0.01 if data.get("key") == "round_to" else 0
    value = _parse_number(message.text, min_value=min_value)
    if value is None:
        await flow.step_from_text(message, state, "Нужно число. Попробуйте ещё раз:", kb.cancel_keyboard())
        return
    if data.get("percent_input"):
        try:
            value = pricing_guidance.percent_to_stored(data["kind"], data["key"], value)
        except ValueError as exc:
            await flow.step_from_text(message, state, str(exc), kb.cancel_keyboard())
            return
    if data["kind"] == "coef":
        await content_store.update_coefficient(message.chat.id, data["key"], value, stage=True)
    else:
        await content_store.update_rounding(message.chat.id, data["key"], value, stage=True)
    # flow.step_from_text (P1-3, Batch 3) — success-переход в
    # edit_coefficients_pick (cancel_to="pricing" сохраняется).
    await flow.step_from_text(message, state, "Обновлено ✅\n\nЧто ещё изменить?", kb.coefficients_menu_keyboard())
    await state.set_state(AdminStates.edit_coefficients_pick)


# ---- Опции услуги (вложены в редактирование услуги — service_id уже в data) ----

@router.callback_query(AdminStates.edit_service_field_pick, F.data.startswith("adminoptaction:"))
async def option_action(callback: CallbackQuery, state: FSMContext) -> None:
    action = callback.data.split(":", 1)[1]
    if action == "back":
        await callback.message.edit_text("Что изменить?", reply_markup=kb.service_field_keyboard())
        await callback.answer()
        return

    data = await state.get_data()
    service_id = data["service_id"]
    await state.update_data(cancel_to="options")

    if action == "add":
        await callback.message.edit_text("Название новой опции:", reply_markup=kb.cancel_keyboard())
        await state.set_state(AdminStates.option_add_name)
    elif action == "edit":
        options = await content_store.list_options(service_id)
        if not options:
            await callback.message.edit_text("У этой услуги пока нет опций.", reply_markup=kb.options_menu_keyboard())
            await callback.answer()
            return
        await callback.message.edit_text("Какую опцию редактировать?", reply_markup=kb.option_pick_keyboard(options, "admineditoption"))
        await state.set_state(AdminStates.option_edit_pick)
    elif action == "delete":
        options = await content_store.list_options(service_id)
        if not options:
            await callback.message.edit_text("У этой услуги пока нет опций.", reply_markup=kb.options_menu_keyboard())
            await callback.answer()
            return
        await callback.message.edit_text("Какую опцию удалить?", reply_markup=kb.option_pick_keyboard(options, "admindeloption"))
        await state.set_state(AdminStates.option_delete_pick)
    await callback.answer()


@router.callback_query(AdminStates.option_edit_pick, F.data == "adminoptaction:tomenu")
@router.callback_query(AdminStates.option_delete_pick, F.data == "adminoptaction:tomenu")
async def option_back_to_menu(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.message.edit_text("Опции этой услуги:", reply_markup=kb.options_menu_keyboard())
    await state.set_state(AdminStates.edit_service_field_pick)
    await callback.answer()


@router.message(AdminStates.option_add_name, F.text)
async def option_add_name(message: Message, state: FSMContext) -> None:
    # flow.step_from_text (P1-3, Batch 1) — не названа явно в scope Batch 1,
    # но нужна по той же причине, что и about_experience_add_role: без неё
    # option_add_price ниже редактировало бы уже устаревший message.
    await state.update_data(opt_name=message.text.strip())
    await flow.step_from_text(message, state, "Цена опции, +₽ (число):", kb.cancel_keyboard())
    await state.set_state(AdminStates.option_add_price)


@router.message(AdminStates.option_add_price, F.text)
async def option_add_price(message: Message, state: FSMContext) -> None:
    value = _parse_number(message.text)
    if value is None:
        await flow.step_from_text(message, state, "Нужно число. Попробуйте ещё раз:", kb.cancel_keyboard())
        return
    await state.update_data(opt_price=value)
    await flow.step_from_text(message, state, "Срок опции, +дней (число, можно дробное, например 0.5):", kb.cancel_keyboard())
    await state.set_state(AdminStates.option_add_days)


@router.message(AdminStates.option_add_days, F.text)
async def option_add_days(message: Message, state: FSMContext) -> None:
    value = _parse_number(message.text)
    if value is None:
        await flow.step_from_text(message, state, "Нужно число. Попробуйте ещё раз:", kb.cancel_keyboard())
        return
    await state.update_data(opt_days=value)
    await flow.step_from_text(
        message, state,
        "Можно выбирать эту опцию несколько раз (умножается на количество)?",
        kb.yes_no_keyboard("adminoptmultipliable"),
    )
    await state.set_state(AdminStates.option_add_multipliable)


@router.callback_query(AdminStates.option_add_multipliable, F.data.startswith("adminoptmultipliable:"))
async def option_add_multipliable(callback: CallbackQuery, state: FSMContext) -> None:
    multipliable = callback.data.split(":", 1)[1] == "yes"
    data = await state.get_data()
    service_id = data["service_id"]
    option_id = await content_store.next_option_id(service_id)
    await content_store.add_option(
        callback.message.chat.id,
        option_id=option_id,
        service_id=service_id,
        name=data["opt_name"],
        price=data["opt_price"],
        days=data["opt_days"],
        multipliable=multipliable,
     stage=True)
    await callback.message.edit_text("Опция добавлена ✅\n\nОпции этой услуги:", reply_markup=kb.options_menu_keyboard())
    await state.set_state(AdminStates.edit_service_field_pick)
    await callback.answer()


@router.callback_query(AdminStates.option_edit_pick, F.data.startswith("admineditoption:"))
async def option_edit_picked(callback: CallbackQuery, state: FSMContext) -> None:
    option_id = callback.data.split(":", 1)[1]
    await state.update_data(option_id=option_id)
    await callback.message.edit_text("Что изменить?", reply_markup=kb.option_field_keyboard())
    await state.set_state(AdminStates.option_edit_field_pick)
    await callback.answer()


@router.callback_query(AdminStates.option_edit_field_pick, F.data.startswith("admineditoptionfield:"))
async def option_edit_field(callback: CallbackQuery, state: FSMContext) -> None:
    field = callback.data.split(":", 1)[1]
    if field == "done":
        await callback.message.edit_text("Опции этой услуги:", reply_markup=kb.options_menu_keyboard())
        await state.set_state(AdminStates.edit_service_field_pick)
        await callback.answer()
        return
    await state.update_data(field=field)
    if field == "multipliable":
        await callback.message.edit_text("Множится на количество?", reply_markup=kb.yes_no_keyboard("adminoptfieldbool"))
    else:
        await callback.message.edit_text(f"Новое значение поля «{kb.OPTION_FIELD_LABELS[field]}»:", reply_markup=kb.cancel_keyboard())
    await state.set_state(AdminStates.option_edit_value)
    await callback.answer()


@router.callback_query(AdminStates.option_edit_value, F.data.startswith("adminoptfieldbool:"))
async def option_edit_value_bool(callback: CallbackQuery, state: FSMContext) -> None:
    value = callback.data.split(":", 1)[1] == "yes"
    data = await state.get_data()
    await content_store.update_option(callback.message.chat.id, data["option_id"], multipliable=value, stage=True)
    await callback.message.edit_text("Обновлено ✅\n\nЧто изменить?", reply_markup=kb.option_field_keyboard())
    await state.set_state(AdminStates.option_edit_field_pick)
    await callback.answer()


@router.message(AdminStates.option_edit_value, F.text)
async def option_edit_value_text(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    field = data["field"]
    if field in ("price", "days"):
        value = _parse_number(message.text)
        if value is None:
            await flow.step_from_text(message, state, "Нужно число. Попробуйте ещё раз:", kb.cancel_keyboard())
            return
        await content_store.update_option(message.chat.id, data["option_id"], **{field: value}, stage=True)
    else:
        await content_store.update_option(message.chat.id, data["option_id"], **{field: message.text.strip()}, stage=True)
    # flow.step_from_text (P1-3, Batch 3) — success-переход в
    # option_edit_field_pick (cancel_to="options" сохраняется).
    await flow.step_from_text(message, state, "Обновлено ✅\n\nЧто изменить?", kb.option_field_keyboard())
    await state.set_state(AdminStates.option_edit_field_pick)


@router.callback_query(AdminStates.option_delete_pick, F.data.startswith("admindeloption:"))
async def option_delete_confirm(callback: CallbackQuery, state: FSMContext) -> None:
    option_id = callback.data.split(":", 1)[1]
    data = await state.get_data()
    option = next((o for o in await content_store.list_options(data["service_id"]) if o["id"] == option_id), None)
    await state.update_data(option_id=option_id)
    name = option["name"] if option else option_id
    await callback.message.edit_text(f"Удалить опцию «{name}»? Это необратимо.", reply_markup=kb.confirm_keyboard("admindeloptionconfirm"))
    await state.set_state(AdminStates.option_delete_confirm)
    await callback.answer()


@router.callback_query(AdminStates.option_delete_confirm, F.data.startswith("admindeloptionconfirm:"))
async def option_delete_do(callback: CallbackQuery, state: FSMContext) -> None:
    answer = callback.data.split(":", 1)[1]
    data = await state.get_data()
    if answer == "yes":
        await content_store.delete_option(callback.message.chat.id, data["option_id"], stage=True)
        text = "Опция удалена ✅"
    else:
        text = "Отменено."
    await callback.message.edit_text(f"{text}\n\nОпции этой услуги:", reply_markup=kb.options_menu_keyboard())
    await state.set_state(AdminStates.edit_service_field_pick)
    await callback.answer()


# ---- Категории портфолио ----

@router.callback_query(F.data == "admincataction:add")
async def cat_add_start(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.message.edit_text("Название новой категории:", reply_markup=kb.cancel_keyboard())
    await state.update_data(cancel_to="categories")
    await state.set_state(AdminStates.add_category_label)
    await callback.answer()


@router.message(AdminStates.add_category_label, F.text)
async def cat_add_label(message: Message, state: FSMContext) -> None:
    try:
        cat = await content_store.add_portfolio_type(message.chat.id, label=message.text)
    except ValueError as exc:
        await flow.step_from_text(message, state, escape(str(exc)), kb.cancel_keyboard())
        return
    await flow.step_from_text(message, state, f"Категория «{escape(cat['label'])}» добавлена ✅", kb.categories_menu_keyboard())
    await flow.finish_flow(state)


@router.callback_query(F.data == "admincataction:rename")
async def cat_rename_start(callback: CallbackQuery, state: FSMContext) -> None:
    types = await content_store.list_portfolio_types()
    await callback.message.edit_text("Какую категорию переименовать?", reply_markup=kb.category_manage_pick_keyboard(types, "adminrenamecat"))
    await state.update_data(cancel_to="categories")
    await state.set_state(AdminStates.rename_category_pick)
    await callback.answer()


@router.callback_query(F.data.startswith("admincategoryrename:"))
@router.callback_query(AdminStates.rename_category_pick, F.data.startswith("adminrenamecat:"))
async def cat_rename_picked(callback: CallbackQuery, state: FSMContext) -> None:
    type_id = callback.data.split(":", 1)[1]
    await state.update_data(type_id=type_id, cancel_to="categories")
    await callback.message.edit_text("Новое название категории:", reply_markup=kb.cancel_keyboard())
    await state.set_state(AdminStates.rename_category_value)
    await callback.answer()


@router.message(AdminStates.rename_category_value, F.text)
async def cat_rename_value(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    try:
        renamed = await content_store.rename_portfolio_type(message.chat.id, data["type_id"], message.text)
    except ValueError as exc:
        await flow.step_from_text(message, state, escape(str(exc)), kb.cancel_keyboard())
        return
    text = "Переименовано ✅" if renamed else "Категория уже удалена. Откройте актуальный список."
    await flow.step_from_text(message, state, text, kb.categories_menu_keyboard())
    await flow.finish_flow(state)


@router.callback_query(F.data == "admincataction:relservice")
async def cat_relservice_start(callback: CallbackQuery, state: FSMContext) -> None:
    """Дефолтная "похожая услуга" для новых кейсов в категории — раньше эта
    связь была захардкожена в TYPE_TO_SERVICE и не редактировалась вообще;
    теперь живёт в data/portfolio.json -> types[].related_service."""
    types = await content_store.list_portfolio_types()
    await callback.message.edit_text("Для какой категории задать похожую услугу?", reply_markup=kb.category_manage_pick_keyboard(types, "admincatrelpick"))
    await state.update_data(cancel_to="categories")
    await state.set_state(AdminStates.category_related_service_pick)
    await callback.answer()


@router.callback_query(F.data.startswith("admincategoryservice:"))
@router.callback_query(AdminStates.category_related_service_pick, F.data.startswith("admincatrelpick:"))
async def cat_relservice_picked(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AdminStates.category_related_service_pick)
    type_id = callback.data.split(":", 1)[1]
    await state.update_data(type_id=type_id, cancel_to="categories")
    services = await content_store.list_services(live=True)
    await callback.message.edit_text(
        "С какой услугой связать эту категорию (подставляется в новые кейсы этой категории)?",
        reply_markup=kb.related_service_pick_keyboard(services, "admincatrelservice"),
    )
    await callback.answer()


@router.callback_query(AdminStates.category_related_service_pick, F.data.startswith("admincatrelservice:"))
async def cat_relservice_set(callback: CallbackQuery, state: FSMContext) -> None:
    value = callback.data.split(":", 1)[1]
    data = await state.get_data()
    await content_store.update_portfolio_type_related_service(callback.message.chat.id, data["type_id"], None if value == "none" else value)
    # flow.step_from_callback (P1-3, Batch 4).
    await flow.reset_state_keep_nav(state)
    await flow.step_from_callback(callback, state, "Обновлено ✅", kb.categories_menu_keyboard())
    await callback.answer()


@router.callback_query(F.data == "admincataction:delete")
async def cat_delete_start(callback: CallbackQuery, state: FSMContext) -> None:
    types = await content_store.list_portfolio_types()
    await callback.message.edit_text("Какую категорию удалить?", reply_markup=kb.category_manage_pick_keyboard(types, "admindelcat"))
    await state.update_data(cancel_to="categories")
    await state.set_state(AdminStates.delete_category_pick)
    await callback.answer()


@router.callback_query(F.data.startswith("admincategorydelete:"))
@router.callback_query(AdminStates.delete_category_pick, F.data.startswith("admindelcat:"))
async def cat_delete_confirm(callback: CallbackQuery, state: FSMContext) -> None:
    type_id = callback.data.split(":", 1)[1]
    in_use = await content_store.count_cases_with_type(type_id)
    if in_use > 0:
        # reset_state_keep_nav ДО step_from_callback (P1-3, Batch 4) —
        # порядок важен: step_from_callback пишет anchor через
        # state.update_data (merge), а reset_state_keep_nav делает
        # state.set_data (полная замена) — если бы reset шёл после, он
        # стёр бы только что записанный anchor обратно.
        await flow.reset_state_keep_nav(state)
        await flow.step_from_callback(
            callback, state,
            f"Нельзя удалить — категория используется в {in_use} кейс(ах). "
            "Учитываются также кейсы в корзине и черновые правки. Перенесите кейсы в другую категорию или удалите их навсегда из корзины.",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Открыть корзину", callback_data="admincasesaction:trash")],
                [InlineKeyboardButton(text="К категориям", callback_data="adminmenu:categories")],
            ]),
        )
        await callback.answer()
        return
    await state.update_data(type_id=type_id, cancel_to="categories")
    await callback.message.edit_text("Удалить категорию? Это необратимо.", reply_markup=kb.confirm_keyboard("admindelcatconfirm"))
    await state.set_state(AdminStates.delete_category_confirm)
    await callback.answer()


@router.callback_query(AdminStates.delete_category_confirm, F.data.startswith("admindelcatconfirm:"))
async def cat_delete_do(callback: CallbackQuery, state: FSMContext) -> None:
    answer = callback.data.split(":", 1)[1]
    data = await state.get_data()
    if answer == "yes":
        deleted = await content_store.delete_portfolio_type(callback.message.chat.id, data["type_id"])
        text = "Категория удалена ✅" if deleted else "Категория уже удалена или используется кейсом. Обновите список категорий."
    else:
        text = "Отменено."
    # flow.step_from_callback (P1-3, Batch 4).
    await flow.reset_state_keep_nav(state)
    await flow.step_from_callback(callback, state, text, kb.categories_menu_keyboard())
    await callback.answer()


# ---- Заявки ----

@router.callback_query(F.data == "adminmenu:leads")
async def menu_leads(callback: CallbackQuery, state: FSMContext) -> None:
    # Дефолтный экран — активные заявки (см. content_store.ACTIVE_LEAD_STATUSES,
    # UX-аудит "Заявки как рабочая очередь"): DONE/CANCELLED не должны
    # заслонять то, что реально требует внимания. "Заявок вообще нет"
    # проверяем отдельно по ВСЕМ заявкам — иначе "0 активных, но есть
    # завершённые" ошибочно выглядело бы как пустая система и уводило бы
    # сразу в корень меню, а не в список с доступом к фильтру "Все".
    await flow.reset_state_keep_nav(state)
    all_leads = await content_store.list_leads("ALL")
    if not all_leads:
        await flow.step_from_callback(callback, state, "Заявок пока нет.", kb.admin_root_keyboard())
        await callback.answer()
        return
    leads = await content_store.list_leads("ACTIVE")
    await state.update_data(lead_filter="ACTIVE")
    text = f"Заявки — активные ({len(leads)}):" if leads else "Активных заявок нет."
    await flow.step_from_callback(callback, state, text, kb.leads_list_keyboard(leads, "ACTIVE"))
    await state.set_state(AdminStates.leads_list)
    await callback.answer()


@router.callback_query(AdminStates.leads_list, F.data == "adminleadaction:filter")
async def leads_filter_start(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.message.edit_text("Показать заявки:", reply_markup=kb.leads_filter_keyboard())
    await callback.answer()


@router.callback_query(AdminStates.leads_list, F.data.startswith("adminleadfilter:"))
async def leads_filter_apply(callback: CallbackQuery, state: FSMContext) -> None:
    status = callback.data.split(":", 1)[1]
    leads = await content_store.list_leads(status)
    await state.update_data(lead_filter=status)
    label = kb.LEAD_FILTER_LABELS[status]
    text = f"Заявки — {label} ({len(leads)}):" if leads else f"Заявок в статусе «{label}» нет."
    await callback.message.edit_text(text, reply_markup=kb.leads_list_keyboard(leads, status))
    await callback.answer()


@router.callback_query(AdminStates.leads_list, F.data.startswith("adminleadpick:"))
async def lead_open_detail(callback: CallbackQuery, state: FSMContext) -> None:
    lead_id = int(callback.data.split(":", 1)[1])
    lead = await content_store.get_lead(lead_id)
    if lead is None:
        await callback.answer("Заявка не найдена", show_alert=True)
        return
    if lead["status"] == "NEW":
        # Открытие карточки владельцем = "заявка просмотрена" — тот же
        # content_store.update_lead_status(), что и у кнопок статуса в
        # деталях, но БЕЗ уведомления клиента (его шлёт только
        # lead_change_status — явная смена статуса кликом, не сам факт
        # чтения) и без owner_message (см. UX-аудит "Заявки как рабочая
        # очередь"). Ровно один update; на любом другом статусе (включая
        # уже VIEWED) — ничего не меняем.
        await content_store.update_lead_status(callback.message.chat.id, lead_id, "VIEWED")
        lead = await content_store.get_lead(lead_id)
    await state.update_data(lead_id=lead_id)
    await callback.message.edit_text(lead_format.format_lead_admin_detail(lead), reply_markup=kb.lead_detail_keyboard(lead))
    await state.set_state(AdminStates.lead_detail)
    await callback.answer()


@router.callback_query(AdminStates.lead_detail, F.data.startswith("adminleadstatus:"))
async def lead_change_status(callback: CallbackQuery, state: FSMContext) -> None:
    status = callback.data.split(":", 1)[1]
    data = await state.get_data()
    # Старый статус — ДО update_lead_status, иначе "изменился ли статус
    # реально" неизвестно (сигнатуру update_lead_status не меняем, она
    # по-прежнему просто bool успех/неуспех — см. аудит).
    lead_before = await content_store.get_lead(data["lead_id"])
    old_status = lead_before["status"] if lead_before else None

    if old_status == status:
        # Повторный тап уже активного статуса (двойной клик/медленная сеть) —
        # карточка не изменится (тот же status, те же supplements/materials/
        # owner_messages), но update_lead_status всё равно обновил бы
        # updated_at, из-за чего edit_text() получил бы байт-в-байт то же
        # сообщение и ту же клавиатуру — Telegram отвечает необработанным
        # TelegramBadRequest("message is not modified") (E2E MVP audit,
        # Batch 4). Ничего не меняем и не перерисовываем.
        await callback.answer("Статус уже установлен")
        return

    await content_store.update_lead_status(callback.message.chat.id, data["lead_id"], status)
    lead = await content_store.get_lead(data["lead_id"])

    # P1-3, Batch 7: заявка могла быть удалена между открытием карточки и
    # кликом по статусу (другая сессия, устаревший callback) — раньше
    # format_lead_admin_detail(None)/lead_detail_keyboard(None) падали с
    # TypeError вместо graceful "не найдена" (воспроизведено до фикса).
    if lead is None:
        leads = await content_store.list_leads("ALL")
        await callback.message.edit_text(f"Заявка не найдена.\n\nЗаявки ({len(leads)}):", reply_markup=kb.leads_list_keyboard(leads, "ALL"))
        await state.set_state(AdminStates.leads_list)
        await callback.answer()
        return

    # Уведомление клиенту — только если статус реально поменялся (не
    # повторная установка того же значения) и есть куда слать. owner_messages[]
    # здесь не трогается вообще — это отдельный, независимый поток (только
    # явные текстовые ответы дизайнера через "Ответить через бота"), не
    # персистентный лог статус-уведомлений — сам lead["status"] уже
    # источник правды, Mini App покажет его корректно независимо от того,
    # дошло ли сейчас сообщение в Telegram.
    if (old_status != status and lead.get("telegram", {}).get("user_id")
            and not await access_control.is_blocked(
                lead["telegram"]["user_id"], lead["telegram"].get("username")
            )):
        try:
            await callback.bot.send_message(
                chat_id=lead["telegram"]["user_id"],
                text=lead_format.format_status_notification(lead.get("payload", {}).get("service_name"), status),
            )
        except Exception:
            logger.exception("Не удалось уведомить клиента о смене статуса заявки #%s", lead["id"])

    await callback.message.edit_text(lead_format.format_lead_admin_detail(lead), reply_markup=kb.lead_detail_keyboard(lead))
    await callback.answer("Статус обновлён")


@router.callback_query(AdminStates.lead_detail, F.data == "adminleadarchive:retry")
async def lead_archive_retry(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    lead = await content_store.get_lead(data["lead_id"])
    if lead is None:
        await callback.answer("Заявка не найдена", show_alert=True)
        return
    await callback.answer("Повторяем неудачные копирования")
    from bot.client_materials_archive import retry_archive_copies
    await retry_archive_copies(callback.bot, lead_id=lead["id"], manual=True)
    lead = await content_store.get_lead(lead["id"])
    await callback.message.edit_text(lead_format.format_lead_admin_detail(lead), reply_markup=kb.lead_detail_keyboard(lead))


@router.callback_query(AdminStates.lead_detail, F.data.startswith("adminleadhistory:"))
async def lead_history(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    lead = await content_store.get_lead(data["lead_id"])
    if lead is None:
        await callback.answer("Заявка не найдена", show_alert=True)
        return
    requested = callback.data.split(":", 1)[1]
    if requested == "back":
        await callback.message.edit_text(lead_format.format_lead_admin_detail(lead), reply_markup=kb.lead_detail_keyboard(lead))
    else:
        pages = lead_format.conversation_pages(lead)
        try:
            page = int(requested)
        except ValueError:
            await callback.answer("Страница недоступна", show_alert=True)
            return
        if not 0 <= page < len(pages):
            await callback.answer("Переписка пока пуста", show_alert=True)
            return
        await callback.message.edit_text(
            f"Переписка по заявке #{lead['id']} · {page + 1}/{len(pages)}\n\n{pages[page]}",
            parse_mode=None, reply_markup=kb.lead_history_keyboard(page, len(pages)),
        )
    await callback.answer()


@router.callback_query(AdminStates.lead_detail, F.data == "adminleadaction:reply")
async def lead_reply_start(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    lead = await content_store.get_lead(data["lead_id"])
    if lead is None or not lead.get("telegram", {}).get("user_id"):
        await callback.answer("Нет Telegram ID клиента — ответить через бота нельзя", show_alert=True)
        return
    if await access_control.is_blocked(lead["telegram"]["user_id"], lead["telegram"].get("username")):
        await callback.answer("Пользователь заблокирован; ответы отключены", show_alert=True)
        return
    await callback.message.edit_text("Текст сообщения клиенту:", reply_markup=kb.cancel_keyboard())
    # cancel_to="leads", не "root" (P1-3, Batch 7) — раньше "❌ Отмена"/
    # /cancel отсюда уводили на весь Админ-меню, теряя карточку заявки,
    # к которой уже был открыт диалог ответа (см. _resolve_cancel).
    await state.update_data(cancel_to="leads")
    await state.set_state(AdminStates.lead_reply_text)
    await callback.answer()


@router.message(AdminStates.lead_reply_text, F.text)
async def lead_reply_send(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    lead = await content_store.get_lead(data["lead_id"])
    if lead is None:
        # step_from_text, затем finish_flow, НЕ reset_state_keep_nav
        # (P1-3, Batch 4) — см. обоснование в cat_add_label.
        await flow.step_from_text(message, state, "Заявка не найдена.", kb.admin_root_keyboard())
        await flow.finish_flow(state)
        return
    text = message.text.strip()
    from bot.owner_replies import deliver_owner_reply, RESULT_TEXT
    status = await deliver_owner_reply(message, lead, text)
    result_text = RESULT_TEXT[status]
    lead = await content_store.get_lead(lead["id"]) or lead
    # flow.step_from_text (P1-3, Batch 3) — success-переход в lead_detail
    # (cancel_to="root" сохраняется). "Заявка не найдена" веткой выше НЕ
    # мигрирована сознательно — reset_state_keep_nav сразу после неё
    # переводит state в None, /cancel там уже недостижим (см. аудит).
    await flow.step_from_text(message, state, f"{result_text}\n\n{lead_format.format_lead_admin_detail(lead)}", kb.lead_detail_keyboard(lead))
    await state.set_state(AdminStates.lead_detail)


@router.callback_query(AdminStates.lead_detail, F.data == "adminleadaction:back")
async def lead_back_to_list(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    status = data.get("lead_filter", "ALL")
    leads = await content_store.list_leads(status)
    await callback.message.edit_text(f"Заявки ({len(leads)}):", reply_markup=kb.leads_list_keyboard(leads, status))
    await state.set_state(AdminStates.leads_list)
    await callback.answer()


@router.callback_query(AdminStates.lead_detail, F.data == "adminleadaction:materials")
async def lead_materials_open(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    lead = await content_store.get_lead(data["lead_id"])
    if lead is None:
        await callback.answer("Заявка не найдена", show_alert=True)
        return
    materials = lead_format.lead_material_items(lead)
    await callback.message.edit_text(
        f"Материалы заявки #{lead['id']} ({len(materials)}):", reply_markup=kb.lead_materials_keyboard(lead)
    )
    await state.set_state(AdminStates.lead_materials_list)
    await callback.answer()


# kind -> метод Bot для повторной отправки уже полученного файла по
# сохранённому file_id — Telegram отдаёт его заново на своей стороне, без
# скачивания на Render (см. content_store.record_lead_material). Имя kind
# совпадает с именем keyword-параметра каждого метода не случайно — это
# официальные имена параметров Bot API (photo/document/video/animation).
_MATERIAL_RESEND_METHODS = ("document", "photo", "video", "animation")


@router.callback_query(AdminStates.lead_materials_list, F.data.startswith("adminmaterialsend:"))
async def lead_material_resend(callback: CallbackQuery, state: FSMContext) -> None:
    index = int(callback.data.split(":", 1)[1])
    data = await state.get_data()
    lead = await content_store.get_lead(data["lead_id"])
    if lead is None:
        await callback.answer("Заявка не найдена", show_alert=True)
        return
    materials = lead_format.lead_material_items(lead)
    if not (0 <= index < len(materials)):
        await callback.answer("Материал не найден", show_alert=True)
        return
    material = materials[index]
    kind = material.get("kind")
    if kind not in _MATERIAL_RESEND_METHODS:
        await callback.answer("Неизвестный тип материала", show_alert=True)
        return
    sender = getattr(callback.bot, f"send_{kind}")
    try:
        await sender(chat_id=config.DESIGNER_CHAT_ID, **{kind: material.get("file_id")})
    except TelegramAPIError:
        # Не падаем, lead не трогаем — file_id мог устареть на стороне
        # Telegram (нет официальной гарантии вечного хранения, см. Stage A/B
        # аудит) или сам материал стать недоступен. Секреты/токен в лог не
        # попадают — logger.exception здесь не включает ни file_id, ни текст
        # исключения с деталями Bot API.
        logger.exception("Не удалось повторно отправить материал заявки #%s (индекс %s)", lead["id"], index)
        await callback.answer("Не удалось получить файл — возможно, он больше недоступен.", show_alert=True)
        return
    await callback.answer("Отправлено ✅")


@router.callback_query(AdminStates.lead_materials_list, F.data == "adminleadaction:materialsback")
async def lead_materials_back(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    lead = await content_store.get_lead(data["lead_id"])
    if lead is None:
        leads = await content_store.list_leads("ALL")
        await callback.message.edit_text(f"Заявка не найдена.\n\nЗаявки ({len(leads)}):", reply_markup=kb.leads_list_keyboard(leads, "ALL"))
        await state.set_state(AdminStates.leads_list)
        await callback.answer()
        return
    await callback.message.edit_text(lead_format.format_lead_admin_detail(lead), reply_markup=kb.lead_detail_keyboard(lead))
    await state.set_state(AdminStates.lead_detail)
    await callback.answer()


@router.callback_query(AdminStates.lead_detail, F.data == "adminleadaction:delete")
async def lead_delete_start(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    await callback.message.edit_text(
        "Удаление заявки\n\n«Только запись» удалит заявку, историю и ссылки на материалы из приложения. Тема и сообщения Telegram останутся.\n\n«Запись и тему» дополнительно удалит связанную тему текущей архивной группы со всеми её сообщениями. Копии в личном чате клиента и медиаархив портфолио не удаляются. Это необратимо.\n\nЗаявка со связанным проектом защищена от удаления.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Удалить только запись", callback_data="admindelleadconfirm:yes")],
            [InlineKeyboardButton(text="Удалить запись и тему", callback_data="admindelleadconfirm:with_topic")],
            [InlineKeyboardButton(text="Отмена", callback_data="admindelleadconfirm:no")],
        ])
    )
    await state.set_state(AdminStates.lead_delete_confirm)
    await callback.answer()


@router.callback_query(AdminStates.lead_delete_confirm, F.data.startswith("admindelleadconfirm:"))
async def lead_delete_do(callback: CallbackQuery, state: FSMContext) -> None:
    answer = callback.data.split(":", 1)[1]
    data = await state.get_data()
    status = data.get("lead_filter", "ALL")
    deleted = False
    if answer == "with_topic":
        try:
            deleted = await owner_maintenance.delete_lead_with_topic(callback.message.chat.id, data["lead_id"], callback.bot)
        except Exception:
            logger.exception("Lead/topic deletion incomplete")
            await callback.message.edit_text("Удаление не завершено. Заявка сохранена либо операция требует проверки. Проверьте права бота и доступность темы; при сетевом сбое тема могла уже удалиться. Можно повторить действие из карточки заявки.", reply_markup=kb.admin_root_keyboard())
            await callback.answer()
            return
    elif answer == "yes":
        deleted = await content_store.delete_lead(callback.message.chat.id, data["lead_id"])
    leads = await content_store.list_leads(status)
    if answer in {"yes", "with_topic"} and not deleted:
        text = f"Заявка привязана к проекту либо уже удалена. Финансовая история сохранена.\n\nЗаявки ({len(leads)}):"
    else:
        text = f"Заявка удалена. {'Связанная тема удалена или уже отсутствует.' if answer == 'with_topic' else 'Тема Telegram сохранена.'}\n\nЗаявки ({len(leads)}):" if deleted else f"Отменено.\n\nЗаявки ({len(leads)}):"
    await callback.message.edit_text(text, reply_markup=kb.leads_list_keyboard(leads, status))
    await state.set_state(AdminStates.leads_list)
    await callback.answer()


# ---- Бэкап (экспорт/восстановление data/*.json + фото через .zip) ----
# На бесплатном Render нет персистентного диска — без Upstash Redis
# единственный бесплатный способ пережить redeploy без стороннего сервиса:
# дизайнер сам выгружает .zip себе в Telegram (сохраняется у него как любой
# присланный файл) и загружает его обратно после деплоя через
# "Восстановить". Если же UPSTASH_REDIS_REST_URL/TOKEN заданы (см.
# content_store.is_redis_backed) — data/*.json и так переживают redeploy
# сами, и бэкап — просто дополнительная копия на случай сбоя, а не
# обязательный шаг после каждого деплоя (Product Readiness batch,
# 2026-08-22 — старая формулировка это не учитывала и могла подтолкнуть
# восстановить устаревший .zip поверх свежих данных в Redis).

def _backup_menu_text() -> str:
    if content_store.is_redis_backed():
        return (
            "Бэкап данных (заявки, проекты и оплаты, кейсы, «Обо мне», услуги, FAQ, фото) — "
            "данные хранятся в Redis и переживают деплой автоматически. "
            "Бэкап нужен как дополнительная копия на всякий случай, "
            "восстанавливать его после каждого деплоя не требуется:"
        )
    return (
        "Бэкап данных (заявки, проекты и оплаты, кейсы, «Обо мне», услуги, FAQ, фото) — "
        "переживает деплой, только если вы его восстановите после каждого обновления бота:"
    )


@router.callback_query(F.data == "adminmenu:backup")
async def menu_backup(callback: CallbackQuery, state: FSMContext) -> None:
    await flow.reset_state_keep_nav(state)
    await flow.step_from_callback(
        callback, state,
        _backup_menu_text(),
        kb.backup_menu_keyboard(),
    )
    await callback.answer()


@router.callback_query(F.data == "adminbackupaction:export")
async def backup_export(callback: CallbackQuery, state: FSMContext) -> None:
    try:
        zip_bytes = await content_store.export_backup_bytes()
    except content_store.BackupExportError as e:
        await callback.message.answer(
            f"❌ Резервная копия НЕ создана: отсутствуют данные — {', '.join(e.missing_filenames)}.\n\n"
            "Архив не выдан, чтобы неполный бэкап случайно не приняли за полноценный.\n\nБэкап:",
            reply_markup=kb.backup_menu_keyboard(),
        )
        await callback.answer()
        return
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H%M")
    filename = f"design-bot-backup-{stamp}.zip"
    if content_store.is_redis_backed():
        caption = (
            "Бэкап готов ✅ Telegram сохранит его у вас как обычный файл. "
            "Данные хранятся в Redis и деплой переживают сами — этот файл нужен "
            "только как дополнительная копия на случай непредвиденной потери данных."
        )
    else:
        caption = "Бэкап готов ✅ Telegram сохранит его у вас как обычный файл — этим же файлом восстанавливайте после деплоя."
    await callback.message.answer_document(
        BufferedInputFile(zip_bytes, filename=filename),
        caption=caption,
    )
    await flow.panel_after_attachment(callback, state, "Резервная копия отправлена. Что дальше?", kb.backup_menu_keyboard())
    await callback.answer()


@router.callback_query(F.data == "adminbackupaction:import")
async def backup_import_start(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.message.edit_text("Пришлите .zip файл бэкапа:", reply_markup=kb.cancel_keyboard())
    await state.update_data(cancel_to="backup")
    await state.set_state(AdminStates.backup_restore_wait_file)
    await callback.answer()


@router.message(AdminStates.backup_restore_wait_file, F.document)
async def backup_import_receive(message: Message, state: FSMContext) -> None:
    # P1-3, Batch 10: раньше загрузка файла НЕМЕДЛЕННО запускала restore —
    # единственное destructive-действие во всём admin.py без confirm-шага
    # (перезаписывает разом все 6 файлов данных бота содержимым архива, без
    # проверки "тот ли это файл"). Теперь только скачивает и сохраняет байты
    # в state.data (MemoryStorage — обычный dict в памяти процесса, без
    # сериализации, см. bot/main.py) — сам import_backup_bytes (со всей его
    # Phase 0-3 валидацией/rollback, не изменёнными) вызывается только из
    # backup_restore_do после явного "Да".
    file = await message.bot.get_file(message.document.file_id)
    file_bytes_io = await message.bot.download_file(file.file_path)
    await state.update_data(pending_backup_bytes=file_bytes_io.read())
    # flow.step_from_text (P1-3, Batch 2/3, тот же RULE 3 на этом шаге) —
    # без него /cancel с confirm-экрана удалял бы не тот message.
    await flow.step_from_text(
        message, state,
        "⚠️ Восстановление ЗАМЕНИТ текущие данные (заявки, кейсы, услуги, FAQ, «Обо мне», меню) "
        "содержимым этого файла. Если файл повреждён или не подходит — ничего не изменится. Продолжить?",
        kb.confirm_keyboard("adminbackuprestoreconfirm"),
    )
    await state.set_state(AdminStates.backup_restore_confirm)


@router.callback_query(AdminStates.backup_restore_confirm, F.data.startswith("adminbackuprestoreconfirm:"))
async def backup_restore_do(callback: CallbackQuery, state: FSMContext) -> None:
    answer = callback.data.split(":", 1)[1]
    if answer == "no":
        await callback.message.edit_text("Отменено. Бэкап:", reply_markup=kb.backup_menu_keyboard())
        await state.set_state(AdminStates.backup_menu)
        await callback.answer()
        return

    data = await state.get_data()
    zip_bytes = data.get("pending_backup_bytes")
    if zip_bytes is None:
        # Устаревший/повторный callback без реально сохранённого файла
        # (см. аудит "stale/concurrent operations") — не должно случиться
        # при нормальной навигации (backup_import_receive всегда пишет
        # ключ перед этим состоянием), но graceful fallback вместо KeyError.
        await callback.message.edit_text("Файл не найден — пришлите его заново.\n\nБэкап:", reply_markup=kb.backup_menu_keyboard())
        await state.set_state(AdminStates.backup_menu)
        await callback.answer()
        return

    try:
        result = await content_store.import_backup_bytes(callback.message.chat.id, zip_bytes)
    except zipfile.BadZipFile:
        # Единственная ветка, что возвращает в AdminStates.backup_restore_wait_file
        # (ждёт другой файл, настоящий retry) — остальные ниже ведут в
        # AdminStates.backup_menu, не retry.
        await callback.message.edit_text("Файл повреждён или не .zip — пришлите другой файл.", reply_markup=kb.cancel_keyboard())
        await state.set_state(AdminStates.backup_restore_wait_file)
        await callback.answer()
        return
    except content_store.BackupValidationError as e:
        found = ", ".join(e.found_filenames) if e.found_filenames else "—"
        await callback.message.edit_text(
            "❌ Восстановление ПОЛНОСТЬЮ отменено, ничего не изменено.\n\n"
            f"Файл: {e.filename}\nОшибка: {e.reason}\nНайдено в архиве: {found}",
            reply_markup=kb.backup_menu_keyboard(),
        )
        await state.set_state(AdminStates.backup_menu)
        await callback.answer()
        return
    except content_store.BackupSnapshotError as e:
        # P2-6: не удалось прочитать текущее значение файла перед записью
        # (Phase 1) — restore отменён ДО первой записи, Phase 2 не начался,
        # ничего не изменено. Не раскрываем токен/детали исходного
        # исключения клиенту — только имя файла и факт отмены (полная
        # причина уже залогирована через logger.exception внутри
        # content_store.import_backup_bytes).
        await callback.message.edit_text(
            "❌ Восстановление отменено: не удалось прочитать текущее значение "
            f"{e.filename!r} перед записью. Ничего не изменено — попробуйте ещё раз.",
            reply_markup=kb.backup_menu_keyboard(),
        )
        await state.set_state(AdminStates.backup_menu)
        await callback.answer()
        return
    except content_store.BackupRestoreFailedError as e:
        if e.rollback_failed:
            await callback.message.edit_text(
                f"🔴 КРИТИЧНО: восстановление прервано на файле {e.failed_filename}, "
                f"откат НЕ полностью удался для: {', '.join(e.rollback_failed)}.\n\n"
                "Требуется ручная проверка данных через /admin!",
                reply_markup=kb.backup_menu_keyboard(),
            )
        else:
            await callback.message.edit_text(
                f"⚠️ Восстановление отменено из-за ошибки записи ({e.failed_filename}). "
                "Исходное состояние данных восстановлено.",
                reply_markup=kb.backup_menu_keyboard(),
            )
        await state.set_state(AdminStates.backup_menu)
        await callback.answer()
        return

    lines: list[str] = []
    if result.restored_json:
        lines.append(f"Восстановлено файлов данных: {len(result.restored_json)} — {', '.join(result.restored_json)}")
    if result.missing_json:
        lines.append(f"Отсутствовали в бэкапе (не восстановлены, текущие данные не тронуты): {', '.join(result.missing_json)}")
    if result.restored_images:
        lines.append(f"Восстановлено изображений: {len(result.restored_images)}")
    if result.failed_images:
        lines.append(f"⚠️ Не удалось восстановить {len(result.failed_images)} изображений (данные уже восстановлены): {', '.join(result.failed_images)}")
    if not result.restored_json and not result.restored_images:
        lines.append("В архиве не нашлось знакомых файлов данных/фото — ничего не восстановлено.")
    await callback.message.edit_text("\n".join(lines) + "\n\nБэкап:", reply_markup=kb.backup_menu_keyboard())
    await state.set_state(AdminStates.backup_menu)
    await callback.answer()


@router.message(AdminStates.backup_restore_wait_file)
async def backup_import_wrong(message: Message, state: FSMContext) -> None:
    await flow.step_from_text(message, state, "Нужен .zip файл 📎.", kb.cancel_keyboard())


# ---- Фолбэк: сообщение не того типа/формата на любом шаге админки ----
# Держим самым последним хендлером файла — сработает, только если ни один
# более конкретный хендлер выше не подошёл (например, стикер вместо текста,
# голосовое вместо числа). Раньше такие сообщения проваливались сквозь все
# роутеры бота без единого ответа — админ не понимал, жив ли бот.

def _preview_url(case_id: str, *, edit_gallery: bool = False) -> str:
    parts = urlsplit(config.miniapp_url())
    query = dict(parse_qsl(parts.query))
    query["preview_case"] = case_id
    if edit_gallery:
        query["edit_gallery"] = "1"
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


async def _review_screen(callback: CallbackQuery, state: FSMContext, kind: str, *, refreshed: bool = False) -> None:
    actor = callback.message.chat.id
    data = await state.get_data()
    if kind == "case":
        case_id = data.get("case_id")
        working = await content_store.get_case_edit(actor, case_id) if case_id else None
        if not working:
            await callback.answer("Сначала выберите кейс для редактирования", show_alert=True); return
        live_case = next((c for c in await content_store.list_cases() if c["id"] == case_id), {})
        can_discard = "_editor" in live_case
        target = case_id
        text = "Проверка кейса: " + escape(working.get("title", "")) + "\n\nОткройте предпросмотр. Клиенты увидят изменения только после публикации."
        if refreshed:
            text = "Черновик изменился. Проверьте новую версию и подтвердите действие ещё раз.\n\n" + text
        back = "adminreviewback"
        extra = [[InlineKeyboardButton(text="👁 Предпросмотр и галерея", web_app=WebAppInfo(url=_preview_url(case_id)))],
            [InlineKeyboardButton(text="🔄 Обновить после правок в Mini App", callback_data="adminreview:case")],
        ]
    else:
        await content_store.begin_pricing_edit(actor)
        working = await content_store.get_pricing_edit(actor)
        target = "pricing"
        can_discard = True
        text = "Проверка черновика прайса\n\nВыберите услугу для контрольного расчёта. Применение обновит весь прайс; уже сохранённые заявки не изменятся."
        back = "adminmenu:pricing"
        extra = [[InlineKeyboardButton(text=service["name"][:60], callback_data=f"adminsample:{i}")] for i, service in enumerate(working["services"])]
    digest = content_store.editor_digest(working)
    await state.update_data(review_kind=kind, review_target=target, review_digest=digest)
    empty_pricing = kind == "pricing" and not working["services"]
    if empty_pricing:
        text = "В черновике нет услуг. Если применить пустой прайс, клиентам будут недоступны калькулятор и подробный бриф."
    apply_rows = []
    if kind == "case" or empty_pricing or data.get("sample_digest") == digest:
        label = "✅ Опубликовать кейс" if kind == "case" else (
            "Применить пустой прайс" if empty_pricing else "✅ Применить прайс"
        )
        apply_rows.append([InlineKeyboardButton(text=label, callback_data=f"adminapply:{digest[:16]}")])
    discard_rows = [[InlineKeyboardButton(text="Отменить черновые правки", callback_data=f"admindiscard:{digest[:16]}")]] if can_discard else []
    rows = extra + apply_rows + discard_rows + [
        [InlineKeyboardButton(text="◀️ Назад", callback_data=back)],
    ]
    await callback.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await callback.answer()


@router.callback_query(F.data == "adminreviewback")
async def review_back_to_case(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AdminStates.edit_case_field_pick)
    await callback.message.edit_text("Черновик кейса: что изменить?", reply_markup=kb.case_field_keyboard())
    await callback.answer()


@router.callback_query(F.data.startswith("adminreview:"))
async def review_start(callback: CallbackQuery, state: FSMContext) -> None:
    await _review_screen(callback, state, callback.data.split(":", 1)[1])


@router.callback_query(F.data.startswith("adminsample:"))
async def review_price_sample(callback: CallbackQuery, state: FSMContext) -> None:
    from bot.calculator import calculate
    saved = await state.get_data()
    pricing = await content_store.get_pricing_edit(callback.message.chat.id)
    buttons = []
    try:
        if content_store.editor_digest(pricing) != saved.get("review_digest"):
            raise ValueError("Прайс изменился. Откройте проверку заново.")
        content_store.validate_pricing(pricing)
        service = pricing["services"][int(callback.data.split(":", 1)[1])]
        selected = [{"id": o["id"], "qty": 1} for o in pricing["options"] if o["service_id"] == service["id"]]
        rows = []
        for label, options, urgent in [("Базовая услуга", [], False), ("Все опции по 1 шт.", selected, False), ("Все опции по 1 шт. + срочность", selected, True)]:
            result = calculate(pricing, service["id"], options, urgent, False)
            rows.append(f"{label}: {result.price_from:,.0f}–{result.price_to:,.0f} ₽; {result.term_from:g}–{result.term_to:g} дней")
        digest = content_store.editor_digest(pricing)
        await state.update_data(sample_digest=digest)
        buttons.append([InlineKeyboardButton(text="✅ Применить прайс", callback_data=f"adminapply:{digest[:16]}")])
        text = "Контрольный расчёт: " + escape(service["name"]) + "\n\n" + "\n\n".join(rows) + "\n\nЭто пример, заявка не создаётся."
    except (ValueError, IndexError, KeyError, OverflowError) as exc:
        text = escape(str(exc)) if isinstance(exc, ValueError) else "Не удалось проверить прайс. Проверьте значения и повторите."
    buttons.append([InlineKeyboardButton(text="◀️ К проверке прайса", callback_data="adminreview:pricing")])
    await callback.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    await callback.answer()


@router.callback_query(F.data.startswith("adminapply:"))
@router.callback_query(F.data.startswith("admindiscard:"))
async def review_finish(callback: CallbackQuery, state: FSMContext) -> None:
    saved = await state.get_data()
    expected = saved.get("review_digest", "")
    if not expected or callback.data.split(":", 1)[1] != expected[:16]:
        await callback.answer("Эта проверка устарела. Откройте предпросмотр заново.", show_alert=True); return
    publish = callback.data.startswith("adminapply:")
    try:
        if saved.get("review_kind") == "case":
            working = await content_store.get_case_edit(callback.message.chat.id, saved["review_target"])
            if working and content_store.editor_digest(working) != expected:
                await state.update_data(case_id=saved["review_target"])
                await _review_screen(callback, state, "case", refreshed=True)
                return
            ok = await content_store.finish_case_edit(callback.message.chat.id, saved["review_target"], expected, publish=publish)
            keyboard = kb.admin_cases_menu_keyboard()
        else:
            if publish and saved.get("sample_digest") != expected:
                pricing = await content_store.get_pricing_edit(callback.message.chat.id)
                if pricing["services"] or content_store.editor_digest(pricing) != expected:
                    raise ValueError("Сначала выполните контрольный расчёт.")
            ok = await content_store.finish_pricing_edit(callback.message.chat.id, expected, publish=publish)
            keyboard = kb.pricing_menu_keyboard()
        if not ok: raise ValueError("Черновик больше недоступен. Откройте редактор заново.")
    except ValueError as exc:
        await callback.answer(str(exc), show_alert=True); return
    await flow.reset_state_keep_nav(state)
    await flow.step_from_callback(callback, state, "Изменения опубликованы ✅" if publish else "Черновые правки отменены. Действующая версия сохранена.", keyboard)
    await callback.answer()


@router.callback_query(F.data == "adminclean:prepare")
async def clean_start_prepare(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer("Готовлю резервную копию…")
    backup, digest, counts = await owner_maintenance.prepare_clean_start(callback.message.chat.id)
    await callback.message.answer_document(
        BufferedInputFile(backup, filename="design-assistant-before-clean-start.zip"),
        caption="Копия данных перед очисткой. Файлы и сообщения Telegram целиком в неё не входят.",
    )
    await state.update_data(clean_start_digest=digest)
    summary = "\n".join(f"{name}: {count}" for name, count in counts.items())
    await flow.panel_after_attachment(callback, state,
        "Подготовлена очистка данных приложения\n\n" + summary +
        "\n\nТакже будут очищены профиль «Обо мне», черновики, история заявок и проектов. "
        "Калькулятор начнёт с пустого списка услуг и простого расчёта. "
        "Подключения, доступы и меню сохранятся.\n\n"
        "Темы, сообщения в Telegram и медиаархив НЕ удаляются. Это отдельное необратимое действие. "
        "Здесь очищается только приложение; восстановление возможно из выданного файла.\n\n"
        "Проверьте копию и подтвердите удаление перечисленных данных.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Очистить данные приложения", callback_data="adminclean:confirm:" + digest[:16])],
            [InlineKeyboardButton(text="Отмена", callback_data="adminmenu:settings")],
        ]),
    )


@router.callback_query(F.data.startswith("adminclean:confirm:"))
async def clean_start_confirm(callback: CallbackQuery, state: FSMContext) -> None:
    saved = await state.get_data()
    digest = saved.get("clean_start_digest", "")
    if not digest or callback.data.rsplit(":", 1)[-1] != digest[:16]:
        await callback.answer("Подготовьте очистку заново: подтверждение устарело.", show_alert=True)
        return
    await callback.answer("Очищаю данные приложения…")
    try:
        await owner_maintenance.clean_start(callback.message.chat.id, digest)
    except (ValueError, owner_maintenance.ResetFailedError) as exc:
        await callback.message.edit_text(str(exc), reply_markup=kb.admin_settings_keyboard())
        return
    await flow.reset_state_keep_nav(state)
    await flow.step_from_callback(callback, state,
        "Данные приложения очищены. Подключения и меню сохранены. Темы и файлы Telegram сохранены. "
        "Начните с «Услуги и цены → Добавить услугу», затем создайте категории и кейсы. Переоткройте Mini App.",
        kb.admin_root_keyboard())


@router.message(StateFilter(AdminStates))
async def admin_unexpected_input(message: Message) -> None:
    await message.answer(
        "Не поняла это сообщение 🙂 Нажмите кнопку в сообщении выше или пришлите нужный текст/число. "
        "Чтобы выйти — /cancel. Восстановить нижние кнопки — /menu."
    )
