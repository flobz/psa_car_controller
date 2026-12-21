import json
import logging
import os
import tempfile
import threading
from copy import copy
from .car_status import CarStatus
from ..repository.car_model import CarModelRepository

logger = logging.getLogger(__name__)


# pylint: disable=too-many-arguments,too-many-positional-arguments
class Car:
    def __init__(self, vin, vehicle_id, brand, label=None, battery_power=None, fuel_capacity=None,
                 max_elec_consumption=None, max_fuel_consumption=None, abrp_name=None):
        self.vin = vin
        model = None
        if label is not None:
            model = CarModelRepository().find_model_by_name(label)
        if model is None:
            model = CarModelRepository().find_model_by_vin(self.vin)
            label = model.name
        self.vehicle_id = vehicle_id
        self.label = label
        self.brand = brand
        self._status = None
        self.abrp_name = abrp_name or model.abrp_name
        self.battery_power = battery_power or model.battery_power
        self.fuel_capacity = fuel_capacity or model.fuel_capacity
        self.max_elec_consumption = max_elec_consumption or model.max_elec_consumption  # kwh/100Km
        self.max_fuel_consumption = max_fuel_consumption or model.max_fuel_consumption  # L/100Km

    def set_model_name(self, name):
        self.label = name

    def is_electric(self) -> bool:
        return self.fuel_capacity == 0 and self.battery_power > 0

    def is_thermal(self) -> bool:
        return self.fuel_capacity > 0 and self.battery_power == 0

    def is_hybrid(self) -> bool:
        return self.fuel_capacity > 0 and self.battery_power > 0

    def has_battery(self):
        return self.battery_power > 0

    def has_fuel(self):
        return self.fuel_capacity > 0

    def get_status(self):
        if self.status is not None:
            return self.status
        logger.error("status of %s is None", self.vin)
        raise ValueError("status of {} is None".format(self.vin))

    @classmethod
    def from_json(cls, data: dict):
        return cls(**data)

    def to_dict(self):
        car_dict = copy(self.__dict__)
        car_dict.pop("_status")
        return car_dict

    def __str__(self):
        return str(self.to_dict())

    def get_abrp_name(self):
        if self.abrp_name is not None:
            return self.abrp_name
        raise ValueError("ABRP model is not set")

    @property
    def status(self) -> CarStatus:
        return self._status

    @status.setter
    def status(self, value: CarStatus):
        self._status = value
        if self._status is not None and self.status.__class__ != CarStatus:
            self._status.__class__ = CarStatus
            self._status.correct(self.is_electric())

    def get_charge_speed(self, diff_elvel, duration_in_sec) -> float:
        duration_in_hour = duration_in_sec / 3600
        charged_kw = self.battery_power * diff_elvel / 100
        kw_hour = charged_kw / duration_in_hour
        return kw_hour


class Cars(list):
    def __init__(self, *args):
        list.__init__(self, *args)
        self.config_filename = "cars.json"
        self.vehicles_history = {}
        self.lock = threading.RLock()

    def get_car_by_vin(self, vin) -> Car:
        for car in self:
            if car.vin == vin:
                return car
        return None

    def get_car_by_id(self, vehicle_id) -> Car:
        for car in self:
            if car.vehicle_id == vehicle_id:
                return car
        return None

    def add(self, car: Car):
        car_with_same_vin = self.get_car_by_vin(car.vin)
        if not car_with_same_vin:
            self.append(car)
        elif car_with_same_vin.vehicle_id != car.vehicle_id:
            logger.warning("Vehicle ID changed !")
            car_with_same_vin.vehicle_id = car.vehicle_id

    @classmethod
    def from_json(cls, data):
        if isinstance(data, list):
            active_data = data
            history_data = {}
        elif isinstance(data, dict):
            active_data = data.get("vehicles")
            history_data = data.get("history", {})
        else:
            raise TypeError("Invalid cars inventory")
        if not isinstance(active_data, list) or not isinstance(history_data, dict):
            raise TypeError("Invalid cars inventory")
        cars = cls([Car.from_json(car) for car in active_data])
        cars.vehicles_history = {vin: Car.from_json(car) for vin, car in history_data.items()}
        return cars

    def __str__(self):
        return str(list(map(str, self)))

    def save_cars(self, name=None):
        if name is None:
            name = self.config_filename
        name = os.fspath(name)
        with self.lock:
            active = [car.to_dict() for car in self]
            if self.vehicles_history:
                payload = {
                    "vehicles": active,
                    "history": {vin: car.to_dict() for vin, car in self.vehicles_history.items()},
                }
            else:
                # Keep the legacy list format until historical metadata exists.
                payload = active
            config_str = json.dumps(payload, sort_keys=True, indent=4)
            directory = os.path.dirname(os.path.abspath(name))
            fd, temporary_name = tempfile.mkstemp(prefix=".cars-", dir=directory)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as file:
                    file.write(config_str)
                os.replace(temporary_name, name)
            except BaseException:
                try:
                    os.unlink(temporary_name)
                except FileNotFoundError:
                    pass
                raise

    @staticmethod
    def load_cars(name=None):
        if name is None:
            name = Cars().config_filename
        try:
            with open(name, "r", encoding="utf-8") as file:
                json_str = file.read()
                cars = Cars.from_json(json.loads(json_str))
                cars.config_filename = name
                cars.save_cars()
                return cars
        except (FileNotFoundError, TypeError) as ex:
            logger.debug(ex)
            return Cars()
