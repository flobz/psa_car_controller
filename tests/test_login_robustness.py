import unittest
from datetime import datetime
from http import HTTPStatus
from types import SimpleNamespace
from unittest import mock
from unittest.mock import MagicMock, Mock

from oauth2_client.credentials_manager import CredentialManager, OAuthError, ServiceInformation
from requests import ConnectionError as RequestsConnectionError

from psa_car_controller.common.utils import RateLimitException
from psa_car_controller.psa.RemoteClient import RemoteServerError
from psa_car_controller.psa.oauth import OpenIdCredentialManager
from psa_car_controller.psacc.application.car_controller import PSACarController
from psa_car_controller.psacc.application.psa_client import PSAClient
from psa_car_controller.web.login_helpers import remote_start_error_text

from tests.test_refresh_remote_token import get_remote_client

CAR_CONTROLLER = "psa_car_controller.psacc.application.car_controller"
INVALID_GRANT = OAuthError(HTTPStatus.BAD_REQUEST, "invalid_grant", "grant is invalid")


class TestAccountStatus(unittest.TestCase):
    def setUp(self):
        self.manager = OpenIdCredentialManager(ServiceInformation("https://a", "https://t", "id", "secret", ["openid"]))
        self.manager.refresh_token = "refresh"
        self.parent_refresh = mock.patch.object(CredentialManager, "_refresh_token").start()
        self.addCleanup(mock.patch.stopall)

    def test_refresh_done_by_the_library_on_a_401_is_recorded(self):
        self.parent_refresh.side_effect = INVALID_GRANT
        response = MagicMock(status_code=401)
        response.json.return_value = {"moreInformation": "Token is invalid"}
        with mock.patch.object(OpenIdCredentialManager, "_get_session") as session, self.assertRaises(OAuthError):
            session.return_value.get = Mock(return_value=response, __name__="get")
            self.manager.get("https://api")
        self.assertTrue(self.manager.login_required)

    def test_network_error_does_not_hide_a_rejected_token(self):
        self.parent_refresh.side_effect = INVALID_GRANT
        self.assertFalse(self.manager.refresh_token_now())
        self.parent_refresh.side_effect = RequestsConnectionError("down")
        with self.assertRaises(RequestsConnectionError):
            self.manager._refresh_token()
        self.assertIn("down", self.manager.last_refresh_error)
        self.assertTrue(self.manager.login_required)

    def test_success_clears_the_rejection(self):
        self.parent_refresh.side_effect = INVALID_GRANT
        self.manager.refresh_token_now()
        self.parent_refresh.side_effect = None
        self.assertTrue(self.manager.refresh_token_now())
        self.assertFalse(self.manager.login_required)
        self.assertIsNone(self.manager.last_refresh_error)


class TestRemoteErrors(unittest.TestCase):
    def refresh_with(self, status_code, data, remote_refresh_token):
        remote_client = get_remote_client(remote_refresh_token)
        remote_client.manager.post.return_value = MagicMock(status_code=status_code, json=lambda: data)
        remote_client.get_otp_code = MagicMock(return_value="123456")
        self.assertFalse(remote_client._refresh_remote_token(force=True))
        return remote_client

    def test_server_error_on_refresh_is_an_outage_and_uses_no_otp_code(self):
        remote_client = self.refresh_with(503, {"error": "server_error"}, "remote_refresh_token")
        self.assertEqual("network", remote_client.last_remote_error_kind)
        remote_client.get_otp_code.assert_not_called()

    def test_server_error_on_otp_login_is_an_outage(self):
        remote_client = self.refresh_with(500, {}, None)
        self.assertEqual("network", remote_client.last_remote_error_kind)
        self.assertIn(RemoteServerError.__name__, remote_client.last_remote_error)

    def test_server_error_with_a_body_that_is_not_an_object_is_an_outage(self):
        for remote_refresh_token in ("remote_refresh_token", None):
            for body in ([], None):
                with self.subTest(remote_refresh_token=remote_refresh_token, body=body):
                    remote_client = self.refresh_with(503, body, remote_refresh_token)
                    self.assertEqual("network", remote_client.last_remote_error_kind)

    def test_failed_mqtt_connection_is_recorded_until_connected(self):
        remote_client = get_remote_client()
        remote_client.load_otp = MagicMock(return_value=True)
        with mock.patch("psa_car_controller.psa.RemoteClient.mqtt.Client") as client:
            client.return_value.connect.side_effect = TimeoutError("timed out")
            with self.assertRaises(TimeoutError):
                remote_client.start()
        self.assertEqual("mqtt", remote_client.last_remote_error_kind)
        self.assertIn("timed out", remote_client.last_remote_error)
        remote_client.vehicles_list = []
        remote_client._RemoteClient__on_mqtt_connect(MagicMock(), None, {}, 0)
        self.assertIsNone(remote_client.last_remote_error)

    def test_rejected_otp_code_asks_for_the_otp_step(self):
        remote_client = self.refresh_with(400, {"error": "invalid_grant"}, None)
        self.assertEqual("otp", remote_client.last_remote_error_kind)


