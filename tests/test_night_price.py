import unittest
from datetime import datetime, timezone

from psa_car_controller.psacc.model.charge import Charge
from psa_car_controller.psacc.repository.config_repository import ElectricityPriceConfig

DAY = 0.30
NIGHT = 0.08


def local(hour, minute=0):
    # the hours of the config are in local time, the dates of the database in UTC
    return datetime(2026, 6, 15, hour, minute).astimezone(timezone.utc)


class TestNightPrice(unittest.TestCase):
    def check_prices(self, night_start, night_end, expected):
        config = ElectricityPriceConfig(day_price=DAY, night_price=NIGHT, night_hour_start=night_start,
                                        night_hour_end=night_end, charger_efficiency=1)
        for time, price in expected.items():
            with self.subTest(night=f"{night_start}-{night_end}", time=time):
                self.assertEqual(price, config.get_instant_price(local(*time)))
        return config

    def test_night_starting_before_midnight(self):
        self.check_prices("22h30", "6h00", {(22, 29): DAY, (22, 30): NIGHT, (0, 0): NIGHT, (5, 59): NIGHT,
                                            (6, 0): DAY, (14, 0): DAY})

    def test_night_starting_after_midnight(self):
        config = self.check_prices("0h30", "5h30", {(0, 0): DAY, (0, 29): DAY, (0, 30): NIGHT, (5, 29): NIGHT,
                                                    (5, 30): DAY, (14, 0): DAY, (23, 0): DAY})
        charge = Charge(local(14), local(18), kw=10, charging_mode="Slow")
        self.assertEqual(3, config.get_price(charge, []))


if __name__ == '__main__':
    unittest.main()
