import logging
import hashlib
import secrets
import base64
import time
from copy import copy
from typing import Tuple

from http import HTTPStatus
from typing import Optional

from oauth2_client.credentials_manager import CredentialManager, OAuthError, ServiceInformation
from requests import Response, RequestException

from psa_car_controller.common.utils import rate_limit, RateLimitException, TIMEOUT_IN_S
from psa_car_controller.psa import connected_car_api
from psa_car_controller.psa.connected_car_api import ApiClient
from psa_car_controller.psa.connected_car_api.rest import ApiException

logger = logging.getLogger(__name__)


def generate_sha256_pkce(length: int) -> Tuple[str, str]:
    if not (43 <= length <= 128):
        raise ValueError("Invalid length: %d" % length)
    verifier = secrets.token_urlsafe(length)
    encoded = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode('ascii')).digest())
    challenge = encoded.decode('ascii')[:-1]
    return verifier, challenge


class OpenIdCredentialManager(CredentialManager):
    @staticmethod
    def create(service_information: ServiceInformation, scheme: str, country_code: str,
               proxies: Optional[dict] = None):
        manager = OpenIdCredentialManager(service_information, proxies)
        manager.redirect_uri = scheme + "://oauth2redirect/" + country_code.lower()
        return manager

    def __init__(self, service_information: ServiceInformation, proxies: Optional[dict] = None):
        super().__init__(service_information, proxies)
        self.refresh_callbacks = []
        self.code_verifier = None
        self.redirect_uri = None

    def _grant_password_request_realm(self, login: str, password: str, realm: str) -> dict:
        return {"grant_type": 'password', "username": login, "scope": ' '.join(self.service_information.scopes),
                "password": password, "realm": realm}

    def generate_redirect_url(self):
        self.code_verifier, code_challenge = generate_sha256_pkce(64)
        return self.generate_authorize_url(self.redirect_uri, secrets.token_urlsafe(16),
                                           code_challenge=code_challenge, code_challenge_method="S256")

    def connect_with_code(self, code: str):
        if len(code) != 36:
            raise ValueError(f"Invalid code length: {len(code)} (expected 36)")
        self._token_request({"grant_type": 'authorization_code', "code": code,
                             "redirect_uri": self.redirect_uri, "code_verifier": self.code_verifier},
                            False)

    @staticmethod
    def _is_token_expired(response: Response) -> bool:
        if response.status_code != HTTPStatus.UNAUTHORIZED.value:
            return False
        # the gateway signals an expired access token via the WWW-Authenticate header; matching a
        # single body string breaks whenever the gateway changes its error message (e.g.
        # "Cannot pass the security checks that are required by the target API or operation")
        www_authenticate = response.headers.get('WWW-Authenticate', "")
        if "invalid_token" in www_authenticate:
            return True
        try:
            json_data = response.json()
            return json_data.get('moreInformation') == 'Token is invalid'
        except ValueError:
            return False

    @property
    def access_token(self):
        return self._access_token

    def _refresh_token(self):
        """Notify persistence callbacks after explicit and automatic token refreshes."""
        super()._refresh_token()
        for refresh_callback in self.refresh_callbacks:
            refresh_callback()

    @rate_limit(6, 1800)
    def refresh_token_now(self):
        # The PSA token endpoint sometimes drops the connection without a
        # response (RemoteDisconnected), leaving the caller with a stale
        # token that then fails every API call with 401 until the next
        # successful refresh. Retry a few times with backoff before giving up.
        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            try:
                self._refresh_token()
                logger.info("access token refreshed")
                return True
            except OAuthError as e:
                logger.error("Can't refresh token: %s", e)
                break
            except RequestException as e:
                if attempt < max_attempts:
                    delay = 2 ** attempt
                    logger.warning("Can't refresh token: %s - retrying in %ss (attempt %d/%d)",
                                   e, delay, attempt, max_attempts)
                    time.sleep(delay)
                else:
                    logger.error("Can't refresh token: %s", e)
        return False

    def request(self, method, url, **kwargs):  # pylint: disable=W0221
        if "timeout" not in kwargs:
            kwargs["timeout"] = TIMEOUT_IN_S
        return super().request(method, url, **kwargs)


class Oauth2PSACCApiConfig(connected_car_api.Configuration):
    def __init__(self):
        super().__init__()
        self.refresh_callback = lambda: True
        self._manager = None

    def set_refresh_callback(self, callback):
        self.refresh_callback = callback

    def set_manager(self, manager):
        """Keep a reference to the OpenIdCredentialManager so a 401 retry can re-sync
        configuration.access_token with the token the manager just refreshed."""
        self._manager = manager

    def get_manager_access_token(self) -> str:
        return self._manager.access_token if self._manager is not None else self.access_token


class OauthAPIClient(ApiClient):
    # pylint: disable=no-member,too-many-arguments,too-many-positional-arguments
    def call_api(self, resource_path, method,
                 path_params=None, query_params=None, header_params=None,
                 body=None, post_params=None, files=None,
                 response_type=None, auth_settings=None, async_req=None,
                 _return_http_data_only=None, collection_formats=None,
                 _preload_content=True, _request_timeout=None):
        _request_timeout = _request_timeout or TIMEOUT_IN_S
        # Generated auth handling mutates query/header collections in place; copy them for every attempt.
        for attempt in range(0, 2):
            try:
                if not async_req:
                    return self._ApiClient__call_api(resource_path, method,
                                                     path_params,
                                                     copy(query_params),
                                                     copy(header_params),
                                                     body, post_params, files,
                                                     response_type, auth_settings,
                                                     _return_http_data_only, collection_formats,
                                                     _preload_content, _request_timeout)
                return self.pool.apply_async(self.__call_api, (resource_path,
                                                               method, path_params,
                                                               copy(query_params),
                                                               copy(header_params),
                                                               body,
                                                               post_params, files,
                                                               response_type, auth_settings,
                                                               _return_http_data_only,
                                                               collection_formats,
                                                               _preload_content, _request_timeout))
            except ApiException as e:
                if attempt == 1 or e.status != HTTPStatus.UNAUTHORIZED.value:
                    raise e
                try:
                    if not self.configuration.refresh_callback():
                        raise e
                except RateLimitException:
                    logger.warning("OAuth token refresh rate limit exceeded")
                    raise e from None
                # refresh_callback() renewed the manager's session token, but the retry re-reads
                # configuration.access_token: without re-syncing it here the retry re-sends the
                # same stale token and 401s identically.
                self.configuration.access_token = self.configuration.get_manager_access_token()
        raise RuntimeError("OAuth API retry loop exhausted without returning")
