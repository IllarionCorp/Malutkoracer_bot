from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import unittest

from telegram import Message
from telegram.error import Forbidden

from booking_bot.handlers import TrackBot, build_application
from tests.test_booking import BookingFixture


class HandlerTests(BookingFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.handler = TrackBot(self.settings, self.service)
        self.message = MagicMock(spec=Message)
        self.message.chat = SimpleNamespace(type="private")
        self.message.reply_text = AsyncMock()
        self.user = SimpleNamespace(id=20, full_name="Пилот", username="driver")
        self.query = SimpleNamespace(message=self.message, data="", answer=AsyncMock())
        self.update = SimpleNamespace(message=self.message, callback_query=self.query, effective_user=self.user)
        self.context = SimpleNamespace(user_data={}, bot=SimpleNamespace(send_message=AsyncMock()))

    async def click(self, data):
        self.query.data = data
        await self.handler.callback(self.update, self.context)

    async def text(self, value):
        self.message.text = value
        await self.handler.text(self.update, self.context)

    async def prepare_confirmation(self):
        window = self.window()
        await self.click(f"hours:{window.id}:{self.timestamp(10)}:3")
        await self.text("а123вс77")
        return self.context.user_data["flow"]["nonce"]

    async def test_admin_creates_window_then_user_books_and_cancels(self):
        self.user.id = 1
        await self.click("admin:add")
        await self.text("10.05.2030")
        await self.text("10:00-20:00")
        await self.text("2500,50")
        await self.text("1")
        await self.text("https://example.com/collection")
        nonce = self.context.user_data["flow"]["nonce"]
        await self.click(f"admin:save:{nonce}")
        windows = self.store.windows(int(self.now.timestamp()))
        self.assertEqual(len(windows), 1)
        self.user.id = 20
        await self.click("book:0")
        await self.click("day:2030-05-10")
        await self.click(f"window:{windows[0].id}")
        await self.click(f"start:{windows[0].id}:{self.timestamp(10)}")
        await self.click(f"hours:{windows[0].id}:{self.timestamp(10)}:3")
        await self.text("а123вс77")
        self.assertIn("7 501,50 ₽", self.message.reply_text.call_args.args[0])
        nonce = self.context.user_data["flow"]["nonce"]
        await self.click(f"confirm:{nonce}")
        bookings = self.store.upcoming(int(self.now.timestamp()))
        self.assertEqual(len(bookings), 1)
        self.assertEqual(bookings[0].car_plate, "А123ВС77")
        self.assertEqual(bookings[0].status, "pending_payment")
        self.context.bot.send_message.assert_awaited_once()
        await self.click(f"paid:{bookings[0].id}")
        self.assertEqual(self.store.get_booking(bookings[0].id).status, "pending_confirmation")
        self.user.id = 1
        await self.click(f"admin:approve:{bookings[0].id}")
        self.assertEqual(self.store.get_booking(bookings[0].id).status, "active")
        self.assertEqual(self.context.bot.send_message.call_args.args[0], 20)
        self.user.id = 20
        await self.click(f"cancelask:{bookings[0].id}")
        await self.click(f"cancel:{bookings[0].id}")
        self.assertEqual(self.store.upcoming(int(self.now.timestamp())), [])

    async def test_forged_admin_button_is_denied(self):
        await self.click("admin:add")
        self.assertNotIn("flow", self.context.user_data)
        self.assertIn("администратору", self.message.reply_text.call_args.args[0])
        self.assertEqual(self.store.windows(int(self.now.timestamp())), [])

    async def test_regular_user_cannot_close_window(self):
        window = self.window()
        await self.click(f"admin:close:{window.id}")
        self.assertEqual(self.store.get_window(window.id).status, "open")

    async def test_stale_confirmation_does_not_create_booking(self):
        await self.prepare_confirmation()
        await self.click("confirm:wrong_nonce")
        self.assertEqual(self.store.upcoming(int(self.now.timestamp())), [])

    async def test_expired_confirmation_does_not_create_booking(self):
        nonce = await self.prepare_confirmation()
        self.now += timedelta(minutes=16)
        await self.click(f"confirm:{nonce}")
        self.assertEqual(self.store.upcoming(int(self.now.timestamp())), [])

    async def test_repeated_confirmation_does_not_duplicate_booking(self):
        nonce = await self.prepare_confirmation()
        await self.click(f"confirm:{nonce}")
        await self.click(f"confirm:{nonce}")
        self.assertEqual(len(self.store.upcoming(int(self.now.timestamp()))), 1)
        self.context.bot.send_message.assert_awaited_once()

    async def test_notification_failure_keeps_booking(self):
        nonce = await self.prepare_confirmation()
        self.context.bot.send_message.side_effect = Forbidden("bot blocked")
        with self.assertLogs("booking_bot.handlers", level="WARNING"):
            await self.click(f"confirm:{nonce}")
        self.assertEqual(len(self.store.upcoming(int(self.now.timestamp()))), 1)

    async def test_group_callback_is_rejected(self):
        self.user.id = 1
        self.message.chat.type = "supergroup"
        await self.click("admin:add")
        self.assertNotIn("flow", self.context.user_data)
        self.message.reply_text.assert_not_awaited()

    async def test_application_builds_without_network(self):
        application = build_application(self.settings, self.service)
        self.assertIsNotNone(application.updater)
        self.assertEqual(application.concurrent_updates, 1)
        # Создание клиента не обращается в Telegram; закрываем его ресурсы.
        await application.bot.shutdown()

    async def test_admin_can_set_capacity(self):
        self.user.id = 1
        await self.click("admin:add")
        await self.text("10.05.2030")
        await self.text("10:00-20:00")
        await self.text("2500")
        self.assertEqual(self.context.user_data["flow"]["stage"], "admin_capacity")
        await self.text("0")
        self.assertEqual(self.context.user_data["flow"]["stage"], "admin_capacity")
        await self.text("3")
        await self.text("https://example.com/collection")
        confirmation = self.message.reply_text.call_args.args[0]
        self.assertIn("Общая цена часа: 2 500 ₽", confirmation)
        self.assertIn("Максимум машин: 3", confirmation)
        self.assertIn("С человека: 833,34 ₽/ч", confirmation)
        self.assertIn("округлена вверх до копейки", confirmation)
        nonce = self.context.user_data["flow"]["nonce"]
        await self.click(f"admin:save:{nonce}")
        window = self.store.windows(int(self.now.timestamp()))[0]
        self.assertEqual(window.capacity, 3)
        self.assertEqual(window.total_hourly_price, 250_000)
        self.assertEqual(window.hourly_price, 83_334)

    async def test_admin_total_is_split_and_user_sees_own_booking_price(self):
        self.user.id = 1
        await self.click("admin:add")
        await self.text("10.05.2030")
        await self.text("10:00-20:00")
        self.assertIn("общую цену часа", self.message.reply_text.call_args.args[0])
        await self.text("12000")
        await self.text("6")
        await self.text("https://example.com/collection")
        self.assertIn("С человека: 2 000 ₽/ч", self.message.reply_text.call_args.args[0])
        nonce = self.context.user_data["flow"]["nonce"]
        await self.click(f"admin:save:{nonce}")
        window = self.store.windows(int(self.now.timestamp()))[0]

        self.user.id = 20
        await self.click(f"window:{window.id}")
        self.assertIn("2 000 ₽/ч с человека", self.message.reply_text.call_args.args[0])
        await self.click(f"hours:{window.id}:{self.timestamp(10)}:3")
        await self.text("а123вс77")
        self.assertIn("Итого: 6 000 ₽", self.message.reply_text.call_args.args[0])
        nonce = self.context.user_data["flow"]["nonce"]
        await self.click(f"confirm:{nonce}")
        booking = self.store.upcoming(int(self.now.timestamp()))[0]
        self.assertEqual(booking.hourly_price, 200_000)
        self.assertEqual(booking.total_price, 600_000)

    async def test_admin_can_add_link_to_existing_window(self):
        window = self.window()
        self.user.id = 1
        await self.click(f"admin:payment:{window.id}")
        await self.text("http://example.com/insecure")
        self.assertEqual(self.context.user_data["flow"]["stage"], "admin_window_payment")
        self.assertEqual(self.store.get_window(window.id).payment_url, window.payment_url)
        await self.text("https://example.com/other-collection")
        self.assertEqual(self.store.get_window(window.id).payment_url, "https://example.com/other-collection")

    async def test_creation_requires_valid_collection_link(self):
        self.user.id = 1
        await self.click("admin:add")
        await self.text("10.05.2030")
        await self.text("10:00-20:00")
        await self.text("12000")
        await self.text("6")
        self.assertEqual(self.context.user_data["flow"]["stage"], "admin_payment_url")
        await self.text("not a link")
        self.assertEqual(self.context.user_data["flow"]["stage"], "admin_payment_url")
        self.assertEqual(self.store.windows(int(self.now.timestamp())), [])
        await self.text("https://example.com/special-collection")
        nonce = self.context.user_data["flow"]["nonce"]
        await self.click(f"admin:save:{nonce}")
        self.assertEqual(self.store.windows(int(self.now.timestamp()))[0].payment_url,
                         "https://example.com/special-collection")

    async def test_payment_button_uses_reserved_collection_link(self):
        nonce = await self.prepare_confirmation()
        await self.click(f"confirm:{nonce}")
        booking = self.store.upcoming(int(self.now.timestamp()))[0]
        keyboard = self.message.reply_text.call_args.kwargs["reply_markup"]
        self.assertTrue(any(button.url == booking.payment_url for row in keyboard.inline_keyboard for button in row))
        self.assertIn("Ожидает оплаты", self.message.reply_text.call_args.args[0])
        await self.click(f"paid:{booking.id}")
        self.assertIn("Ожидай проверки", self.message.reply_text.call_args.args[0])
        admin_keyboard = self.context.bot.send_message.call_args.kwargs["reply_markup"]
        self.assertTrue(any(button.callback_data == f"admin:approve:{booking.id}"
                            for row in admin_keyboard.inline_keyboard for button in row))
        self.assertEqual(self.store.get_booking(booking.id).status, "pending_confirmation")

    async def test_repeated_paid_callback_notifies_admin_once(self):
        booking = self.book(self.window().id, approved=False)
        await self.click(f"paid:{booking.id}")
        await self.click(f"paid:{booking.id}")
        self.context.bot.send_message.assert_awaited_once()

    async def test_user_cannot_review_booking_or_change_collection_link(self):
        booking = self.book(self.window().id, approved=False)
        self.store.mark_paid(booking.id, booking.user_id, int(self.now.timestamp()))
        for action in (f"admin:approve:{booking.id}", f"admin:reject:{booking.id}",
                       f"admin:payment:{booking.window_id}"):
            with self.subTest(action=action):
                await self.click(action)
                self.assertIn("администратору", self.message.reply_text.call_args.args[0])
                self.assertEqual(self.store.get_booking(booking.id).status, "pending_confirmation")

    async def test_user_cannot_report_payment_for_another_person(self):
        booking = self.book(self.window().id, approved=False)
        self.user.id = 999
        await self.click(f"paid:{booking.id}")
        self.assertEqual(self.store.get_booking(booking.id).status, "pending_payment")
        self.context.bot.send_message.assert_not_awaited()

    async def test_admin_rejection_notifies_user_and_releases_capacity(self):
        booking = self.book(self.window().id, approved=False)
        self.user.id = 1
        await self.click(f"admin:rejectask:{booking.id}")
        self.assertEqual(self.store.get_booking(booking.id).status, "pending_payment")
        await self.click(f"admin:reject:{booking.id}")
        self.assertEqual(self.store.get_booking(booking.id).status, "rejected")
        self.assertEqual(self.context.bot.send_message.call_args.args[0], booking.user_id)
        self.assertEqual(self.store.remaining(booking.starts_at, booking.ends_at, 1), 1)
        self.user.id = booking.user_id
        await self.click("my:0")
        self.assertIn("Отклонена администратором", self.message.reply_text.call_args.args[0])

    async def test_user_notification_failure_does_not_undo_approval(self):
        booking = self.book(self.window().id, approved=False)
        self.store.mark_paid(booking.id, booking.user_id, int(self.now.timestamp()))
        self.user.id = 1
        self.context.bot.send_message.side_effect = Forbidden("bot blocked")
        with self.assertLogs("booking_bot.handlers", level="WARNING"):
            await self.click(f"admin:approve:{booking.id}")
        self.assertEqual(self.store.get_booking(booking.id).status, "active")

    async def test_public_view_shows_places_nickname_and_hours(self):
        window = self.window(end=14, capacity=3)
        self.book(window.id, hours=3, username="racer")
        await self.click(f"participants:{window.id}:0")
        text = self.message.reply_text.call_args.args[0]
        self.assertIn("осталось 2 из 3", text)
        self.assertIn("@racer — 3 ч", text)
        self.assertNotIn("А123ВС77", text)
        self.assertNotIn("Telegram ID", text)
        self.assertNotIn("7 501,50 ₽", text)
        self.assertNotIn("Пилот", text)

    async def test_public_view_uses_name_when_username_is_missing(self):
        window = self.window()
        self.book(window.id, username=None, full_name="Иван Петров")
        await self.click(f"participants:{window.id}:0")
        self.assertIn("Иван Петров (без username) — 1 ч", self.message.reply_text.call_args.args[0])

    async def test_full_window_stays_visible_in_public_schedule(self):
        window = self.window(end=11)
        self.book(window.id)
        await self.click("schedule:0")
        keyboard = self.message.reply_text.call_args.kwargs["reply_markup"]
        self.assertTrue(any(button.callback_data == "schedule_day:2030-05-10"
                            for row in keyboard.inline_keyboard for button in row))
        await self.click("schedule_day:2030-05-10")
        keyboard = self.message.reply_text.call_args.kwargs["reply_markup"]
        self.assertTrue(any(button.callback_data == f"participants:{window.id}:0"
                            for row in keyboard.inline_keyboard for button in row))
        await self.click(f"participants:{window.id}:0")
        self.assertIn("осталось 0 из 1", self.message.reply_text.call_args.args[0])

    async def test_participant_pages_and_refresh(self):
        window = self.window(capacity=6)
        for index in range(6):
            self.book(window.id, key=str(index), user_id=30 + index, username=f"racer{index}")
        await self.click(f"participants:{window.id}:0")
        text = self.message.reply_text.call_args.args[0]
        self.assertIn("@racer4", text)
        self.assertNotIn("@racer5", text)
        keyboard = self.message.reply_text.call_args.kwargs["reply_markup"]
        self.assertTrue(any(button.callback_data == f"participants:{window.id}:1"
                            for row in keyboard.inline_keyboard for button in row))
        await self.click(f"participants:{window.id}:1")
        self.assertIn("@racer5", self.message.reply_text.call_args.args[0])
        self.assertNotIn("@racer0", self.message.reply_text.call_args.args[0])

    async def test_public_refresh_reflects_cancellation(self):
        window = self.window(end=11, capacity=2)
        booking = self.book(window.id, username="racer")
        await self.click(f"participants:{window.id}:0")
        self.assertIn("осталось 1 из 2", self.message.reply_text.call_args.args[0])
        self.store.cancel(booking.id, booking.user_id, int(self.now.timestamp()))
        await self.click(f"participants:{window.id}:0")
        self.assertIn("осталось 2 из 2", self.message.reply_text.call_args.args[0])
        self.assertNotIn("@racer", self.message.reply_text.call_args.args[0])

    async def test_closed_window_lists_participants_without_accepting_bookings(self):
        window = self.window(end=11, capacity=2)
        self.book(window.id, username="racer")
        self.store.close_window(window.id)
        await self.click("schedule:0")
        keyboard = self.message.reply_text.call_args.kwargs["reply_markup"]
        self.assertTrue(any(button.callback_data == "schedule_day:2030-05-10"
                            for row in keyboard.inline_keyboard for button in row))
        await self.click(f"participants:{window.id}:0")
        text = self.message.reply_text.call_args.args[0]
        self.assertIn("Запись закрыта", text)
        self.assertIn("@racer", text)
        keyboard = self.message.reply_text.call_args.kwargs["reply_markup"]
        self.assertFalse(any(button.callback_data == f"window:{window.id}"
                             for row in keyboard.inline_keyboard for button in row))

    async def test_duration_displays_remaining_for_whole_booking(self):
        window = self.window(end=14, capacity=3)
        self.book(window.id, hour=11, hours=2)
        self.book(window.id, hour=12, hours=1, user_id=21, key="second")
        await self.click(f"start:{window.id}:{self.timestamp(10)}")
        keyboard = self.message.reply_text.call_args.kwargs["reply_markup"]
        labels = {button.callback_data: button.text for row in keyboard.inline_keyboard for button in row}
        self.assertIn("мест: 3", labels[f"hours:{window.id}:{self.timestamp(10)}:1"])
        self.assertIn("мест: 1", labels[f"hours:{window.id}:{self.timestamp(10)}:3"])


if __name__ == "__main__":
    unittest.main()

