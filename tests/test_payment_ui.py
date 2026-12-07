from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

from telegram import Message
from telegram.error import Forbidden

from booking_bot.config import Settings
from booking_bot.handlers import TrackBot
from booking_bot.service import BookingService
from booking_bot.storage import Availability, Booking, BookingError, BookingStore


class PaymentUiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = datetime(2030, 5, 10, 9, tzinfo=ZoneInfo("Europe/Moscow"))
        self.starts_at = int(self.now.replace(hour=10).timestamp())
        settings = Settings(token="123456:offline_test_token", track_name="Трек", timezone=self.now.tzinfo,
                            admin_ids=frozenset({1}), database_url="postgresql://localhost/offline")
        self.store = MagicMock(spec=BookingStore)
        self.store.available.return_value = True
        self.store.remaining.return_value = 1
        self.service = BookingService(settings, self.store, clock=lambda: self.now)
        self.handler = TrackBot(settings, self.service)
        self.window = Availability(1, self.starts_at, self.starts_at + 10 * 3600, 200_000, "open", 6,
                                   1_200_000, "https://example.com/collection")
        self.booking = Booking(7, 1, 20, "Пилот", "driver", "А123ВС77", self.starts_at,
                               self.starts_at + 3 * 3600, 3, 200_000, 600_000, "pending_payment",
                               self.window.payment_url)
        self.store.get_window.return_value = self.window
        self.store.get_owned.return_value = self.booking
        self.store.get_booking.return_value = self.booking
        self.store.create.return_value = self.booking
        self.store.windows.return_value = [self.window]
        self.store.upcoming.return_value = [self.booking]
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

    async def test_complete_admin_window_flow_requires_collection_link(self):
        self.user.id = 1
        await self.click("admin:add")
        for value in ("10.05.2030", "10:00-20:00", "12000", "6"):
            await self.text(value)
        self.assertEqual(self.context.user_data["flow"]["stage"], "admin_payment_url")
        await self.text("javascript:bad")
        self.assertEqual(self.context.user_data["flow"]["stage"], "admin_payment_url")
        self.store.add_window.assert_not_called()
        await self.text(self.window.payment_url)
        self.assertIn("С человека: 2 000 ₽/ч", self.message.reply_text.call_args.args[0])
        self.assertIn(self.window.payment_url, self.message.reply_text.call_args.args[0])
        self.store.add_window.return_value = self.window
        nonce = self.context.user_data["flow"]["nonce"]
        await self.click(f"admin:save:{nonce}")
        self.assertEqual(self.store.add_window.call_args.kwargs["payment_url"], self.window.payment_url)
        self.assertEqual(self.store.add_window.call_args.kwargs["total_hourly_price"], 1_200_000)

    async def test_user_confirmation_creates_request_and_payment_buttons(self):
        await self.click(f"hours:1:{self.starts_at}:3")
        await self.text("а123вс77")
        nonce = self.context.user_data["flow"]["nonce"]
        await self.click(f"confirm:{nonce}")
        self.assertEqual(self.store.create.call_args.kwargs["expected_price"], 600_000)
        self.assertIn("Ожидает оплаты", self.message.reply_text.call_args.args[0])
        self.assertIn("Ссылка на сбор:\n" + self.window.payment_url, self.message.reply_text.call_args.args[0])
        keyboard = self.message.reply_text.call_args.kwargs["reply_markup"]
        self.assertTrue(any(button.url == self.window.payment_url for row in keyboard.inline_keyboard for button in row))
        self.assertTrue(any(button.callback_data == "paid:7" for row in keyboard.inline_keyboard for button in row))
        self.store.review.assert_not_called()

    async def test_old_window_requires_collection_link_before_booking(self):
        self.store.get_window.return_value = replace(self.window, payment_url="")
        await self.click("window:1")
        self.assertIn("ещё не добавил ссылку", self.message.reply_text.call_args.args[0])
        self.store.create.assert_not_called()

    async def test_payment_report_notifies_admin_once_with_review_actions(self):
        pending = replace(self.booking, status="pending_confirmation")
        self.store.mark_paid.side_effect = [(pending, True), (pending, False)]
        await self.click("paid:7")
        await self.click("paid:7")
        self.context.bot.send_message.assert_awaited_once()
        self.assertEqual(self.store.mark_paid.call_args.args[:2], (7, 20))
        keyboard = self.context.bot.send_message.call_args.kwargs["reply_markup"]
        self.assertTrue(any(button.callback_data == "admin:approve:7"
                            for row in keyboard.inline_keyboard for button in row))
        self.assertTrue(any(button.url == self.window.payment_url for row in keyboard.inline_keyboard for button in row))
        self.assertIn("Ожидай проверки", self.message.reply_text.call_args.args[0])
        self.assertIn("Ссылка на сбор:\n" + self.booking.payment_url, self.message.reply_text.call_args.args[0])
        self.store.review.assert_not_called()

    async def test_non_admin_cannot_review_or_change_link(self):
        for data in ("admin:approve:7", "admin:reject:7", "admin:payment:1"):
            await self.click(data)
            self.assertIn("администратору", self.message.reply_text.call_args.args[0])
        self.store.review.assert_not_called()
        self.store.set_payment_url.assert_not_called()

    async def test_payment_report_passes_owner_id_to_storage(self):
        self.store.mark_paid.side_effect = BookingError("Заявка не найдена")
        self.user.id = 999
        await self.click("paid:7")
        self.assertEqual(self.store.mark_paid.call_args.args[:2], (7, 999))
        self.context.bot.send_message.assert_not_awaited()

    async def test_admin_approval_notifies_owner_only_when_status_changes(self):
        self.user.id = 1
        approved = replace(self.booking, status="active")
        self.store.review.side_effect = [(approved, True), (approved, False)]
        await self.click("admin:approve:7")
        await self.click("admin:approve:7")
        self.assertTrue(self.store.review.call_args.kwargs["approve"])
        self.assertEqual(self.store.review.call_args.args[:2], (7, 1))
        self.context.bot.send_message.assert_awaited_once()
        self.assertEqual(self.context.bot.send_message.call_args.args[0], 20)
        self.assertIn("подтверждена администратором", self.context.bot.send_message.call_args.args[1])

    async def test_rejection_asks_for_confirmation_and_notifies_owner(self):
        self.user.id = 1
        await self.click("admin:rejectask:7")
        self.store.review.assert_not_called()
        self.store.review.return_value = (replace(self.booking, status="rejected"), True)
        await self.click("admin:reject:7")
        self.assertFalse(self.store.review.call_args.kwargs["approve"])
        self.assertEqual(self.context.bot.send_message.call_args.args[0], 20)
        self.assertIn("отклонил", self.context.bot.send_message.call_args.args[1])

    async def test_admin_can_change_window_link(self):
        self.user.id = 1
        self.store.set_payment_url.return_value = replace(self.window, payment_url="https://example.com/new")
        await self.click("admin:payment:1")
        await self.text("https://example.com/new")
        self.store.set_payment_url.assert_called_once_with(1, "https://example.com/new")

    async def test_pending_list_uses_storage_filter(self):
        self.user.id = 1
        await self.click("admin:pending:0")
        self.assertTrue(self.store.upcoming.call_args.kwargs["pending_only"])

    async def test_notification_failure_does_not_repeat_admin_decision(self):
        self.user.id = 1
        self.store.review.return_value = (replace(self.booking, status="active"), True)
        self.context.bot.send_message.side_effect = Forbidden("bot blocked")
        with self.assertLogs("booking_bot.handlers", level="WARNING"):
            await self.click("admin:approve:7")
        self.store.review.assert_called_once()


if __name__ == "__main__":
    unittest.main()
