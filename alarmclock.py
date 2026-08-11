#!/usr/bin/env python3
"""
Alarm Clock (Pi) — rings the buzzer when an alarm fires, button dismisses.

MQTT (HA Mosquitto):
  subscribe  alarm/ring       payload "ring"  -> start ringing
  subscribe  alarm/dismiss    payload any     -> stop ringing (from HA button)
  publish    alarm/state      {"ringing": bool} (retained) -> HA binary_sensor

Hardware:
  - Speaker/buzzer: GPIO 22 (PWM tones)
  - Button: GPIO 27 (short press = dismiss / snooze-free)

The claw-questions MCP server fires alarms/timers; it publishes alarm/ring here.
"""

import json
import os
import threading
import time
from typing import Any, Optional

try:
    from gpiozero import Button, PWMOutputDevice
    HAVE_GPIO = True
except ImportError:
    HAVE_GPIO = False
    print("WARNING: no GPIO library - running in test mode", flush=True)

try:
    import paho.mqtt.client as mqtt
    HAVE_MQTT = True
except ImportError:
    HAVE_MQTT = False
    print("WARNING: paho-mqtt not available", flush=True)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

MQTT_HOST = os.environ.get("MQTT_HOST", "192.168.0.149")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "1883"))
MQTT_USER = os.environ.get("MQTT_USER", "serverstatus")
MQTT_PASS = os.environ.get("MQTT_PASS", "serverstatus")

PIN_BUZZER = int(os.environ.get("PIN_BUZZER", "22"))
PIN_BUTTON = int(os.environ.get("PIN_BUTTON", "27"))

DEVICE_ID = "alarm_clock_pi"
DEVICE_NAME = "Alarm Clock"

# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

_ringing = False
_state_lock = threading.Lock()
_spk = None
_btn = None


# ---------------------------------------------------------------------------
# GPIO / tones
# ---------------------------------------------------------------------------

def setup_gpio():
    global _spk, _btn
    if not HAVE_GPIO:
        return
    _spk = PWMOutputDevice(PIN_BUZZER, initial_value=0.0)
    _btn = Button(PIN_BUTTON, pull_up=True, bounce_time=0.05)


def _tone(freq: float, duration: float, volume: float = 0.5):
    if not HAVE_GPIO:
        return
    _spk.frequency = freq
    _spk.value = volume
    time.sleep(duration)
    _spk.value = 0.0


def ring_pattern():
    """Classic alarm ring: alternating high/low tones, 3 rounds."""
    for _ in range(3):
        _tone(880, 0.25)
        time.sleep(0.1)
        _tone(440, 0.25)
        time.sleep(0.1)


def beep_confirm():
    """Confirm blip: 1200Hz."""
    _tone(1200, 0.12)


def ring_loop():
    """Ring the buzzer while _ringing is True."""
    if not HAVE_GPIO:
        return
    while True:
        with _state_lock:
            active = _ringing
        if active:
            ring_pattern()
            time.sleep(1.0)  # gap between rounds
        else:
            time.sleep(0.5)


def dismiss():
    """Stop ringing (from button or MQTT). Returns True if it was ringing."""
    global _ringing
    with _state_lock:
        was = _ringing
        _ringing = False
    if was:
        beep_confirm()
        publish_state()
    return was


def button_loop():
    """Short press dismisses the alarm."""
    if not HAVE_GPIO:
        return
    while True:
        _btn.wait_for_press()
        if dismiss():
            print("ALARM DISMISSED (button)", flush=True)
            publish_dismiss()


# ---------------------------------------------------------------------------
# MQTT
# ---------------------------------------------------------------------------

_mqtt = None


def on_mqtt_message(client, userdata, msg):
    global _ringing
    topic = msg.topic
    payload = msg.payload.strip()
    if topic == "alarm/ring":
        with _state_lock:
            _ringing = True
        print("ALARM RING command received", flush=True)
        publish_state()
    elif topic == "alarm/dismiss":
        dismiss()
        print("ALARM dismiss command received", flush=True)


def mqtt_connect() -> Optional[Any]:
    global _mqtt
    if not HAVE_MQTT:
        return None
    try:
        c = mqtt.Client(client_id=DEVICE_ID, protocol=mqtt.MQTTv311)
        c.username_pw_set(MQTT_USER, MQTT_PASS)
        c.on_connect = lambda cl, u, f, rc: print(f"MQTT connected rc={rc}", flush=True)
        c.on_message = on_mqtt_message
        c.connect(MQTT_HOST, MQTT_PORT, 10)
        c.loop_start()
        c.subscribe("alarm/ring")
        c.subscribe("alarm/dismiss")
        publish_discovery(c)
        _mqtt = c
        return c
    except Exception as e:
        print(f"MQTT connect failed: {e}", flush=True)
        return None


def publish_discovery(c):
    """MQTT discovery: HA binary_sensor for ringing state + dismiss button."""
    base = "homeassistant"
    dev = {
        "identifiers": [DEVICE_ID],
        "name": DEVICE_NAME,
        "manufacturer": "Claw",
        "model": "Pi Alarm Clock",
        "sw_version": "1.0",
    }

    def disc(component, node_id, obj_id, cfg):
        topic = f"{base}/{component}/{node_id}/{obj_id}/config"
        c.publish(topic, json.dumps(cfg), qos=1, retain=True)

    disc("binary_sensor", "alarm", "ringing", {
        "name": "Alarm Ringing", "device_class": None,
        "state_topic": "alarm/state",
        "value_template": "{{ 'ON' if value_json.ringing else 'OFF' }}",
        "unique_id": f"{DEVICE_ID}_ringing", "device": dev,
    })
    disc("button", "alarm", "dismiss", {
        "name": "Dismiss Alarm", "icon": "mdi:alarm-off",
        "command_topic": "alarm/dismiss",
        "payload_press": "dismiss",
        "unique_id": f"{DEVICE_ID}_dismiss", "device": dev,
    })


def publish_state():
    if not _mqtt:
        return
    try:
        with _state_lock:
            ringing = _ringing
        _mqtt.publish("alarm/state", json.dumps({"ringing": ringing}), qos=1, retain=True)
    except Exception:
        pass


def publish_dismiss():
    if not _mqtt:
        return
    try:
        _mqtt.publish("alarm/dismiss", "dismiss", qos=1, retain=False)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def main():
    print("Starting alarm clock", flush=True)
    setup_gpio()
    mqtt_connect()
    threading.Thread(target=ring_loop, daemon=True).start()
    threading.Thread(target=button_loop, daemon=True).start()
    print("Running (Ctrl+C to stop)", flush=True)
    try:
        while True:
            time.sleep(60)
    except KeyboardInterrupt:
        if HAVE_GPIO:
            _spk.close()
            _btn.close()
        if _mqtt:
            _mqtt.disconnect()


if __name__ == "__main__":
    main()
