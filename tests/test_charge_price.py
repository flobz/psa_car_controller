import unittest

from psa_car_controller.psacc.application.battery_charge_curve import BatteryChargeCurve
from psa_car_controller.psacc.model.charge import Charge
from psa_car_controller.psacc.repository.config_repository import ElectricityPriceConfig
from tests.utils import date0, date1


class TestChargePrice(unittest.TestCase):
    # 50 kW at most, the sum of all speeds is 120 kW
    curve_50_kw = [BatteryChargeCurve(20, 50), BatteryChargeCurve(50, 40), BatteryChargeCurve(70, 30),
                   BatteryChargeCurve(80, 0)]
    curve_100_kw = [BatteryChargeCurve(20, 100), BatteryChargeCurve(60, 60), BatteryChargeCurve(80, 0)]

    def setUp(self):
        self.config = ElectricityPriceConfig(day_price=0.2,
                                             dc_charge_price=0.5,
                                             high_speed_dc_charge_price=0.8,
                                             high_speed_dc_charge_threshold=60,
                                             charger_efficiency=1)

    def get_price(self, charging_mode, curve):
        charge = Charge(date0, date1, "VRAAAAAAA", 20, 80, kw=30, charging_mode=charging_mode)
        return self.config.get_price(charge, curve)

    def test_ac_charge_does_not_use_dc_price(self):
        self.assertEqual(6, self.get_price("Slow", self.curve_50_kw))

    def test_dc_charge(self):
        self.assertEqual(15, self.get_price("Quick", self.curve_50_kw))

    def test_high_speed_dc_charge(self):
        self.assertEqual(24, self.get_price("Quick", self.curve_100_kw))


if __name__ == '__main__':
    unittest.main()
