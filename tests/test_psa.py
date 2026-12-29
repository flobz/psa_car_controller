from unittest.mock import MagicMock, patch

from psa_car_controller.psa.connected_car_api import Vehicles, ApiClient
from psa_car_controller.psa.connected_car_api.models.doors_state import DoorsState
from psa_car_controller.psa.constants import DISCONNECTED, INPROGRESS
from psa_car_controller.psacc.model.car import Car, Cars
from tests.data.car_status import ELECTRIC_CAR_STATUS

import unittest

from paho.mqtt.client import MQTTMessage

from psa_car_controller.psa.RemoteClient import MQTT_EVENT_TOPIC, CHARGE_START_WAKEUP_DELAY
from tests.utils import get_rc

message_without_precond = b'{"date":"2022-03-30T12:00:52Z","etat_res_elec":0,"precond_state":{},"charging_state":{"program":{' \
                          b'"hour":22,"minute":30},"available":1,"remaining_time":0,"rate":0,"cable_detected":1,"soc_batt":76,' \
                          b'"autonomy_zev":178,"type":0,"hmi_state":0,"mode":2},"stolen_state":0,"vin":"vin",' \
                          b'"reason":0,"signal_quality":3,"sev_stop_date":"2022-03-30T11:10:25Z","fds":[],"sev_state":0,' \
                          b'"obj_counter":1,"privacy_customer":0,"privacy_applicable":0,"privacy_applicable_max":2,' \
                          b'"superlock_state":0} '
message_without_charge_info = b'{"date":"2022-03-30T13:18:56Z","etat_res_elec":5,"precond_state":{"available":1,' \
    b'"programs":{"program1":{"hour":34,"minute":7,"on":0,"day":[0,0,0,0,0,0,0]},' \
    b'"program2":{"hour":34,"minute":7,"on":0,"day":[0,0,0,0,0,0,0]},"program3":{' \
    b'"hour":34,"minute":7,"on":0,"day":[0,0,0,0,0,0,0]},"program4":{"hour":34,"minute":7,' \
    b'"on":0,"day":[0,0,0,0,0,0,0]}},"asap":0,"status":0,"aff":1},"charging_state":{' \
    b'"program":{"hour":22,"minute":30},"available":1,"rate":0,"cable_detected":1,' \
    b'"soc_batt":61,"type":0,"aff":1,"hmi_state":0,"mode":2},"stolen_state":0,' \
    b'"vin":"VIN","reason":4,"signal_quality":5,' \
    b'"sev_stop_date":"2022-03-30T12:41:10Z","fds":["NDR01","NBM01","NCG01","NAO01",' \
    b'"NAS01"],"sev_state":1,"obj_counter":2,"privacy_customer":0,"privacy_applicable":0,' \
    b'"privacy_applicable_max":2,"superlock_state":0} '


class TestUnit(unittest.TestCase):

    @staticmethod
    def rc_with_car_status(charging_status):
        remote_client = get_rc()
        car = Car("a", "b", "c")
        car.status = ApiClient()._ApiClient__deserialize(ELECTRIC_CAR_STATUS, "Status")
        car.status.get_energy('Electric').charging.status = charging_status
        remote_client.vehicles_list = MagicMock()
        remote_client.vehicles_list.get_car_by_vin.return_value = car
        remote_client.wakeup = MagicMock()
        return remote_client

    @patch('psa_car_controller.psa.RemoteClient.threading.Timer')
    def test_fix_not_updated_api(self, timer):
        # GIVEN
        remote_client = self.rc_with_car_status(DISCONNECTED)
        vin = "myvin"
        # WHEN
        remote_client._fix_not_updated_api({'remaining_time': 1, 'rate': 64}, vin)
        # THEN the wakeup is delayed off the mqtt thread, then sent once the delay is over
        timer.return_value.start.assert_called_once()
        remote_client.wakeup.assert_not_called()
        delay, callback, args = timer.call_args.args
        self.assertEqual(CHARGE_START_WAKEUP_DELAY, delay)
        callback(*args)
        remote_client.wakeup.assert_called_once_with(vin)

    @patch('psa_car_controller.psa.RemoteClient.threading.Timer')
    def test_fix_not_updated_api_ignores_stale_remaining_time(self, timer):
        remote_client = self.rc_with_car_status(DISCONNECTED)
        remote_client._fix_not_updated_api({'remaining_time': 635, 'rate': 0}, "myvin")
        timer.assert_not_called()

    @patch('psa_car_controller.psa.RemoteClient.threading.Timer')
    def test_fix_not_updated_api_schedules_one_wakeup_per_burst(self, timer):
        remote_client = self.rc_with_car_status(DISCONNECTED)
        for _ in range(3):
            remote_client._fix_not_updated_api({'remaining_time': 200, 'rate': 64}, "myvin")
        self.assertEqual(1, timer.call_count)

    @patch('psa_car_controller.psa.RemoteClient.threading.Timer')
    def test_fix_not_updated_api_skips_wakeup_when_status_caught_up(self, timer):
        remote_client = self.rc_with_car_status(DISCONNECTED)
        remote_client._fix_not_updated_api({'remaining_time': 200, 'rate': 64}, "myvin")
        remote_client.vehicles_list.get_car_by_vin().status.get_energy('Electric').charging.status = INPROGRESS
        _, callback, args = timer.call_args.args
        callback(*args)
        remote_client.wakeup.assert_not_called()

    @patch('psa_car_controller.psa.RemoteClient.threading.Timer')
    def test_fix_not_updated_api_cancels_wakeup_when_charge_stops(self, timer):
        remote_client = self.rc_with_car_status(DISCONNECTED)
        remote_client._fix_not_updated_api({'rate': 64}, "myvin")
        remote_client._fix_not_updated_api(None, "myvin")
        timer.return_value.cancel.assert_not_called()

        remote_client._fix_not_updated_api({'rate': 0}, "myvin")

        timer.return_value.cancel.assert_called_once()
        remote_client._fix_not_updated_api({'rate': 64}, "myvin")
        self.assertEqual(2, timer.call_count)

    @patch('psa_car_controller.psa.RemoteClient.threading.Timer')
    def test_stop_cancels_pending_charge_wakeup(self, timer):
        remote_client = self.rc_with_car_status(DISCONNECTED)
        remote_client._fix_not_updated_api({'rate': 64}, "myvin")

        remote_client.stop()

        timer.return_value.cancel.assert_called_once()
        self.assertFalse(remote_client.pending_charge_wakeups)

    def test_message_without_precond(self):
        remote_client = get_rc()
        msg = MQTTMessage(topic=MQTT_EVENT_TOPIC.encode("utf-8"))
        msg.payload = message_without_precond
        remote_client._on_mqtt_message(None, None, msg)
        self.assertEqual(remote_client.precond_programs, {})

    def test_message_without_charge_info(self):
        remote_client = get_rc()
        msg = MQTTMessage(topic=MQTT_EVENT_TOPIC.encode("utf-8"))
        msg.payload = message_without_charge_info
        remote_client._on_mqtt_message(None, None, msg)


