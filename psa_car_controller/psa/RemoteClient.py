import json
import logging
import re
import threading
from datetime import datetime
from os import environ
from typing import Optional
import time

import paho.mqtt.client as mqtt
from requests import RequestException

from psa_car_controller.psacc.model.car import Cars
from psa_car_controller.psa.AccountInformation import AccountInformation
from psa_car_controller.psa.connected_car_api.models.doors_state import DoorsState
from psa_car_controller.psa.RemoteCredentials import RemoteCredentials
from psa_car_controller.psa.constants import INPROGRESS, DEFAULT_PRECONDITIONING_PROGRAM, IMMEDIATE_CHARGE, \
    DELAYED_CHARGE, REMOTE_URL
from psa_car_controller.psa.mqtt_request import MQTTRequest
from psa_car_controller.psa.oauth import OpenIdCredentialManager
from psa_car_controller.common.utils import RateLimitException, rate_limit, parse_hour, TIMEOUT_IN_S
from psa_car_controller.psa.otp.otp import ConfigException, save_otp, load_otp

logger = logging.getLogger(__name__)

# mqtt reports the lock state as an int, unlike the rest api's DoorsState.lockedState enum.
# Only these two values have been observed on a real car (an Opel Mokka Electric, confirmed
# against the /Doors command responses).
MQTT_DOORS_LOCKING_STATE = {1: "Locked", 3: "Unlocked"}
MQTT_SERVER = "mwa.mpsa.com"
MQTT_RESP_TOPIC = "psa/RemoteServices/to/cid/"
MQTT_EVENT_TOPIC = "psa/RemoteServices/events/MPHRTServices/"
MQTT_TOKEN_TTL = 890
# minimum delay between two remote token refresh attempts: the broker closes the socket without
# CONNACK when the access token is expired, and paho reconnects at least every
# MAX_REFRESH_DELAY seconds, so refreshing on every disconnect would burn the
# refresh_token_now() rate limit (6 per 30 min) during a mere network outage.
MAX_REFRESH_DELAY = 120
# The remote refresh token's server-side lifetime is about 24h: a grant attempted 24h
# (plus a few seconds) after the previous one fails with 'invalid_grant', and each grant
# rotates the token. The __keep_mqtt timer is the ONLY periodic refresh on an idle car,
# so it must run well within that lifetime: 8h keeps the chain rotating forever and
# survives one missed cycle.
KEEPALIVE_PERIOD = 3600 * 8
# CONNACK codes for a refused sign-in: 4 bad user name or password, 5 not authorised. The broker has been seen
# refusing every reconnect with 5 for hours, even after the token was refreshed; only a new client (an app restart)
# got in. So the first refusal refreshes the token, and a refusal after that rebuilds the client.
MQTT_REFUSED_CODES = (4, 5)
# A rebuild runs start(), which also wakes the car (__keep_mqtt), so at most one per 30 minutes.
MQTT_REBUILD_DELAY = 1800


class RemoteException(Exception):
    pass


