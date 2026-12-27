import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from bot import access_control, config, content_store, flow
from bot.handlers import admin, webapp
from bot.states import AdminStates


class ChatScopeTests(unittest.IsolatedAsyncioTestCase):
    async def test_dm_and_explicit_archive_commands_only(self):
        middleware=access_control.ChatScopeMiddleware()
        with patch.object(config,"DESIGNER_CHAT_ID","777"),patch.object(config,"CLIENT_MATERIALS_CHANNEL","-100123"):
            scenarios=[
                (42,42,"private","a question",True),
                (777,777,"private","/admin",True),
                (42,-100123,"supergroup","client material",False),
                (777,-100123,"supergroup","/reply reply",True),
                (42,-100123,"supergroup","/reply reply",False),
                (777,-100124,"supergroup","/reply reply",False),
                (777,-100124,"supergroup","/archiveid",True),
                (777,-100123,"supergroup","general discussion",False),
                (42,-100124,"supergroup","/start",False),
            ]
            for user,chat,kind,text,allowed in scenarios:
                with self.subTest(user=user,chat=chat,text=text):
                    handler=AsyncMock()
                    event=NS(from_user=NS(id=user),chat=NS(id=chat,type=kind),text=text)
                    await middleware(handler,event,{})
                    self.assertEqual(handler.await_count,int(allowed))

    async def test_group_callback_blocked_and_private_callback_kept(self):
        middleware=access_control.ChatScopeMiddleware()
        for chatid,kind,allowed in [(-100123,"supergroup",False),(42,"private",True)]:
            handler=AsyncMock()
            event=NS(from_user=NS(id=42),message=NS(chat=NS(id=chatid,type=kind)))
            await middleware(handler,event,{})
            self.assertEqual(handler.await_count,int(allowed))


class MaterialRaceTests(unittest.IsolatedAsyncioTestCase):
    async def test_waiting_state_and_owner_rechecked_under_lock(self):
        leads=[{"id":7,"status":"NEW","telegram":{"user_id":42},"awaiting_tz_file":False},
               {"id":8,"status":"NEW","telegram":{"user_id":42},"awaiting_tz_file":True,"awaiting_tz_file_source":"new"}]
        with patch.object(content_store,"_read_leads",AsyncMock(return_value=leads)), \
             patch.object(content_store,"_write_leads",AsyncMock()) as write:
            self.assertFalse(await content_store.record_lead_material(7,"f","u","document","new",
                expected_user_id=42,source_message_id=123))
            self.assertFalse(await content_store.record_lead_material(8,"f","u","document","new",
                expected_user_id=99,source_message_id=123))
            write.assert_not_awaited()
            self.assertTrue(await content_store.record_lead_material(8,"f","u","document","new",
                expected_user_id=42,source_message_id=123))
            # A newer request appears before replay of the original update.
            leads[0]["awaiting_tz_file"]=True
            self.assertFalse(await content_store.record_lead_material(7,"f","u","document","new",
                expected_user_id=42,source_message_id=123))
            self.assertEqual((await content_store.find_recorded_material(42,123))["id"],8)
            self.assertIsNone(await content_store.find_recorded_material(99,123))
            self.assertTrue(leads[0]["awaiting_tz_file"])
            self.assertEqual(write.await_count,1)

    async def test_duplicate_delivery_does_not_consume_new_waiting_request(self):
        msg=NS(from_user=NS(id=42),message_id=123,answer=AsyncMock(),bot=AsyncMock(),forward=AsyncMock())
        with patch.object(content_store,"find_recorded_material",AsyncMock(return_value={"id":7})), \
             patch.object(content_store,"find_lead_awaiting_file",AsyncMock()) as find, \
             patch.object(webapp.client_materials_archive,"archive_lead_material",AsyncMock(return_value=True)) as archive:
            await webapp.handle_tz_file(msg)
            archive.assert_awaited_once_with(msg,7)
            find.assert_not_awaited()
            msg.forward.assert_not_awaited()


class UploadCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_cleans_only_pending_unreferenced_case_cover(self):
        state=AsyncMock()
        state.get_state.return_value=AdminStates.add_case_description.state
        state.get_data.return_value={"source_type":"upload","source_ref":"archive:@demo:1"}
        bot=NS(delete_message=AsyncMock())
        with patch.object(content_store,"editor_media_retained",AsyncMock(return_value=False)):
            await flow.discard_pending_case_upload(bot,state)
        bot.delete_message.assert_awaited_once_with(chat_id="@demo",message_id=1)
        bot.delete_message.reset_mock()
        with patch.object(content_store,"editor_media_retained",AsyncMock(return_value=True)):
            await flow.discard_pending_case_upload(bot,state)
        bot.delete_message.assert_not_awaited()

    async def test_failed_gallery_write_cleans_just_uploaded_image(self):
        msg=NS(chat=NS(id=777),photo=[NS(file_id="synthetic")],document=None,bot=AsyncMock())
        state=AsyncMock();state.get_data.return_value={"case_id":"synthetic"}
        with patch.object(admin,"_is_valid_image_upload",return_value=True), \
             patch.object(admin,"_gallery_image_from_upload",AsyncMock(return_value=("https://example.invalid/synthetic.jpg","archive:@demo:1"))), \
             patch.object(content_store,"add_case_image",AsyncMock(return_value=False)), \
             patch.object(admin.media_archive,"delete_archive_message",AsyncMock()) as cleanup, \
             patch.object(flow,"step_from_text",AsyncMock()) as reply:
            await admin.case_image_add_receive(msg,state)
            cleanup.assert_awaited_once_with(msg.bot,"archive:@demo:1")
            self.assertIn("не добавлено",reply.await_args.args[2].lower())


class ImageDocumentTests(unittest.IsolatedAsyncioTestCase):
    async def test_photo_file_id_does_not_download(self):
        msg=NS(photo=[NS(file_id="photo-id")],document=None,bot=AsyncMock())
        self.assertEqual(await admin._archive_image_input(msg),"photo-id")
        msg.bot.download.assert_not_awaited()

    async def test_png_document_reuploaded_as_inputfile(self):
        from aiogram.types import BufferedInputFile
        raw=b"\x89PNG\r\n\x1a\nsynthetic"
        async def download(file_id, *, destination, timeout):
            destination.write(raw)
        msg=NS(photo=[],document=NS(file_id="document-id",mime_type="image/png",file_size=len(raw)),bot=NS(download=AsyncMock(side_effect=download)))
        prepared=await admin._archive_image_input(msg)
        self.assertIsInstance(prepared,BufferedInputFile)
        self.assertEqual(prepared.data,raw)
        self.assertEqual(prepared.filename,"portfolio.png")

    async def test_size_bound_and_wrong_signature(self):
        msg=NS(photo=[],document=NS(file_id="bad",mime_type="image/png",file_size=10_000_001),bot=AsyncMock())
        with self.assertRaises(admin.ImageDocumentUploadError):
            await admin._archive_image_input(msg)
        msg.bot.download.assert_not_awaited()
        msg.document.file_size=8
        async def bad_download(file_id, *, destination, timeout):
            destination.write(b"not png")
        msg.bot.download.side_effect=bad_download
        with self.assertRaises(admin.ImageDocumentUploadError):
            await admin._archive_image_input(msg)

