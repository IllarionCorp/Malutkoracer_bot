from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
import unittest

from booking_bot.storage import BookingError, BookingStore
from tests.test_booking import BookingFixture


class SpectatorBookingTests(BookingFixture, unittest.TestCase):
    def spectate(self, window_id, number=0, *, user_id=20, key=None, plate=None):
        return self.service.spectate(
            window_id=window_id, user_id=user_id, full_name="Зритель", username="viewer",
            car_plate=plate or f"А{number:03d}ВС77", request_key=key or f"viewer-{number}",
        )

    def test_free_registration_uses_full_window_without_payment_link(self):
        window = self.store.add_window(starts_at=self.timestamp(10), ends_at=self.timestamp(20),
                                       hourly_price=100_000, admin_id=1, now=int(self.now.timestamp()))
        booking = self.spectate(window.id, plate="а 123 вс-77")
        self.assertEqual(booking.status, "active")
        self.assertEqual(booking.car_plate, "А123ВС77")
        self.assertEqual((booking.starts_at, booking.ends_at), (window.starts_at, window.ends_at))
        self.assertEqual(self.store.spectator_remaining(window.id), 9)
        self.assertEqual(self.store.remaining(window.starts_at, window.ends_at, window.capacity), 1)
        self.assertEqual(self.store.upcoming(int(self.now.timestamp())), [])
        self.store.initialize()
        reopened = BookingStore(self.settings.database_url)
        self.assertEqual(reopened.get_owned_spectator(booking.id, 20), booking)

    def test_ten_car_limit_is_total_per_window_and_independent_of_paid_capacity(self):
        window = self.window(capacity=1)
        for number in range(10):
            self.spectate(window.id, number, user_id=20 + number)
        with self.assertRaises(BookingError):
            self.spectate(window.id, 10)
        self.assertEqual(len(self.store.spectators(window.id)), 10)
        self.assertEqual(self.store.spectator_remaining(window.id), 0)
        paid = self.book(window.id, hours=10)
        self.assertEqual(paid.status, "active")
        self.assertEqual(self.store.remaining(window.starts_at, window.ends_at, 1), 0)
        other_window = self.window(start=20, end=23)
        self.spectate(other_window.id, 11)
        self.assertEqual(self.store.spectator_remaining(other_window.id), 9)

    def test_full_paid_window_still_accepts_spectators(self):
        window = self.window()
        self.book(window.id, hours=10, approved=False)
        self.assertEqual(self.store.remaining(window.starts_at, window.ends_at, 1), 0)
        self.assertTrue(self.service.spectator_available(window))
        self.assertEqual(self.spectate(window.id).status, "active")

    def test_concurrent_requests_cannot_exceed_ten(self):
        window = self.window()
        barrier = Barrier(12)

        def reserve(number):
            barrier.wait(timeout=20)
            try:
                return self.spectate(window.id, number, user_id=20 + number)
            except BookingError:
                return None

        with ThreadPoolExecutor(max_workers=12) as executor:
            bookings = list(executor.map(reserve, range(12)))
        self.assertEqual(sum(booking is not None for booking in bookings), 10)
        self.assertEqual(len(self.store.spectators(window.id)), 10)
        self.assertEqual(self.store.spectator_remaining(window.id), 0)

    def test_request_retry_is_idempotent_and_plate_cannot_take_second_place(self):
        window = self.window()
        booking = self.spectate(window.id, plate="а 123 вс-77")
        self.assertEqual(self.spectate(window.id, plate="А123ВС77"), booking)
        for user_id in (20, 999):
            with self.assertRaises(BookingError):
                self.spectate(window.id, user_id=user_id, key=f"duplicate-{user_id}", plate="А123ВС77")
        with self.assertRaises(BookingError):
            self.spectate(window.id, user_id=999, plate="А123ВС77")
        self.assertEqual(self.store.spectator_remaining(window.id), 9)

    def test_only_owner_can_cancel_and_cancellation_releases_place(self):
        window = self.window()
        booking = self.spectate(window.id)
        for number in range(1, 10):
            self.spectate(window.id, number)
        self.assertIsNone(self.store.get_owned_spectator(booking.id, 999))
        with self.assertRaises(BookingError):
            self.store.cancel_spectator(booking.id, 999, int(self.now.timestamp()))
        self.assertEqual(self.store.spectator_remaining(window.id), 0)
        cancelled = self.store.cancel_spectator(booking.id, 20, int(self.now.timestamp()))
        self.assertEqual(cancelled.status, "cancelled")
        self.assertEqual(self.store.spectator_remaining(window.id), 1)
        with self.assertRaises(BookingError):
            self.store.cancel_spectator(booking.id, 20, int(self.now.timestamp()))
        with self.assertRaises(BookingError):
            self.spectate(window.id)
        replacement = self.spectate(window.id, key="replacement")
        self.assertNotEqual(replacement.id, booking.id)
        self.assertEqual(self.store.spectator_remaining(window.id), 0)

    def test_closed_window_keeps_spectators_and_remains_in_public_schedule(self):
        window = self.window()
        booking = self.spectate(window.id)
        self.store.close_window(window.id)
        with self.assertRaises(BookingError):
            self.spectate(window.id, 1)
        self.assertEqual(self.store.spectators(window.id), [booking])
        self.assertEqual(self.store.windows(int(self.now.timestamp())), [])
        public = self.store.windows(int(self.now.timestamp()), include_closed=True)
        self.assertEqual([item.id for item in public], [window.id])
        self.store.cancel_spectator(booking.id, 20, int(self.now.timestamp()))
        self.assertEqual(self.store.windows(int(self.now.timestamp()), include_closed=True), [])

    def test_started_window_refuses_registration_and_cancellation(self):
        window = self.window()
        booking = self.spectate(window.id)
        self.now += timedelta(hours=1)
        self.assertFalse(self.service.spectator_available(window))
        with self.assertRaises(BookingError):
            self.spectate(window.id, 1)
        with self.assertRaises(BookingError):
            self.store.cancel_spectator(booking.id, 20, int(self.now.timestamp()))

    def test_lists_filter_owner_cancelled_and_finished_records_and_paginate(self):
        window = self.window()
        first = self.spectate(window.id)
        second = self.spectate(window.id, 1, user_id=21)
        third = self.spectate(window.id, 2)
        self.store.cancel_spectator(third.id, 20, int(self.now.timestamp()))
        now = int(self.now.timestamp())
        self.assertEqual(self.store.upcoming_spectators(now, user_id=20), [first])
        self.assertEqual(self.store.upcoming_spectators(now, limit=1, offset=1), [second])
        self.assertEqual(self.store.upcoming_spectators(window.ends_at), [])


if __name__ == "__main__":
    unittest.main()
