import logging
import unittest
from unittest import mock
from unittest.mock import MagicMock

from urllib3.exceptions import MaxRetryError, ReadTimeoutError

from psa_car_controller.psa.oauth import Oauth2PSACCApiConfig
from psa_car_controller.psacc.application.psa_client import PSAClient
from psa_car_controller.psacc.model.car import Car, Cars

URL = "/connectedcar/v4/user/vehicles"


def psa_timeout() -> MaxRetryError:
    # what urllib3 raises once its retries are spent on a read timeout, as seen during the Dec 2026 slowness
    return MaxRetryError(None, URL, ReadTimeoutError(None, URL, "Read timed out. (read timeout=9.7)"))


def get_psa_client() -> PSAClient:
    with mock.patch("psa_car_controller.psacc.application.psa_client.Cars.load_cars", return_value=Cars()):
        client = PSAClient("refresh_token", "client_id", "client_secret", None, "customer_id",
                           "clientsB2CPeugeot", "FR")
    client.vehicles_list = Cars([Car("VIN", "vehicle_id", "Peugeot")])
    client.vehicles_list.save_cars = MagicMock()
    return client


class TestApiTimeoutLogging(unittest.TestCase):
    def assert_one_line_warning(self, logs, call):
        self.assertEqual(1, len(logs.records), logs.output)
        record = logs.records[0]
        self.assertEqual(logging.WARNING, record.levelno)
        self.assertIsNone(record.exc_info)  # no traceback
        self.assertIn(f"{call}: the PSA API did not answer", record.getMessage())
        self.assertIn("Read timed out", record.getMessage())

    def test_get_vehicles_timeout_is_one_warning(self):
        client = get_psa_client()
        api = MagicMock()
        api.get_vehicles_by_device.side_effect = psa_timeout()
        with mock.patch.object(client, "api", return_value=api), \
                self.assertLogs("psa_car_controller.psacc.application.psa_client", level="INFO") as logs:
            vehicles = client.get_vehicles()
        self.assert_one_line_warning(logs, "get_vehicles")
        self.assertEqual(["VIN"], [car.vin for car in vehicles])  # the known vehicles are kept

    def test_status_refresh_timeout_is_one_warning_per_attempt(self):
        client = get_psa_client()
        api = MagicMock()
        api.get_vehicle_status.side_effect = psa_timeout()
        with mock.patch.object(client, "api", return_value=api), \
                self.assertLogs("psa_car_controller.psacc.application.psa_client", level="INFO") as logs:
            self.assertIsNone(client.get_vehicle_info("VIN"))
        # get_vehicle_info tries twice
        self.assertEqual(2, len(logs.records), logs.output)
        for record in logs.records:
            self.assertEqual(logging.WARNING, record.levelno)
            self.assertIsNone(record.exc_info)
            self.assertIn("Read timed out", record.getMessage())

    def test_debug_mode_keeps_the_traceback(self):
        client = get_psa_client()
        api = MagicMock()
        api.get_vehicles_by_device.side_effect = psa_timeout()
        with mock.patch.object(client, "api", return_value=api), \
                self.assertLogs("psa_car_controller.psacc.application.psa_client", level="DEBUG") as logs:
            client.get_vehicles()
        self.assertIsNotNone(logs.records[0].exc_info)


class TestApiClientLogHandlers(unittest.TestCase):
    def test_api_config_adds_no_console_handler(self):
        # each PSAClient (one more per login) creates a configuration: none may add a handler of its own,
        # or every urllib3 message is printed once more
        urllib3_logger = logging.getLogger("urllib3")
        before = list(urllib3_logger.handlers)
        Oauth2PSACCApiConfig()
        Oauth2PSACCApiConfig()
        self.assertEqual(before, urllib3_logger.handlers)
