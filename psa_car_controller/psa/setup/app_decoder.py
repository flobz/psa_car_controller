#!/usr/bin/env python3
import json
import logging
import re
import traceback
import uuid

import requests

from psa_car_controller.psa.constants import BRAND
from psa_car_controller.psa.setup.apk_parser import ApkParser
from psa_car_controller.psa.setup.github import urlretrieve_from_github
from psa_car_controller.psacc.application.car_controller import PSACarController
from psa_car_controller.psacc.application.psa_client import PSAClient
from psa_car_controller.psacc.application.charge_control import ChargeControl, ChargeControls

logger = logging.getLogger(__name__)

GITHUB_USER = "flobz"
GITHUB_REPO = "psa_apk"
TIMEOUT_IN_S = 30


def get_content_from_apk(filename: str, country_code: str) -> ApkParser:
    urlretrieve_from_github(GITHUB_USER, GITHUB_REPO, "", filename)
    apk_parser = ApkParser(filename, country_code)
    apk_parser.retrieve_content_from_apk()
    return apk_parser


class InitialSetup:
    def __init__(self, package_name, client_email, client_password, country_code):
        self.package_name = package_name
        filename = package_name.split(".")[-1] + ".apk"
        apk_parser = get_content_from_apk(filename, country_code)
        self.culture = apk_parser.culture
        self.site_code = apk_parser.site_code
        self.client_id = apk_parser.client_id
        self.client_secret = apk_parser.client_secret
        self.version = apk_parser.version
        self.country_code = country_code
        self.user_info = None
        self.customer_id = None
        try:
            res = requests.post(apk_parser.host_brandid_prod + "/GetAccessToken",
                                headers={
                                    "Connection": "Keep-Alive",
                                    "Content-Type": "application/json",
                                    "User-Agent": "okhttp/2.3.0"
                                },
                                params={"jsonRequest": json.dumps(
                                    {"siteCode": apk_parser.site_code, "culture": "fr-FR", "action": "authenticate",
                                     "fields": {"USR_EMAIL": {"value": client_email},
                                                "USR_PASSWORD": {"value": client_password}}
                                     }
                                )},
                                timeout=TIMEOUT_IN_S
                                )
            data = res.json()
            if token := data.get("accessToken"):
                self.token = token
            elif token := data.get("token"):
                self.token = token
            else:
                raise ConnectionError("No access token in response:", res.text)
        except ConnectionError as e:
            raise e
        except Exception as ex:
            msg = traceback.format_exc() + f"\nHOST_BRANDID : {apk_parser.host_brandid_prod} " \
                f"sitecode: {apk_parser.site_code}"
            try:
                msg += res.text
            except BaseException:
                pass
            logger.error(msg)
            raise ConnectionError(msg) from ex

        # Psacc
        self.user_info = self.__fetch_user_info()
        if not self.user_info.get("id"):
            self.customer_id = None
        else:
            self.customer_id = BRAND[self.package_name]["brand_code"] + "-" + self.user_info["id"]

        self.psacc = PSAClient(None, self.client_id, self.client_secret,
                               None, self.customer_id, BRAND[self.package_name]["realm"],
                               self.country_code, BRAND[self.package_name]["brand_code"])

    def __fetch_user_info(self):
        try:
            res2 = requests.post(
                f"https://mw-{BRAND[self.package_name]['brand_code'].lower()}-m2c.mym.awsmpsa.com/api/v1/user",
                params={
                    "culture": self.culture,
                    "width": 1080,
                    "version": self.version
                },
                data=json.dumps({"site_code": self.site_code, "ticket": self.token}),
                headers={
                    "Connection": "Keep-Alive",
                    "Content-Type": "application/json;charset=UTF-8",
                    "Source-Agent": "App-Android",
                    "Token": self.token,
                    "User-Agent": "okhttp/4.8.0",
                    "Version": self.version
                },
                cert=("certs/public.pem", "certs/private.pem"),
                timeout=TIMEOUT_IN_S
            )

            res_dict = res2.json()["success"]
        except Exception as ex:
            msg = traceback.format_exc()
            try:
                msg += res2.text
            except BaseException:
                pass
            logger.error(msg)
            raise ConnectionError(msg) from ex
        return res_dict

    def _association_customer(self):
        response = requests.get(
            "https://api.groupe-psa.com/applications/cvs/v4/mauv/car-associations",
            params={"client_id": self.client_id, "locale": self.culture.replace("_", "-")},
            headers={
                "Authorization": "Bearer " + self.psacc.manager.access_token,
                "x-introspect-realm": self.psacc.realm,
                "x-transaction-id": str(uuid.uuid4()),
                "Accept": "application/hal+json",
                "User-Agent": "okhttp/4.8.0",
            },
            timeout=TIMEOUT_IN_S,
            allow_redirects=False,
        )
        if response.status_code != 200:
            raise ConnectionError(f"Vehicle association lookup returned HTTP {response.status_code}.")
        rows = response.json()
        if not isinstance(rows, list) or not rows:
            raise ValueError("No vehicle associations returned. Check vehicle pairing in the brand app.")
        brand_code = BRAND[self.package_name]["brand_code"]
        customers = set()
        for row in rows:
            customer = row.get("customer") if isinstance(row, dict) else None
            if not isinstance(customer, str) or not re.fullmatch(r"[A-Z]{2}-ACNT[0-9]+", customer):
                raise ValueError(f"Unrecognized association customer format: {customer!r}")
            # The association returns the remote prefix (e.g. OV); store the local brand code.
            customers.add(brand_code + "-" + customer.split("-", 1)[1])
        if len(customers) != 1:
            raise ValueError("Vehicle associations returned multiple customer IDs.")
        return customers.pop()

    def connect(self, code, config_prefix=""):
        self.psacc.config_file = config_prefix + "config.json"
        self.psacc.connect(code)
        if self.customer_id is None:
            self.customer_id = self._association_customer()
            self.psacc.customer_id = self.customer_id
            self.psacc.account_info.customer_id = self.customer_id
        self.psacc.save_config(name=config_prefix + "config.json")
        res = self.psacc.get_vehicles()

        if res is None:
            raise ConnectionError("Vehicle discovery failed; check your account connection and try again.")
        if len(res) == 0:
            raise ValueError(
                "No vehicle in your account is compatible with this API, you vehicle is probably too old...")

        for vehicle in self.user_info["vehicles"]:
            if vin := vehicle.get("vin"):
                car = self.psacc.vehicles_list.get_car_by_vin(vin)
                if car is not None and "short_label" in vehicle and car.label == "unknown":
                    car.label = vehicle["short_label"].split(" ")[-1]  # remove new, nouvelle, neu word....
        self.psacc.vehicles_list.save_cars()

        logger.info("\nYour vehicles: %s", res)

        # Charge control
        charge_controls = ChargeControls(config_prefix + "charge_config.json")
        for vehicle in res:
            chc = ChargeControl(self.psacc, vehicle.vin, 100, [0, 0])
            charge_controls[vehicle.vin] = chc
        charge_controls.save_config()
        app = PSACarController()
        if app.load_app() and app.is_good:
            app.start_remote_control()
