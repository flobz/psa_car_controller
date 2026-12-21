import json
import os
import tempfile
import threading
import unittest
from http import HTTPStatus
from unittest import mock
from unittest.mock import MagicMock

from oauth2_client.credentials_manager import CredentialManager, OAuthError
from requests import Response

from psa_car_controller.psacc.application.psa_client import PSAClient
from psa_car_controller.psacc.model.car import Cars


def get_psa_client(config_file) -> PSAClient:
    with mock.patch("psa_car_controller.psacc.application.psa_client.Cars.load_cars", return_value=Cars()):
        client = PSAClient("old_refresh_token", "client_id", "client_secret", "remote_refresh_token",
                           "customer_id", "clientsB2CPeugeot", "FR")
    client.config_file = config_file
    return client


def saved_refresh_token(config_file):
    with open(config_file, encoding="utf-8") as f:
        return json.load(f)["refresh_token"]


class TestSaveRefreshedToken(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(tmp.cleanup)
        self.config_file = os.path.join(tmp.name, "config.json")

    def test_refreshed_token_is_saved_immediately(self):
        # GIVEN a client whose config on disk holds the current refresh token
        client = get_psa_client(self.config_file)
        client.save_config()
        self.assertEqual("old_refresh_token", saved_refresh_token(self.config_file))

        # WHEN a refresh returns a new refresh token
        def refresh(manager):
            manager.refresh_token = "new_refresh_token"
        # Patch the base method so the subclass callback wrapper remains in the call path.
        with mock.patch.object(CredentialManager, "_refresh_token", new=refresh):
            self.assertTrue(client.manager.refresh_token_now())

        # THEN config.json holds the new token straight away, not only after the periodic save
        self.assertEqual("new_refresh_token", saved_refresh_token(self.config_file))

    def test_automatic_refresh_saves_rotated_token_exactly_once(self):
        client = get_psa_client(self.config_file)
        client.save_config()
        save_callback = MagicMock(side_effect=client.save_config)
        client.manager.refresh_callbacks = [save_callback]
        unauthorized = Response()
        unauthorized.status_code = HTTPStatus.UNAUTHORIZED.value
        unauthorized.headers["WWW-Authenticate"] = "Bearer error='invalid_token'"
        authorized = Response()
        authorized.status_code = HTTPStatus.OK.value
        responses = iter([unauthorized, authorized])

        def send(url, **kwargs):
            return next(responses)

        def refresh(manager):
            manager.refresh_token = "new_refresh_token"

        # Patch the dependency base method: _bearer_request must still dispatch through
        # OpenIdCredentialManager._refresh_token, which owns callback notification.
        with mock.patch.object(CredentialManager, "_refresh_token", new=refresh):
            response = client.manager._bearer_request(send, "https://api.invalid")

        self.assertIs(authorized, response)
        save_callback.assert_called_once_with()
        self.assertEqual("new_refresh_token", saved_refresh_token(self.config_file))

    def test_rejected_refresh_does_not_save(self):
        # a refresh the server rejects keeps the stored token: nothing new to write
        client = get_psa_client(self.config_file)
        client.manager._refresh_token = MagicMock(
            side_effect=OAuthError(HTTPStatus.BAD_REQUEST, "invalid_grant", "grant is invalid"))
        with mock.patch.object(PSAClient, "save_config") as save_config:
            client.manager.refresh_callbacks = [save_config]
            self.assertFalse(client.manager.refresh_token_now())
        save_config.assert_not_called()

    def test_periodic_save_cannot_overwrite_newer_refresh(self):
        client = get_psa_client(self.config_file)
        client.save_config()
        original_dumps = json.dumps
        old_serialized = threading.Event()
        release_old = threading.Event()
        errors = []

        def controlled_dumps(obj, **kwargs):
            serialized = original_dumps(obj, **kwargs)
            if json.loads(serialized)["refresh_token"] == "old_refresh_token":
                old_serialized.set()
                if not release_old.wait(2):
                    raise TimeoutError("timed out waiting to release the old snapshot")
            return serialized

        def periodic_save():
            try:
                client.save_config(force=True)
            except BaseException as ex:  # propagate thread failures to the test
                errors.append(ex)

        def refreshed_save():
            try:
                client.manager.refresh_token = "new_refresh_token"
                client.save_config()
            except BaseException as ex:  # propagate thread failures to the test
                errors.append(ex)

        periodic = threading.Thread(target=periodic_save, daemon=True)
        refreshed = None
        with mock.patch("psa_car_controller.psacc.application.psa_client.json.dumps",
                        side_effect=controlled_dumps):
            periodic.start()
            try:
                self.assertTrue(old_serialized.wait(1))
                # The paused old save must own the lock; probing is deterministic,
                # unlike waiting for the newer thread to finish (it should be blocked).
                lock_acquired = client._config_lock.acquire(blocking=False)
                if lock_acquired:
                    client._config_lock.release()
                self.assertFalse(lock_acquired, "periodic save does not hold the config lock")

                refreshed = threading.Thread(target=refreshed_save, daemon=True)
                refreshed.start()
            finally:
                release_old.set()
                periodic.join(2)
                if refreshed is not None:
                    refreshed.join(2)

        self.assertFalse(periodic.is_alive())
        assert refreshed is not None
        self.assertFalse(refreshed.is_alive())
        self.assertEqual([], errors)
        self.assertEqual("new_refresh_token", saved_refresh_token(self.config_file))