LOCK_EVENT = '{"date":"2026-08-30T22:35:44Z","precond_state":{},"charging_state":{"remaining_time":0,"rate":0},' \
             '"vin":"VXKUKZKW0SW011711",' \
             '"doors_state":{"doors_opening_state":[0,0,0,0,0,0,0],"doors_locking_state":%s}}'


class TestMqttLockState(unittest.TestCase):
    VIN = "VXKUKZKW0SW011711"

    def setUp(self):
        self.remote_client = get_rc()
        self.car = Car(self.VIN, "vehicle_id", "Opel")
        self.car.status = ApiClient()._ApiClient__deserialize(ELECTRIC_CAR_STATUS, "Status")
        self.remote_client.vehicles_list = Cars([self.car])

    def _send_event(self, locking_state):
        msg = MQTTMessage(topic=(MQTT_EVENT_TOPIC + self.VIN).encode("utf-8"))
        msg.payload = (LOCK_EVENT % locking_state).encode("utf-8")
        self.remote_client._on_mqtt_message(None, None, msg)

    def test_locked(self):
        self._send_event(1)
        self.assertEqual("Locked", self.remote_client.lock_state[self.VIN])
        self.assertEqual(["Locked"], self.car.status.doors_state.locked_state)

    def test_unlocked(self):
        self._send_event(3)
        self.assertEqual("Unlocked", self.remote_client.lock_state[self.VIN])
        self.assertEqual(["Unlocked"], self.car.status.doors_state.locked_state)

    def test_unknown_value_is_not_guessed(self):
        self._send_event(2)
        self.assertNotIn(self.VIN, self.remote_client.lock_state)
        self.assertIsNone(self.car.status.doors_state)

    def test_null_doors_state(self):
        # the key can be present and null, which must not raise out of the mqtt callback
        msg = MQTTMessage(topic=(MQTT_EVENT_TOPIC + self.VIN).encode("utf-8"))
        msg.payload = b'{"precond_state":{},"charging_state":{"remaining_time":0,"rate":0},' \
                      b'"doors_state":null,"vin":"%s"}' % self.VIN.encode("utf-8")
        self.remote_client._on_mqtt_message(None, None, msg)
        self.assertEqual({}, self.remote_client.lock_state)

    def test_event_without_doors_state(self):
        msg = MQTTMessage(topic=(MQTT_EVENT_TOPIC + self.VIN).encode("utf-8"))
        msg.payload = b'{"precond_state":{},"charging_state":{"remaining_time":0,"rate":0},"vin":"%s"}' \
                      % self.VIN.encode("utf-8")
        self.remote_client._on_mqtt_message(None, None, msg)
        self.assertEqual({}, self.remote_client.lock_state)

    def test_mqtt_overwrites_api_value(self):
        # mqtt is live, the rest api lags behind it, so mqtt wins on conflict
        self.car.status.doors_state = DoorsState(locked_state=["Locked"])
        self._send_event(3)
        self.assertEqual(["Unlocked"], self.car.status.doors_state.locked_state)
