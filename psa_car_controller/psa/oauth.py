import logging
import hashlib
import secrets
import base64
import time
from datetime import datetime
from typing import Tuple

from http import HTTPStatus
from typing import Optional

from oauth2_client.credentials_manager import CredentialManager, OAuthError, ServiceInformation
from requests import Response, RequestException

from psa_car_controller.common.utils import rate_limit, TIMEOUT_IN_S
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
        self.last_refresh_ok_at: Optional[datetime] = None
        self.last_refresh_error: Optional[str] = None
        self.last_refresh_error_at: Optional[datetime] = None
        # set when the server rejects the refresh token, cleared only by a successful authentication:
        # a later network error must not hide that a new login is needed
        self.refresh_token_rejected = False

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
        self._set_refresh_status(None)

    @staticmethod
    def _is_token_expired(response: Response) -> bool:
        if response.status_code == HTTPStatus.UNAUTHORIZED.value:
            logger.info("token expired, renew")
            try:
                json_data = response.json()
                return json_data.get('moreInformation') == 'Token is invalid'
            except ValueError:
                return False
        else:
            return False

    @property
    def access_token(self):
        return self._access_token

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
                for refresh_callback in self.refresh_callbacks:
                    refresh_callback()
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

    def _refresh_token(self):
        # Also called directly by CredentialManager._bearer_request() on a 401, not only by
        # refresh_token_now(): record the result here so that both paths update the status.
        try:
            super()._refresh_token()
        except OAuthError as e:
            rejected = e.error == "invalid_grant"
            self._set_refresh_status(str(e), rejected=rejected)
            raise
        except RequestException as e:
            self._set_refresh_status(str(e))
            raise
        self._set_refresh_status(None)

    def _set_refresh_status(self, error: Optional[str], rejected: bool = False):
        now = datetime.now()
        if error is None:
            self.last_refresh_ok_at = now
            self.last_refresh_error = None
            self.last_refresh_error_at = None
            self.refresh_token_rejected = False
        else:
            self.last_refresh_error = error
            self.last_refresh_error_at = now
            if rejected:
                self.refresh_token_rejected = True

    @property
    def login_required(self) -> bool:
        """True once the server rejected the refresh token, until a new login or a successful refresh."""
        return self.refresh_token_rejected

    def request(self, method, url, **kwargs):  # pylint: disable=W0221
        if "timeout" not in kwargs:
            kwargs["timeout"] = TIMEOUT_IN_S
        return super().request(method, url, **kwargs)


class Oauth2PSACCApiConfig(connected_car_api.Configuration):
    def __init__(self):
        super().__init__()
        # The generated Configuration adds a console handler of its own to the urllib3 and connected_car_api
        # loggers, one more per instance (each login creates one). Their messages already reach psacc's handlers
        # through the root logger, so they were printed twice or more: keep only psacc's handlers.
        for configured_logger in self.logger.values():
            configured_logger.removeHandler(self.logger_stream_handler)
        self.refresh_callback = lambda: True

    def set_refresh_callback(self, callback):
        self.refresh_callback = callback


class OauthAPIClient(ApiClient):
    # pylint: disable=no-member,too-many-arguments,too-many-positional-arguments
    def call_api(self, resource_path, method,
                 path_params=None, query_params=None, header_params=None,
                 body=None, post_params=None, files=None,
                 response_type=None, auth_settings=None, async_req=None,
                 _return_http_data_only=None, collection_formats=None,
                 _preload_content=True, _request_timeout=None):
        _request_timeout = _request_timeout or TIMEOUT_IN_S
        for attempt in range(0, 2):
            try:
                if not async_req:
                    return self._ApiClient__call_api(resource_path, method,
                                                     path_params, query_params, header_params,
                                                     body, post_params, files,
                                                     response_type, auth_settings,
                                                     _return_http_data_only, collection_formats,
                                                     _preload_content, _request_timeout)
                return self.pool.apply_async(self.__call_api, (resource_path,
                                                               method, path_params, query_params,
                                                               header_params, body,
                                                               post_params, files,
                                                               response_type, auth_settings,
                                                               _return_http_data_only,
                                                               collection_formats,
                                                               _preload_content, _request_timeout))
            except ApiException as e:
                if attempt == 1 or e.reason != 'Unauthorized' or not self.configuration.refresh_callback():
                    raise e
            return None
