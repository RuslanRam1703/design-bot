import re

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot import content_store, flow, texts
from bot.data import get_service, load_faq, load_pricing, load_ui_config
from bot.keyboards import (
    faq_back_keyboard,
    faq_list_keyboard,
    faq_price_answer_keyboard,
    faq_service_picker_keyboard,
)

router = Router(name="faq")


async def _runtime_data(filename: str, local_loader):
    # /admin writes Redis when configured; local development still reads files.
    if content_store.is_redis_backed():
        return await content_store.read_async(filename)
    return local_loader()


async def _client_faq_items_live() -> list[dict]:
    data = await _runtime_data("faq.json", load_faq)
    return [item for item in data["faq"] if not item.get("needs_review")]



def _client_faq_items() -> list[dict]:
    """Пункты needs_review — черновики, ответ которых буквально "уточняется
    у дизайнера" (см. data/faq.json). Дизайнеру они видны в /admin с
    пометкой ⚠️, но клиенту их показывать не нужно: вопрос, который сам
    отправляет "напишите дизайнеру напрямую", противоречит цели FAQ —
    ответить без переписки."""
    return [i for i in load_faq()["faq"] if not i.get("needs_review")]


async def _faq_screen():
    items = await _client_faq_items_live()
    if not items:
        return texts.FAQ_EMPTY, InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💬 Задать вопрос", callback_data="intake:question")],
        ])
    return texts.FAQ_INTRO, faq_list_keyboard(items)


async def _send_faq_list(message: Message, state: FSMContext) -> None:
    # P1-3, Batch 13: /admin -> Меню и навигация уже позволяет выключить
    # пункт "faq" в ui_config.json, но ни одна из двух точек входа сюда
    # (/faq, кнопка "❓ Частые вопросы") этот флаг не проверяла — выключение
    # было полностью без эффекта (см. аудит Batch 9/11). load_ui_config,
    # не content_store.get_ui_config — тот же синхронный локальный источник,
    # что load_faq/load_pricing уже используют в этом файле; заново
    # открытые faq:*/faqprice:* колбэки уже показанного клиенту сообщения
    # сознательно не ретроактивны (то же принятое поведение, что и у
    # needs_review-фильтра выше — устаревшее открытое сообщение продолжает
    # работать, пока клиент не уйдёт с него).
    if not (await _runtime_data("ui_config.json", load_ui_config))["menu"].get("faq", True):
        await flow.open_root(message, state, texts.FAQ_DISABLED, None)
        return
    # flow.open_root (не голый message.answer) — FAQ-список сам по себе
    # "корневой экран без FSM-состояния", в точности как /portfolio, /about,
    # /brief, /admin (см. open_root docstring). Раньше этот список никогда
    # не регистрировался как текущий anchor — "⌂ Главное меню"/"/start"
    # после FAQ физически не могли найти его, чтобы удалить (см. UX-аудит,
    # regression после 88acc40 — сам разрыв существовал с первого коммита,
    # просто не был так заметен без persistent-кнопки "вернуться в корень").
    # Внутри самого FAQ (faq_back/faq_answer/faq_price_answer ниже) сообщение
    # редактируется на месте (callback.message.edit_text) — тот же anchor,
    # тот же message_id, повторно регистрировать не нужно. reply-клавиатура
    # "освежается" автоматически внутри open_flow (см. bot/flow.py) —
    # отдельный вызов здесь больше не нужен (и раньше выполнялся уже ПОСЛЕ
    # удаления предыдущего anchor — источник отдельного regression, см. аудит).
    text, markup = await _faq_screen()
    await flow.open_root(message, state, text, markup)


@router.message(F.text == texts.MENU_FAQ)
async def show_faq_list(message: Message, state: FSMContext) -> None:
    await _send_faq_list(message, state)


@router.message(Command("faq"))
async def cmd_faq(message: Message, state: FSMContext) -> None:
    await _send_faq_list(message, state)


@router.callback_query(F.data == "faq:back")
async def faq_back(callback: CallbackQuery) -> None:
    text, markup = await _faq_screen()
    await callback.message.edit_text(text, reply_markup=markup)
    await callback.answer()


@router.callback_query(F.data.regexp(re.compile(r"^faq:(\d+)$")))
async def faq_answer(callback: CallbackQuery) -> None:
    item_id = int(callback.data.split(":", 1)[1])
    # needs_review исключены и здесь — не только из списка выше — на случай
    # устаревшей клавиатуры в старом сообщении, которое клиент мог не закрыть.
    item = next((i for i in await _client_faq_items_live() if i["id"] == item_id), None)
    if item is None:
        await callback.answer("Вопрос не найден", show_alert=True)
        return

    if item["type"] == "service_price":
        pricing = await _runtime_data("pricing.json", load_pricing)
        await callback.message.edit_text(texts.FAQ_PICK_SERVICE, reply_markup=faq_service_picker_keyboard(pricing["services"]))
    else:
        await callback.message.edit_text(item["answer"], reply_markup=faq_back_keyboard())
    await callback.answer()


@router.callback_query(F.data.regexp(re.compile(r"^faqprice:(.+)$")))
async def faq_price_answer(callback: CallbackQuery) -> None:
    service_id = callback.data.split(":", 1)[1]
    pricing = await _runtime_data("pricing.json", load_pricing)
    service = get_service(pricing, service_id)
    if service is None:
        await callback.answer("Услуга не найдена", show_alert=True)
        return

    faq_items = (await _runtime_data("faq.json", load_faq))["faq"]
    # next(..., None) — тот же graceful-паттерн, что и в faq_answer выше
    # (P1-3, Batch 12): шаблонный вопрос service_price мог быть удалён из
    # /admin -> FAQ между показом пикера услуг и нажатием клиента (TOCTOU) —
    # раньше next(...) без default падал с StopIteration.
    template_item = next((i for i in faq_items if i["type"] == "service_price"), None)
    if template_item is None:
        await callback.answer("Вопрос не найден", show_alert=True)
        return
    text = template_item["answer_template"].format(**service)
    await callback.message.edit_text(text, reply_markup=faq_price_answer_keyboard(template_item["id"]))
    await callback.answer()
