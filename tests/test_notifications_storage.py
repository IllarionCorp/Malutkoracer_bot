from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import unittest
from unittest.mock import patch

from booking_bot.storage import BookingStore
from tests.test_booking import BookingFixture


class WindowNotificationStorageTests(BookingFixture, unittest.TestCase):
    def remember(self, user_id):
        self.store.remember_user(user_id, int(self.now.timestamp()))

    def drain(self):
        notifications = []
        for _ in range(100):
            notification = self.store.next_window_notification()
            if notification is None:
                return notifications
            notifications.append((notification.user_id, notification.event, notification.window.id))
            self.store.complete_window_notification(notification.id)
        self.fail("Очередь не завершилась")

    def test_all_known_users_including_users_without_bookings_receive_open_and_close(self):
        self.remember(20)
        self.remember(20)
        self.remember(21)
        window = self.window()
        self.assertEqual(self.drain(), [(20, "opened", window.id), (21, "opened", window.id)])
        self.assertTrue(self.store.close_window(window.id))
        self.assertFalse(self.store.close_window(window.id))
        self.assertEqual(self.drain(), [(20, "closed", window.id), (21, "closed", window.id)])

    def test_user_registry_is_unique_persistent_and_reactivates_after_new_interaction(self):
        now = int(self.now.timestamp())
        self.store.remember_user(20, now)
        self.store.remember_user(20, now + 60)
        self.store.disable_notifications(20)
        reopened = BookingStore(self.settings.database_url)
        reopened.initialize()
        with reopened.connect() as connection:
            users = connection.execute("SELECT * FROM bot_users").fetchall()
        self.assertEqual(len(users), 1)
        self.assertEqual(users[0]["first_seen_at"], now)
        self.assertEqual(users[0]["last_seen_at"], now + 60)
        self.assertFalse(users[0]["can_notify"])
        reopened.remember_user(20, now + 120)
        window = self.window()
        self.assertEqual(self.drain(), [(20, "opened", window.id)])

    def test_blocked_recipient_is_removed_from_pending_and_future_broadcasts(self):
        self.remember(20)
        self.remember(21)
        window = self.window()
        self.store.disable_notifications(20)
        self.assertEqual(self.drain(), [(21, "opened", window.id)])
        self.store.close_window(window.id)
        self.assertEqual(self.drain(), [(21, "closed", window.id)])
        with self.store.connect() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) AS count FROM window_notifications").fetchone()["count"], 0)

    def test_pending_broadcasts_survive_reopening_store_in_event_order(self):
        self.remember(20)
        window = self.window()
        self.store.close_window(window.id)
        reopened = BookingStore(self.settings.database_url)
        reopened.initialize()
        notification = reopened.next_window_notification()
        self.assertEqual(notification.event, "opened")
        self.assertEqual(notification.user_id, 20)
        reopened.complete_window_notification(notification.id)
        notification = reopened.next_window_notification()
        self.assertEqual(notification.event, "closed")
        self.assertEqual(notification.user_id, 20)
        reopened.complete_window_notification(notification.id)
        self.assertIsNone(reopened.next_window_notification())

    def test_old_users_are_backfilled_without_broadcasting_historical_windows(self):
        window = self.window()
        self.book(window.id, user_id=20)
        self.service.spectate(window_id=window.id, user_id=21, full_name="Зритель", username=None,
                              car_plate="В456АА77", request_key="spectator")
        self.store.initialize()
        self.store.initialize()
        self.assertIsNone(self.store.next_window_notification())
        with self.store.connect() as connection:
            users = connection.execute("SELECT user_id FROM bot_users ORDER BY user_id").fetchall()
        self.assertEqual([row["user_id"] for row in users], [1, 20, 21])
        self.store.disable_notifications(20)
        self.store.initialize()
        self.store.close_window(window.id)
        self.assertEqual(self.drain(), [(1, "closed", window.id), (21, "closed", window.id)])

    def test_failed_creation_does_not_leave_window_or_partial_broadcast(self):
        self.remember(20)
        with patch.object(self.store, "_queue_window_notifications", side_effect=RuntimeError("queue unavailable")):
            with self.assertRaises(RuntimeError):
                self.window()
        self.assertEqual(self.store.windows(int(self.now.timestamp())), [])
        self.assertIsNone(self.store.next_window_notification())

    def test_failed_closing_rolls_back_window_state_and_broadcast(self):
        self.remember(20)
        window = self.window()
        self.drain()
        with patch.object(self.store, "_queue_window_notifications", side_effect=RuntimeError("queue unavailable")):
            with self.assertRaises(RuntimeError):
                self.store.close_window(window.id)
        self.assertEqual(self.store.get_window(window.id).status, "open")
        self.assertIsNone(self.store.next_window_notification())
        self.assertTrue(self.store.close_window(window.id))
        self.assertEqual(self.drain(), [(20, "closed", window.id)])

    def test_concurrent_close_creates_one_notification_per_user(self):
        self.remember(20)
        window = self.window()
        self.drain()
        barrier = Barrier(2)

        def close(_):
            barrier.wait(timeout=20)
            return self.store.close_window(window.id)

        with ThreadPoolExecutor(max_workers=2) as executor:
            changed = list(executor.map(close, range(2)))
        self.assertEqual(sum(changed), 1)
        self.assertEqual(self.drain(), [(20, "closed", window.id)])


if __name__ == "__main__":
    unittest.main()
