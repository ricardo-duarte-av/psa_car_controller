import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from psa_car_controller.psa.setup import app_decoder
from psa_car_controller.psa.setup.app_decoder import InitialSetup, saved_customer_id

AKAMAI_500 = ("<HTML><HEAD>\n<TITLE>Internal Server Error</TITLE>\n</HEAD>"
              "<BODY>Internal Server Error - Read</BODY></HTML>")


def apk_parser():
    parser = MagicMock()
    parser.host_brandid_prod = "https://id-dcr.peugeot.com/mobile-services"
    parser.site_code = "AP_PT_ESP"
    parser.client_id = "client-id"
    parser.client_secret = "client-secret"
    return parser


def html_answer():
    res = MagicMock()
    res.text = AKAMAI_500
    res.json.side_effect = ValueError("Expecting value")
    return res


class TestInitialSetup(unittest.TestCase):
    def setUp(self):
        self.cwd = os.getcwd()
        self.dir = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        os.chdir(self.dir.name)

    def tearDown(self):
        os.chdir(self.cwd)
        self.dir.cleanup()

    @staticmethod
    def save_config(customer_id):
        with open("config.json", "w", encoding="utf-8") as f:
            json.dump({"customer_id": customer_id, "realm": "clientsB2CPeugeot"}, f)

    def setup(self):
        with patch.object(app_decoder, "get_content_from_apk", return_value=apk_parser()), \
                patch.object(app_decoder.requests, "post", return_value=html_answer()):
            return InitialSetup("com.psa.mym.mypeugeot", "someone@example.com", "secret", "PT")

    def test_the_saved_customer_id_is_reused_when_the_legacy_login_is_down(self):
        # id-dcr.peugeot.com answering akamai's 500 page (19/12/2026)
        self.save_config("AP-1234")
        setup = self.setup()
        self.assertEqual("AP-1234", setup.customer_id)
        self.assertEqual("AP-1234", setup.psacc.account_info.customer_id)
        self.assertEqual([], setup.user_info["vehicles"])

    def test_without_a_saved_config_the_legacy_login_error_is_raised(self):
        with self.assertRaises(ConnectionError):
            self.setup()

    def test_another_brands_customer_id_is_not_reused(self):
        self.save_config("AC-1234")
        self.assertIsNone(saved_customer_id("AP"))

    def test_a_broken_config_has_no_customer_id(self):
        with open("config.json", "w", encoding="utf-8") as f:
            f.write("{")
        self.assertIsNone(saved_customer_id("AP"))
