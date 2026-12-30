import json
import os
import unittest
from configparser import ConfigParser
from datetime import datetime, timezone
from unittest.mock import patch

from psa_car_controller.common.mylogger import my_logger

from psa_car_controller.psacc.repository.config_repository import (
    ConfigRepository,
    ElectricityPriceConfig,
    Hour,
)


class TestUnit(unittest.TestCase):
    def test_read_config(self):
        from psa_car_controller.psacc.repository.config_repository import ConfigRepository
        ConfigRepository.read_config()

    @patch("psa_car_controller.psacc.repository.config_repository.ConfigRepository._write")
    @patch("psa_car_controller.psacc.repository.config_repository.ConfigRepository._read_file")
    def test_read_old_config(self, mock_read, mock_write):
        old_config_str = """[General]
currency = €

[Electricity config]
day price = 42
night price = 0.1
night hour start = 1h00
night hour end = 4h42

"""
        mock_read.return_value = old_config_str
        conf = ConfigRepository.read_config()
        conf.write_config(conf)
        config_written: ConfigParser = mock_write.call_args_list[0][0][1]
        self.assertEqual(config_written["General"]["currency"].value, "€")
        self.assertEqual(config_written["Electricity config"]["day price"].value, 42)
        self.assertEqual(config_written["Electricity config"]["night price"].value, 0.1)
        self.assertEqual(str(config_written["Electricity config"]["night hour start"].value), "1h00")
        self.assertEqual(str(config_written["Electricity config"]["night hour end"].value), "4h42")
        conf.json()

    def test_read_non_existent_config(self):
        from psa_car_controller.psacc.repository.config_repository import ConfigRepository
        self.assertRaises(FileNotFoundError, lambda: ConfigRepository._read_file("nonexistent.ini"))

    def test_read_config_non_existent_config(self):
        from psa_car_controller.psacc.repository.config_repository import ConfigRepository
        result = ConfigRepository.read_config("nonexistent.ini")
        expected_result = ConfigRepository.config_file_to_dto(ConfigRepository.get_default_config())
        self.assertEqual(result, expected_result)

    def test_get_instant_price_without_complete_night_config(self):
        test_date = datetime(2026, 1, 1, 23, 0, tzinfo=timezone.utc)
        cases = [
            ("all_none", None, None, None),
            ("missing_night_price", None, Hour.validate("22h00"), Hour.validate("6h00")),
            ("missing_night_hour_start", 0.10, None, Hour.validate("6h00")),
            ("missing_night_hour_end", 0.10, Hour.validate("22h00"), None),
        ]

        for name, night_price, night_hour_start, night_hour_end in cases:
            with self.subTest(name=name):
                config = ElectricityPriceConfig(
                    day_price=0.25,
                    night_price=night_price,
                    night_hour_start=night_hour_start,
                    night_hour_end=night_hour_end,
                )
                self.assertEqual(config.get_instant_price(test_date), 0.25)

    @patch("psa_car_controller.psacc.repository.config_repository.ConfigRepository._write")
    def test_read_invalid_hour(self, mock_write):
        conf = ConfigRepository.config_file_to_dto(ConfigRepository.get_default_config())
        conf.Electricity_config.night_hour_start = "200"
        self.assertRaises(ValueError, lambda: conf.write_config())


if __name__ == '__main__':
    my_logger(handler_level=os.environ.get("DEBUG_LEVEL", 20))
    unittest.main()

