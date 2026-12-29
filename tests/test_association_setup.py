import unittest
from unittest.mock import Mock, patch

from psa_car_controller.psa.setup import app_decoder


class TestAssociationSetup(unittest.TestCase):
    def make_setup(self, profile, package_name="com.psa.mym.myopel"):
        with patch.object(app_decoder, "get_content_from_apk") as apk, \
                patch.object(app_decoder.requests, "post") as post, \
                patch.object(app_decoder, "PSAClient") as client:
            apk.return_value.culture = "de_DE"
            apk.return_value.site_code = "OP_DE_ESP"
            apk.return_value.host_brandid_prod = "https://example.invalid"
            apk.return_value.version = "1.56.0"
            post.return_value.json.side_effect = [{"accessToken": "ticket"}, {"success": profile}]
            client.return_value.manager.access_token = "oauth-token"
            return app_decoder.InitialSetup(package_name, "email", "password", "DE")

    @patch.object(app_decoder.requests, "get")
    def test_missing_profile_id_is_resolved_after_oauth(self, get):
        setup = self.make_setup({})
        get.return_value.status_code = 200
        get.return_value.json.return_value = [{"customer": "OV-ACNT123"}] * 2
        setup.psacc.get_vehicles.return_value = []
        # Stop at the next setup step after the resolved account has been saved.
        with self.assertRaisesRegex(ValueError, "No vehicle"):
            setup.connect("code")
        setup.psacc.connect.assert_called_once_with("code")
        self.assertEqual(get.call_args.kwargs["headers"]["Authorization"], "Bearer oauth-token")
        self.assertEqual(setup.psacc.account_info.customer_id, "OP-ACNT123")
        setup.psacc.save_config.assert_called_once()

    @patch.object(app_decoder.requests, "get")
    def test_missing_profile_id_is_resolved_for_any_brand(self, get):
        setup = self.make_setup({}, package_name="com.psa.mym.mypeugeot")
        get.return_value.status_code = 200
        get.return_value.json.return_value = [{"customer": "AP-ACNT456"}]
        setup.psacc.get_vehicles.return_value = []
        with self.assertRaisesRegex(ValueError, "No vehicle"):
            setup.connect("code")
        self.assertEqual(setup.psacc.account_info.customer_id, "AP-ACNT456")
        setup.psacc.save_config.assert_called_once()

    @patch.object(app_decoder.requests, "get")
    def test_existing_profile_id_skips_lookup(self, get):
        setup = self.make_setup({"id": "ACNT123"})
        setup.psacc.get_vehicles.return_value = []
        with self.assertRaisesRegex(ValueError, "No vehicle"):
            setup.connect("code")
        self.assertEqual(setup.customer_id, "OP-ACNT123")
        get.assert_not_called()

    @patch.object(app_decoder.requests, "get")
    def test_unusable_association_does_not_save_configuration(self, get):
        for body in ([], [{}], [{"customer": "OV-ACNT1"}, {"customer": "OV-ACNT2"}]):
            with self.subTest(body=body):
                setup = self.make_setup({})
                get.return_value = Mock(status_code=200)
                get.return_value.json.return_value = body
                with self.assertRaises(ValueError):
                    setup.connect("code")
                setup.psacc.save_config.assert_not_called()

    def test_non_default_config_prefix_is_bound_before_discovery(self):
        setup = self.make_setup({"id": "ACNT123"})
        setup.psacc.get_vehicles.return_value = []

        with self.assertRaisesRegex(ValueError, "No vehicle"):
            setup.connect("code", config_prefix="install/")

        self.assertEqual("install/config.json", setup.psacc.config_file)
        setup.psacc.save_config.assert_called_once_with(name="install/config.json")

    def test_failed_discovery_does_not_continue_setup(self):
        setup = self.make_setup({"id": "ACNT123"})
        setup.psacc.get_vehicles.return_value = None

        with self.assertRaisesRegex(ConnectionError, "discover"):
            setup.connect("code")

    def test_setup_starts_remote_control_only_after_successful_startup(self):
        for is_good, expected_calls in ((False, 0), (True, 1)):
            with self.subTest(is_good=is_good):
                setup = self.make_setup({"id": "ACNT123", "vehicles": []})
                vehicle = Mock(vin="VIN")
                setup.psacc.get_vehicles.return_value = [vehicle]
                with patch.object(app_decoder, "ChargeControls"), \
                        patch.object(app_decoder, "ChargeControl"), \
                        patch.object(app_decoder, "PSACarController") as controller:
                    controller.return_value.load_app.return_value = True
                    controller.return_value.is_good = is_good

                    setup.connect("code")

                    self.assertEqual(expected_calls,
                                     controller.return_value.start_remote_control.call_count)
