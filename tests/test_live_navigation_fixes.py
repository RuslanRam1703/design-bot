import unittest
from unittest.mock import patch, AsyncMock

from bot import flow, texts
from bot.handlers import faq, start
from test_regression import make_state, make_flow_message, make_callback, make_flow_message_factory


class LiveNavigationFixTests(unittest.IsolatedAsyncioTestCase):
    async def test_recover_menu_sends_single_welcome_without_editing_reply_keyboard(self):
        state=make_state(777)
        await state.update_data(**{flow._NAV_ANCHOR_MSG_KEY: 111, flow._NAV_ANCHOR_CHAT_KEY: 777})
        msg=make_flow_message_factory(chat_id=777, start_id=900)(text="/start")
        await start.recover_menu(msg,state)
        self.assertEqual([x.args[0] for x in msg.answer.await_args_list],
                         [texts.WELCOME,texts.CLIENT_HOME])
        msg.bot.edit_message_text.assert_not_awaited()
        msg.bot.delete_message.assert_any_await(chat_id=777,message_id=111)

    async def test_no_published_faq_has_real_question_button(self):
        state=make_state(777)
        msg=make_flow_message(chat_id=777,text="/faq")
        with patch.object(faq,"_runtime_data",AsyncMock(return_value={"menu":{"faq":True}})), \
             patch.object(faq,"_client_faq_items_live",AsyncMock(return_value=[])):
            await faq.cmd_faq(msg,state)
        self.assertEqual(msg.answer.await_args.args[0],texts.FAQ_EMPTY)
        button=msg.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
        self.assertEqual(button.callback_data,"intake:question")

    async def test_back_to_empty_faq_has_question_button(self):
        cb=make_callback("faq:back",chat_id=777)
        with patch.object(faq,"_client_faq_items_live",AsyncMock(return_value=[])):
            await faq.faq_back(cb)
        self.assertEqual(cb.message.edit_text.await_args.args[0],texts.FAQ_EMPTY)
        self.assertEqual(cb.message.edit_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data,"intake:question")
