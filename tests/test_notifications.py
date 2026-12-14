import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

from telegram import Message, Update
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError
from telegram.ext import TypeHandler

from booking_bot.config import Settings
from booking_bot.handlers import TrackBot, build_application, post_init, post_stop
from booking_bot.notifications import WindowNotifier
from booking_bot.service import BookingService
from booking_bot.storage import Availability, BookingError, BookingStore, WindowNotification


class WindowNotificationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = datetime(2030, 5, 10, 9, tzinfo=ZoneInfo("Europe/Moscow"))
        self.settings = Settings(token="123456:offline_test_token", track_name="Трек", timezone=self.now.tzinfo,
                                 admin_ids=frozenset({1}), database_url="postgresql://localhost/offline")
        starts_at = int(self.now.replace(hour=10).timestamp())
        self.window = Availability(7, starts_at, starts_at + 10 * 3600, 200_000, "open", 6,
                                   1_200_000, "https://example.com/collection")
        self.notification = WindowNotification(12, 20, "opened", self.window)
        self.store = MagicMock(spec=BookingStore)
        self.notifier = WindowNotifier(self.settings, self.store)
        self.bot = SimpleNamespace(send_message=AsyncMock())
        self.handler = TrackBot(self.settings, BookingService(self.settings, self.store, clock=lambda: self.now))
        self.store.windows.return_value = [self.window]
        self.store.get_window.return_value = self.window
        self.store.add_window.return_value = self.window
        self.message = MagicMock(spec=Message)
        self.message.chat = SimpleNamespace(type="private")
        self.message.reply_text = AsyncMock()
        self.user = SimpleNamespace(id=1)
        self.query = SimpleNamespace(message=self.message, data="", answer=AsyncMock())
        self.update = SimpleNamespace(callback_query=self.query, effective_user=self.user)
        self.context = SimpleNamespace(user_data={}, bot=self.bot)

    async def click(self, data):
        self.query.data = data
        await self.handler.callback(self.update, self.context)

    def callbacks(self):
        keyboard = self.message.reply_text.call_args.kwargs["reply_markup"]
        return [button.callback_data for row in keyboard.inline_keyboard for button in row]

    async def test_admin_can_choose_window_to_announce_from_menu_and_windows(self):
        await self.click("admin:menu")
        self.assertIn("admin:announce_windows:0", self.callbacks())
        await self.click("admin:announce_windows:0")
        self.assertIn("admin:announce:7", self.callbacks())
        await self.click("admin:slots:0")
        self.assertIn("admin:announce:7", self.callbacks())

    async def test_manual_button_queues_announcement_instead_of_sending_in_callback(self):
        self.store.announce_window.return_value = 2
        await self.click("admin:announce:7")
        self.store.announce_window.assert_called_once_with(7, int(self.now.timestamp()))
        self.assertIn("Получателей: 2", self.message.reply_text.call_args.args[0])
        self.bot.send_message.assert_not_awaited()

    async def test_non_admin_cannot_select_or_send_announcement(self):
        self.user.id = 20
        for data in ("admin:announce_windows:0", "admin:announce:7"):
            await self.click(data)
            self.assertIn("администратору", self.message.reply_text.call_args.args[0])
        self.store.windows.assert_not_called()
        self.store.announce_window.assert_not_called()

    async def test_duplicate_and_empty_broadcast_have_clear_feedback(self):
        for count, text in ((None, "уже запущено"), (0, "Пока нет получателей")):
            with self.subTest(count=count):
                self.store.announce_window.return_value = count
                await self.click("admin:announce:7")
                self.assertIn(text, self.message.reply_text.call_args.args[0])
        self.bot.send_message.assert_not_awaited()

    async def test_closed_window_error_is_shown_without_sending(self):
        self.store.announce_window.side_effect = BookingError("Для оповещения выбери открытое окно.")
        await self.click("admin:announce:7")
        self.assertIn("открытое окно", self.message.reply_text.call_args.args[0])
        self.bot.send_message.assert_not_awaited()

    async def test_created_window_offers_manual_notification_button(self):
        flow = self.handler.new_flow(self.context, "admin_confirm", starts_at=self.window.starts_at,
                                     ends_at=self.window.ends_at, total_hourly_price=1_200_000,
                                     capacity=6, payment_url=self.window.payment_url)
        await self.click(f"admin:save:{flow['nonce']}")
        created_message = self.message.reply_text.call_args_list[0]
        keyboard = created_message.kwargs["reply_markup"]
        self.assertIn("admin:announce:7", [button.callback_data for row in keyboard.inline_keyboard for button in row])
        self.store.announce_window.assert_not_called()
        self.bot.send_message.assert_not_awaited()

    async def test_open_notice_contains_local_times_price_and_both_booking_choices(self):
        text, keyboard = self.notifier.message(self.notification)
        self.assertIn("Открыто новое окно записи!", text)
        self.assertIn("10.05.2030 10:00 — 10.05.2030 20:00", text)
        self.assertIn("Europe/Moscow", text)
        self.assertIn("2 000 ₽/ч", text)
        self.assertIn("Мест для участников: 6", text)
        self.assertIn("до 10 машин", text)
        self.assertNotIn(self.window.payment_url, text)
        callbacks = [button.callback_data for row in keyboard.inline_keyboard for button in row]
        self.assertIn("window:7", callbacks)
        self.assertIn("spectator_window:7", callbacks)
        self.assertIn("participants:7:0", callbacks)

    async def test_closed_notice_explains_existing_bookings_are_kept(self):
        text, keyboard = self.notifier.message(replace(self.notification, event="closed"))
        self.assertIn("Запись в окно закрыта администратором", text)
        self.assertIn("брони участников и записи зрителей сохраняются", text)
        callbacks = [button.callback_data for row in keyboard.inline_keyboard for button in row]
        self.assertEqual(callbacks, ["my:0", "spectator_my:0"])

    async def test_successful_delivery_acknowledges_only_sent_notice(self):
        delay = await self.notifier.deliver(self.bot, self.notification)
        self.assertGreater(delay, 0)
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(self.bot.send_message.call_args.args[0], 20)
        self.store.complete_window_notification.assert_called_once_with(12)

    async def test_blocked_bot_disables_recipient_without_stopping_dispatch(self):
        self.bot.send_message.side_effect = Forbidden("bot blocked")
        await self.notifier.deliver(self.bot, self.notification)
        self.store.disable_notifications.assert_called_once_with(20)
        self.store.complete_window_notification.assert_not_called()
        self.bot.send_message.side_effect = None
        await self.notifier.deliver(self.bot, replace(self.notification, id=13, user_id=21))
        self.assertEqual(self.bot.send_message.call_args.args[0], 21)
        self.store.complete_window_notification.assert_called_once_with(13)

    async def test_rate_limit_retains_notice_and_respects_both_retry_time_types(self):
        for use_timedelta in ("0", "1"):
            with self.subTest(use_timedelta=use_timedelta), patch.dict(os.environ, {"PTB_TIMEDELTA": use_timedelta}):
                self.bot.send_message.side_effect = RetryAfter(timedelta(seconds=7))
                delay = await self.notifier.deliver(self.bot, self.notification)
                self.assertGreaterEqual(delay, 7)
        self.store.complete_window_notification.assert_not_called()
        self.store.disable_notifications.assert_not_called()

    async def test_network_failure_keeps_notice_for_retry(self):
        self.bot.send_message.side_effect = NetworkError("offline")
        with self.assertLogs("booking_bot.notifications", level="WARNING"):
            delay = await self.notifier.deliver(self.bot, self.notification)
        self.assertGreaterEqual(delay, 1)
        self.store.complete_window_notification.assert_not_called()
        self.store.disable_notifications.assert_not_called()
        self.bot.send_message.side_effect = None
        await self.notifier.deliver(self.bot, self.notification)
        self.store.complete_window_notification.assert_called_once_with(12)

    async def test_permanent_request_error_does_not_leave_queue_stuck(self):
        for error in (BadRequest("chat not found"), TelegramError("permanent error")):
            with self.subTest(error=type(error).__name__):
                self.store.reset_mock()
                self.bot.send_message.side_effect = error
                with self.assertLogs("booking_bot.notifications", level="WARNING"):
                    await self.notifier.deliver(self.bot, self.notification)
                self.store.complete_window_notification.assert_called_once_with(12)

    async def test_cancellation_keeps_unfinished_notification(self):
        self.bot.send_message.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.notifier.deliver(self.bot, self.notification)
        self.store.complete_window_notification.assert_not_called()

    async def test_worker_recovers_after_database_failure(self):
        self.store.next_window_notification.side_effect = [RuntimeError("database unavailable"), self.notification]
        with patch("booking_bot.notifications.asyncio.sleep", new_callable=AsyncMock) as sleep:
            sleep.side_effect = [None, asyncio.CancelledError()]
            with self.assertLogs("booking_bot.notifications", level="WARNING"), self.assertRaises(asyncio.CancelledError):
                await self.notifier.run(self.bot)
        self.bot.send_message.assert_awaited_once()
        self.store.complete_window_notification.assert_called_once_with(12)

    async def test_start_creates_one_worker_and_stop_cancels_without_waiting_for_queue(self):
        self.store.next_window_notification.return_value = None
        self.notifier.start(self.bot)
        task = self.notifier.task
        try:
            self.notifier.start(self.bot)
            self.assertIs(self.notifier.task, task)
            await asyncio.sleep(0)
        finally:
            await self.notifier.stop()
        self.assertTrue(task.cancelled())
        self.assertIsNone(self.notifier.task)

    async def test_lifecycle_and_user_registration_handler_are_wired_to_application(self):
        application = build_application(self.settings, BookingService(self.settings, self.store))
        self.assertIsInstance(application.bot_data["window_notifier"], WindowNotifier)
        self.assertIs(application.post_init, post_init)
        self.assertIs(application.post_stop, post_stop)
        handler = application.handlers[-1][0]
        self.assertIsInstance(handler, TypeHandler)
        self.assertIs(handler.type, Update)
        notifier = MagicMock(spec=WindowNotifier)
        notifier.stop = AsyncMock()
        fake_application = SimpleNamespace(bot=SimpleNamespace(set_my_commands=AsyncMock()),
                                           bot_data={"window_notifier": notifier})
        await post_init(fake_application)
        notifier.start.assert_called_once_with(fake_application.bot)
        await post_stop(fake_application)
        notifier.stop.assert_awaited_once()

    async def test_remember_private_users_for_commands_messages_and_callbacks(self):
        service = BookingService(self.settings, self.store, clock=lambda: self.now)
        handler = TrackBot(self.settings, service)
        update = SimpleNamespace(effective_chat=SimpleNamespace(type="private"), effective_user=SimpleNamespace(id=20))
        await handler.remember_user(update, SimpleNamespace())
        self.store.remember_user.assert_called_once_with(20, int(self.now.timestamp()))
        self.store.reset_mock()
        for chat in (None, SimpleNamespace(type="group"), SimpleNamespace(type="channel")):
            update.effective_chat = chat
            await handler.remember_user(update, SimpleNamespace())
        self.store.remember_user.assert_not_called()


if __name__ == "__main__":
    unittest.main()
