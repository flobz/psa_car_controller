import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from psa_car_controller.psa.connected_car_api.rest import ApiException
from psa_car_controller.psacc.application import car_controller
from psa_car_controller.psacc.application.psa_client import PSAClient
from psa_car_controller.psacc.model.car import Cars


def make_car(vin):
    car = MagicMock()
    car.vin = vin
    car.vehicle_id = vin + "-id"
    return car


def make_client(cars):
    client = PSAClient.__new__(PSAClient)
    client.vehicles_list = Cars(cars)
    client.vehicles_list.save_cars = MagicMock()
    client.api = MagicMock()
    return client


class TestVehicleInfoRecovery(unittest.TestCase):
    def test_failed_refresh_preserves_last_known_status(self):
        car = make_car("VIN")
        last_status = MagicMock()
        car.status = last_status
        client = make_client([car])
        client.api.return_value.get_vehicle_status.side_effect = ApiException(status=401)

        self.assertIsNone(client.get_vehicle_info(car.vin))
        self.assertIs(last_status, car.status)


class TestVehicleDiscoveryRecovery(unittest.TestCase):
    def test_failed_discovery_returns_no_fresh_result(self):
        cached_car = make_car("CACHED")
        client = make_client([cached_car])
        client.api.return_value.get_vehicles_by_device.side_effect = ApiException(status=401)

        self.assertIsNone(client.get_vehicles())
        self.assertEqual([cached_car], list(client.vehicles_list))
        client.vehicles_list.save_cars.assert_not_called()

    def test_successful_discovery_prunes_stale_vins_and_preserves_retained_cars(self):
        retained_car = make_car("KEEP")
        stale_car = make_car("STALE")
        client = make_client([retained_car, stale_car])
        vehicle = MagicMock()
        vehicle.vin = "KEEP"
        vehicle.id = "NEW-ID"
        vehicle.brand = "BRAND"
        vehicle.label = "LABEL"
        client.api.return_value.get_vehicles_by_device.return_value.embedded.vehicles = [vehicle]
        discovered_car = make_car("KEEP")
        discovered_car.vehicle_id = "NEW-ID"

        with patch("psa_car_controller.psacc.application.psa_client.Car", return_value=discovered_car):
            result = client.get_vehicles()

        self.assertIs(client.vehicles_list, result)
        self.assertEqual([retained_car], list(result))
        self.assertIs(retained_car, result[0])
        self.assertEqual("NEW-ID", retained_car.vehicle_id)
        client.vehicles_list.save_cars.assert_called_once_with()


class TestStartupDiscoveryRecovery(unittest.TestCase):
    def test_failed_discovery_prevents_remote_control_startup(self):
        controller = car_controller.PSACarController.__new__(car_controller.PSACarController)
        controller.args = SimpleNamespace(debug=20, config=None, offline=False, web_conf=True,
                                          refresh=None, record=False)
        controller.config_name = "config.json"
        controller.config = SimpleNamespace(Electricity_config=0.2)
        controller.is_good = True
        controller.start_remote_control = MagicMock()
        controller.save_config = MagicMock()
        client = MagicMock()
        client.manager.refresh_token_now.return_value = True
        client.get_vehicles.return_value = None

        with patch.object(car_controller, "my_logger"), \
                patch.object(car_controller.path, "isfile", return_value=True), \
                patch.object(car_controller.PSAClient, "load_config", return_value=client), \
                patch.object(car_controller.Database, "check_db_access", return_value=True), \
                patch.object(car_controller.atexit, "register"), \
                patch.object(car_controller.Charging, "elec_price", 0.2, create=True):
            result = controller.load_app()

        self.assertTrue(result)
        self.assertFalse(controller.is_good)
        controller.start_remote_control.assert_not_called()
        client.start_refresh_thread.assert_not_called()


class TestVehicleDiscoveryApi(unittest.TestCase):
    def test_failed_discovery_returns_http_503(self):
        # A fresh interpreter isolates the module's import-time Flask and Singleton registration.
        script = """
import sys
from unittest.mock import MagicMock
from flask import Flask
sys.argv = ['psa_car_controller', '--offline', '--web-conf']
from psa_car_controller.web import app as web_app
web_app.app = Flask(__name__)
from psa_car_controller.web.view import api
api.APP.myp = MagicMock()
api.APP.myp.get_vehicles.return_value = None
response = api.get_vehicules()
print(response.status_code)
print(response.get_data(as_text=True))
if response.status_code != 503:
    raise SystemExit('expected HTTP 503 for failed discovery')
"""
        result = subprocess.run([sys.executable, "-c", script],
                                cwd=Path(__file__).resolve().parents[1],
                                text=True, capture_output=True, timeout=30, check=False)

        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertIn("503", result.stdout)


if __name__ == "__main__":
    unittest.main()
