import unittest

from booking_bot.pricing import per_car_hourly_price


class SharedHourlyPriceTests(unittest.TestCase):
    def test_total_is_split_between_maximum_cars(self):
        self.assertEqual(per_car_hourly_price(1_200_000, 6), 200_000)
        self.assertEqual(per_car_hourly_price(250_050, 1), 250_050)
        self.assertEqual(per_car_hourly_price(1_000_000, 1000), 1000)

    def test_fraction_of_a_kopeck_is_rounded_up(self):
        self.assertEqual(per_car_hourly_price(1_000_000, 3), 333_334)
        self.assertEqual(per_car_hourly_price(250_050, 4), 62_513)
        self.assertEqual(per_car_hourly_price(1, 1000), 1)

    def test_large_prices_do_not_lose_integer_precision(self):
        self.assertEqual(per_car_hourly_price(9_007_199_254_740_993, 2), 4_503_599_627_370_497)

    def test_invalid_totals_are_rejected(self):
        for value in (0, -1, 12.5, True, "12000", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                per_car_hourly_price(value, 3)

    def test_invalid_capacities_are_rejected(self):
        for value in (0, -1, 1001, 1.5, True, "3", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                per_car_hourly_price(1_200_000, value)


if __name__ == "__main__":
    unittest.main()
