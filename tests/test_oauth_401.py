import unittest
from unittest.mock import MagicMock, patch

from oauth2_client.credentials_manager import CredentialManager, ServiceInformation
from requests import Response

from psa_car_controller.common.utils import RateLimitException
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


def make_manager() -> OpenIdCredentialManager:
    service_information = ServiceInformation("https://authorize.invalid", "https://token.invalid",
                                             "client_id", None, [], True)
    manager = OpenIdCredentialManager(service_information)
    manager.refresh_token = "old_refresh_token"
    manager._access_token = "stale_access_token"
    return manager


def rotate_token(manager):
    manager.refresh_token = "new_refresh_token"
    manager._access_token = "fresh_access_token"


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


class TestRefreshCallbacks(unittest.TestCase):
    def test_automatic_refresh_persists_rotated_token_once(self):
        manager = make_manager()
        callback = MagicMock()
        manager.refresh_callbacks.append(callback)
        method = MagicMock(side_effect=[
            make_response(401, {"WWW-Authenticate": "Bearer error='invalid_token'"}, GATEWAY_401_BODY),
            make_response(200),
        ])
        method.__name__ = "get"

        with patch.object(CredentialManager, "_refresh_token", new=rotate_token):
            response = manager._bearer_request(method, "https://api.invalid")

        self.assertEqual(200, response.status_code)
        self.assertEqual(2, method.call_count)
        self.assertEqual("new_refresh_token", manager.refresh_token)
        callback.assert_called_once_with()

    def test_explicit_refresh_persists_rotated_token_once(self):
        manager = make_manager()
        callback = MagicMock()
        manager.refresh_callbacks.append(callback)

        with patch.object(CredentialManager, "_refresh_token", new=rotate_token):
            self.assertTrue(manager.refresh_token_now())

        self.assertEqual("new_refresh_token", manager.refresh_token)
        callback.assert_called_once_with()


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

    def test_rate_limited_refresh_reraises_original_401(self):
        config = Oauth2PSACCApiConfig()
        original_error = ApiException(status=401, reason="Unauthorized")
        config.refresh_callback = MagicMock(side_effect=RateLimitException("refresh_token_now"))
        client = OauthAPIClient(config)
        with patch.object(ApiClient, "_ApiClient__call_api", side_effect=original_error) as call:
            with self.assertRaises(ApiException) as raised:
                client.call_api("/user/vehicles/vid/status", "GET")

        self.assertIs(original_error, raised.exception)
        self.assertEqual(1, call.call_count)
        config.refresh_callback.assert_called_once_with()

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


class TestCallApiRetryParameters(unittest.TestCase):
    def test_retry_uses_fresh_auth_parameter_collections(self):
        config = Oauth2PSACCApiConfig()
        config.access_token = "stale_token"
        config.api_key["client_id"] = "client_id"
        config.api_key["x-introspect-realm"] = "realm"
        config.refresh_callback = MagicMock(return_value=True)
        config.get_manager_access_token = MagicMock(return_value="fresh_token")
        client = OauthAPIClient(config)
        query_params = []
        header_params = {"X-Test": "value"}
        requests_seen = []
        ok_response = object()

        def request(method, url, query_params=None, headers=None, **kwargs):
            requests_seen.append((list(query_params or []), dict(headers or {})))
            if len(requests_seen) == 1:
                raise ApiException(status=401, reason=None)
            return ok_response

        with patch.object(client, "request", side_effect=request):
            result = client.call_api("/user/vehicles/vid/status", "GET",
                                     query_params=query_params, header_params=header_params,
                                     auth_settings=["client_id", "realm", "Vehicle_auth"],
                                     _return_http_data_only=True, _preload_content=False)

        self.assertIs(ok_response, result)
        self.assertEqual(2, len(requests_seen))
        for seen_query, _ in requests_seen:
            client_ids = [value for key, value in seen_query if key == "client_id"]
            self.assertEqual(["client_id"], client_ids)
        self.assertEqual([], query_params)
        self.assertEqual({"X-Test": "value"}, header_params)
        self.assertEqual("Bearer fresh_token", requests_seen[1][1]["Authorization"])


if __name__ == '__main__':
    unittest.main()
