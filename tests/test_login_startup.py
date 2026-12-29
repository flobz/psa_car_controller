import unittest
from argparse import Namespace
from unittest.mock import MagicMock, patch

from psa_car_controller.psa.setup import app_decoder
from psa_car_controller.psacc.application import car_controller
from psa_car_controller.psacc.application.car_controller import PSACarController
from psa_car_controller.psacc.model.car import Car


def make_setup():
    with patch.object(app_decoder, "get_content_from_apk") as apk, \
            patch.object(app_decoder.requests, "post") as post, \
            patch.object(app_decoder, "PSAClient"):
        apk.return_value.culture = "pt_PT"
        apk.return_value.site_code = "OP_PT_ESP"
        apk.return_value.host_brandid_prod = "https://example.invalid"
        apk.return_value.version = "1.56.0"
        post.return_value.json.side_effect = [{"accessToken": "ticket"},
                                              {"success": {"id": "ACNT1", "vehicles": []}}]
        return app_decoder.InitialSetup("com.psa.mym.myopel", "email", "password", "PT")


class TestLoginStartsServicesOnce(unittest.TestCase):
    def test_login_reloads_the_app_once_without_fetching_vehicles_again(self):
        # GIVEN a login whose vehicle list was fetched
        setup = make_setup()
        setup.psacc.get_vehicles.return_value = [Car("VIN", "vehicle_id", "Opel")]
        app = MagicMock()
        with patch.object(app_decoder, "PSACarController", return_value=app), \
                patch.object(app_decoder, "ChargeControls"):
            # WHEN the login finishes
            setup.connect("code")

        # THEN the vehicle list is fetched once, the app is reloaded without fetching it again,
        # and remote control is left to load_app (it starts it once the token works)
        setup.psacc.get_vehicles.assert_called_once()
        app.load_app.assert_called_once_with(fetch_vehicles=False)
        app.start_remote_control.assert_not_called()


def make_controller():
    # bypass the singleton and the command line parsing
    controller = object.__new__(PSACarController)
    controller.args = Namespace(debug=20, config=None, web_conf=True, record=False, offline=False, refresh=None,
                                remote_disable=False, charge_control=None)
    controller.config_name = "config.json"
    controller.config = MagicMock()
    controller.chc = None
    controller.is_good = False
    controller.save_config = MagicMock()
    controller.start_remote_control = MagicMock()
    return controller


class TestLoadAppFetchVehicles(unittest.TestCase):
    def load_app(self, **kwargs):
        controller = make_controller()
        myp = MagicMock()
        myp.manager.refresh_token_now.return_value = True
        with patch.object(car_controller, "my_logger"), \
                patch.object(car_controller.path, "isfile", return_value=True), \
                patch.object(car_controller.PSAClient, "load_config", return_value=myp), \
                patch.object(car_controller.Database, "check_db_access", return_value=True), \
                patch.object(car_controller.atexit, "register"), \
                patch.object(car_controller.Charging, "elec_price"), \
                patch.object(car_controller.logger, "error") as log_error:
            controller.load_app(**kwargs)
        # a working token must not log the "please reconnect" advice
        log_error.assert_not_called()
        return controller, myp

    def test_startup_fetches_vehicles_and_starts_remote_control(self):
        controller, myp = self.load_app()
        myp.get_vehicles.assert_called_once()
        controller.start_remote_control.assert_called_once()

    def test_reload_after_login_skips_the_vehicle_fetch_only(self):
        controller, myp = self.load_app(fetch_vehicles=False)
        myp.get_vehicles.assert_not_called()
        myp.manager.refresh_token_now.assert_called_once()
        controller.start_remote_control.assert_called_once()
