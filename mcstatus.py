#!/usr/bin/env python3
"""
Minecraft Server Status Device (Pi 1)

Hardware:
  - LED  : GPIO 17 (green = online, red = offline via dual LED or color)
  - Buzzer/speaker: GPIO 22 (beeps when server goes offline; loading tone during reboot)
  - Button: GPIO 27 (press = reboot Minecraft server)

Function:
  - Polls the Minecraft server via RCON every N seconds
  - Publishes status to MQTT (HA auto-discovers via MQTT discovery)
  - Reboot via SSH to the server host (systemctl --user restart ecraft.service)

MQTT topics:
  homeassistant/binary_sensor/mcstatus_online/config   -> binary_sensor.mcstatus_online
  homeassistant/sensor/mcstatus_players/config         -> sensor.mcstatus_players
  homeassistant/button/mcstatus_reboot/config          -> button.mcstatus_reboot
  minecraft/status     (retained JSON status)
  minecraft/reboot     (command topic, "reboot" triggers reboot)
"""

import json
import os
import socket
import struct
import subprocess
import threading
import time
from typing import Any, Dict, Optional

try:
    from gpiozero import Button, PWMOutputDevice
    HAVE_GPIO = True
    GPIO_MODE = "gpiozero"
except ImportError:
    try:
        import RPi.GPIO as GPIO
        HAVE_GPIO = True
        GPIO_MODE = "rpi"
    except ImportError:
        HAVE_GPIO = False
        GPIO_MODE = None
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

RCON_HOST = os.environ.get("RCON_HOST", "192.168.0.100")
RCON_PORT = int(os.environ.get("RCON_PORT", "1155"))
RCON_PASS = os.environ.get("RCON_PASS", "tails1154gamingiscool")

SSH_HOST = os.environ.get("SSH_HOST", "192.168.0.100")
SSH_PORT = int(os.environ.get("SSH_PORT", "2222"))
SSH_USER = os.environ.get("SSH_USER", "tails1154")
SSH_KEY = os.environ.get("SSH_KEY", "/home/tails1154/.ssh/id_ecdsa_mc")
SSH_PASS = os.environ.get("SSH_PASS", "")
REBOOT_CMD = os.environ.get("REBOOT_CMD", "systemctl --user restart ecraft.service")
REBOOT_MODE = os.environ.get("REBOOT_MODE", "key")  # key = ssh key, sshpass = password

MQTT_HOST = os.environ.get("MQTT_HOST", "192.168.0.149")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "1883"))
MQTT_USER = os.environ.get("MQTT_USER", "serverstatus")
MQTT_PASS = os.environ.get("MQTT_PASS", "serverstatus")

POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "5"))
DEVICE_ID = "mcstatus_pi1"
DEVICE_NAME = "Minecraft Server Status"

# GPIO pins (BCM)
PIN_LED = int(os.environ.get("PIN_LED", "17"))
PIN_BUZZER = int(os.environ.get("PIN_BUZZER", "22"))
PIN_BUTTON = int(os.environ.get("PIN_BUTTON", "27"))

# ---------------------------------------------------------------------------
# RCON client (minecraft protocol)
# ---------------------------------------------------------------------------

