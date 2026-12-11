from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

from telegram import Message

from booking_bot.config import Settings
from booking_bot.exports import roster_markdown
from booking_bot.handlers import TrackBot
from booking_bot.service import BookingService
from booking_bot.storage import Availability, Booking, BookingError, BookingStore, SpectatorBooking


class ExportFixture:
    def setUp(self):
        self.timezone = ZoneInfo("Europe/Moscow")
        self.now = datetime(2030, 5, 10, 9, tzinfo=self.timezone)
        self.starts_at = int(self.now.replace(hour=10).timestamp())
        self.window = Availability(1, self.starts_at, self.starts_at + 10 * 3600, 200_000, "open", 10)
        self.booking = Booking(7, 1, 20, "Имя участника", "driver_private", "А123ВС77", self.starts_at,
                               self.starts_at + 3 * 3600, 3, 200_000, 600_000, "active",
                               "https://example.com/private")
        self.spectator = SpectatorBooking(8, 1, 21, "Имя зрителя", "viewer_private", "В456АА77",
                                          self.window.starts_at, self.window.ends_at, "active")


class ExportFormatTests(ExportFixture, unittest.TestCase):
    def test_exact_columns_local_time_and_no_other_personal_or_payment_data(self):
        text = roster_markdown(self.window, [self.booking], [self.spectator], self.timezone)
        self.assertIn("| Госномер | Забронированное время |", text)
        self.assertIn("| А123ВС77 | 10.05.2030 10:00 — 10.05.2030 13:00 (3 ч) |", text)
        self.assertEqual(text.split("## Зрители\n", 1)[1], "\n| Госномер |\n| --- |\n| В456АА77 |\n")
        for value in ("Имя участника", "driver_private", "Имя зрителя", "viewer_private", "Telegram ID",
                      "200_000", "600_000", "₽", self.booking.payment_url):
            self.assertNotIn(value, text)
        self.assertIn("Europe/Moscow", text)

    def test_empty_groups_still_have_correct_headers(self):
        text = roster_markdown(self.window, [], [], self.timezone)
        self.assertIn("| Госномер | Забронированное время |\n| --- | --- |", text)
        self.assertIn("Нет подтверждённых броней.", text)
        self.assertIn("## Зрители\n\n| Госномер |\n| --- |", text)
        self.assertIn("Нет записей зрителей.", text)

    def test_end_date_is_explicit_for_booking_crossing_midnight(self):
        starts_at = int(self.now.replace(hour=23).timestamp())
        ends_at = starts_at + 2 * 3600
        booking = replace(self.booking, starts_at=starts_at, ends_at=ends_at, hours=2)
        window = replace(self.window, starts_at=starts_at, ends_at=ends_at)
        text = roster_markdown(window, [booking], [], self.timezone)
        self.assertIn("10.05.2030 23:00 — 11.05.2030 01:00 (2 ч)", text)

    def test_legacy_plate_cannot_add_columns_lines_or_html(self):
        booking = replace(self.booking, car_plate="А123|<b>\nВС77")
        text = roster_markdown(self.window, [booking], [], self.timezone)
        self.assertIn("А123\\|&lt;b&gt; ВС77", text)
        self.assertNotIn("<b>", text)


