import json
import threading
from copy import copy
from datetime import datetime, timedelta, timezone
from json import JSONEncoder
from hashlib import md5
from sqlite3.dbapi2 import IntegrityError
from urllib.parse import parse_qs, urlsplit

from oauth2_client.credentials_manager import ServiceInformation
from urllib3.exceptions import HTTPError

from psa_car_controller.psa.connected_car_api.api.vehicles_api import VehiclesApi
from psa_car_controller.psa.connected_car_api.rest import ApiException
from psa_car_controller.psacc.model.car import Cars, Car
from psa_car_controller.psacc.application.charging import Charging
from psa_car_controller.psa.AccountInformation import AccountInformation
from psa_car_controller.psa.RemoteClient import RemoteClient
from psa_car_controller.psa.RemoteCredentials import RemoteCredentials
from psa_car_controller.psa.oauth import OpenIdCredentialManager, Oauth2PSACCApiConfig, OauthAPIClient
from .ecomix import Ecomix
from psa_car_controller.psa.constants import realm_info, AUTHORIZE_SERVICE

from .abrp import Abrp
from psa_car_controller.psacc.repository.db import Database
from psa_car_controller.common.mylogger import CustomLogger

SCOPE = ['openid profile']
CARS_FILE = "cars.json"
DEFAULT_CONFIG_FILENAME = "config.json"

logger = CustomLogger.getLogger(__name__)