class TestStop(unittest.TestCase):
    def test_keepalive_is_not_rearmed_when_stopped_during_the_wakeup(self):
        remote_client = get_remote_client()
        remote_client.vehicles_list = [SimpleNamespace(vin="vin")]
        remote_client.wakeup = MagicMock(side_effect=lambda vin: remote_client.stop())
        with mock.patch("psa_car_controller.psa.RemoteClient.threading.Timer") as timer:
            remote_client._RemoteClient__keep_mqtt()
        timer.assert_not_called()

    def start_and_retire_during(self, step):
        """Start a client that another one replaces during the given step; returns its MQTT client mock."""
        remote_client = get_remote_client()
        remote_client.vehicles_list = [SimpleNamespace(vin="vin")]

        def retire(*_args, **_kwargs):
            remote_client.retire()
            return True

        steps = {"load_otp": MagicMock(return_value=True), "_refresh_remote_token": MagicMock(return_value=True),
                 "wakeup": MagicMock()}
        if step in steps:
            steps[step].side_effect = retire
        for name, step_mock in steps.items():
            setattr(remote_client, name, step_mock)
        with mock.patch("psa_car_controller.psa.RemoteClient.mqtt.Client") as client, \
                mock.patch("psa_car_controller.psa.RemoteClient.threading.Timer") as timer:
            if step == "connect":
                client.return_value.connect.side_effect = retire
            self.assertFalse(remote_client.start())
            self.assertFalse(remote_client.start())  # e.g. a pending rebuild
        self.assertEqual(timer.return_value.start.call_count, timer.return_value.cancel.call_count)
        return client.return_value

    def test_client_retired_before_the_connection_does_not_connect(self):
        for step in ("load_otp", "_refresh_remote_token"):
            with self.subTest(step=step):
                self.start_and_retire_during(step).connect.assert_not_called()

    def test_client_retired_while_connecting_is_disconnected(self):
        for step in ("connect", "wakeup"):
            with self.subTest(step=step):
                client = self.start_and_retire_during(step)
                client.connect.assert_called_once()
                self.assertEqual("disconnect", client.method_calls[-1][0])

    def test_refresh_pass_is_dropped_when_stopped_while_rearming(self):
        client = PSAClient.__new__(PSAClient)
        client._stopped = False
        client.info_refresh_rate = 120
        client.refresh_thread = None
        client.vehicles_list = [SimpleNamespace(vin="vin")]
        client.get_vehicle_info = MagicMock()

        def stop_during_start():
            client._stopped = True

        with mock.patch("psa_car_controller.psacc.application.psa_client.threading.Timer") as timer:
            timer.return_value.start.side_effect = stop_during_start
            client._PSAClient__refresh_vehicle_info()
        timer.return_value.cancel.assert_called_once()
        client.get_vehicle_info.assert_not_called()


class TestVehicleStatus(unittest.TestCase):
    def test_rate_limit_is_recorded_and_still_raised(self):
        client = PSAClient.__new__(PSAClient)
        client.vehicles_list = MagicMock()
        client.last_status_error = client.last_status_error_at = None
        client.api = MagicMock(side_effect=RateLimitException("refresh_token_now", 600))
        with self.assertRaises(RateLimitException):
            client.get_vehicle_info("vin")
        self.assertIn("refresh_token_now", client.last_status_error)
        self.assertIsInstance(client.last_status_error_at, datetime)


class TestCarController(unittest.TestCase):
    def setUp(self):
        # PSACarController is a singleton reading the command line: build one without its constructor
        self.controller = object.__new__(PSACarController)
        self.controller.args = SimpleNamespace(remote_disable=False, web_conf=True, charge_control=None, debug=20,
                                               config="config.json")
        self.controller.myp = MagicMock()
        self.isfile = mock.patch(CAR_CONTROLLER + ".path.isfile", return_value=True).start()
        mock.patch(CAR_CONTROLLER + ".my_logger").start()
        self.addCleanup(mock.patch.stopall)

    def test_failed_reload_keeps_the_current_client_running(self):
        current = self.controller.myp
        with mock.patch(CAR_CONTROLLER + ".PSAClient.load_config", side_effect=ValueError("bad config")):
            with self.assertRaises(ValueError):
                self.controller.load_app()
        self.assertIs(current, self.controller.myp)
        current.stop.assert_not_called()

    def test_start_remote_control_result(self):
        remote_client = self.controller.myp.remote_client
        remote_client.start.return_value = True
        self.assertIs(True, self.controller.start_remote_control())
        remote_client.start.return_value = False
        self.assertIs(False, self.controller.start_remote_control())
        remote_client.start.side_effect = ConnectionResetError()
        self.assertIs(False, self.controller.start_remote_control())
        self.isfile.return_value = False
        self.assertIsNone(self.controller.start_remote_control())

    def test_start_returns_true_before_the_broker_answers(self):
        remote_client = get_remote_client()
        remote_client.load_otp = MagicMock(return_value=True)
        remote_client._refresh_remote_token = MagicMock(return_value=True)
        remote_client.vehicles_list = []
        with mock.patch("psa_car_controller.psa.RemoteClient.mqtt.Client") as client, \
                mock.patch("psa_car_controller.psa.RemoteClient.threading.Timer"):
            client.return_value.is_connected.return_value = False
            self.assertIs(True, remote_client.start())


class TestRemoteStartErrorText(unittest.TestCase):
    def test_tells_whether_there_is_something_to_redo(self):
        for error, kind in (("ReadTimeout", "network"), ("timed out", "mqtt"), ("wait", "rate_limit"), (None, None)):
            text = remote_start_error_text(error, kind)
            self.assertIn("No need to redo", text)
            self.assertIn("restart psacc", text)
        self.assertIn("step 1", remote_start_error_text("account token refresh failed", "account"))
        self.assertIn("new SMS", remote_start_error_text("NOK", "otp"))
