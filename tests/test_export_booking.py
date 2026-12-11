from datetime import timedelta
import unittest

from booking_bot.storage import BookingError
from tests.test_booking import BookingFixture


class ExportBookingTests(BookingFixture, unittest.TestCase):
    def test_roster_contains_only_confirmed_participants_and_active_spectators_of_selected_window(self):
        window = self.window(capacity=10)
        active = self.book(window.id, hours=3)
        self.book(window.id, user_id=21, key="unpaid", approved=False)
        pending = self.book(window.id, user_id=22, key="pending", approved=False)
        self.store.mark_paid(pending.id, 22, int(self.now.timestamp()))
        cancelled = self.book(window.id, user_id=23, key="cancelled")
        self.store.cancel(cancelled.id, 23, int(self.now.timestamp()))
        rejected = self.book(window.id, user_id=24, key="rejected", approved=False)
        self.store.review(rejected.id, 1, int(self.now.timestamp()), approve=False)
        spectator = self.service.spectate(window_id=window.id, user_id=25, full_name="Зритель", username=None,
                                          car_plate="В456АА77", request_key="spectator")
        cancelled_spectator = self.service.spectate(
            window_id=window.id, user_id=26, full_name="Отменённый зритель", username=None,
            car_plate="В457АА77", request_key="cancelled-spectator",
        )
        self.store.cancel_spectator(cancelled_spectator.id, 26, int(self.now.timestamp()))
        other_window = self.window(start=20, end=23)
        self.book(other_window.id, hour=20, user_id=27, key="other-window")
        self.service.spectate(window_id=other_window.id, user_id=28, full_name="Другой зритель", username=None,
                              car_plate="В458АА77", request_key="other-spectator")
        exported_window, participants, spectators = self.store.window_roster(window.id)
        self.assertEqual(exported_window, window)
        self.assertEqual(participants, [active])
        self.assertEqual(spectators, [spectator])
        self.store.close_window(window.id)
        self.now += timedelta(days=1)
        exported_window, participants, spectators = self.store.window_roster(window.id)
        self.assertEqual(exported_window.status, "closed")
        self.assertEqual(participants, [active])
        self.assertEqual(spectators, [spectator])
        self.assertIn(window.id, [item.id for item in self.store.export_windows()])

    def test_roster_is_not_limited_to_first_interface_page(self):
        window = self.window(capacity=20)
        bookings = [self.book(window.id, user_id=20 + index, key=f"booking-{index}") for index in range(12)]
        self.assertEqual(self.store.window_roster(window.id)[1], bookings)

    def test_windows_paginate_from_new_dates_and_empty_or_missing_window_is_handled(self):
        first = self.window(start=10, end=12)
        second = self.window(start=12, end=14)
        self.store.close_window(first.id)
        self.assertEqual(self.store.export_windows(limit=1), [second])
        self.assertEqual([item.id for item in self.store.export_windows(limit=1, offset=1)], [first.id])
        self.assertEqual(self.store.export_windows(limit=1, offset=2), [])
        self.assertEqual(self.store.window_roster(second.id), (second, [], []))
        with self.assertRaises(BookingError):
            self.store.window_roster(999_999)


if __name__ == "__main__":
    unittest.main()