class RemoteClient:

    def __init__(self, account_info: AccountInformation, vehicles_list: Cars, manager: OpenIdCredentialManager,
                 remoteCredentials: RemoteCredentials):
        self.vehicles_list = vehicles_list
        self.remoteCredentials: RemoteCredentials = remoteCredentials
        self.manager = manager
        self.precond_programs = {}
        self.precond_programs_date = {}
        self.pending_precond_programs = {}
        self.precond_asap = {}
        self.remote_results = {}
        self.lock_state = {}
        self.account_info = account_info
        self.headers = {
            "x-introspect-realm": self.account_info.realm,
            "accept": "application/hal+json",
            "User-Agent": "okhttp/4.8.0",
        }
        self.last_request = None
        self.mqtt_client = None
        self.otp = None
        self._lock = threading.Lock()
        self.update_thread: threading.Timer = None
        self.remote_token_last_update: Optional[datetime] = None
        self.mqtt_refusals = 0
        self.mqtt_rebuilt_at: Optional[float] = None

    def __on_mqtt_connect(self, client, userdata, flags, result_code):  # pylint: disable=unused-argument
        # paho calls this for a refused sign-in too, followed by _on_mqtt_disconnect with the same code.
        if result_code != 0:
            logger.warning("MQTT sign-in refused: %s", mqtt.connack_string(result_code))
            return
        logger.info("Connected with result code %s", result_code)
        self.mqtt_refusals = 0
        topics = [MQTT_RESP_TOPIC + self.account_info.get_mqtt_customer_id() + "/#"]
        for car in self.vehicles_list:
            topics.append(MQTT_EVENT_TOPIC + car.vin)
        for topic in topics:
            client.subscribe(topic)
            logger.info("subscribe to %s", topic)

    def _on_mqtt_disconnect(self, client, userdata, result_code):  # pylint: disable=unused-argument
        logger.warning("Disconnected with result code %d", result_code)
        if result_code == 1:
            self._refresh_remote_token(force=True)
        elif result_code == 7:
            # the broker closes the socket without CONNACK when the access token is expired:
            # paho then retries forever with the same stale token unless it is refreshed here.
            # Throttling is handled inside _refresh_remote_token.
            self._refresh_remote_token(force=True)
        elif result_code in MQTT_REFUSED_CODES:
            self._on_mqtt_refused()
        else:
            logger.warning(mqtt.error_string(result_code))

    def _on_mqtt_refused(self):
        self.mqtt_refusals += 1
        if self.mqtt_refusals == 1:
            self._refresh_remote_token(force=True)
            return
        now = time.time()
        if self.mqtt_rebuilt_at is not None and now - self.mqtt_rebuilt_at < MQTT_REBUILD_DELAY:
            return
        self.mqtt_rebuilt_at = now
        self.mqtt_refusals = 0
        logger.warning("MQTT sign-in still refused after a token refresh: starting a new MQTT client")
        # Not from paho's own thread, which stop() would be waiting on.
        threading.Thread(target=self._rebuild_mqtt, daemon=True).start()

    def _rebuild_mqtt(self):
        try:
            self.stop()
            self.start()
        except Exception:  # pylint: disable=broad-except
            logger.exception("Can't start a new MQTT client")

    def _on_mqtt_message(self, client, userdata, msg):  # pylint: disable=unused-argument
        try:
            logger.info("mqtt msg received: %s %s", msg.topic, msg.payload)
            data = json.loads(msg.payload)
            charge_info = None
            if msg.topic.startswith(MQTT_RESP_TOPIC):
                self._store_remote_result(msg.topic, data)
                self._resolve_pending_programs(data)
                if "return_code" not in data:
                    logger.debug("mqtt msg hasn't return code")
                elif data["return_code"] == "400":
                    self._refresh_remote_token(force=True)
                    if self.last_request:
                        logger.warning("last request is send again, token was expired")
                        last_request = self.last_request
                        self.last_request = None
                        self.publish(last_request, store=False)
                    else:
                        logger.error("Last request might have been send twice without success")
                elif data["return_code"] != "0":
                    logger.error('mqtt error %s : %s', data["return_code"], data.get("reason", "?"))
            elif msg.topic.startswith(MQTT_EVENT_TOPIC):
                charge_info = data["charging_state"]
                programs = data["precond_state"].get("programs", None)
                if programs:
                    self._update_precond_programs(data["vin"], programs, parse_api_date(data.get("date")))
                if "asap" in data["precond_state"]:
                    self.precond_asap[data["vin"]] = data["precond_state"]["asap"] == 1
                self._store_lock_state(data)
            self._fix_not_updated_api(charge_info, data["vin"])
        except KeyError:
            logger.exception("on_mqtt_message:")

    def _update_precond_programs(self, vin, programs, date: Optional[datetime]):
        # mqtt events can arrive late or be repeated, so only a newer state may replace the stored one
        known_date = self.precond_programs_date.get(vin)
        if date is not None and known_date is not None and date <= known_date:
            return
        self.precond_programs[vin] = programs
        self.precond_programs_date[vin] = date

    def apply_status_programs(self, vin, status):
        """Take the preconditioning programs from a rest api status.

        The rest api follows changes made in the car or in the official app within minutes,
        while mqtt only reports them when the car is woken up.
        """
        try:
            air_conditioning = status.preconditionning.air_conditioning
        except AttributeError:
            return
        if air_conditioning is None or not air_conditioning.programs:
            return
        programs = programs_from_api(air_conditioning.programs)
        if programs is None:
            logger.debug("unexpected preconditioning programs in status: %s", air_conditioning.programs)
            return
        self._update_precond_programs(vin, programs, air_conditioning.updated_at)

    def _store_remote_result(self, topic, data):
        if "return_code" not in data or "vin" not in data:
            return
        # topic: psa/RemoteServices/to/cid/<customer id>/<service>[/<sub service>]
        service = "/".join(topic[len(MQTT_RESP_TOPIC):].split("/")[1:])
        self.remote_results.setdefault(data["vin"], {})[service] = {
            "return_code": data["return_code"],
            "reason": data.get("reason"),
            "date": datetime.now().astimezone().isoformat(timespec="seconds"),
        }

    def _resolve_pending_programs(self, data):
        pending = self.pending_precond_programs.get(data.get("vin"))
        if pending is None or "return_code" not in data:
            return
        request, programs = pending
        if data.get("correlation_id") != request.data.get("correlation_id"):
            return
        if data["return_code"] == "0":
            del self.pending_precond_programs[data["vin"]]
            self._update_precond_programs(data["vin"], programs, datetime.now().astimezone())
        elif data["return_code"] != "400":
            del self.pending_precond_programs[data["vin"]]
            logger.warning("car rejected preconditioning programs: %s", data.get("reason"))

    def get_remote_results(self, vin) -> dict:
        return self.remote_results.get(vin, {})

    def _store_lock_state(self, data):
        # doors_state can be absent or explicitly null depending on the event
        locking_state = (data.get("doors_state") or {}).get("doors_locking_state")
        if locking_state is None:
            return
        lock_state = self._decode_lock_state(locking_state)
        if lock_state is None:
            return
        vin = data["vin"]
        self.lock_state[vin] = lock_state
        self.apply_lock_state(self.vehicles_list.get_car_by_vin(vin))

    @staticmethod
    def _decode_lock_state(locking_state):
        lock_state = MQTT_DOORS_LOCKING_STATE.get(locking_state)
        if lock_state is None:
            logger.warning("unknown doors_locking_state %s, please report it on github", locking_state)
        return lock_state

    def apply_lock_state(self, car):
        """Overwrite car.status's doors lock state with the last one seen on mqtt.

        mqtt pushes changes live; the rest api is polled every ~2 min and on some cars never
        reports lockedState at all, so mqtt takes precedence whenever we have a value for it.
        """
        if car is None or car.status is None:
            return
        lock_state = self.lock_state.get(car.vin)
        if lock_state is None:
            return
        if car.status.doors_state is None:
            car.status.doors_state = DoorsState()
        car.status.doors_state.locked_state = [lock_state]
        logger.debug("lock state of %s set from mqtt: %s", car.vin, lock_state)

    def _fix_not_updated_api(self, charge_info, vin):
        if charge_info is not None and (charge_info.get('remaining_time', 0) != 0 or charge_info.get('rate', 0) != 0):
            try:
                car = self.vehicles_list.get_car_by_vin(vin=vin)
                if car and car.status.get_energy('Electric').charging.status != INPROGRESS:
                    # fix a psa server bug where charge beginning without status api being properly updated
                    logger.warning("charge begin but API isn't updated")
                    time.sleep(60)
                    self.wakeup(vin)
            except (IndexError, AttributeError, RateLimitException):
                logger.exception("on_mqtt_message:")

    def start(self):
        if self.load_otp():
            self.mqtt_client = mqtt.Client(clean_session=True, protocol=mqtt.MQTTv311)
            if environ.get("MQTT_LOG", "0") == "1":
                self.mqtt_client.enable_logger(logger=logger)
            if self._refresh_remote_token():
                # The refresh skips a token under MQTT_TOKEN_TTL old and then doesn't sign the new client in,
                # so a client started soon after a refresh (as by a rebuild) was refused with rc 5.
                self.mqtt_client.username_pw_set("IMA_OAUTH_ACCESS_TOKEN", self.remoteCredentials.access_token)
                self.mqtt_client.tls_set_context()
                self.mqtt_client.on_connect = self.__on_mqtt_connect
                self.mqtt_client.on_message = self._on_mqtt_message
                self.mqtt_client.on_disconnect = self._on_mqtt_disconnect
                self.mqtt_client.connect(MQTT_SERVER, 8885, 60)
                self.mqtt_client.loop_start()
                self.__keep_mqtt()
                return self.mqtt_client.is_connected()
        logger.error("Can't configure MQTT Client")
        return False

    def stop(self):
        if self.mqtt_client:
            logger.info("stop mqtt...")
            self.mqtt_client.on_disconnect = None
            self.mqtt_client.disconnect()
        if self.update_thread:
            self.update_thread.cancel()
            self.update_thread.join(timeout=TIMEOUT_IN_S)

    def __keep_mqtt(self):  # avoid token expiration
        if len(self.vehicles_list) > 0:
            try:
                self.wakeup(self.vehicles_list[0].vin)
            except Exception:
                logger.exception("__keep_mqtt")
        self.update_thread = threading.Timer(KEEPALIVE_PERIOD, self.__keep_mqtt)
        self.update_thread.daemon = True
        self.update_thread.start()

    def veh_charge_request(self, vin, hour, minute, charge_type):
        msg = self.mqtt_request(vin, {"program": {"hour": hour, "minute": minute}, "type": charge_type}, "/VehCharge")
        logger.info("veh_charge_request: %s", msg)
        self.publish(msg)
        return msg

    def publish(self, mqtt_request: MQTTRequest, store=True) -> bool:
        if not self._refresh_remote_token():
            logger.error("Can't publish %s: remote token refresh failed", mqtt_request.topic)
            return False
        message = mqtt_request.get_message_to_json(self.remoteCredentials.access_token)
        logger.debug("mqtt publish: %s %s", mqtt_request.topic, message)
        self.mqtt_client.publish(mqtt_request.topic, message)
        if store:
            self.last_request = mqtt_request
        return True

    def mqtt_request(self, vin, req_parameters, topic):
        return MQTTRequest(topic, vin, req_parameters, self.account_info.get_mqtt_customer_id())

    def _refresh_remote_token(self, force=False) -> bool:
        with self._lock:
            bad_remote_token = self.remoteCredentials.refresh_token is None
            if not force and not bad_remote_token and self.remoteCredentials.last_update:
                last_update: datetime = self.remoteCredentials.last_update
                if (datetime.now() - last_update).total_seconds() < MQTT_TOKEN_TTL:
                    return True
            if force and self.remote_token_last_update is not None:
                # throttle forced refreshes (e.g. one per paho reconnect attempt on rc 7):
                # a stale token makes the broker drop the socket, and paho retries at most every
                # MAX_REFRESH_DELAY seconds, so refreshing more often than that is either
                # useless (network outage: the token isn't the problem) or harmful
                # (it burns the refresh_token_now() rate limit: 6 per 30 min).
                since_last_refresh = (datetime.now() - self.remote_token_last_update).total_seconds()
                if since_last_refresh < MAX_REFRESH_DELAY:
                    logger.debug("remote token refreshed %.0fs ago, skipping forced refresh",
                                 since_last_refresh)
                    return True
            try:
                if not self.manager.refresh_token_now():
                    logger.error("Can't refresh remote token: access token refresh failed")
                    return False
                if bad_remote_token:
                    logger.warning("remote_refresh_token isn't defined")
                else:
                    res = self.manager.post(REMOTE_URL + self.account_info.client_id,
                                            json={"grant_type": "refresh_token",
                                                  "refresh_token": self.remoteCredentials.refresh_token},
                                            headers=self.headers, timeout=TIMEOUT_IN_S)
                    data = res.json()
                    logger.debug("refresh_remote_token: %s", data)
                    if "access_token" in data:
                        self.remoteCredentials.access_token = data["access_token"]
                        # The refresh_token setter does this too, but the response often has no refresh token.
                        self.remoteCredentials.last_update = datetime.now()
                        bad_remote_token = False
                        if "refresh_token" in data:
                            self.remoteCredentials.refresh_token = data["refresh_token"]
                    else:
                        logger.error("can't refresh_remote_token: %s\n Create a new one", data)
                        bad_remote_token = True
                if bad_remote_token:
                    otp_code = self.get_otp_code()
                    self._get_remote_access_token(otp_code)
                self.remote_token_last_update = datetime.now()
                return True
            except RateLimitException as e:
                logger.error("Can't refresh remote token please wait... %s", e)
                return False
            except (RequestException, KeyError, AttributeError, RemoteException, ConfigException):
                logger.exception("Can't refresh remote token, please redo otp procedure")
                return False

    def get_sms_otp_code(self):
        res = self.manager.post(
            "https://api.groupe-psa.com/applications/cvs/v4/mobile/smsCode?client_id=" + self.account_info.client_id,
            headers=self.headers, timeout=TIMEOUT_IN_S)
        logger.info("SMS code request: HTTP %s", res.status_code)
        if not res.ok:
            logger.error("SMS code request failed: HTTP %s %s", res.status_code, res.text)
            raise RemoteException(f"SMS request failed: HTTP {res.status_code} {res.text}")
        return res

    # 6 otp by day
    @rate_limit(6, 3600 * 24)
    def get_otp_code(self):
        try:
            otp_code = self.otp.get_otp_code()
        except ConfigException:
            logger.exception("get_otp_code:")
            # load_otp() re-reads otp.bin from disk: it is the ONLY recovery when the pickled
            # session is desynchronized with the server. force_new would NOT reload it (it
            # always takes the "Please redo otp config" branch and returns False), so the old
            # code retried the very session that just failed.
            if not self.load_otp():
                raise
            otp_code = self.otp.get_otp_code()
        save_otp(self.otp)
        return otp_code

    def _get_remote_access_token(self, password):
        res = self.manager.post(REMOTE_URL + self.account_info.client_id,
                                json={"grant_type": "password", "password": password},
                                headers=self.headers, timeout=TIMEOUT_IN_S)
        data = res.json()
        try:
            self.remoteCredentials.access_token = data["access_token"]
            self.remoteCredentials.refresh_token = data["refresh_token"]
        except KeyError as e:
            raise RemoteException("get_remote_access_token: bad response" + str(data)) from e
        return res

    def horn(self, vin, count):
        msg = self.mqtt_request(vin, {"nb_horn": count, "action": "activate"}, "/Horn")
        logger.info(msg)
        self.publish(msg)

    def lights(self, vin, duration: int):
        msg = self.mqtt_request(vin, {"action": "activate", "duration": duration}, "/Lights")
        logger.info(msg)
        self.publish(msg)

    @rate_limit(6, 60 * 20)
    def wakeup(self, vin):
        logger.info("ask wakeup to %s", vin)
        msg = self.mqtt_request(vin, {"action": "state"}, "/VehCharge/state")
        logger.info(msg)
        self.publish(msg)
        return True

    def lock_door(self, vin, lock: bool):
        if lock:
            value = "lock"
        else:
            value = "unlock"

        msg = self.mqtt_request(vin, {"action": value}, "/Doors")
        logger.info(msg)
        self.publish(msg)
        return True

    def preconditioning(self, vin, activate: bool):
        if activate:
            value = "activate"
        else:
            value = "deactivate"
        if vin in self.precond_programs:
            programs = self.precond_programs[vin]
        else:
            programs = DEFAULT_PRECONDITIONING_PROGRAM
        msg = self.mqtt_request(vin, {"asap": value, "programs": programs}, "/ThermalPrecond")
        logger.info("Preconditioning: %s", msg)
        self.publish(msg)
        return True

    def get_preconditioning_programs(self, vin) -> Optional[dict]:
        return self.precond_programs.get(vin)

    def set_preconditioning_programs(self, vin, programs: dict):
        validate_preconditioning_programs(programs)
        # the car only accepts asap and programs together, so resend the current asap state
        # to avoid stopping a running preconditioning
        value = "activate" if self.precond_asap.get(vin, False) else "deactivate"
        msg = self.mqtt_request(vin, {"asap": value, "programs": programs}, "/ThermalPrecond")
        logger.info("Preconditioning programs: %s", msg)
        if not self.publish(msg):
            return False
        # only take the programs over once the car accepted them, a sleeping or unreachable car drops them
        self.pending_precond_programs[vin] = (msg, programs)
        return True

    def load_otp(self, force_new=False):
        otp_session = load_otp()
        if otp_session is None or force_new:
            logger.error("Please redo otp config")
            return False
        self.otp = otp_session
        return True

    def change_charge_hour(self, vin, hour, miinute):
        self.veh_charge_request(vin, hour, miinute, DELAYED_CHARGE)
        return True

    def charge_now(self, vin, now):
        if now:
            charge_type = IMMEDIATE_CHARGE
        else:
            charge_type = DELAYED_CHARGE
        hour, minute = self.get_charge_hour(vin)
        res = self.veh_charge_request(vin, hour, minute, charge_type)
        logger.info("charge_now: %s", res)
        return True

    def get_charge_hour(self, vin):
        hour_str = self.vehicles_list.get_car_by_vin(vin).status.get_energy('Electric').charging.next_delayed_time
        try:
            return parse_hour(hour_str)[:2]
        except IndexError:
            logger.exception("Can't get charge hour: %s", hour_str)
            return None


