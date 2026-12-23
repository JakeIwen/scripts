"""Publish BME280 readings to Home Assistant over MQTT."""

import json
import logging
import socket
from threading import Lock
import time

logger = logging.getLogger(__name__)

PUBLISH_INTERVAL = 10
INITIAL_RETRY_DELAY = 30
MAX_RETRY_DELAY = 600
SENSOR_ADDRESS = 0x76
# Adafruit's probe can report a missing address without raising OSError.
PROBE_ERRORS = {
    f"Device not responding at {SENSOR_ADDRESS:#x}",
    f"No I2C device at address: {SENSOR_ADDRESS:#x}",
}

DEVICE_ID = "vanpi_bme280_1"             # change per sensor
FRIENDLY  = "BME280 (Pi)"       # name in HA
BROKER    = "127.0.0.1"                  # or your HA IP
PORT      = 1883
USERNAME  = None                         # set if your broker requires it
PASSWORD  = None

# Topics
state_topic = f"vanpi/sensors/{DEVICE_ID}/state"
avail_topic = f"vanpi/sensors/{DEVICE_ID}/availability"

# ---- Home Assistant MQTT Discovery ----
base = f"homeassistant/sensor/{DEVICE_ID}"
device_obj = {
    "identifiers": [DEVICE_ID],
    "manufacturer": "BME280",
    "model": "Env Sensor",
    "name": FRIENDLY,
}
discovery = [
    {
        "obj_id": "temperature",
        "name": f"{FRIENDLY} Temperature",
        "dev_class": "temperature",
        "unit": "°C",
        "value_template": "{{ value_json.temperature }}",
        "precision": 1,
    },
    {
        "obj_id": "humidity",
        "name": f"{FRIENDLY} Humidity",
        "dev_class": "humidity",
        "unit": "%",
        "value_template": "{{ value_json.humidity }}",
        "precision": 1,
    },
    {
        "obj_id": "pressure",
        "name": f"{FRIENDLY} Pressure",
        "dev_class": "pressure",
        "unit": "hPa",
        "value_template": "{{ value_json.pressure }}",
        "precision": 1,
    },
]

def publish_discovery(client):
    for d in discovery:
        cfg_topic = f"{base}/{d['obj_id']}/config"
        payload = {
            "name": d["name"],
            "unique_id": f"{DEVICE_ID}_{d['obj_id']}",
            "state_topic": state_topic,
            "availability_topic": avail_topic,
            "value_template": d["value_template"],
            "device_class": d["dev_class"],
            "state_class": "measurement",
            "unit_of_measurement": d["unit"],
            "suggested_display_precision": d["precision"],
            "device": device_obj,
        }
        client.publish(cfg_topic, json.dumps(payload), retain=True)


def make_sensor_factory():
    import board
    import adafruit_bitbangio as bitbangio
    from adafruit_bme280.basic import Adafruit_BME280_I2C

    # GPIO setup is not a sensor probe: let setup failures reach systemd.
    # Software I2C on GPIO24=SCL (pin 18) / GPIO23=SDA (pin 16).
    bus = bitbangio.I2C(board.D24, board.D23, frequency=50_000)
    return lambda: Adafruit_BME280_I2C(bus, address=SENSOR_ADDRESS)


def publish_readings(client, sensor_factory, sleep, set_availability):
    sensor = None
    missing = False
    delay = INITIAL_RETRY_DELAY
    while True:
        connecting = sensor is None
        try:
            if connecting:
                sensor = sensor_factory()
            data = {
                "temperature": round(sensor.temperature, 1),
                "humidity": round(sensor.humidity, 1),
                "pressure": round(sensor.pressure, 1),
            }
        except (OSError, RuntimeError, ValueError) as exc:
            if not isinstance(exc, OSError) and str(exc) not in PROBE_ERRORS:
                raise
            sensor = None
            if not missing:
                logger.warning("BME280 unavailable; retrying: %s", exc)
                set_availability(False)
                missing = True
            sleep(delay)
            delay = min(delay * 2, MAX_RETRY_DELAY)
            continue

        if connecting:
            if missing:
                logger.info("BME280 responding again")
                missing = False
            set_availability(True)
            delay = INITIAL_RETRY_DELAY
        client.publish(state_topic, json.dumps(data), retain=True)
        sleep(PUBLISH_INTERVAL)


def main(*, sensor_factory=None, client=None, sleep=time.sleep):
    if sensor_factory is None:
        sensor_factory = make_sensor_factory()
    if client is None:
        import paho.mqtt.client as mqtt

        client = mqtt.Client(client_id=f"{DEVICE_ID}-{socket.gethostname()}")
    available = False
    availability_lock = Lock()

    def publish_availability():
        client.publish(avail_topic, "online" if available else "offline", retain=True)

    def set_availability(current):
        nonlocal available
        with availability_lock:
            if current != available:
                available = current
                publish_availability()

    def on_connect(_client, _userdata, _flags, rc):
        if rc == 0:
            publish_discovery(client)
            # Order the replay against transitions in the sensor thread.
            with availability_lock:
                publish_availability()

    if USERNAME and PASSWORD:
        client.username_pw_set(USERNAME, PASSWORD)
    client.on_connect = on_connect
    client.will_set(avail_topic, "offline", retain=True)
    client.connect(BROKER, PORT, keepalive=60)
    client.loop_start()
    try:
        publish_readings(client, sensor_factory, sleep, set_availability)
    except KeyboardInterrupt:
        pass
    finally:
        set_availability(False)
        client.loop_stop()
        client.disconnect()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
