"""State of the connections to the PSA servers, for the config page and the /connection_status API.

The point is to tell apart what needs the user (redo the login, redo the SMS + PIN step) from what
does not (PSA servers down or slow: nothing to do but wait).
"""
from datetime import datetime
from os import path
from typing import Optional

from psa_car_controller.psa.otp.otp import CONFIG_NAME as OTP_CONFIG_NAME

STATE_NOT_CONFIGURED = "not_configured"
STATE_LOGIN_REQUIRED = "login_required"
STATE_OTP_REQUIRED = "otp_required"
STATE_PSA_UNREACHABLE = "psa_unreachable"
STATE_OK = "ok"

MESSAGES = {
    STATE_NOT_CONFIGURED: "Not configured: do step 1 (account login).",
    STATE_LOGIN_REQUIRED: "The PSA server rejected the session: redo step 1 (account login).",
    STATE_OTP_REQUIRED: "Remote control needs step 2 (SMS + PIN) again.",
    STATE_PSA_UNREACHABLE: "PSA servers do not answer or fail: nothing to do, it should recover by itself.",
    STATE_OK: "Everything works.",
}


def _iso(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    return value.isoformat()


def _is_failing(error_at: Optional[datetime], ok_at: Optional[datetime]) -> bool:
    return error_at is not None and (ok_at is None or error_at > ok_at)


def _account(manager) -> dict:
    if manager.login_required:
        state = "login_required"
    elif _is_failing(manager.last_refresh_error_at, manager.last_refresh_ok_at):
        state = "error"
    elif manager.last_refresh_ok_at is not None:
        state = "ok"
    else:
        state = "unknown"
    return {"state": state, "last_ok": _iso(manager.last_refresh_ok_at),
            "error": manager.last_refresh_error, "error_at": _iso(manager.last_refresh_error_at)}


def _remote(remote, remote_disabled: bool) -> dict:
    connected = remote.mqtt_client is not None and remote.mqtt_client.is_connected()
    if remote_disabled:
        state = "disabled"
    elif not path.isfile(OTP_CONFIG_NAME) or remote.last_remote_error_kind == "otp":
        state = "otp_required"
    elif remote.last_remote_error is not None:
        state = "error"
    elif connected:
        state = "ok"
    else:
        state = "not_connected"
    return {"state": state, "connected": connected, "last_ok": _iso(remote.remote_token_last_update),
            "error": remote.last_remote_error, "error_kind": remote.last_remote_error_kind,
            "error_at": _iso(remote.last_remote_error_at)}


def _vehicles(myp) -> list:
    vehicles = []
    for car in myp.vehicles_list:
        updated = None
        if car.status is not None and car.status.energy:
            dates = [energy.updated_at for energy in car.status.energy if energy.updated_at is not None]
            if dates:
                updated = max(dates)
        vehicles.append({"vin": car.vin, "label": car.label, "data_updated_at": _iso(updated)})
    return vehicles


def connection_status(app) -> dict:
    """app: the PSACarController."""
    myp = getattr(app, "myp", None)
    if myp is None:
        return {"state": STATE_NOT_CONFIGURED, "action_required": "login",
                "message": MESSAGES[STATE_NOT_CONFIGURED],
                "account": {"state": "unknown"}, "remote": {"state": "unknown"},
                "vehicle_status": {}, "vehicles": []}
    account = _account(myp.manager)
    remote = _remote(myp.remote_client, bool(app.args.remote_disable))
    vehicle_status = {"last_ok": _iso(myp.last_status_ok_at), "error": myp.last_status_error,
                      "error_at": _iso(myp.last_status_error_at)}

    if account["state"] == "login_required":
        state, action = STATE_LOGIN_REQUIRED, "login"
    elif remote["state"] == "otp_required":
        state, action = STATE_OTP_REQUIRED, "otp"
    elif account["state"] == "error" or remote["state"] in ("error", "not_connected") \
            or _is_failing(myp.last_status_error_at, myp.last_status_ok_at):
        state, action = STATE_PSA_UNREACHABLE, None
    else:
        state, action = STATE_OK, None
    return {"state": state, "action_required": action, "message": MESSAGES[state],
            "account": account, "remote": remote, "vehicle_status": vehicle_status,
            "vehicles": _vehicles(myp)}
