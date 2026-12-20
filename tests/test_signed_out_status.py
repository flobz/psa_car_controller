import unittest
from http import HTTPStatus
from unittest.mock import MagicMock, patch

from oauth2_client.credentials_manager import OAuthError, ServiceInformation

from psa_car_controller.psa.oauth import OpenIdCredentialManager
from psa_car_controller.psacc.application.car_controller import PSACarController


def get_app():
    # The app is a singleton that reads the command line when first made
    with patch("sys.argv", ["psa-car-controller", "--web-conf"]):
        return PSACarController()


def get_manager():
    info = ServiceInformation("https://auth.example/authorize", "https://auth.example/token", "client", "secret",
                              ["openid"])
    return OpenIdCredentialManager(info)


def refresh(manager, error=None):
    # refresh_token_now is rate limited (6 per 30 min per process), so call the undecorated function
    with patch.object(manager, "_refresh_token", side_effect=error):
        return OpenIdCredentialManager.refresh_token_now.__wrapped__(manager)


class TestSignedOut(unittest.TestCase):

    def test_invalid_grant_marks_signed_out(self):
        # GIVEN a signed-in manager
        manager = get_manager()

        # WHEN the token endpoint refuses the refresh token
        refreshed = refresh(manager, OAuthError(HTTPStatus.BAD_REQUEST, "invalid_grant", "grant is invalid"))

        # THEN it's signed out from now on
        self.assertFalse(refreshed)
        self.assertIsNotNone(manager.signed_out_since)

    def test_first_refusal_time_is_kept(self):
        manager = get_manager()
        refresh(manager, OAuthError(HTTPStatus.BAD_REQUEST, "invalid_grant", "grant is invalid"))
        first = manager.signed_out_since

        refresh(manager, OAuthError(HTTPStatus.BAD_REQUEST, "invalid_grant", "grant is invalid"))

        self.assertEqual(first, manager.signed_out_since)

    def test_other_errors_dont_sign_out(self):
        # A server error isn't a dead refresh token: the next refresh may work
        manager = get_manager()

        refresh(manager, OAuthError(HTTPStatus.INTERNAL_SERVER_ERROR, "server_error", "try later"))

        self.assertIsNone(manager.signed_out_since)

    def test_successful_refresh_clears_signed_out(self):
        manager = get_manager()
        manager.signed_out_since = 1.0

        self.assertTrue(refresh(manager))

        self.assertIsNone(manager.signed_out_since)


class TestStatus(unittest.TestCase):

    def setUp(self):
        self.app = get_app()
        self.previous = getattr(self.app, "myp", None), self.app.is_good

    def tearDown(self):
        self.app.myp, self.app.is_good = self.previous

    def with_client(self, signed_out_since=None, mqtt_connected=True):
        myp = MagicMock()
        myp.manager.signed_out_since = signed_out_since
        myp.remote_client.mqtt_client.is_connected.return_value = mqtt_connected
        self.app.myp = myp
        self.app.is_good = True

    def test_signed_in(self):
        self.with_client()

        status = self.app.status()

        self.assertEqual({"configured": True, "signed_in": True, "signed_out_since": None, "mqtt_connected": True},
                         status)

    def test_signed_out(self):
        self.with_client(signed_out_since=1766099787.0, mqtt_connected=False)

        status = self.app.status()

        self.assertFalse(status["signed_in"])
        self.assertEqual("2025-12-18T23:16:27+00:00", status["signed_out_since"])
        self.assertFalse(status["mqtt_connected"])

    def test_not_configured(self):
        self.app.myp = None
        self.app.is_good = False

        status = self.app.status()

        self.assertFalse(status["configured"])
        self.assertFalse(status["signed_in"])


class TestStopReplacedClient(unittest.TestCase):

    def test_reload_stops_previous_client(self):
        # GIVEN a running client
        app = get_app()
        previous_myp = getattr(app, "myp", None)
        old = MagicMock()
        app.myp = old
        new = MagicMock()
        new.manager.refresh_token_now.return_value = False
        try:
            # WHEN a new sign-in reloads the app
            with patch("psa_car_controller.psacc.application.car_controller.path.isfile", return_value=True), \
                    patch("psa_car_controller.psacc.application.car_controller.PSAClient.load_config",
                          return_value=new), \
                    patch("psa_car_controller.psacc.application.car_controller.Database.check_db_access",
                          return_value=True), \
                    patch("psa_car_controller.psacc.application.car_controller.atexit.register"), \
                    patch.object(PSACarController, "save_config"), \
                    patch.object(app.args, "web_conf", True), \
                    patch.object(app.args, "offline", False):
                app.load_app()

            # THEN the old client's refresh and MQTT are stopped
            old.stop.assert_called_once()
            self.assertIs(new, app.myp)
        finally:
            app.myp = previous_myp


if __name__ == '__main__':
    unittest.main()
