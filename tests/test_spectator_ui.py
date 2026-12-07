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
from booking_bot.storage import Availability, BookingError, BookingStore, SpectatorBooking


class SpectatorUiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = datetime(2030, 5, 10, 9, tzinfo=ZoneInfo("Europe/Moscow"))
        self.starts_at = int(self.now.replace(hour=10).timestamp())
        settings = Settings(token="123456:offline_test_token", track_name="Трек", timezone=self.now.tzinfo,
                            admin_ids=frozenset({1}), database_url="postgresql://localhost/offline")
        self.store = MagicMock(spec=BookingStore)
        self.window = Availability(1, self.starts_at, self.starts_at + 10 * 3600, 200_000, "open", 6)
        self.booking = SpectatorBooking(7, 1, 20, "Зритель", "viewer", "А123ВС77", self.window.starts_at,
                                        self.window.ends_at, "active")
        self.store.get_window.return_value = self.window
        self.store.windows.return_value = [self.window]
        self.store.spectator_remaining.return_value = 10
        self.store.remaining.return_value = 0
        self.store.participants.return_value = []
        self.store.spectators.return_value = [self.booking]
        self.store.upcoming.return_value = []
        self.store.upcoming_spectators.return_value = [self.booking]
        self.store.create_spectator.return_value = self.booking
        self.store.get_owned_spectator.return_value = self.booking
        self.store.cancel_spectator.return_value = replace(self.booking, status="cancelled")
        self.service = BookingService(settings, self.store, clock=lambda: self.now)
        self.handler = TrackBot(settings, self.service)
        self.message = MagicMock(spec=Message)
        self.message.chat = SimpleNamespace(type="private")
        self.message.reply_text = AsyncMock()
        self.user = SimpleNamespace(id=20, full_name="Зритель", username="viewer")
        self.query = SimpleNamespace(message=self.message, data="", answer=AsyncMock())
        self.update = SimpleNamespace(message=self.message, callback_query=self.query, effective_user=self.user)
        self.context = SimpleNamespace(user_data={}, bot=SimpleNamespace(send_message=AsyncMock()))

    async def click(self, data):
        self.query.data = data
        await self.handler.callback(self.update, self.context)

    async def text(self, value):
        self.message.text = value
        await self.handler.text(self.update, self.context)

    def buttons(self):
        keyboard = self.message.reply_text.call_args.kwargs["reply_markup"]
        return [button for row in keyboard.inline_keyboard for button in row]

    async def test_booking_menu_and_command_offer_spectator_choice(self):
        keyboard = self.handler.main_keyboard(20)
        self.assertIn("book:start", [button.callback_data for row in keyboard.inline_keyboard for button in row])
        await self.click("book:start")
        self.assertIn("spectators:0", [button.callback_data for button in self.buttons()])
        await self.handler.book_command(self.update, self.context)
        self.assertIn("Зритель", [button.text for button in self.buttons()])

    async def test_dates_and_window_available_with_full_paid_capacity_and_no_payment_link(self):
        await self.click("spectators:0")
        self.assertIn("spectator_day:2030-05-10", [button.callback_data for button in self.buttons()])
        await self.click("spectator_day:2030-05-10")
        window_button = next(button for button in self.buttons() if button.callback_data == "spectator_window:1")
        self.assertIn("бесплатно", window_button.text)
        self.assertIn("10 из 10", window_button.text)
        self.assertNotIn("₽", window_button.text)
        self.store.remaining.assert_not_called()

    async def test_plate_registers_immediately_without_payment_or_hours(self):
        await self.click("spectator_window:1")
        nonce = self.context.user_data["flow"]["nonce"]
        self.assertEqual(self.context.user_data["flow"]["stage"], "spectator_plate")
        await self.text("а 123 вс-77")
        self.store.create_spectator.assert_called_once_with(
            window_id=1, user_id=20, full_name="Зритель", username="viewer", car_plate="А123ВС77",
            now=int(self.now.timestamp()), request_key=f"20:{nonce}",
        )
        self.assertNotIn("flow", self.context.user_data)
        self.assertIn("Ты записан зрителем!", self.message.reply_text.call_args.args[0])
        self.assertIn("оплата не требуется", self.message.reply_text.call_args.args[0])
        self.assertTrue(all(button.url is None for button in self.buttons()))
        self.store.create.assert_not_called()
        self.store.mark_paid.assert_not_called()
        self.store.review.assert_not_called()
        self.context.bot.send_message.assert_awaited_once()
        self.assertIn("А123ВС77", self.context.bot.send_message.call_args.args[1])
        self.assertNotIn("approve", str(self.context.bot.send_message.call_args.kwargs))

    async def test_invalid_plate_keeps_flow_and_does_not_reserve(self):
        await self.click("spectator_window:1")
        await self.text("???")
        self.store.create_spectator.assert_not_called()
        self.assertEqual(self.context.user_data["flow"]["stage"], "spectator_plate")
        self.context.bot.send_message.assert_not_awaited()

    async def test_full_closed_and_started_windows_cannot_start_registration(self):
        for window, remaining in ((self.window, 0), (replace(self.window, status="closed"), 10),
                                  (replace(self.window, starts_at=int(self.now.timestamp())), 10)):
            with self.subTest(window=window, remaining=remaining):
                self.store.get_window.return_value = window
                self.store.spectator_remaining.return_value = remaining
                await self.click("spectator_window:1")
                self.assertNotIn("flow", self.context.user_data)
        self.store.create_spectator.assert_not_called()

    async def test_window_filling_while_entering_plate_does_not_confirm(self):
        await self.click("spectator_window:1")
        self.store.create_spectator.side_effect = BookingError("Все 10 мест для машин зрителей в этом окне заняты.")
        await self.text("А123ВС77")
        self.assertIn("заняты", self.message.reply_text.call_args.args[0])
        self.context.bot.send_message.assert_not_awaited()

    async def test_my_list_scoped_to_owner_without_payment_actions(self):
        await self.click("my:0")
        self.assertIn("spectator_my:0", [button.callback_data for button in self.buttons()])
        await self.click("spectator_my:0")
        self.store.upcoming_spectators.assert_called_once_with(int(self.now.timestamp()), user_id=20, limit=6, offset=0)
        self.assertIn("spectator_cancelask:7", [button.callback_data for button in self.buttons()])
        self.assertTrue(all(button.url is None for button in self.buttons()))

    async def test_cancel_requires_confirmation_and_uses_owner_id(self):
        await self.click("spectator_cancelask:7")
        self.store.get_owned_spectator.assert_called_once_with(7, 20)
        self.store.cancel_spectator.assert_not_called()
        self.assertIn("spectator_cancel:7", [button.callback_data for button in self.buttons()])
        await self.click("spectator_cancel:7")
        self.store.cancel_spectator.assert_called_once_with(7, 20, int(self.now.timestamp()))
        self.assertIn("отменена", self.context.bot.send_message.call_args.args[1])

    async def test_other_user_cannot_view_cancel_confirmation(self):
        self.store.get_owned_spectator.return_value = None
        await self.click("spectator_cancelask:7")
        self.assertIn("не найдена", self.message.reply_text.call_args.args[0])
        self.store.cancel_spectator.assert_not_called()

    async def test_public_list_shows_spectators_without_private_fields(self):
        await self.click("participants:1:0")
        text = self.message.reply_text.call_args.args[0]
        self.assertIn("Зрители: 1 из 10", text)
        self.assertIn("@viewer", text)
        self.assertNotIn("А123ВС77", text)
        self.assertNotIn("Telegram ID", text)
        self.assertIn("spectator_window:1", [button.callback_data for button in self.buttons()])

    async def test_admin_list_has_plate_and_identity_and_is_restricted(self):
        await self.click("admin:spectators:0")
        self.store.upcoming_spectators.assert_not_called()
        self.user.id = 1
        await self.click("admin:menu")
        self.assertIn("admin:spectators:0", [button.callback_data for button in self.buttons()])
        await self.click("admin:spectators:0")
        self.store.upcoming_spectators.assert_called_once_with(int(self.now.timestamp()), user_id=None, limit=6, offset=0)
        self.assertIn("А123ВС77", self.message.reply_text.call_args.args[0])
        self.assertIn("Telegram ID: 20", self.message.reply_text.call_args.args[0])

    async def test_failed_notification_does_not_undo_spectator_registration(self):
        self.context.bot.send_message.side_effect = Forbidden("offline")
        await self.click("spectator_window:1")
        with self.assertLogs("booking_bot.handlers", level="WARNING"):
            await self.text("А123ВС77")
        self.assertNotIn("flow", self.context.user_data)
        self.store.create_spectator.assert_called_once()
        self.assertIn("Ты записан зрителем!", self.message.reply_text.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
