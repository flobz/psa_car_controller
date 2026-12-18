import argparse
import atexit
import logging
import socket
import sys
import threading
from datetime import datetime, timezone
from os import path
from typing import Optional

import psa_car_controller

from .charge_control import ChargeControls
from .charging import Charging
from psa_car_controller.psacc.repository.config_repository import ConfigRepository
from psa_car_controller.psacc.repository.db import Database
from psa_car_controller.psacc.utils.utils import Singleton
from .psa_client import PSAClient
from psa_car_controller.common.mylogger import my_logger
from psa_car_controller.psa.otp.otp import CONFIG_NAME as OTP_CONFIG_NAME, ConfigException
from psa_car_controller import __version__

DEFAULT_NAME = "config.json"

logger = logging.getLogger(__name__)


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("-f", "--config", help="config file, default file: config.json", default="config.json")
    parser.add_argument("-c", "--charge-control", help="enable charge control, default charge_config.json",
                        const="charge_config.json", nargs='?', metavar='charge config file')
    parser.add_argument("-d", "--debug", help="enable debug", const=10, default=20, nargs='?',
                        metavar='Debug level number or name')
    parser.add_argument("-l", "--listen", help="change server listen address", default="127.0.0.1", metavar="IP")
    parser.add_argument("-p", "--port", help="change server listen port", default="5000")
    parser.add_argument("-r", "--record", help="save vehicle data to db", action='store_true')
    parser.add_argument("-R", "--refresh", help="refresh vehicles status every x min", type=int)
    parser.add_argument("--remote-disable", help="disable remote control", action='store_true')
    parser.add_argument("--offline", help="offline limited mode", action='store_true')
    parser.add_argument("--web-conf", help="ignore if config files not existing yet", action='store_true')
    parser.add_argument("-b", "--base-path", help="base path for web app", default="/")
    parser.add_argument('--version', action='version', version='PSACC {}'.format(psa_car_controller.__version__))

    return parser.parse_args()


class PSACarController(metaclass=Singleton):
    def __init__(self):
        self.args = parse_args()
        self.myp: PSAClient
        self.chc: ChargeControls = None
        self.config_name = DEFAULT_NAME
        self.is_good: bool = True
        self.offline = self.args.offline
        self.remote_control = not (self.args.remote_disable or self.offline)
        self.config = ConfigRepository.read_config()

    def start_remote_control(self):
        if self.args.remote_disable:
            logger.info("mqtt disabled")
        elif not self.args.web_conf or path.isfile(OTP_CONFIG_NAME):
            if self.myp.remote_client.mqtt_client is not None:
                self.myp.remote_client.stop()
            try:
                self.myp.remote_client.start()
                if self.args.charge_control:
                    self.chc = ChargeControls.load_config(self.myp, name=self.args.charge_control)
                    self.chc.init()
                    self.myp.start_refresh_thread()
            except (socket.timeout, ConnectionResetError):
                logger.exception(
                    "Can't connect to mqtt broker your are not connected to internet or PSA MQTT server is "
                    "down !")
            except ConfigException as e:
                logger.error("start_remote_control failed redo otp config: %s", e)

    def load_app(self) -> bool:
        my_logger(handler_level=int(self.args.debug))

        logger.info("App version %s", __version__)
        if self.args.config:
            self.config_name = self.args.config
        if path.isfile(self.config_name):
            previous = getattr(self, "myp", None)
            if previous is not None:
                # A new sign-in reloads the app: stop the old client, or it keeps refreshing with its dead token.
                previous.stop()
            self.myp = PSAClient.load_config(name=self.config_name)
        elif self.args.web_conf:
            logger.error("No config file")
            self.is_good = False
            return False
        else:
            raise FileNotFoundError(self.config_name)
        if not Database.check_db_access():
            sys.exit(1)
        atexit.register(self.save_config)
        self.myp.set_record(self.args.record)
        Charging.elec_price = self.config.Electricity_config
        if self.args.offline:
            logger.info("offline mode")
            self.is_good = True
        else:
            self.is_good = False
            self.is_good = self.myp.manager.refresh_token_now()
            if self.is_good:
                logger.info(str(self.myp.get_vehicles()))
            else:
                if self.args.web_conf:
                    logger.error("Please reconnect by going to config web page")
                else:
                    logger.error("Connection need to be updated, Please redo authentication process.")
            if self.args.refresh:
                self.myp.info_refresh_rate = self.args.refresh * 60
                if self.is_good:
                    self.myp.start_refresh_thread()
            if self.is_good:
                self.start_remote_control()
            elif not self.args.web_conf:
                raise ConnectionError
        self.save_config()
        return True

    def signed_out_since(self) -> Optional[float]:
        """When the car account refused psacc's refresh token (a time.time() value), or None while signed in."""
        manager = getattr(getattr(self, "myp", None), "manager", None)
        return getattr(manager, "signed_out_since", None)

    def status(self) -> dict:
        """Whether psacc is signed in to the car account and connected for remote control, for monitoring."""
        myp = getattr(self, "myp", None)
        since = self.signed_out_since()
        mqtt_client = getattr(getattr(myp, "remote_client", None), "mqtt_client", None)
        return {
            "configured": myp is not None,
            "signed_in": bool(self.is_good and myp is not None and since is None),
            "signed_out_since": datetime.fromtimestamp(since, timezone.utc).isoformat() if since else None,
            "mqtt_connected": bool(mqtt_client is not None and mqtt_client.is_connected()),
        }

    def save_config(self):
        threading.Timer(30, self.save_config).start()
        self.myp.save_config(self.config_name)