class PSAClient:
    def connect(self, code: str):
        self.manager.connect_with_code(code)

    # pylint: disable=too-many-arguments,too-many-positional-arguments
    def __init__(self, refresh_token, client_id, client_secret, remote_refresh_token, customer_id, realm, country_code,
                 brand=None, proxies=None, weather_api=None, abrp=None, co2_signal_api=None):
        self.realm = realm
        self.service_information = ServiceInformation(AUTHORIZE_SERVICE[self.realm],
                                                      realm_info[self.realm]['oauth_url'],
                                                      client_id,
                                                      client_secret,
                                                      SCOPE, True)
        self.client_id = client_id
        self.country_code = country_code
        self.manager = OpenIdCredentialManager.create(self.service_information,
                                                      realm_info[self.realm]["scheme"], self.country_code)
        self.api_config = Oauth2PSACCApiConfig()
        self.api_config.set_refresh_callback(self.manager.refresh_token_now)
        self.api_config.set_manager(self.manager)
        self.manager.refresh_token = refresh_token
        self.account_info = AccountInformation(client_id, customer_id, realm, country_code)
        self.remote_access_token = None
        self.vehicles_list = Cars.load_cars(CARS_FILE)
        self.customer_id = customer_id
        self._config_hash = None
        self._config_lock = threading.Lock()
        self.api_config.verify_ssl = True
        self.api_config.api_key['client_id'] = self.client_id
        self.api_config.api_key['x-introspect-realm'] = self.realm
        self.remote_token_last_update = None
        self._record_enabled = False
        self.weather_api = weather_api
        self.brand = brand
        self.info_callback = []
        self.info_refresh_rate = 120
        if abrp is None:
            self.abrp = Abrp()
        else:
            self.abrp: Abrp = Abrp(**abrp)
        self.set_proxies(proxies)
        self.config_file = DEFAULT_CONFIG_FILENAME
        Ecomix.co2_signal_key = co2_signal_api
        self.refresh_thread: threading.Timer = None
        # a refresh replaces the refresh token: write it to disk right away. Left to the periodic save,
        # a restart in between reloads the previous one, which the server then rejects (invalid_grant).
        self.manager.refresh_callbacks.append(self.save_config)
        remote_credentials = RemoteCredentials(remote_refresh_token)
        remote_credentials.update_callbacks.append(self.save_config)
        self.remote_client = RemoteClient(self.account_info,
                                          self.vehicles_list,
                                          self.manager,
                                          remote_credentials)

    @property
    def vehicles_history(self):
        return self.vehicles_list.vehicles_history

    def get_app_name(self):
        return realm_info[self.realm]['app_name']

    def api(self) -> VehiclesApi:
        self.api_config.access_token = self.manager.access_token
        api_instance = VehiclesApi(OauthAPIClient(self.api_config))
        return api_instance

    def set_proxies(self, proxies):
        if proxies is None:
            proxies = {"http": '', "https": ''}
            self.api_config.proxy = None
        else:
            self.api_config.proxy = proxies['http']
            self.abrp.proxies = proxies
        self.manager.proxies = proxies

    def get_vehicle_info(self, vin, cache=False):
        res = None
        car = self.vehicles_list.get_car_by_vin(vin)
        if cache and car.status is not None:
            res = car.status
        else:
            for _ in range(0, 2):
                try:
                    res = self.api().get_vehicle_status(car.vehicle_id)
                    if res is not None:
                        car.status = res
                        # a new status wipes anything mqtt filled in, so put it back
                        self.remote_client.apply_lock_state(car)
                        if self._record_enabled:
                            self.record_info(car)
                        return res
                except (ApiException, HTTPError) as ex:
                    logger.error("get_vehicle_info: ApiException: %s", ex, exc_info_debug=True)
        return res

    def __refresh_vehicle_info(self):
        if self.info_refresh_rate is not None:
            if self.refresh_thread and self.refresh_thread.is_alive():
                logger.debug("refresh_vehicle_info: precedent task still alive")
                self.refresh_thread.cancel()
            self.refresh_thread = threading.Timer(self.info_refresh_rate, self.__refresh_vehicle_info)
            self.refresh_thread.daemon = True
            self.refresh_thread.start()
            try:
                logger.debug("refresh_vehicle_info")
                for car in self.vehicles_list:
                    self.get_vehicle_info(car.vin)
                for callback in self.info_callback:
                    callback()
            except BaseException:
                logger.exception("refresh_vehicle_info: ")

    def start_refresh_thread(self):
        if self.refresh_thread is None:
            self.__refresh_vehicle_info()

    @staticmethod
    def _continuation_token(page):
        links = getattr(page, "links", None)
        next_link = getattr(links, "next", None)
        if next_link is None:
            return None
        href = getattr(next_link, "href", None)
        if not isinstance(href, str):
            raise ValueError("Unsupported vehicles continuation link")
        parsed = urlsplit(href)
        if (parsed.scheme not in ("", "http", "https") or parsed.fragment
                or (parsed.netloc and not parsed.scheme)
                or not parsed.path.endswith("/user/vehicles")):
            raise ValueError("Unsupported vehicles continuation link")
        query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True)
        tokens = query.get("pageToken")
        if set(query) != {"pageToken"} or tokens is None or len(tokens) != 1 or not tokens[0]:
            raise ValueError("Unsupported vehicles continuation token")
        return tokens[0]

    def _discover_vehicles(self, api):
        page = api.get_vehicles_by_device()
        discovered = []
        continuation_tokens = set()
        while True:
            embedded = getattr(page, "embedded", None)
            vehicles = getattr(embedded, "vehicles", None)
            if not isinstance(vehicles, list):
                raise ValueError("Invalid vehicles page")
            discovered.extend(vehicles)
            token = self._continuation_token(page)
            if token is None:
                return discovered
            if token in continuation_tokens:
                raise ValueError("Repeated vehicles continuation token")
            continuation_tokens.add(token)
            page = api.get_vehicles_by_device(page_token=token)

    def _stage_vehicles(self, discovered):
        discovered_vins = {vehicle.vin for vehicle in discovered}
        if any(not isinstance(vin, str) or not vin for vin in discovered_vins):
            raise ValueError("Invalid vehicle VIN")
        existing_by_vin = {car.vin: car for car in self.vehicles_list}
        staged = copy(self.vehicles_list)
        staged[:] = []
        staged.vehicles_history = dict(self.vehicles_list.vehicles_history)
        for vehicle in discovered:
            existing = existing_by_vin.get(vehicle.vin)
            if existing is None:
                car = Car(vehicle.vin, vehicle.id, vehicle.brand, vehicle.label)
            else:
                # Retain shared metadata and status, but stage ID changes until
                # the new inventory has been persisted successfully.
                car = copy(existing)
                if car.vehicle_id != vehicle.id:
                    logger.warning("Vehicle ID changed !")
                    car.vehicle_id = vehicle.id
            staged.add(car)
        for vin, car in existing_by_vin.items():
            if vin not in discovered_vins:
                staged.vehicles_history[vin] = car
        for vin in discovered_vins:
            staged.vehicles_history.pop(vin, None)
        return staged, existing_by_vin

    def _commit_vehicles(self, staged, existing_by_vin):
        committed = []
        for staged_car in staged:
            existing = existing_by_vin.get(staged_car.vin)
            if existing is None:
                committed.append(staged_car)
            else:
                existing.vehicle_id = staged_car.vehicle_id
                committed.append(existing)
        self.vehicles_list[:] = committed
        self.vehicles_list.vehicles_history.clear()
        self.vehicles_list.vehicles_history.update(staged.vehicles_history)

    def get_vehicles(self):
        # Discovery and inventory writes share one lock so an older discovery cannot
        # overwrite a newer result. Nothing shared is mutated until every page and
        # the staged atomic save have succeeded.
        with self.vehicles_list.lock:
            try:
                discovered = self._discover_vehicles(self.api())
                staged, existing_by_vin = self._stage_vehicles(discovered)
                staged.save_cars()
                self._commit_vehicles(staged, existing_by_vin)
            except (ApiException, HTTPError, ValueError, TypeError, AttributeError, OSError):
                logger.exception("get_vehicles:")
                return None
            return self.vehicles_list

    def get_charge_status(self, vin):
        data = self.get_vehicle_info(vin)
        status = data.get_energy('Electric').charging.status
        return status

    def save_config(self, name=None, force=False):
        with self._config_lock:
            if name is None:
                name = self.config_file
            config_str = json.dumps(self, cls=PSAClientEncoder, sort_keys=True, indent=4).encode("utf8")
            new_hash = md5(config_str).hexdigest()
            if force or self._config_hash != new_hash:
                with open(name, "wb") as f:
                    f.write(config_str)
                self._config_hash = new_hash
                logger.info("save config change")

    @staticmethod
    def load_config(name="config.json"):
        with open(name, "r", encoding="utf-8") as f:
            config_str = f.read()
            config = {**json.loads(config_str)}
            if "country_code" not in config:
                config["country_code"] = input("What is your country code ? (ex: FR, GB, DE, ES...)\n")
            for new_el in ["abrp", "co2_signal_api"]:
                if new_el not in config:
                    config[new_el] = None
            psacc = PSAClient(**config)
            psacc.config_file = name
            return psacc

    def set_record(self, value: bool):
        self._record_enabled = value

    def record_info(self, car: Car):  # pylint: disable=too-many-locals
        mileage = car.status.timed_odometer.mileage
        level = car.status.get_energy('Electric').level
        level_fuel = car.status.get_energy('Fuel').level
        if car.is_thermal():
            charge_date = car.status.get_energy('Fuel').updated_at
        else:
            charge_date = car.status.get_energy('Electric').updated_at
        moving = car.status.kinetic.moving

        longitude = car.status.last_position.geometry.coordinates[0]
        latitude = car.status.last_position.geometry.coordinates[1]
        altitude = car.status.last_position.geometry.coordinates[2]
        date = car.status.last_position.properties.updated_at
        if date is None or date < datetime.now(timezone.utc) - timedelta(days=1):  # if position isn't updated
            date = charge_date

        temp = getattr(getattr(getattr(car.status, "environment", None), "air", None), "temp", None)

        logger.debug("vin:%s longitude:%s latitude:%s date:%s mileage:%s level:%s charge_date:%s level_fuel:"
                     "%s moving:%s temp:%s", car.vin, longitude, latitude, date, mileage, level, charge_date,
                     level_fuel, moving, temp)
        Database.record_position(self.weather_api, car.vin, mileage, latitude, longitude, altitude, date, level,
                                 level_fuel, moving, temp)
        self.abrp.call(car, Database.get_last_temp(car.vin))
        if car.has_battery():
            electric_energy_status = car.status.get_energy('Electric')
            try:
                charging_status = electric_energy_status.charging.status
                charging_mode = electric_energy_status.charging.charging_mode
                charging_rate = electric_energy_status.charging.charging_rate
                autonomy = electric_energy_status.autonomy
                Charging.record_charging(car, charging_status, charge_date, level, latitude, longitude,
                                         self.country_code,
                                         charging_mode, charging_rate, autonomy, mileage)
                logger.debug("charging_status:%s ", charging_status)
            except AttributeError as ex:
                logger.error("charging status not available from api")
                logger.debug(ex)
            try:
                soh = electric_energy_status.battery.health.resistance
                Database.record_battery_soh(car.vin, charge_date, soh)
            except IntegrityError:
                logger.debug("SOH already recorded")
            except AttributeError as ex:
                logger.debug("Failed to record SOH: %s", ex)

    def __iter__(self):
        for key, value in self.__dict__.items():
            yield key, value


class PSAClientEncoder(JSONEncoder):

    def default(self, mp: PSAClient):  # pylint: disable=arguments-renamed
        mpd = {"proxies": mp.manager.proxies,
               "refresh_token": mp.manager.refresh_token,
               "client_secret": mp.service_information.client_secret,
               "abrp": dict(mp.abrp),
               "remote_refresh_token": mp.remote_client.remoteCredentials.refresh_token,
               "customer_id": mp.account_info.customer_id,
               "client_id": mp.account_info.client_id,
               "realm": mp.account_info.realm,
               "country_code": mp.account_info.country_code,
               "weather_api": mp.weather_api,
               "co2_signal_api": Ecomix.co2_signal_key
               }
        return mpd