class RCON:
    def __init__(self, host: str, port: int, password: str, timeout: float = 5.0):
        self.host = host
        self.port = port
        self.password = password
        self.timeout = timeout
        self.sock: Optional[socket.socket] = None
        self.request_id = 0

    def connect(self) -> bool:
        try:
            if self.sock:
                self.sock.close()
            self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
            self.request_id = 0
            resp = self._send(3, self.password)  # 3 = login
            return resp is not None
        except Exception:
            return False

    def _send(self, kind: int, body: str) -> Optional[str]:
        if not self.sock:
            return None
        self.request_id += 1
        rid = self.request_id
        payload = struct.pack("<ii", rid, kind) + body.encode("utf-8") + b"\x00\x00"
        try:
            self.sock.sendall(struct.pack("<i", len(payload)) + payload)
            # read length + payload
            length = struct.unpack("<i", self._recv_exact(4))[0]
            data = self._recv_exact(length)
            resp_id, resp_kind = struct.unpack("<ii", data[:8])
            msg = data[12:-2].decode("utf-8", "replace")
            return msg
        except Exception:
            return None

    def _recv_exact(self, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("connection closed")
            buf += chunk
        return buf

    def command(self, cmd: str) -> Optional[str]:
        return self._send(2, cmd)  # 2 = command

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None


# ---------------------------------------------------------------------------
# Server status
# ---------------------------------------------------------------------------

_status = {"online": False, "players": 0, "max_players": 0, "raw": "", "checked_at": 0.0}
_last_online = False
_alarm_active = False  # server offline + alarm ringing (until dismissed)
_alarm_lock = threading.Lock()


def check_status() -> Dict[str, Any]:
    """Poll the server via RCON 'list'."""
    r = RCON(RCON_HOST, RCON_PORT, RCON_PASS)
    if not r.connect():
        return {"online": False, "players": 0, "max_players": 0, "raw": ""}
    out = r.command("list") or ""
    r.close()
    # vanilla: "There are 3 of a max of 20 players online: ..."
    # custom:  "here are §c4§6 out of maximum §c32§6 players online."
    online = ("There are" in out or "players online" in out) and "no players" not in out
    players = 0
    max_players = 0
    if online:
        import re
        # strip color codes
        clean = re.sub(r"§.", "", out)
        m = re.search(r"(?:There are|here are)\s+(\d+)\s+out of (?:a )?(?:max of|maximum)\s+(\d+)\s+players online", clean)
        if m:
            players = int(m.group(1))
            max_players = int(m.group(2))
    return {"online": online, "players": players, "max_players": max_players, "raw": out}


def status_loop():
    """Background: poll status, publish MQTT, raise alarm on offline transition."""
    global _status, _last_online, _alarm_active
    while True:
        try:
            st = check_status()
            _status = dict(st, checked_at=time.time())
            if st["online"] != _last_online:
                _last_online = st["online"]
                if not st["online"]:
                    # server went down -> start the alarm (rings until dismissed)
                    with _alarm_lock:
                        _alarm_active = True
                    print("SERVER OFFLINE - alarm on", flush=True)
                else:
                    # back online -> auto-dismiss
                    with _alarm_lock:
                        _alarm_active = False
                    print("server online - alarm off", flush=True)
                    beep_confirm()
            publish_status()
            publish_alarm()
        except Exception as e:
            print(f"status error: {e}", flush=True)
        time.sleep(POLL_SECONDS)


def alarm_loop():
    """Ring the buzzer while the alarm is active (repeats until dismissed)."""
    if not HAVE_GPIO:
        return
    while True:
        with _alarm_lock:
            active = _alarm_active
        if active:
            beep_offline()
            time.sleep(2)  # gap between alarm rounds
        else:
            time.sleep(0.5)


# ---------------------------------------------------------------------------
# GPIO / hardware
# ---------------------------------------------------------------------------

def setup_gpio():
    global _spk, _btn
    if not HAVE_GPIO:
        return
    if GPIO_MODE == "gpiozero":
        _spk = PWMOutputDevice(PIN_BUZZER, initial_value=0.0)
        _btn = Button(PIN_BUTTON, pull_up=True, bounce_time=0.05)
    else:
        GPIO.setmode(GPIO.BCM)
        GPIO.setup(PIN_BUZZER, GPIO.OUT)
        GPIO.setup(PIN_BUTTON, GPIO.IN, pull_up_down=GPIO.PUD_UP)
        GPIO.output(PIN_BUZZER, GPIO.LOW)


_spk = None
_btn = None


def _tone(freq: float, duration: float, volume: float = 0.5):
    """Play a tone on the GPIO speaker (PWM)."""
    if not HAVE_GPIO or GPIO_MODE != "gpiozero":
        return
    _spk.frequency = freq
    _spk.value = volume
    time.sleep(duration)
    _spk.value = 0.0


def beep_offline():
    """Offline alarm: alternating 880/440Hz beeps (classic alert)."""
    if not HAVE_GPIO:
        return
    if GPIO_MODE == "gpiozero":
        for _ in range(3):
            _tone(880, 0.18)
            time.sleep(0.08)
            _tone(440, 0.18)
            time.sleep(0.08)
    else:
        for _ in range(3):
            GPIO.output(PIN_BUZZER, GPIO.HIGH)
            time.sleep(0.15)
            GPIO.output(PIN_BUZZER, GPIO.LOW)
            time.sleep(0.15)


def beep_loading():
    """Loading tone while reboot command is being sent: steady 660Hz."""
    if not HAVE_GPIO:
        return
    if GPIO_MODE == "gpiozero":
        _tone(660, 1.5)
    else:
        GPIO.output(PIN_BUZZER, GPIO.HIGH)
        time.sleep(1.5)
        GPIO.output(PIN_BUZZER, GPIO.LOW)


def beep_confirm():
    """Short confirm blip after successful reboot command: 1200Hz."""
    if not HAVE_GPIO or GPIO_MODE != "gpiozero":
        return
    _tone(1200, 0.12)


def touch_tone():
    """Touch tone when the button is pressed: quick 950Hz blip."""
    if not HAVE_GPIO or GPIO_MODE != "gpiozero":
        return
    _tone(950, 0.08)


def dismiss_alarm():
    """Stop the alarm (called from physical button or MQTT)."""
    global _alarm_active
    with _alarm_lock:
        was_active = _alarm_active
        _alarm_active = False
    if was_active:
        print("ALARM DISMISSED", flush=True)
        beep_confirm()
    return was_active


def button_loop():
    """Watch button: short press = dismiss alarm, long press (2s) = reboot."""
    if not HAVE_GPIO:
        return
    if GPIO_MODE == "gpiozero":
        while True:
            _btn.wait_for_press()
            touch_tone()
            # measure hold duration
            start = time.time()
            held = 0.0
            while _btn.is_pressed and held < 2.0:
                time.sleep(0.05)
                held = time.time() - start
            if held >= 2.0:
                print("LONG PRESS - rebooting server", flush=True)
                beep_loading()
                publish_command("reboot")
                do_reboot()
                beep_confirm()
            else:
                dismissed = dismiss_alarm()
                if not dismissed:
                    # short press with no alarm: nothing to dismiss (UI is default for reboot)
                    pass
    else:
        while True:
            if GPIO.input(PIN_BUTTON) == GPIO.LOW:
                time.sleep(0.05)
                if GPIO.input(PIN_BUTTON) == GPIO.LOW:
                    touch_tone()
                    start = time.time()
                    held = 0.0
                    while GPIO.input(PIN_BUTTON) == GPIO.LOW and held < 2.0:
                        time.sleep(0.05)
                        held = time.time() - start
                    if held >= 2.0:
                        print("LONG PRESS - rebooting server", flush=True)
                        beep_loading()
                        publish_command("reboot")
                        do_reboot()
                        beep_confirm()
                    else:
                        dismiss_alarm()
                    while GPIO.input(PIN_BUTTON) == GPIO.LOW:
                        time.sleep(0.1)
            time.sleep(0.1)


def do_reboot():
    """Reboot via SSH to the reboot host (MC server or LibreELEC)."""
    try:
        if REBOOT_MODE == "sshpass" and SSH_PASS:
            cmd = [
                "sshpass", "-p", SSH_PASS, "ssh",
                "-p", str(SSH_PORT),
                "-o", "StrictHostKeyChecking=no",
                "-o", "PreferredAuthentications=password",
                "-o", "PubkeyAuthentication=no",
                f"{SSH_USER}@{SSH_HOST}", REBOOT_CMD,
            ]
        else:
            cmd = [
                "ssh", "-i", SSH_KEY, "-p", str(SSH_PORT),
                "-o", "StrictHostKeyChecking=no",
                "-o", "BatchMode=yes",
                f"{SSH_USER}@{SSH_HOST}", REBOOT_CMD,
            ]
        subprocess.run(cmd, timeout=20, capture_output=True)
        print(f"reboot command sent to {SSH_USER}@{SSH_HOST}:{SSH_PORT}", flush=True)
    except Exception as e:
        print(f"reboot failed: {e}", flush=True)


# ---------------------------------------------------------------------------
# MQTT
# ---------------------------------------------------------------------------

_mqtt = None


def mqtt_connect() -> Optional[Any]:
    global _mqtt
    if not HAVE_MQTT:
        return None
    try:
        c = mqtt.Client(client_id="mcstatus_pi1", protocol=mqtt.MQTTv311)
        c.username_pw_set(MQTT_USER, MQTT_PASS)
        c.on_connect = lambda cl, u, f, rc: print(f"MQTT connected rc={rc}", flush=True)
        c.on_message = on_mqtt_message
        c.connect(MQTT_HOST, MQTT_PORT, 10)
        c.loop_start()
        c.subscribe("minecraft/reboot")
        c.subscribe("minecraft/alarm_dismiss")
        publish_discovery(c)
        _mqtt = c
        return c
    except Exception as e:
        print(f"MQTT connect failed: {e}", flush=True)
        return None


def publish_discovery(c):
    """MQTT discovery configs so HA auto-creates entities."""
    base = "homeassistant"
    dev = {
        "identifiers": [DEVICE_ID],
        "name": DEVICE_NAME,
        "manufacturer": "Claw",
        "model": "Pi1 Status Device",
        "sw_version": "1.0",
    }

    def disc(component, node_id, obj_id, cfg):
        topic = f"{base}/{component}/{node_id}/{obj_id}/config"
        c.publish(topic, json.dumps(cfg), qos=1, retain=True)

    disc("binary_sensor", "mcstatus", "online", {
        "name": "Server Online", "device_class": "connectivity",
        "state_topic": "minecraft/status",
        "value_template": "{{ 'ON' if value_json.online else 'OFF' }}",
        "unique_id": f"{DEVICE_ID}_online", "device": dev,
    })
    disc("sensor", "mcstatus", "players", {
        "name": "Players", "device_class": None,
        "state_topic": "minecraft/status",
        "value_template": "{{ value_json.players }}",
        "unique_id": f"{DEVICE_ID}_players", "device": dev,
    })
    disc("binary_sensor", "mcstatus", "alarm", {
        "name": "Alarm Active", "device_class": None,
        "state_topic": "minecraft/alarm",
        "value_template": "{{ 'ON' if value_json.active else 'OFF' }}",
        "unique_id": f"{DEVICE_ID}_alarm", "device": dev,
    })
    disc("button", "mcstatus", "reboot", {
        "name": "Reboot Server", "icon": "mdi:restart",
        "command_topic": "minecraft/reboot",
        "payload_press": "reboot",
        "unique_id": f"{DEVICE_ID}_reboot", "device": dev,
    })
    disc("button", "mcstatus", "dismiss", {
        "name": "Dismiss Alarm", "icon": "mdi:alarm-off",
        "command_topic": "minecraft/alarm_dismiss",
        "payload_press": "dismiss",
        "unique_id": f"{DEVICE_ID}_dismiss", "device": dev,
    })


def on_mqtt_message(client, userdata, msg):
    if msg.topic == "minecraft/reboot" and msg.payload.strip() == b"reboot":
        print("MQTT reboot command received", flush=True)
        beep_loading()
        do_reboot()
    elif msg.topic == "minecraft/alarm_dismiss":
        print("MQTT dismiss command received", flush=True)
        dismiss_alarm()


def publish_status():
    if not _mqtt:
        return
    try:
        _mqtt.publish(
            "minecraft/status",
            json.dumps(_status),
            qos=1, retain=True,
        )
    except Exception:
        pass


def publish_alarm():
    if not _mqtt:
        return
    try:
        with _alarm_lock:
            active = _alarm_active
        _mqtt.publish("minecraft/alarm", json.dumps({"active": active}), qos=1, retain=True)
    except Exception:
        pass


def publish_command(cmd: str):
    if not _mqtt:
        return
    try:
        _mqtt.publish("minecraft/reboot", cmd, qos=1, retain=False)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def main():
    print("Starting MC status device", flush=True)
    setup_gpio()
    mqtt_connect()
    threading.Thread(target=status_loop, daemon=True).start()
    threading.Thread(target=button_loop, daemon=True).start()
    threading.Thread(target=alarm_loop, daemon=True).start()
    print("Running (Ctrl+C to stop)", flush=True)
    try:
        while True:
            time.sleep(60)
    except KeyboardInterrupt:
        if HAVE_GPIO:
            if GPIO_MODE == "gpiozero":
                _spk.close()
                _btn.close()
            else:
                GPIO.cleanup()
        if _mqtt:
            _mqtt.disconnect()


if __name__ == "__main__":
    main()
