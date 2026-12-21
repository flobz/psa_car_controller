import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, call, patch

from psa_car_controller.psa.connected_car_api.api_client import ApiClient
from psa_car_controller.psa.connected_car_api.rest import ApiException
from psa_car_controller.psacc.application import car_controller
from psa_car_controller.psacc.application.charging import Charging
from psa_car_controller.psacc.application.psa_client import PSAClient
from psa_car_controller.psacc.model.car import Car, Cars
from psa_car_controller.psacc.repository.db import Database


def make_car(vin):
    car = MagicMock()
    car.vin = vin
    car.vehicle_id = vin + "-id"
    return car


def make_real_car(vin):
    return Car(vin, vin + "-id", "Peugeot", "208", 46, 0)


def make_client(cars):
    client: Any = PSAClient.__new__(PSAClient)
    client.vehicles_list = Cars(cars)
    client.vehicles_list.save_cars = MagicMock()
    client.api = MagicMock()
    return client


def make_page(vins, next_href=None):
    vehicles = [SimpleNamespace(vin=vin, id=vin + "-id", brand="BRAND", label="LABEL") for vin in vins]
    links = None
    if next_href is not None:
        links = SimpleNamespace(next=SimpleNamespace(href=next_href))
    return SimpleNamespace(embedded=SimpleNamespace(vehicles=vehicles), links=links)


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
        page = make_page(["KEEP"])
        page.embedded.vehicles[0].id = "NEW-ID"
        client.api.return_value.get_vehicles_by_device.return_value = page
        discovered_car = make_car("KEEP")
        discovered_car.vehicle_id = "NEW-ID"

        with patch("psa_car_controller.psacc.application.psa_client.Car", return_value=discovered_car):
            result = client.get_vehicles()

        self.assertIs(client.vehicles_list, result)
        self.assertEqual([retained_car], list(result))
        self.assertIs(retained_car, result[0])
        self.assertEqual("NEW-ID", retained_car.vehicle_id)
        self.assertIs(stale_car, client.vehicles_history["STALE"])
        client.vehicles_list.save_cars.assert_called_once_with()

    def test_discovery_collects_all_pages_before_pruning(self):
        stale_car = make_car("STALE")
        client = make_client([stale_car])
        first_page = make_page(["FIRST"], "https://api.invalid/user/vehicles?pageToken=NEXT")
        second_page = make_page(["SECOND"])
        client.api.return_value.get_vehicles_by_device.side_effect = [first_page, second_page]

        with patch("psa_car_controller.psacc.application.psa_client.Car",
                   side_effect=lambda vin, vehicle_id, brand, label: make_car(vin)):
            result = client.get_vehicles()

        self.assertEqual({"FIRST", "SECOND"}, {car.vin for car in result})
        self.assertIs(stale_car, client.vehicles_history["STALE"])
        self.assertEqual([call(), call(page_token="NEXT")],
                         client.api.return_value.get_vehicles_by_device.call_args_list)
        client.vehicles_list.save_cars.assert_called_once_with()

    def test_later_page_failure_leaves_inventory_unchanged(self):
        cached_car = make_car("CACHED")
        client = make_client([cached_car])
        first_page = make_page(["NEW"], "https://api.invalid/user/vehicles?pageToken=NEXT")
        client.api.return_value.get_vehicles_by_device.side_effect = [
            first_page, ApiException(status=500)]

        self.assertIsNone(client.get_vehicles())
        self.assertEqual([cached_car], list(client.vehicles_list))
        self.assertEqual({}, client.vehicles_history)
        client.vehicles_list.save_cars.assert_not_called()

    def test_save_failure_leaves_inventory_unchanged(self):
        cached_car = make_car("CACHED")
        client = make_client([cached_car])
        client.api.return_value.get_vehicles_by_device.return_value = make_page(["NEW"])
        client.vehicles_list.save_cars.side_effect = OSError("disk full")

        with patch("psa_car_controller.psacc.application.psa_client.Car",
                   side_effect=lambda vin, vehicle_id, brand, label: make_car(vin)):
            self.assertIsNone(client.get_vehicles())

        self.assertEqual([cached_car], list(client.vehicles_list))
        self.assertEqual({}, client.vehicles_history)

    def test_repeated_continuation_token_leaves_inventory_unchanged(self):
        cached_car = make_car("CACHED")
        client = make_client([cached_car])
        next_href = "https://api.invalid/user/vehicles?pageToken=REPEATED"
        client.api.return_value.get_vehicles_by_device.side_effect = [
            make_page(["FIRST"], next_href), make_page(["SECOND"], next_href)]

        self.assertIsNone(client.get_vehicles())
        self.assertEqual([cached_car], list(client.vehicles_list))
        self.assertEqual({}, client.vehicles_history)
        self.assertEqual(2, client.api.return_value.get_vehicles_by_device.call_count)
        client.vehicles_list.save_cars.assert_not_called()

    def test_unsupported_continuation_link_leaves_inventory_unchanged(self):
        cached_car = make_car("CACHED")
        client = make_client([cached_car])
        client.api.return_value.get_vehicles_by_device.return_value = make_page(
            ["NEW"], "https://api.invalid/user/vehicles?unsupported=NEXT")

        self.assertIsNone(client.get_vehicles())
        self.assertEqual([cached_car], list(client.vehicles_list))
        self.assertEqual({}, client.vehicles_history)
        self.assertEqual(1, client.api.return_value.get_vehicles_by_device.call_count)
        client.vehicles_list.save_cars.assert_not_called()

    def test_vehicles_model_deserializes_next_link(self):
        data = {
            "_embedded": {"vehicles": []},
            "_links": {"next": {"href": "https://api.invalid/user/vehicles?pageToken=NEXT"}},
        }

        result = ApiClient()._ApiClient__deserialize(data, "Vehicles")

        self.assertEqual("https://api.invalid/user/vehicles?pageToken=NEXT", result.links.next.href)


