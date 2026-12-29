import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from psa_car_controller.psacc.application import connection_status as cs

NOW = datetime(2026, 12, 20, 22, 0, 0)


def make_app(refresh_ok=NOW, refresh_error=None, refresh_error_at=None,
             remote_error=None, remote_kind=None, remote_error_at=None, remote_ok=NOW, connected=True,
             status_ok=NOW, status_error=None, status_error_at=None, remote_disable=False, offline=False):
    manager = SimpleNamespace(last_refresh_ok_at=refresh_ok, last_refresh_error=refresh_error,
                              last_refresh_error_at=refresh_error_at,
                              login_required=refresh_error is not None and "invalid_grant" in refresh_error)
    mqtt = SimpleNamespace(is_connected=lambda: connected)
    remote = SimpleNamespace(mqtt_client=mqtt, last_remote_error=remote_error, last_remote_error_kind=remote_kind,
                             last_remote_error_at=remote_error_at, remote_token_last_update=remote_ok)
    myp = SimpleNamespace(manager=manager, remote_client=remote, vehicles_list=[],
                          last_status_ok_at=status_ok, last_status_error=status_error,
                          last_status_error_at=status_error_at)
    return SimpleNamespace(myp=myp, remote_control=not (remote_disable or offline))


@patch("psa_car_controller.psacc.application.connection_status.path.isfile", return_value=True)
class TestConnectionStatus(unittest.TestCase):
    def test_ok(self, _):
        status = cs.connection_status(make_app())
        self.assertEqual(status["state"], cs.STATE_OK)
        self.assertIsNone(status["action_required"])

    def test_not_configured(self, _):
        status = cs.connection_status(SimpleNamespace(remote_control=True))
        self.assertEqual(status["state"], cs.STATE_NOT_CONFIGURED)
        self.assertEqual(status["action_required"], "login")

    def test_invalid_grant_asks_for_login(self, _):
        app = make_app(refresh_ok=NOW - timedelta(hours=1), refresh_error="400 - invalid_grant : grant is invalid",
                       refresh_error_at=NOW)
        status = cs.connection_status(app)
        self.assertEqual(status["state"], cs.STATE_LOGIN_REQUIRED)
        self.assertEqual(status["action_required"], "login")

    def test_otp_error_asks_for_otp(self, _):
        app = make_app(remote_error="ConfigException: NOK:ERR1", remote_kind="otp", remote_error_at=NOW,
                       connected=False)
        status = cs.connection_status(app)
        self.assertEqual(status["state"], cs.STATE_OTP_REQUIRED)
        self.assertEqual(status["action_required"], "otp")

    def test_missing_otp_file_asks_for_otp(self, isfile):
        isfile.return_value = False
        status = cs.connection_status(make_app())
        self.assertEqual(status["action_required"], "otp")

    def test_remote_disabled_never_asks_for_otp(self, isfile):
        isfile.return_value = False
        for disabled in ({"remote_disable": True}, {"offline": True}):
            status = cs.connection_status(make_app(**disabled))
            self.assertEqual(status["remote"]["state"], "disabled")
            self.assertEqual(status["state"], cs.STATE_OK)

    def test_psa_timeouts_need_no_action(self, _):
        app = make_app(remote_error="ReadTimeout", remote_kind="network", remote_error_at=NOW, connected=False,
                       status_ok=NOW - timedelta(hours=5), status_error="ApiException: timeout",
                       status_error_at=NOW)
        status = cs.connection_status(app)
        self.assertEqual(status["state"], cs.STATE_PSA_UNREACHABLE)
        self.assertIsNone(status["action_required"])

    def test_recovered_status_read_is_ok(self, _):
        app = make_app(status_ok=NOW, status_error="ApiException: timeout", status_error_at=NOW - timedelta(hours=1))
        self.assertEqual(cs.connection_status(app)["state"], cs.STATE_OK)

    def test_mqtt_not_connected_is_not_ok(self, _):
        # start() failed earlier (PSA timeouts) and the error was cleared by a later token refresh
        app = make_app(connected=False)
        status = cs.connection_status(app)
        self.assertEqual(status["remote"]["state"], "not_connected")
        self.assertEqual(status["state"], cs.STATE_PSA_UNREACHABLE)

    def test_login_wins_over_unreachable(self, _):
        app = make_app(refresh_error="invalid_grant", refresh_error_at=NOW, status_error="timeout",
                       status_error_at=NOW, status_ok=None)
        self.assertEqual(cs.connection_status(app)["action_required"], "login")
