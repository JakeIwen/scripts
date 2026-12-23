import json
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from pi.apps.bme280.bme280_mqtt import main

DEVICE_ID = "vanpi_bme280_1"
STATE = f"vanpi/sensors/{DEVICE_ID}/state"
AVAILABILITY = f"vanpi/sensors/{DEVICE_ID}/availability"
DISCOVERY = f"homeassistant/sensor/{DEVICE_ID}"


def mqtt_client():
    client = Mock()
    client.loop_start.side_effect = lambda: client.on_connect(client, None, {}, 0)
    return client


class FakeClock:
    def __init__(self, stop_after):
        self.delays = []
        self.stop_after = stop_after

    def sleep(self, seconds):
        self.delays.append(seconds)
        if len(self.delays) == self.stop_after:
            raise KeyboardInterrupt


class SensorThatDropsOut:
    temperature = 12.34
    pressure = 1012.97

    def __init__(self):
        self.humidity_reads = 0

    @property
    def humidity(self):
        self.humidity_reads += 1
        if self.humidity_reads > 1:
            raise OSError("I2C read failed")
        return 44.45


class Bme280MqttTests(unittest.TestCase):
    def run_until_interrupted(self, sensor_attempts, delays):
        client = mqtt_client()
        factory = Mock(side_effect=sensor_attempts)
        clock = FakeClock(len(delays))
        with self.assertLogs("pi.apps.bme280.bme280_mqtt", level="INFO") as logs:
            main(sensor_factory=factory, client=client, sleep=clock.sleep)
        self.assertEqual(clock.delays, delays)
        self.assertEqual(factory.call_count, len(sensor_attempts))
        client.will_set.assert_called_once_with(AVAILABILITY, "offline", retain=True)
        client.loop_start.assert_called_once_with()
        client.loop_stop.assert_called_once_with()
        client.disconnect.assert_called_once_with()

        messages = []
        self.assertGreaterEqual(len(client.publish.call_args_list), 3)
        for (topic, payload), options in client.publish.call_args_list:
            self.assertEqual(options, {"retain": True})
            messages.append((topic, payload if topic == AVAILABILITY else json.loads(payload)))
        for (topic, payload), field, unit in zip(
            messages[:3], ("temperature", "humidity", "pressure"), ("°C", "%", "hPa")
        ):
            self.assertEqual(topic, f"{DISCOVERY}/{field}/config")
            self.assertEqual(payload["unique_id"], f"{DEVICE_ID}_{field}")
            self.assertEqual(payload["state_topic"], STATE)
            self.assertEqual(payload["availability_topic"], AVAILABILITY)
            self.assertEqual(payload["unit_of_measurement"], unit)
            self.assertEqual(payload["value_template"], "{{ value_json." + field + " }}")
        return messages[3:], [(record.levelname, record.getMessage()) for record in logs.records]

    def test_missing_at_start_retries_at_cap_then_publishes(self):
        error = RuntimeError("Device not responding at 0x76")
        sensor = SimpleNamespace(temperature=20.27, humidity=44.41, pressure=1012.96)
        messages, logs = self.run_until_interrupted(
            [error, ValueError("No I2C device at address: 0x76")] * 4 + [sensor],
            [30, 60, 120, 240, 480, 600, 600, 600, 10, 10],
        )
        reading = {"temperature": 20.3, "humidity": 44.4, "pressure": 1013.0}
        self.assertEqual(messages, [
            (AVAILABILITY, "offline"), (AVAILABILITY, "online"),
            (STATE, reading), (STATE, reading), (AVAILABILITY, "offline"),
        ])
        self.assertEqual(logs, [
            ("WARNING", "BME280 unavailable; retrying: Device not responding at 0x76"),
            ("INFO", "BME280 responding again"),
        ])

    def test_mid_run_read_failure_reconnects_and_resets_backoff(self):
        messages, logs = self.run_until_interrupted(
            [SensorThatDropsOut(), OSError("no acknowledgment"), SensorThatDropsOut()],
            [10, 30, 60, 10, 30],
        )
        reading = {"temperature": 12.3, "humidity": 44.5, "pressure": 1013.0}
        self.assertEqual(messages, [
            (AVAILABILITY, "offline"), (AVAILABILITY, "online"),
            (STATE, reading), (AVAILABILITY, "offline"),
            (AVAILABILITY, "online"), (STATE, reading), (AVAILABILITY, "offline"),
        ])
        self.assertEqual(logs, [
            ("WARNING", "BME280 unavailable; retrying: I2C read failed"),
            ("INFO", "BME280 responding again"),
            ("WARNING", "BME280 unavailable; retrying: I2C read failed"),
        ])

    def test_reconnect_republishes_discovery_and_dropped_availability(self):
        client = mqtt_client()
        retained = {}
        dropped = []
        connected = True
        delays = []

        def publish(topic, payload, *, retain):
            if not connected:
                dropped.append((topic, payload))
                return SimpleNamespace(rc=4)  # Paho MQTT_ERR_NO_CONN for QoS 0
            if retain:
                retained[topic] = payload
            return SimpleNamespace(rc=0)

        def sleep(delay):
            nonlocal connected
            delays.append(delay)
            if len(delays) == 1:
                self.assertEqual(retained[AVAILABILITY], "online")
            elif len(delays) == 2:
                self.assertEqual(retained[AVAILABILITY], "offline")
                connected = False
            else:
                self.assertIn((AVAILABILITY, "online"), dropped)
                self.assertEqual(retained[AVAILABILITY], "offline")
                connected = True
                for topic in tuple(retained):
                    if topic.startswith(DISCOVERY):
                        del retained[topic]
                client.on_connect(client, None, {}, 0)
                self.assertEqual(retained[AVAILABILITY], "online")
                self.assertTrue(all(f"{DISCOVERY}/{field}/config" in retained for field in (
                    "temperature", "humidity", "pressure",
                )))
                raise KeyboardInterrupt

        client.publish.side_effect = publish
        recovered = SimpleNamespace(temperature=20, humidity=44, pressure=1013)
        factory = Mock(side_effect=[SensorThatDropsOut(), recovered])
        with self.assertLogs("pi.apps.bme280.bme280_mqtt", level="INFO"):
            main(sensor_factory=factory, client=client, sleep=sleep)
        self.assertEqual(delays, [10, 30, 10])

    def test_gpio_setup_error_propagates_without_retrying(self):
        create_bus = Mock(side_effect=RuntimeError("No access to /dev/mem"))
        probe = Mock()
        drivers = {
            "board": SimpleNamespace(D24=24, D23=23),
            "adafruit_bitbangio": SimpleNamespace(I2C=create_bus),
            "adafruit_bme280.basic": SimpleNamespace(Adafruit_BME280_I2C=probe),
        }
        client = mqtt_client()
        sleep = Mock()
        with patch.dict(sys.modules, drivers):
            with self.assertRaisesRegex(RuntimeError, "No access to /dev/mem"):
                main(client=client, sleep=sleep)
        create_bus.assert_called_once_with(24, 23, frequency=50_000)
        probe.assert_not_called()
        sleep.assert_not_called()
        client.connect.assert_not_called()

    def test_mqtt_publish_error_is_not_retried_as_sensor_error(self):
        client = mqtt_client()

        def publish(topic, payload, *, retain):
            if topic == STATE:
                raise OSError("MQTT write failed")

        client.publish.side_effect = publish
        sensor = SimpleNamespace(temperature=20, humidity=44, pressure=1013)
        sleep = Mock()
        with self.assertRaisesRegex(OSError, "MQTT write failed"):
            main(sensor_factory=lambda: sensor, client=client, sleep=sleep)
        sleep.assert_not_called()
        self.assertEqual(client.publish.call_args, call(AVAILABILITY, "offline", retain=True))
        client.disconnect.assert_called_once_with()
