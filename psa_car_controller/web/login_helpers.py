from typing import Optional
from urllib.parse import parse_qs, urlparse

from psa_car_controller.common.utils import RateLimitException


def error_text(error: Exception) -> str:
    """Turn the exceptions met during login into a message a user can act on."""
    if isinstance(error, RateLimitException):
        wait = ""
        if error.retry_in is not None:
            wait = f" Try again in about {max(1, round(error.retry_in / 60))} min."
        return f"Too many attempts in a short time ({error.func_name}).{wait}"
    text = str(error)
    if "NOK:CODE" in text:
        return ("The SMS code or the PIN was rejected. Request a new SMS, then enter the code of the LAST SMS "
                "received (each new SMS cancels the previous code) and the PIN of your brand app "
                f"(MyPeugeot, MyOpel...). Server answer: {text}")
    if "invalid_grant" in text:
        return f"The server rejected the login session (invalid_grant): redo step 1. Server answer: {text}"
    return f"{type(error).__name__}: {text}" if text else type(error).__name__


def remote_start_error_text(error: Optional[str], kind: Optional[str]) -> str:
    """The OTP step succeeded but the remote control did not start: is there something to redo?"""
    text = f"The SMS code and the PIN were accepted, but remote control could not start: {error or 'see the log'}. "
    if kind == "account":
        return text + "Check the account login (step 1)."
    if kind == "otp":
        return text + "If it persists, redo this step with a new SMS."
    return text + ("No need to redo this step: if remote control is still not connected in a while (see the status "
                   "above), restart psacc.")


def extract_oauth_code(value: str) -> str:
    """Accept the bare code or the whole redirect URL (xxxx://oauth2redirect/fr?code=...&scope=...)."""
    value = (value or "").strip()
    if "code=" in value:
        codes = parse_qs(urlparse(value).query).get("code") or parse_qs(value.split("?", 1)[-1]).get("code")
        if codes:
            return codes[0]
    return value
