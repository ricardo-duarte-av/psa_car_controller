import unittest
from http import HTTPStatus
from unittest.mock import MagicMock, patch

from oauth2_client.credentials_manager import OAuthError, ServiceInformation
from requests import ConnectionError as RequestsConnectionError

from psa_car_controller.psa import auth_state
from psa_car_controller.psa.auth_state import API, REMOTE, AuthState
from psa_car_controller.psa.oauth import OpenIdCredentialManager
from psa_car_controller.psa.remote_events import EventBroker
from psa_car_controller.psacc.model.car import Car
from psa_car_controller.psa.connected_car_api import ApiClient
from psa_car_controller.psa.connected_car_api.rest import ApiException
from tests.data.car_status import ELECTRIC_CAR_STATUS
from tests.test_psa_probe import get_client


def invalid_grant():
    return OAuthError(HTTPStatus.BAD_REQUEST, "invalid_grant", "grant is invalid")


def manager():
    info = ServiceInformation("https://auth.example.invalid/authorize", "https://auth.example.invalid/token",
                              "client", "secret", ["openid"], True)
    result = OpenIdCredentialManager.create(info, "mymap", "PT")
    result.refresh_token = "dead-token"
    return result


class TestAuthState(unittest.TestCase):
    def test_unknown_until_tried(self):
        self.assertEqual(auth_state.UNKNOWN, AuthState().to_dict()["state"])

    def test_an_expired_login_says_why_since_when_and_where_to_fix_it(self):
        state = AuthState()
        state.set_failed(API, "PSA refused the login (invalid_grant)")
        auth = state.to_dict()
        self.assertEqual(auth_state.EXPIRED, auth["state"])
        self.assertEqual("PSA refused the login (invalid_grant)", auth["reason"])
        self.assertIsNotNone(auth["since"])
        self.assertEqual("/config_login", auth["login_path"])
        self.assertTrue(state.is_expired())

    def test_the_api_login_outranks_the_remote_one(self):
        state = AuthState()
        state.set_failed(REMOTE, "the otp isn't set up")
        self.assertEqual(auth_state.REMOTE_EXPIRED, state.to_dict()["state"])
        self.assertEqual("/config_otp", state.to_dict()["login_path"])
        state.set_failed(API, "refused")
        self.assertEqual(auth_state.EXPIRED, state.to_dict()["state"])
        self.assertFalse(state.to_dict()["remote"]["ok"])

    def test_listeners_hear_each_change_once(self):
        state = AuthState()
        heard = []
        state.add_listener(heard.append)
        state.set_ok(API)
        state.set_failed(API, "refused")
        state.set_failed(API, "refused again")  # still expired: no new event, the first reason is kept
        state.set_ok(API)
        self.assertEqual([auth_state.OK, auth_state.EXPIRED, auth_state.OK], [s["state"] for s in heard])
        self.assertEqual("refused", heard[1]["reason"])

    def test_a_failing_listener_doesnt_stop_the_others(self):
        state = AuthState()
        heard = []
        state.add_listener(MagicMock(side_effect=RuntimeError("boom")))
        state.add_listener(heard.append)
        state.set_failed(API, "refused")
        self.assertEqual(1, len(heard))