PRECONDITIONING_PROGRAM_NAMES = ("program1", "program2", "program3", "program4")
API_WEEK_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
API_START_PATTERN = re.compile(r"^PT(?:(\d+)H)?(?:(\d+)M)?$")


def parse_api_date(value) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None


def programs_from_api(api_programs) -> Optional[dict]:
    """Convert rest api programs (slot, start "PT9H10M", day names) to the mqtt format."""
    programs = {}
    try:
        for api_program in api_programs:
            start = API_START_PATTERN.match(api_program["start"])
            days = api_program.get("occurence", {}).get("day", [])
            programs["program%d" % api_program["slot"]] = {
                "day": [1 if day in days else 0 for day in API_WEEK_DAYS],
                "hour": int(start.group(1) or 0),
                "minute": int(start.group(2) or 0),
                "on": 1 if api_program["enabled"] else 0,
            }
        validate_preconditioning_programs(programs)
    except (KeyError, TypeError, AttributeError, ValueError):
        return None
    return programs


def validate_preconditioning_programs(programs: dict):
    if not isinstance(programs, dict) or set(programs.keys()) != set(PRECONDITIONING_PROGRAM_NAMES):
        raise ValueError("programs must contain exactly %s" % ", ".join(PRECONDITIONING_PROGRAM_NAMES))
    for name, program in programs.items():
        day = program.get("day")
        if not isinstance(day, list) or len(day) != 7 or any(d not in (0, 1) for d in day):
            raise ValueError("%s.day must be a list of seven 0/1 values" % name)
        if program.get("hour") not in range(24) or program.get("minute") not in range(60):
            raise ValueError("%s needs hour 0-23 and minute 0-59" % name)
        if program.get("on") not in (0, 1):
            raise ValueError("%s.on must be 0 or 1" % name)
