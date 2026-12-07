from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
import unittest

from booking_bot.migration import migrate_sqlite
from booking_bot.storage import BookingError, BookingStore
from tests.test_booking import BookingFixture


class PaymentBookingTests(BookingFixture, unittest.TestCase):
    def test_reservation_becomes_public_only_after_admin_approval(self):
        window = self.window(capacity=2)
        booking = self.book(window.id, approved=False)
        self.assertEqual(booking.status, "pending_payment")
        self.assertEqual(booking.payment_url, window.payment_url)
        self.assertEqual(self.store.remaining(booking.starts_at, booking.ends_at, 2), 1)
        self.assertEqual(self.store.participants(window.starts_at, window.ends_at), [])
        reported, changed = self.store.mark_paid(booking.id, booking.user_id, int(self.now.timestamp()))
        self.assertTrue(changed)
        self.assertEqual(reported.status, "pending_confirmation")
        self.assertEqual(self.store.participants(window.starts_at, window.ends_at), [])
        approved, changed = self.store.review(booking.id, 1, int(self.now.timestamp()), approve=True)
        self.assertTrue(changed)
        self.assertEqual(approved.status, "active")
        self.assertEqual(approved.total_price, booking.total_price)
        self.assertEqual(len(self.store.participants(window.starts_at, window.ends_at)), 1)
        self.assertEqual(self.store.remaining(booking.starts_at, booking.ends_at, 2), 1)

    def test_pending_requests_cannot_exceed_capacity(self):
        window = self.window()
        self.book(window.id, approved=False)
        with self.assertRaises(BookingError):
            self.book(window.id, user_id=21, key="another", approved=False)

    def test_other_user_cannot_report_payment(self):
        booking = self.book(self.window().id, approved=False)
        with self.assertRaises(BookingError):
            self.store.mark_paid(booking.id, 999, int(self.now.timestamp()))
        self.assertEqual(self.store.get_booking(booking.id), booking)

    def test_payment_report_and_approval_are_idempotent(self):
        booking = self.book(self.window().id, approved=False)
        first, changed = self.store.mark_paid(booking.id, booking.user_id, int(self.now.timestamp()))
        self.assertTrue(changed)
        repeated, changed = self.store.mark_paid(booking.id, booking.user_id, int(self.now.timestamp()))
        self.assertFalse(changed)
        self.assertEqual(repeated, first)
        approved, changed = self.store.review(booking.id, 1, int(self.now.timestamp()), approve=True)
        self.assertTrue(changed)
        repeated, changed = self.store.review(booking.id, 2, int(self.now.timestamp()) + 1, approve=True)
        self.assertFalse(changed)
        self.assertEqual(repeated, approved)
        with self.store.connect() as connection:
            row = connection.execute("SELECT reviewed_by, reviewed_at FROM bookings WHERE id = %s", (booking.id,)).fetchone()
        self.assertEqual(row, {"reviewed_by": 1, "reviewed_at": int(self.now.timestamp())})

    def test_unreported_payment_cannot_be_approved(self):
        booking = self.book(self.window().id, approved=False)
        with self.assertRaises(BookingError):
            self.store.review(booking.id, 1, int(self.now.timestamp()), approve=True)
        self.assertEqual(self.store.get_booking(booking.id), booking)

    def test_rejection_releases_place_and_is_visible_to_owner(self):
        window = self.window()
        booking = self.book(window.id, approved=False)
        rejected, changed = self.store.review(booking.id, 1, int(self.now.timestamp()), approve=False)
        self.assertTrue(changed)
        self.assertEqual(rejected.status, "rejected")
        self.assertEqual(self.store.remaining(booking.starts_at, booking.ends_at, 1), 1)
        self.assertEqual(self.store.upcoming(int(self.now.timestamp())), [])
        self.assertEqual(self.store.upcoming(int(self.now.timestamp()), user_id=booking.user_id, include_rejected=True), [rejected])
        _, changed = self.store.review(booking.id, 1, int(self.now.timestamp()), approve=False)
        self.assertFalse(changed)
        with self.assertRaises(BookingError):
            self.store.mark_paid(booking.id, booking.user_id, int(self.now.timestamp()))

    def test_cancellation_of_paid_request_prevents_approval(self):
        booking = self.book(self.window().id, approved=False)
        self.store.mark_paid(booking.id, booking.user_id, int(self.now.timestamp()))
        self.store.cancel(booking.id, booking.user_id, int(self.now.timestamp()))
        with self.assertRaises(BookingError):
            self.store.review(booking.id, 1, int(self.now.timestamp()), approve=True)
        self.assertEqual(self.store.remaining(booking.starts_at, booking.ends_at, 1), 1)

    def test_ended_session_cannot_be_paid_or_approved(self):
        booking = self.book(self.window().id, approved=False)
        with self.assertRaises(BookingError):
            self.store.mark_paid(booking.id, booking.user_id, booking.ends_at)
        self.store.mark_paid(booking.id, booking.user_id, int(self.now.timestamp()))
        with self.assertRaises(BookingError):
            self.store.review(booking.id, 1, booking.ends_at, approve=True)

    def test_link_change_applies_only_to_new_requests(self):
        window = self.window(capacity=2)
        first = self.book(window.id, approved=False)
        self.store.set_payment_url(window.id, "https://example.com/new-collection")
        second = self.book(window.id, user_id=21, key="second", approved=False)
        self.assertEqual(first.payment_url, "https://example.com/collection")
        self.assertEqual(second.payment_url, "https://example.com/new-collection")
        self.assertEqual(self.store.get_booking(first.id).payment_url, first.payment_url)

    def test_window_without_payment_link_does_not_accept_new_requests(self):
        window = self.store.add_window(starts_at=self.timestamp(10), ends_at=self.timestamp(20),
                                       hourly_price=100_000, admin_id=1, now=int(self.now.timestamp()))
        with self.assertRaises(BookingError):
            self.book(window.id, approved=False)
        self.store.set_payment_url(window.id, "https://example.com/pay")
        self.assertEqual(self.book(window.id, approved=False).status, "pending_payment")

    def test_competing_admin_decisions_have_one_winner(self):
        booking = self.book(self.window().id, approved=False)
        self.store.mark_paid(booking.id, booking.user_id, int(self.now.timestamp()))
        barrier = Barrier(2)

        def attempt(approve):
            barrier.wait(timeout=5)
            try:
                return self.store.review(booking.id, 1 if approve else 2, int(self.now.timestamp()), approve=approve)
            except BookingError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, (True, False)))
        self.assertEqual(sum(result is not None and result[1] for result in results), 1)
        self.assertIn(self.store.get_booking(booking.id).status, {"active", "rejected"})

    def test_old_schema_upgrade_preserves_confirmed_bookings(self):
        window = self.window(capacity=2)
        booking = self.book(window.id)
        with self.store.connect() as connection:
            connection.execute("""
                ALTER TABLE bookings DROP CONSTRAINT bookings_payment_status_check;
                ALTER TABLE bookings ADD CONSTRAINT bookings_status_check CHECK (status IN ('active', 'cancelled'));
                ALTER TABLE bookings ALTER COLUMN status SET DEFAULT 'active';
                ALTER TABLE bookings DROP COLUMN payment_url;
                ALTER TABLE bookings DROP COLUMN reviewed_by;
                ALTER TABLE bookings DROP COLUMN reviewed_at;
                ALTER TABLE availability DROP COLUMN payment_url;
            """)
        self.store.initialize()
        self.store.initialize()
        self.assertEqual(self.store.get_booking(booking.id), replace(booking, payment_url=""))
        self.assertEqual(self.store.get_window(window.id).payment_url, "")
        self.store.set_payment_url(window.id, "https://example.com/pay")
        self.assertEqual(self.book(window.id, user_id=21, key="new", approved=False).status, "pending_payment")

    def test_pending_payment_survives_sqlite_import(self):
        window = self.window()
        booking = self.book(window.id, approved=False)
        path = self.export_sqlite()
        migrated = BookingStore(self.isolated_database_url())
        migrate_sqlite(migrated, path)
        self.assertEqual(migrated.get_booking(booking.id), booking)
        self.assertEqual(migrated.get_window(window.id), window)
        self.assertEqual(migrated.remaining(booking.starts_at, booking.ends_at, 1), 0)
        migrated.mark_paid(booking.id, booking.user_id, int(self.now.timestamp()))
        confirmed, _ = migrated.review(booking.id, 1, int(self.now.timestamp()), approve=True)
        self.assertEqual(confirmed.status, "active")


if __name__ == "__main__":
    unittest.main()
