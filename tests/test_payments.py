import unittest

from booking_bot.payments import normalize_payment_url


class PaymentUrlTests(unittest.TestCase):
    def test_collection_links_from_different_providers(self):
        for url in ("https://example.com/collection/123", "https://pay.example.org/?campaign=1&amount=2000",
                    "https://t.me/example", "https://example.com:8443/pay"):
            with self.subTest(url=url):
                self.assertEqual(normalize_payment_url(" " + url + " "), url)

    def test_unsafe_or_malformed_links_are_rejected(self):
        for url in ("", "http://example.com/pay", "javascript:alert(1)", "tg://pay", "https:///pay",
                    "https://user:password@example.com/pay", "https://user@example.com/pay",
                    "https://example.com:invalid/pay", "https://example.com:0/pay", "https://[broken/pay",
                    "https://example.com/pay\nnext", "https://example.com/\x00pay", "https://example.com/a b",
                    "https://example.com/" + "x" * 2048, None):
            with self.subTest(url=url), self.assertRaises(ValueError):
                normalize_payment_url(url)


if __name__ == "__main__":
    unittest.main()