class TestVehicleHistory(unittest.TestCase):
    def test_history_is_persisted_with_active_inventory(self):
        active_car = make_real_car("VRAAAAAAA")
        removed_car = make_real_car("VR3UHZKX")
        cars = Cars([active_car])
        cars.vehicles_history = {removed_car.vin: removed_car}

        with tempfile.TemporaryDirectory() as tmp:
            filename = Path(tmp) / "cars.json"
            cars.save_cars(name=filename)
            loaded = Cars.load_cars(name=filename)

        self.assertEqual([active_car.vin], [car.vin for car in loaded])
        self.assertEqual(46, loaded.vehicles_history[removed_car.vin].battery_power)

    def test_pricing_falls_back_to_historical_car(self):
        cars = Cars()
        historical_car = make_car("REMOVED")
        cars.vehicles_history = {historical_car.vin: historical_car}
        charge = SimpleNamespace(vin=historical_car.vin)
        conn = MagicMock()

        with patch.object(Charging, "elec_price") as elec_price, \
                patch.object(Database, "get_db", return_value=conn), \
                patch.object(Database, "get_all_charge_without_price", return_value=[charge]), \
                patch.object(Charging, "set_charge_price") as set_charge_price, \
                patch.object(Database, "set_chargings_price"):
            elec_price.is_enable.return_value = True
            Charging.set_default_price(cars)

        set_charge_price.assert_called_once_with(charge, conn, historical_car)


class TestStartupDiscoveryRecovery(unittest.TestCase):
    def test_failed_discovery_keeps_app_enabled(self):
        for web_conf in (True, False):
            with self.subTest(web_conf=web_conf):
                controller = car_controller.PSACarController.__new__(car_controller.PSACarController)
                controller.args = SimpleNamespace(debug=20, config=None, offline=False, web_conf=web_conf,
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
                self.assertTrue(controller.is_good)
                controller.start_remote_control.assert_called_once_with()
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
