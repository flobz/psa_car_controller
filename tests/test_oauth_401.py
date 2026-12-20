import unittest
from unittest.mock import MagicMock, patch

from requests import Response

from psa_car_controller.psa.connected_car_api import ApiClient
from psa_car_controller.psa.connected_car_api.rest import ApiException
from psa_car_controller.psa.oauth import Oauth2PSACCApiConfig, OauthAPIClient, OpenIdCredentialManager

GATEWAY_401_BODY = (b'{"httpCode":"401","httpMessage":"Unauthorized","moreInformation":'
                    b'"Cannot pass the security checks that are required by the target API or operation, '
                    b'Enable debug headers for more details."}')


def make_response(status_code: int, headers: dict = None, body: bytes = b"") -> Response:
    response = Response()
    response.status_code = status_code
    response.headers.update(headers if headers is not None else {})
    response._content = body
    return response


class TestIsTokenExpired(unittest.TestCase):
    def test_gateway_www_authenticate_header(self):
        # GIVEN the 401 the gateway actually returns when the access token is expired
        response = make_response(401, {"WWW-Authenticate": "Bearer error='invalid_token'"}, GATEWAY_401_BODY)

        # THEN it is detected as an expired token (previously only the legacy body matched)
        self.assertTrue(OpenIdCredentialManager._is_token_expired(response))

    def test_legacy_body_still_detected(self):
        response = make_response(401, body=b'{"moreInformation": "Token is invalid"}')
        self.assertTrue(OpenIdCredentialManager._is_token_expired(response))

    def test_other_401_body_without_header_is_not_expired(self):
        response = make_response(401, body=GATEWAY_401_BODY)
        self.assertFalse(OpenIdCredentialManager._is_token_expired(response))

    def test_non_401_is_not_expired(self):
        response = make_response(200, {"WWW-Authenticate": "Bearer error='invalid_token'"}, GATEWAY_401_BODY)
        self.assertFalse(OpenIdCredentialManager._is_token_expired(response))


class TestCallApiRetryResyncToken(unittest.TestCase):
    def test_retry_uses_refreshed_token(self):
        # GIVEN an api client whose first call gets a 401 and whose second call succeeds
        config = Oauth2PSACCApiConfig()
        config.access_token = "stale_token"
        config.refresh_callback = MagicMock(return_value=True)
        config.get_manager_access_token = MagicMock(return_value="fresh_token")
        client = OauthAPIClient(config)
        ok_result = object()
        with patch.object(ApiClient, "_ApiClient__call_api",
                          side_effect=[ApiException(status=401, reason="Unauthorized"), ok_result]) as call:
            # WHEN call_api hits the 401 then retries
            result = client.call_api("/user/vehicles/vid/status", "GET")

        # THEN the retry succeeds and the fresh manager token was synced into the config
        self.assertIs(result, ok_result)
        self.assertEqual(2, call.call_count)
        config.refresh_callback.assert_called_once()
        config.get_manager_access_token.assert_called_once()
        self.assertEqual("fresh_token", config.access_token)

    def test_retry_uses_numeric_status_not_reason_phrase(self):
        config = Oauth2PSACCApiConfig()
        config.access_token = "stale_token"
        config.refresh_callback = MagicMock(return_value=True)
        config.get_manager_access_token = MagicMock(return_value="fresh_token")
        client = OauthAPIClient(config)
        ok_result = object()
        with patch.object(ApiClient, "_ApiClient__call_api",
                          side_effect=[ApiException(status=401, reason=None), ok_result]) as call:
            result = client.call_api("/user/vehicles/vid/status", "GET")

        self.assertIs(result, ok_result)
        self.assertEqual(2, call.call_count)
        config.refresh_callback.assert_called_once()
        self.assertEqual("fresh_token", config.access_token)

    def test_no_retry_for_non_401_with_unauthorized_reason(self):
        config = Oauth2PSACCApiConfig()
        config.refresh_callback = MagicMock(return_value=True)
        client = OauthAPIClient(config)
        with patch.object(ApiClient, "_ApiClient__call_api",
                          side_effect=ApiException(status=403, reason="Unauthorized")) as call:
            with self.assertRaises(ApiException):
                client.call_api("/user/vehicles/vid/status", "GET")

        self.assertEqual(1, call.call_count)
        config.refresh_callback.assert_not_called()

    def test_second_401_is_reraised_without_another_refresh(self):
        config = Oauth2PSACCApiConfig()
        config.access_token = "stale_token"
        config.refresh_callback = MagicMock(return_value=True)
        config.get_manager_access_token = MagicMock(return_value="fresh_token")
        client = OauthAPIClient(config)
        with patch.object(ApiClient, "_ApiClient__call_api",
                          side_effect=[ApiException(status=401, reason=None),
                                       ApiException(status=401, reason="Unauthorized")]) as call:
            with self.assertRaises(ApiException) as raised:
                client.call_api("/user/vehicles/vid/status", "GET")

        self.assertEqual(401, raised.exception.status)
        self.assertEqual(2, call.call_count)
        config.refresh_callback.assert_called_once()
        config.get_manager_access_token.assert_called_once()

    def test_no_retry_when_refresh_callback_fails(self):
        config = Oauth2PSACCApiConfig()
        config.access_token = "stale_token"
        config.refresh_callback = MagicMock(return_value=False)
        client = OauthAPIClient(config)
        with patch.object(OauthAPIClient.__mro__[1], "_ApiClient__call_api",
                          side_effect=ApiException(status=401, reason="Unauthorized")) as call:
            with self.assertRaises(ApiException):
                client.call_api("/user/vehicles/vid/status", "GET")
        self.assertEqual(1, call.call_count)
        config.refresh_callback.assert_called_once()
        self.assertEqual("stale_token", config.access_token)


if __name__ == '__main__':
    unittest.main()
