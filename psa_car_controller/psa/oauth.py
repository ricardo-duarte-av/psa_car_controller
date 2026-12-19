import logging
import hashlib
import secrets
import base64
from typing import Tuple

from http import HTTPStatus
from typing import Optional

from oauth2_client.credentials_manager import CredentialManager, OAuthError, ServiceInformation
from requests import Response, RequestException

from psa_car_controller.common.utils import rate_limit, TIMEOUT_IN_S
from psa_car_controller.psa import connected_car_api
from psa_car_controller.psa.auth_state import AuthState, API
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
        self.auth_state = AuthState()
        # the refresh token psa refused for good (invalid_grant): sending it again only burns the
        # refresh budget, so it isn't until a new login replaces it
        self._dead_refresh_token = None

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
        self._dead_refresh_token = None
        self.auth_state.set_ok(API)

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

    def refresh_token_now(self):
        if self.refresh_token is None:
            self.auth_state.set_failed(API, "not logged in")
            return False
        if self.refresh_token == self._dead_refresh_token:
            logger.debug("Refresh token refused by psa earlier, waiting for a new login")
            return False
        return self._refresh_token_limited()

    @rate_limit(6, 1800)
    def _refresh_token_limited(self):
        refresh_token = self.refresh_token
        try:
            self._refresh_token()
            for refresh_callback in self.refresh_callbacks:
                refresh_callback()
            self.auth_state.set_ok(API)
            return True
        except OAuthError as e:
            logger.error("Can't refresh token: %s", e)
            if self.is_login_refused(e):
                self._dead_refresh_token = refresh_token
                self.auth_state.set_failed(API, "PSA refused the login ({})".format(e.error))
        except RequestException as e:
            # psa unreachable: the login may well be fine, try again later
            logger.error("Can't refresh token: %s", e)
        return False

    @staticmethod
    def is_login_refused(error: OAuthError) -> bool:
        """True when psa refused the refresh token itself, not when it failed to answer."""
        return error.error in ("invalid_grant", "invalid_token") or \
            error.status_code == HTTPStatus.UNAUTHORIZED

    def request(self, method, url, **kwargs):  # pylint: disable=W0221
        if "timeout" not in kwargs:
            kwargs["timeout"] = TIMEOUT_IN_S
        return super().request(method, url, **kwargs)


class Oauth2PSACCApiConfig(connected_car_api.Configuration):
    def __init__(self):
        super().__init__()
        self.refresh_callback = lambda: True

    def set_refresh_callback(self, callback):
        self.refresh_callback = callback


class OauthAPIClient(ApiClient):
    # pylint: disable=no-member,too-many-arguments,too-many-positional-arguments,too-many-locals
    def call_api(self, resource_path, method,
                 path_params=None, query_params=None, header_params=None,
                 body=None, post_params=None, files=None,
                 response_type=None, auth_settings=None, async_req=None,
                 _return_http_data_only=None, collection_formats=None,
                 _preload_content=True, _request_timeout=None):
        _request_timeout = _request_timeout or TIMEOUT_IN_S
        for attempt in range(0, 2):
            # The generated client adds the auth to the query and headers it's given, in place: a
            # retry sent the client_id twice, which psa refuses ("Invalid client id or secret").
            path = dict(path_params) if path_params is not None else None
            query = list(query_params) if query_params is not None else None
            headers = dict(header_params) if header_params is not None else None
            post = list(post_params) if post_params is not None else None
            try:
                if not async_req:
                    return self._ApiClient__call_api(resource_path, method,
                                                     path, query, headers,
                                                     body, post, files,
                                                     response_type, auth_settings,
                                                     _return_http_data_only, collection_formats,
                                                     _preload_content, _request_timeout)
                return self.pool.apply_async(self.__call_api, (resource_path,
                                                               method, path, query,
                                                               headers, body,
                                                               post, files,
                                                               response_type, auth_settings,
                                                               _return_http_data_only,
                                                               collection_formats,
                                                               _preload_content, _request_timeout))
            except ApiException as e:
                if attempt == 1 or e.reason != 'Unauthorized' or not self.configuration.refresh_callback():
                    raise e
                # the token expired and was refreshed: the second attempt uses the new one
        return None