class TestManagerLogin(unittest.TestCase):
    def test_psa_refusing_the_refresh_token_expires_the_login(self):
        # 19/12/2026 13:20: invalid_grant, then a refresh attempt every 2 minutes until rate limited
        mgr = manager()
        with patch.object(OpenIdCredentialManager, "_refresh_token", side_effect=invalid_grant()) as refresh:
            self.assertFalse(mgr.refresh_token_now())
            self.assertTrue(mgr.auth_state.is_expired())
            # the same token isn't sent again
            self.assertFalse(mgr.refresh_token_now())
            self.assertFalse(mgr.refresh_token_now())
            self.assertEqual(1, refresh.call_count)

    def test_psa_unreachable_isnt_an_expired_login(self):
        mgr = manager()
        with patch.object(OpenIdCredentialManager, "_refresh_token", side_effect=RequestsConnectionError()):
            self.assertFalse(mgr.refresh_token_now())
        self.assertFalse(mgr.auth_state.is_expired())

    def test_a_working_refresh_is_ok(self):
        mgr = manager()
        with patch.object(OpenIdCredentialManager, "_refresh_token"):
            self.assertTrue(mgr.refresh_token_now())
        self.assertEqual(auth_state.OK, mgr.auth_state.to_dict()["state"])

    def test_a_new_login_brings_it_back(self):
        mgr = manager()
        with patch.object(OpenIdCredentialManager, "_refresh_token", side_effect=invalid_grant()):
            mgr.refresh_token_now()
        with patch.object(OpenIdCredentialManager, "_token_request") as token_request:
            token_request.side_effect = lambda *args: setattr(mgr, "refresh_token", "new-token")
            mgr.connect_with_code("c" * 36)
        self.assertEqual(auth_state.OK, mgr.auth_state.to_dict()["state"])
        with patch.object(OpenIdCredentialManager, "_refresh_token") as refresh:
            self.assertTrue(mgr.refresh_token_now())
            refresh.assert_called_once()

    def test_no_refresh_token_is_no_login(self):
        mgr = manager()
        mgr.refresh_token = None
        self.assertFalse(mgr.refresh_token_now())
        self.assertTrue(mgr.auth_state.is_expired())


class TestClientDuringAnExpiredLogin(unittest.TestCase):
    def setUp(self):
        self.client = get_client()
        self.client.manager.auth_state = AuthState()
        self.client._record_enabled = False  # pylint: disable=protected-access
        self.car: Car = self.client.vehicles_list[0]
        self.car.status = ApiClient()._ApiClient__deserialize(  # pylint: disable=protected-access
            ELECTRIC_CAR_STATUS, "Status")
        self.last_status = self.car.status

    def test_the_last_known_status_is_kept_without_asking_psa(self):
        self.client.manager.auth_state.set_failed(API, "refused")
        with patch.object(type(self.client), "api") as api:
            self.assertIs(self.last_status, self.client.get_vehicle_info("myvin"))
            api.assert_not_called()
        self.assertIs(self.last_status, self.car.status)

    def test_the_call_that_finds_the_login_expired_keeps_the_status(self):
        def expire(*args):  # pylint: disable=unused-argument
            self.client.manager.auth_state.set_failed(API, "refused")
            raise auth_api_exception()
        with patch.object(type(self.client), "api") as api:
            api.return_value.get_vehicle_status.side_effect = expire
            self.assertIs(self.last_status, self.client.get_vehicle_info("myvin"))
            self.assertEqual(1, api.return_value.get_vehicle_status.call_count)
        self.assertIs(self.last_status, self.car.status)

    def test_an_ordinary_failure_still_clears_the_status(self):
        with patch.object(type(self.client), "api") as api:
            api.return_value.get_vehicle_status.side_effect = auth_api_exception()
            self.assertIsNone(self.client.get_vehicle_info("myvin"))
        self.assertIsNone(self.car.status)


def auth_api_exception():
    return ApiException(status=401, reason="Unauthorized")


class TestAuthEvent(unittest.TestCase):
    def test_a_change_is_pushed_on_the_event_stream(self):
        broker = EventBroker()
        state = AuthState()
        state.add_listener(lambda auth: broker.publish("auth", auth))
        queue = broker.subscribe()
        state.set_failed(API, "refused")
        event = queue.get_nowait()
        self.assertEqual("auth", event["type"])
        self.assertEqual(auth_state.EXPIRED, event["data"]["state"])
        # a client connecting later gets it too: the stream replays the last event of each type
        self.assertEqual(["auth"], [e["type"] for e in broker.get_last_events()])
