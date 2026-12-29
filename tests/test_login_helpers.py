import unittest

from psa_car_controller.common.utils import RateLimitException
from psa_car_controller.web.login_helpers import error_text, extract_oauth_code


class TestLoginHelpers(unittest.TestCase):
    def test_extract_oauth_code(self):
        code = "0123456789abcdef0123456789abcdef0123"
        self.assertEqual(extract_oauth_code(code), code)
        self.assertEqual(extract_oauth_code(f"  {code} "), code)
        self.assertEqual(extract_oauth_code(f"mymap://oauth2redirect/fr?code={code}&scope=openid%20profile"), code)
        self.assertEqual(extract_oauth_code(f"code={code}&scope=openid"), code)

    def test_error_text(self):
        msg = error_text(RateLimitException("refresh_token_now", 600))
        self.assertIn("10 min", msg)
        msg = error_text(Exception("Error during activation finalize: {'err': 'NOK:CODE'}"))
        self.assertIn("LAST SMS", msg)
        msg = error_text(Exception("400  - invalid_grant : grant is invalid"))
        self.assertIn("redo step 1", msg)
        self.assertEqual(error_text(ValueError("boom")), "ValueError: boom")
