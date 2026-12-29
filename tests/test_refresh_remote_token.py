import json
import unittest
from datetime import datetime, timedelta
from unittest.mock import MagicMock
from unittest import mock

from psa_car_controller.psa.RemoteClient import KEEPALIVE_PERIOD, MAX_REFRESH_DELAY, MQTT_RESP_TOPIC, \
    MQTT_TOKEN_TTL, RemoteClient
from psa_car_controller.psa.RemoteCredentials import RemoteCredentials
from psa_car_controller.psa.otp.otp import ConfigException

from tests.utils import get_rc


def get_remote_client(remote_refresh_token="remote_refresh_token"):
    remote_client: RemoteClient = get_rc()
    remote_client.manager = MagicMock()
    remote_client.manager.refresh_token_now.return_value = True
    res = MagicMock()
    res.json.return_value = {"access_token": "access_token"}
    remote_client.manager.post.return_value = res
    remote_client.remoteCredentials = RemoteCredentials(remote_refresh_token)
    remote_client.mqtt_client = MagicMock()
    return remote_client


class TestRefreshRemoteToken(unittest.TestCase):

    def test_forced_refresh_is_throttled(self):
        # GIVEN a remote client whose token was just refreshed
        remote_client = get_remote_client()
        remote_client._refresh_remote_token(force=True)
        remote_client.manager.reset_mock()

        # WHEN a forced refresh is requested (e.g. on mqtt disconnect rc 7)
        refreshed = remote_client._refresh_remote_token(force=True)

        # THEN the refresh is skipped: it happened less than MAX_REFRESH_DELAY ago
        self.assertTrue(refreshed)
        remote_client.manager.refresh_token_now.assert_not_called()
        remote_client.manager.post.assert_not_called()

    def test_forced_refresh_after_max_delay(self):
        # GIVEN a remote client whose token was refreshed MAX_REFRESH_DELAY ago
        remote_client = get_remote_client()
        remote_client.remote_token_last_attempt = datetime.now() - timedelta(seconds=MAX_REFRESH_DELAY)

        # WHEN a forced refresh is requested
        refreshed = remote_client._refresh_remote_token(force=True)

        # THEN the token is actually refreshed
        self.assertTrue(refreshed)
        remote_client.manager.refresh_token_now.assert_called_once()
        remote_client.manager.post.assert_called_once()
        self.assertEqual("access_token", remote_client.remoteCredentials.access_token)
        self.assertIsNotNone(remote_client.remote_token_last_attempt)

    def test_first_forced_refresh_is_not_throttled(self):
        # GIVEN a remote client which never refreshed its token
        remote_client = get_remote_client()
        self.assertIsNone(remote_client.remote_token_last_attempt)

        # WHEN a forced refresh is requested
        refreshed = remote_client._refresh_remote_token(force=True)

        # THEN the token is refreshed
        self.assertTrue(refreshed)
        remote_client.manager.refresh_token_now.assert_called_once()

    def test_unforced_refresh_respects_ttl(self):
        # GIVEN a remote client whose remote credentials were updated less than MQTT_TOKEN_TTL ago
        remote_client = get_remote_client()
        remote_client.remoteCredentials.refresh_token = "new_remote_refresh_token"

        # WHEN a refresh is requested without force
        refreshed = remote_client._refresh_remote_token()

        # THEN no refresh is performed
        self.assertTrue(refreshed)
        remote_client.manager.refresh_token_now.assert_not_called()

    def test_consecutive_commands_reuse_the_token(self):
        # GIVEN a remote client whose token endpoint doesn't return a new refresh token
        remote_client = get_remote_client()
        remote_client.account_info.get_mqtt_customer_id.return_value = "customer_id"

        # WHEN two commands are sent in a row
        self.assertTrue(remote_client.preconditioning("VR3UHZKX", True))
        self.assertTrue(remote_client.preconditioning("VR3UHZKX", False))

        # THEN both are published with the same token
        self.assertEqual(2, remote_client.mqtt_client.publish.call_count)
        remote_client.manager.refresh_token_now.assert_called_once()
        remote_client.manager.post.assert_called_once()

    def test_token_is_refreshed_again_after_ttl(self):
        # GIVEN a remote client whose token was refreshed MQTT_TOKEN_TTL ago
        remote_client = get_remote_client()
        remote_client._refresh_remote_token()
        remote_client.remoteCredentials.last_update -= timedelta(seconds=MQTT_TOKEN_TTL)

        # WHEN a refresh is requested without force
        refreshed = remote_client._refresh_remote_token()

        # THEN a new token is requested
        self.assertTrue(refreshed)
        self.assertEqual(2, remote_client.manager.post.call_count)

    def test_keepalive_period_is_well_under_token_lifetime(self):
        # Regression test for Sentry issue 150805222 / the daily invalid_grant: the remote
        # refresh token lives ~24h and __keep_mqtt is the only periodic refresh on an idle
        # car. The old 24h keepalive always fired a few seconds too late and killed the
        # chain daily.
        self.assertLess(KEEPALIVE_PERIOD, 24 * 3600 / 2,
                        "keepalive must run at least twice per remote token lifetime")

    def test_keep_mqtt_schedules_next_cycle(self):
        # GIVEN a remote client with at least one vehicle
        remote_client = get_remote_client()
        remote_client.vehicles_list = ["VR3UHZKX"]

        # WHEN the keepalive runs
        remote_client._RemoteClient__keep_mqtt()

        # THEN the next keepalive cycle is scheduled at KEEPALIVE_PERIOD
        self.assertIsNotNone(remote_client.update_thread)
        self.assertAlmostEqual(remote_client.update_thread.interval, KEEPALIVE_PERIOD)
        remote_client.update_thread.cancel()
        remote_client.update_thread = None

    def test_keep_mqtt_refreshes_token_without_waking_the_car(self):
        # GIVEN a remote client whose remote token was last refreshed hours ago
        remote_client = get_remote_client()
        remote_client.vehicles_list = ["VR3UHZKX"]
        remote_client.remoteCredentials.last_update = datetime.now() - timedelta(seconds=KEEPALIVE_PERIOD)
        remote_client.manager.post.return_value.json.return_value = {
            "access_token": "new_access_token", "refresh_token": "new_refresh_token"}
        remote_client.wakeup = MagicMock()

        # WHEN the keepalive runs
        remote_client._RemoteClient__keep_mqtt()
        remote_client.update_thread.cancel()

        # THEN the token chain is rotated and the car is left asleep
        self.assertEqual(remote_client.remoteCredentials.refresh_token, "new_refresh_token")
        remote_client.wakeup.assert_not_called()

    def test_refresh_signs_in_the_running_client(self):
        # GIVEN a running client whose access token expired
        remote_client = get_remote_client()

        # WHEN the broker drops it without CONNACK (rc 7)
        remote_client._on_mqtt_disconnect(None, None, 7)

        # THEN paho reconnects with the new token instead of the expired one
        remote_client.mqtt_client.username_pw_set.assert_called_once_with("IMA_OAUTH_ACCESS_TOKEN", "access_token")

    def test_failed_refresh_throttles_the_next_forced_one(self):
        remote_client = get_remote_client()
        remote_client.manager.refresh_token_now.return_value = False

        for _ in range(3):
            self.assertFalse(remote_client._refresh_remote_token(force=True))

        remote_client.manager.refresh_token_now.assert_called_once()

    def test_failed_refresh_throttles_commands(self):
        # GIVEN an expired access token and an auth server that is down
        remote_client = get_remote_client()
        remote_client.manager.refresh_token_now.return_value = False

        # WHEN commands are sent
        for _ in range(3):
            self.assertFalse(remote_client.publish(MagicMock()))

        # THEN they don't use up the rate limit and nothing is sent with the expired token
        remote_client.manager.refresh_token_now.assert_called_once()
        remote_client.mqtt_client.publish.assert_not_called()

        # AND a command works again once the delay is over
        remote_client.manager.refresh_token_now.return_value = True
        remote_client.remote_token_last_attempt -= timedelta(seconds=MAX_REFRESH_DELAY)
        self.assertTrue(remote_client.publish(MagicMock()))

    def test_failed_refresh_keeps_a_valid_token_usable(self):
        remote_client = get_remote_client()
        remote_client.remoteCredentials.last_update = datetime.now()
        remote_client.manager.refresh_token_now.return_value = False

        self.assertFalse(remote_client._refresh_remote_token(force=True))

        self.assertTrue(remote_client.publish(MagicMock()))

    def test_rejected_request_is_not_sent_again_with_the_rejected_token(self):
        # GIVEN a recent token that the car's gateway rejects, and a refresh that fails
        remote_client = get_remote_client()
        remote_client.vehicles_list = []
        remote_client.remoteCredentials.last_update = datetime.now()
        remote_client.last_request = MagicMock()
        remote_client.manager.refresh_token_now.return_value = False

        # WHEN the request is answered with 400
        remote_client._on_mqtt_message(None, None, MagicMock(
            topic=MQTT_RESP_TOPIC, payload=b'{"return_code": "400", "vin": "myvin"}'))

        # THEN it is dropped
        remote_client.mqtt_client.publish.assert_not_called()
        self.assertIsNone(remote_client.last_request)

    def test_missing_remote_token_is_not_retried_at_once(self):
        remote_client = get_remote_client(remote_refresh_token=None)
        remote_client.manager.refresh_token_now.return_value = False

        self.assertFalse(remote_client._refresh_remote_token())
        self.assertFalse(remote_client._refresh_remote_token())

        remote_client.manager.refresh_token_now.assert_called_once()

    @mock.patch('psa_car_controller.psa.RemoteClient.mqtt.Client')
    def test_start_is_not_throttled(self, _client_class):
        # GIVEN a failed attempt right before the user logs in again
        remote_client = get_remote_client(remote_refresh_token=None)
        remote_client.remote_token_last_attempt = datetime.now()
        remote_client.load_otp = MagicMock(return_value=True)
        remote_client.manager.refresh_token_now.return_value = False

        remote_client.start()

        remote_client.manager.refresh_token_now.assert_called_once()

    def test_otp_failure_is_contained_in_refresh(self):
        # GIVEN a remote client whose remote refresh token is broken and whose otp
        # session fails to produce a code (e.g. NOK:ERR1 from the inwebo server)
        remote_client = get_remote_client()
        remote_client.manager.post.return_value.json.return_value = {"error": "invalid_grant"}
        remote_client.otp = MagicMock()
        remote_client.otp.get_otp_code.side_effect = ConfigException("NOK:ERR1")

        # WHEN the remote token is refreshed (no saved otp.bin on disk)
        with mock.patch("psa_car_controller.psa.RemoteClient.load_otp", return_value=None):
            refreshed = remote_client._refresh_remote_token()

        # THEN the ConfigException doesn't escape _refresh_remote_token (it used to
        # propagate up through publish/wakeup into unrelated exception handlers)
        self.assertFalse(refreshed)

    def test_get_otp_code_reload_recovers_from_config_exception(self):
        # GIVEN a remote client whose otp session is desynchronized from the server
        remote_client = get_remote_client()
        broken_session = MagicMock()
        broken_session.get_otp_code.side_effect = ConfigException("NOK:ERR1")
        remote_client.otp = broken_session

        # AND a saved session on disk that works
        saved_session = MagicMock()
        saved_session.get_otp_code.return_value = "otp_code"
        with mock.patch("psa_car_controller.psa.RemoteClient.load_otp", return_value=saved_session), \
                mock.patch("psa_car_controller.psa.RemoteClient.save_otp"):
            # WHEN get_otp_code is called
            otp_code = remote_client.get_otp_code()

        # THEN the session is reloaded from disk and the code is produced
        self.assertEqual("otp_code", otp_code)
        saved_session.get_otp_code.assert_called_once()

    def test_get_otp_code_raises_when_no_saved_session(self):
        # GIVEN a remote client whose otp session fails and no valid otp.bin on disk
        remote_client = get_remote_client()
        remote_client.otp = MagicMock()
        remote_client.otp.get_otp_code.side_effect = ConfigException("NOK:ERR1")

        # WHEN get_otp_code is called THEN the original ConfigException is re-raised
        # (the old code raised a misleading AttributeError on self.otp=None instead)
        with self.assertRaises(ConfigException):
            with mock.patch("psa_car_controller.psa.RemoteClient.load_otp", return_value=None):
                remote_client.get_otp_code()

    def test_horn_publishes_message(self):
        # GIVEN a remote client with a valid token
        remote_client = get_remote_client()
        remote_client.account_info.get_mqtt_customer_id.return_value = "customer_id"

        # WHEN the horn is requested
        remote_client.horn("vin", 1)

        # THEN the topic and the json message are sent
        topic, message = remote_client.mqtt_client.publish.call_args[0]
        self.assertTrue(topic.endswith("/Horn"))
        self.assertEqual({"nb_horn": 1, "action": "activate"}, json.loads(message)["req_parameters"])


if __name__ == '__main__':
    unittest.main()