class ExportUiTests(ExportFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        settings = Settings(token="123456:offline_test_token", track_name="Трек", timezone=self.timezone,
                            admin_ids=frozenset({1}), database_url="postgresql://localhost/offline")
        self.store = MagicMock(spec=BookingStore)
        self.store.export_windows.return_value = [self.window]
        self.store.window_roster.return_value = (self.window, [self.booking], [self.spectator])
        self.handler = TrackBot(settings, BookingService(settings, self.store, clock=lambda: self.now))
        self.message = MagicMock(spec=Message)
        self.message.chat = SimpleNamespace(type="private")
        self.message.reply_text = AsyncMock()
        self.message.reply_document = AsyncMock()
        self.user = SimpleNamespace(id=1)
        self.query = SimpleNamespace(message=self.message, data="", answer=AsyncMock())
        self.update = SimpleNamespace(callback_query=self.query, effective_user=self.user)
        self.context = SimpleNamespace(user_data={})

    async def click(self, data):
        self.query.data = data
        await self.handler.callback(self.update, self.context)

    def callbacks(self):
        keyboard = self.message.reply_text.call_args.kwargs["reply_markup"]
        return [button.callback_data for row in keyboard.inline_keyboard for button in row]

    async def test_admin_can_select_window_and_receive_utf8_markdown_document(self):
        await self.click("admin:menu")
        self.assertIn("admin:export:0", self.callbacks())
        await self.click("admin:export:0")
        self.store.export_windows.assert_called_once_with(limit=6, offset=0)
        self.assertIn("admin:export_window:1", self.callbacks())
        await self.click("admin:export_window:1")
        self.store.window_roster.assert_called_once_with(1)
        self.message.reply_document.assert_awaited_once()
        document = self.message.reply_document.call_args.kwargs["document"]
        self.assertEqual(document.filename, "roster-2030-05-10-window-1.md")
        text = document.input_file_content.decode("utf-8")
        self.assertIn("А123ВС77", text)
        self.assertIn("В456АА77", text)
        self.assertNotIn("driver_private", text)

    async def test_non_admin_cannot_list_or_export_rosters(self):
        self.user.id = 20
        for data in ("admin:export:0", "admin:export_window:1"):
            await self.click(data)
            self.assertIn("администратору", self.message.reply_text.call_args.args[0])
        self.store.export_windows.assert_not_called()
        self.store.window_roster.assert_not_called()
        self.message.reply_document.assert_not_awaited()

    async def test_export_is_not_available_in_group_chat(self):
        self.message.chat.type = "group"
        await self.click("admin:export_window:1")
        self.store.window_roster.assert_not_called()
        self.message.reply_document.assert_not_awaited()
        self.query.answer.assert_awaited_once_with("Открой личный чат с ботом.", show_alert=True)

    async def test_window_list_paginates_and_supports_closed_windows(self):
        self.store.export_windows.return_value = [replace(self.window, id=number, status="closed")
                                                 for number in range(1, 7)]
        await self.click("admin:export:1")
        self.store.export_windows.assert_called_once_with(limit=6, offset=5)
        callbacks = self.callbacks()
        self.assertIn("admin:export:0", callbacks)
        self.assertIn("admin:export:2", callbacks)
        self.assertIn("admin:export_window:5", callbacks)
        self.assertNotIn("admin:export_window:6", callbacks)

    async def test_missing_window_returns_message_without_document(self):
        self.store.window_roster.side_effect = BookingError("Окно записи не найдено.")
        await self.click("admin:export_window:404")
        self.assertIn("не найдено", self.message.reply_text.call_args.args[0])
        self.message.reply_document.assert_not_awaited()

    async def test_empty_and_malformed_selection_do_not_send_document(self):
        self.store.export_windows.return_value = []
        await self.click("admin:export:0")
        self.assertEqual(self.callbacks(), ["admin:menu"])
        self.assertIn("пока нет", self.message.reply_text.call_args.args[0])
        for data in ("admin:export_window:bad", "admin:export_window"):
            await self.click(data)
        self.store.window_roster.assert_not_called()
        self.message.reply_document.assert_not_awaited()

    async def test_export_contains_every_booking_not_only_first_interface_page(self):
        bookings = [replace(self.booking, id=number, car_plate=f"А{number:03d}ВС77") for number in range(12)]
        self.store.window_roster.return_value = (self.window, bookings, [self.spectator])
        await self.click("admin:export_window:1")
        text = self.message.reply_document.call_args.kwargs["document"].input_file_content.decode("utf-8")
        for booking in bookings:
            self.assertIn(booking.car_plate, text)


if __name__ == "__main__":
    unittest.main()
