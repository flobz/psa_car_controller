import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

from pytz import UTC

from psa_car_controller.psacc.application.ecomix import Ecomix


def eco2mix_answer(*days):
    # the value of each quarter of an hour is its number, +100 for each day
    xml = "<liste>"
    for number, (date, nb_values) in enumerate(days):
        values = "".join(f"<valeur periode='{i}'>{number * 100 + i}</valeur>" for i in range(nb_values))
        xml += f"<mixtr date='{date}'><type v='Taux de Co2'>{values}</type></mixtr>"
    return MagicMock(text=xml + "</liste>")


class TestEcomixFrance(unittest.TestCase):
    def get_co2(self, start, end, *days):
        with patch("psa_car_controller.psacc.application.ecomix.requests.get",
                   return_value=eco2mix_answer(*days)) as get:
            res = Ecomix.get_data_france(start.replace(tzinfo=UTC), end.replace(tzinfo=UTC))
        self.url = get.call_args[0][0]
        return res

    def test_french_time(self):
        # 10:35 to 11:20 in France: quarters 42 to 45
        self.assertEqual(43.5, self.get_co2(datetime(2026, 12, 15, 9, 35), datetime(2026, 12, 15, 10, 20),
                                            ("2026-12-15", 96)))
        # one hour more in summer
        self.assertEqual(47.5, self.get_co2(datetime(2026, 6, 15, 9, 35), datetime(2026, 6, 15, 10, 20),
                                            ("2026-06-15", 96)))

    def test_short_charge(self):
        self.assertEqual(42, self.get_co2(datetime(2026, 12, 15, 9, 31), datetime(2026, 12, 15, 9, 44),
                                          ("2026-12-15", 96)))

    def test_charge_over_midnight(self):
        # 23:35 to 00:20 in France, the same day in UTC: quarters 94 and 95, then 0 and 1 of the next day
        self.assertEqual((94 + 95 + 100 + 101) / 4,
                         self.get_co2(datetime(2026, 12, 15, 22, 35), datetime(2026, 12, 15, 23, 20),
                                      ("2026-12-15", 96), ("2026-12-16", 96)))
        self.assertIn("dateDeb=15/12/2026&dateFin=16/12/2026", self.url)

    def test_clock_changes(self):
        # 2:15 summer time to 2:00 winter time: quarters 9 to 11
        self.assertEqual((9 + 10 + 11) / 3,
                         self.get_co2(datetime(2026, 10, 25, 0, 15), datetime(2026, 10, 25, 1, 0),
                                      ("2026-10-25", 96)))
        # 2:15 to 3:00 summer time, then 2:00 to 2:20 winter time: quarters 9 to 11, then 8 and 9
        self.assertEqual((9 + 10 + 11 + 8 + 9) / 5,
                         self.get_co2(datetime(2026, 10, 25, 0, 15), datetime(2026, 10, 25, 1, 20),
                                      ("2026-10-25", 96)))
        # 1:45 to 2:00 winter time, then 3:00 to 3:15 summer time: quarters 7 and 12
        self.assertEqual((7 + 12) / 2,
                         self.get_co2(datetime(2026, 3, 29, 0, 45), datetime(2026, 3, 29, 1, 15),
                                      ("2026-03-29", 96)))

    def test_last_values_not_published_yet(self):
        # quarter 45 is missing
        self.assertEqual(43, self.get_co2(datetime(2026, 12, 15, 9, 35), datetime(2026, 12, 15, 10, 20),
                                          ("2026-12-15", 45)))
        self.assertIsNone(self.get_co2(datetime(2026, 12, 15, 9, 35), datetime(2026, 12, 15, 10, 20),
                                       ("2026-12-15", 40)))


if __name__ == '__main__':
    unittest.main()
