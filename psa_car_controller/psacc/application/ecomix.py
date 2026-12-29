import logging
from datetime import datetime, timedelta
from statistics import mean, StatisticsError
import xml.etree.ElementTree as ElT
import numbers
from typing import Union

import requests
import reverse_geocode
from pytz import UTC, timezone
from requests import RequestException

CO2_SIGNAL_REQ_INTERVAL = 600
CO2_SIGNAL_URL = "https://api.electricitymaps.com"
TIMEOUT_IN_S = 10
FRENCH_TIMEZONE = timezone("Europe/Paris")
logger = logging.getLogger(__name__)


class Ecomix:
    _cache = {}
    co2_signal_key = None

    @staticmethod
    def get_data_france(start: datetime, end: datetime) -> Union[float, None]:
        # eco2mix gives 96 values a day, one for each quarter of an hour in French time
        start_str = start.astimezone(FRENCH_TIMEZONE).strftime("%d/%m/%Y")
        end_str = end.astimezone(FRENCH_TIMEZONE).strftime("%d/%m/%Y")
        try:
            res = requests.get(
                f"https://eco2mix.rte-france.com/curves/eco2mixWeb?type=co2&&dateDeb={start_str}"
                f"&dateFin={end_str}&mode=NORM",
                headers={
                    "Origin": "https://www.rte-france.com",
                    "Referer": "https://www.rte-france.com/eco2mix/les-emissions-de-co2-par-kwh-produit-en-france",
                },
                timeout=TIMEOUT_IN_S
            )
        except RequestException:
            logger.exception("get_data_france: ")
            return None
        etree = ElT.fromstring(res.text)
        values = {(day.attrib["date"], int(valeur.attrib["periode"])): valeur.text
                  for day in etree.iter("mixtr") for valeur in day.iter("valeur")}
        co2_per_kw = []
        # each quarter is converted on its own, because French time goes back one hour in autumn
        quarter = start.replace(minute=start.minute // 15 * 15, second=0, microsecond=0)
        while quarter < end:
            french_time = quarter.astimezone(FRENCH_TIMEZONE)
            period = (french_time.strftime("%Y-%m-%d"), french_time.hour * 4 + french_time.minute // 15)
            if period in values:
                co2_per_kw.append(int(values[period]))
            quarter += timedelta(minutes=15)
        try:
            return mean(co2_per_kw)
        except StatisticsError:
            logger.error("Can't get CO2 value between %s %s", start, end)
            return None

    @staticmethod
    def get_data_from_co2_signal(latitude, longitude, country_code_default):
        if Ecomix.co2_signal_key is not None:
            try:
                now = datetime.utcnow().replace(tzinfo=UTC)
                country_code = Ecomix.get_country(latitude, longitude, country_code_default)
                if country_code is None:
                    logger.warning("Can't find country for %s %s", latitude, longitude)
                    return False
                if country_code not in Ecomix._cache:
                    Ecomix._cache[country_code] = []
                elif len(Ecomix._cache[country_code]) > 0 and \
                        (now - Ecomix._cache[country_code][-1][0]).total_seconds() < CO2_SIGNAL_REQ_INTERVAL:
                    return False
                res = requests.get(CO2_SIGNAL_URL + "/v3/carbon-intensity/latest",
                                   headers={"auth-token": Ecomix.co2_signal_key},
                                   params={"zone": country_code},
                                   timeout=TIMEOUT_IN_S)
                if res.status_code != 200:
                    return False

                data = res.json()
                value = data["carbonIntensity"]
                if not isinstance(value, numbers.Number):
                    logger.error("carbonIntensity invalid value: '%s'", value)
                    return False
                Ecomix._cache[country_code].append([now, value])
                return True
            except (NameError, KeyError):
                logger.debug("ecomix:", exc_info=True)
                return False
        else:
            return False

    @staticmethod
    def clean_cache():
        max_date = datetime.utcnow().replace(tzinfo=UTC) - timedelta(days=1)
        for values in Ecomix._cache.values():
            values[:] = [x for x in values if max_date < x[0]]

    @staticmethod
    def get_co2_from_signal_cache(start: datetime, end: datetime, country_code):
        Ecomix.clean_cache()
        co2_per_kw = []
        for row in Ecomix._cache.get(country_code, []):
            if start < row[0] < end:
                co2_per_kw.append(row[1])
        if len(co2_per_kw) == 0:
            return None
        return mean(co2_per_kw)

    @staticmethod
    def get_country(latitude, longitude, country_code_default):
        try:
            location = reverse_geocode.search([(latitude, longitude)])[0]
            country_code = location["country_code"]
            return country_code
        except (UnicodeDecodeError, IndexError, ValueError):
            logger.error("Can't find country for %s %s", latitude, longitude)
            # return None
            country_code = country_code_default
            logger.warning("Using country of origin : %s (wrong co2 when traveling abroad)", country_code)
            return country_code

    @staticmethod
    def get_co2_per_kw(start: datetime, end: datetime, latitude, longitude, country_code_default):
        co2_per_kw = None
        country_code = Ecomix.get_country(latitude, longitude, country_code_default)
        if country_code is None:
            return None
        if Ecomix.co2_signal_key is not None:
            co2_per_kw = Ecomix.get_co2_from_signal_cache(start, end, country_code)
        elif country_code == 'FR':
            co2_per_kw = Ecomix.get_data_france(start, end)
        return co2_per_kw
