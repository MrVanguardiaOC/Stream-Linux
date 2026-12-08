#!/usr/bin/env python3
"""
Gyroscope Receiver - Gyroscope/Sensor Data → Virtual Mouse via uinput
Receives orientation data from Android client over WebRTC DataChannel and
emulates a virtual mouse using Linux uinput for VR head-look in games.

Requirements:
  - python-evdev (pip install evdev) OR direct /dev/uinput access
  - /dev/uinput must be accessible (needs uinput kernel module loaded)
    Run: sudo modprobe uinput
    For persistent: echo 'uinput' > /etc/modules-load.d/uinput.conf
"""

import os
import struct
import fcntl
import json
import math
import time
import logging
import threading
from typing import Optional, Callable

logger = logging.getLogger('GyroReceiver')


# ──────────────────────────────────────────
# uinput constants (from linux/uinput.h)
# ──────────────────────────────────────────
UINPUT_PATH = '/dev/uinput'
UI_SET_EVBIT   = 0x40045564
UI_SET_RELBIT  = 0x40045566
UI_SET_KEYBIT  = 0x40045567
UI_DEV_CREATE  = 0x5501
UI_DEV_DESTROY = 0x5502

EV_SYN  = 0x00
EV_KEY  = 0x01
EV_REL  = 0x02

REL_X   = 0x00
REL_Y   = 0x01

SYN_REPORT = 0x00

BTN_LEFT   = 0x110
BTN_RIGHT  = 0x111
BTN_MIDDLE = 0x112

# uinput_user_dev struct format:
#   char name[80], bus(H), vendor(H), product(H), version(H), ff_effects_max(I),
#   absmax[64*I], absmin[64*I], absfuzz[64*I], absflat[64*I]
UINPUT_USER_DEV_FORMAT = '80sHHHHI' + 'i' * 64 * 4
UINPUT_USER_DEV_SIZE   = struct.calcsize(UINPUT_USER_DEV_FORMAT)

# input_event struct: timeval(ll+ll) + type(H) + code(H) + value(i)
INPUT_EVENT_FORMAT = 'llHHi'
INPUT_EVENT_SIZE   = struct.calcsize(INPUT_EVENT_FORMAT)


def _write_event(fd: int, etype: int, code: int, value: int):
    t = time.time()
    sec  = int(t)
    usec = int((t - sec) * 1_000_000)
    data = struct.pack(INPUT_EVENT_FORMAT, sec, usec, etype, code, value)
    os.write(fd, data)


class VirtualMouse:
    """
    Creates a virtual mouse device via /dev/uinput.
    Accepts relative X/Y moves and button clicks.
    """

    def __init__(self, name: str = 'StreamLinux VR Mouse'):
        self._fd: Optional[int] = None
        self._name = name
        self._lock = threading.Lock()

    def open(self) -> bool:
        """Open /dev/uinput and set up the virtual mouse."""
        if not os.path.exists(UINPUT_PATH):
            logger.error(
                "uinput device not found. Run: sudo modprobe uinput"
            )
            return False

        try:
            self._fd = os.open(UINPUT_PATH, os.O_WRONLY | os.O_NONBLOCK)

            # Enable event types
            fcntl.ioctl(self._fd, UI_SET_EVBIT, EV_KEY)
            fcntl.ioctl(self._fd, UI_SET_EVBIT, EV_REL)
            fcntl.ioctl(self._fd, UI_SET_EVBIT, EV_SYN)

            # Enable relative axes
            fcntl.ioctl(self._fd, UI_SET_RELBIT, REL_X)
            fcntl.ioctl(self._fd, UI_SET_RELBIT, REL_Y)

            # Enable mouse buttons
            fcntl.ioctl(self._fd, UI_SET_KEYBIT, BTN_LEFT)
            fcntl.ioctl(self._fd, UI_SET_KEYBIT, BTN_RIGHT)
            fcntl.ioctl(self._fd, UI_SET_KEYBIT, BTN_MIDDLE)

            # Write device info
            name_bytes = self._name.encode('utf-8')[:79].ljust(80, b'\x00')
            dev_data = struct.pack(
                UINPUT_USER_DEV_FORMAT,
                name_bytes,
                0x03,   # BUS_USB
                0x1234, # vendor
                0x5678, # product
                1,      # version
                0,      # ff_effects_max
                *([0] * 64 * 4)  # abs arrays (unused)
            )
            os.write(self._fd, dev_data)

            # Create device
            fcntl.ioctl(self._fd, UI_DEV_CREATE)
            logger.info(f"Virtual mouse created: {self._name}")
            return True

        except (OSError, PermissionError) as e:
            logger.error(f"Failed to create virtual mouse: {e}")
            if self._fd is not None:
                os.close(self._fd)
                self._fd = None
            return False

    def move(self, dx: int, dy: int):
        """Move the mouse by (dx, dy) pixels."""
        if self._fd is None:
            return
        with self._lock:
            _write_event(self._fd, EV_REL, REL_X, dx)
            _write_event(self._fd, EV_REL, REL_Y, dy)
            _write_event(self._fd, EV_SYN, SYN_REPORT, 0)

    def click(self, button: int = BTN_LEFT):
        """Send a mouse button click."""
        if self._fd is None:
            return
        with self._lock:
            _write_event(self._fd, EV_KEY, button, 1)  # press
            _write_event(self._fd, EV_SYN, SYN_REPORT, 0)
            _write_event(self._fd, EV_KEY, button, 0)  # release
            _write_event(self._fd, EV_SYN, SYN_REPORT, 0)

    def close(self):
        """Destroy and close the virtual mouse."""
        if self._fd is not None:
            try:
                fcntl.ioctl(self._fd, UI_DEV_DESTROY)
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
            logger.info("Virtual mouse destroyed")

    def is_open(self) -> bool:
        return self._fd is not None

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *args):
        self.close()


class GyroReceiver:
    """
    Processes gyroscope/orientation data from the Android client and
    drives a VirtualMouse for head-look control in games.

    Expected JSON message format from Android DataChannel:
        {"type": "gyro", "az": 0.123, "ay": -0.05, "ax": 0.01,
         "pitch": 1.23, "yaw": 0.45, "roll": 0.12}

    The 'pitch' and 'yaw' Euler angles (radians) are used for mouse movement.
    """

    def __init__(self,
                 sensitivity_x: float = 8.0,
                 sensitivity_y: float = 6.0,
                 deadzone: float = 0.005):
        """
        Args:
            sensitivity_x: Horizontal mouse pixels per radian.
            sensitivity_y: Vertical mouse pixels per radian.
            deadzone: Minimum angular change to register movement.
        """
        self._mouse = VirtualMouse()
        self._enabled = False
        self._sensitivity_x = sensitivity_x
        self._sensitivity_y = sensitivity_y
        self._deadzone = deadzone

        # Low-pass filter state
        self._prev_yaw   = None
        self._prev_pitch = None
        self._alpha      = 0.4   # smoothing factor (0=heavy, 1=none)

        # Callback for mode-change notifications
        self.on_error: Optional[Callable[[str], None]] = None

    # ── Public API ────────────────────────────────────────────────────────────

    def enable(self) -> bool:
        """Open virtual mouse device and start processing gyro data."""
        if self._enabled:
            return True
        ok = self._mouse.open()
        if ok:
            self._enabled = True
            self._prev_yaw = None
            self._prev_pitch = None
            logger.info("GyroReceiver enabled - head-look active")
        else:
            if self.on_error:
                self.on_error(
                    "No se pudo crear el ratón virtual. "
                    "Ejecuta: sudo modprobe uinput"
                )
        return ok

    def disable(self):
        """Stop processing and close virtual mouse."""
        self._enabled = False
        self._mouse.close()
        logger.info("GyroReceiver disabled")

    def is_enabled(self) -> bool:
        return self._enabled

    def set_sensitivity(self, x: float, y: float):
        self._sensitivity_x = x
        self._sensitivity_y = y

    def process_message(self, raw_message: str):
        """
        Parse a JSON control message from the Android client and
        move the virtual mouse accordingly.

        Call this from the WebRTC DataChannel message handler.
        """
        if not self._enabled:
            return
        try:
            data = json.loads(raw_message)
            msg_type = data.get('type', '')

            if msg_type == 'gyro':
                self._handle_gyro(data)
            elif msg_type == 'mouse_click':
                btn_map = {'left': BTN_LEFT, 'right': BTN_RIGHT, 'middle': BTN_MIDDLE}
                btn = btn_map.get(data.get('button', 'left'), BTN_LEFT)
                self._mouse.click(btn)

        except (json.JSONDecodeError, KeyError) as e:
            logger.debug(f"GyroReceiver: bad message: {e}")

    def process_raw(self, az: float, pitch: float, yaw: float, roll: float = 0.0):
        """
        Directly process orientation angles (radians).
        az = angular velocity z-axis, pitch / yaw = Euler angles.
        """
        if not self._enabled:
            return
        self._handle_gyro({'pitch': pitch, 'yaw': yaw, 'az': az, 'roll': roll})

    # ── Internal ──────────────────────────────────────────────────────────────

    def _handle_gyro(self, data: dict):
        """Process orientation data and move virtual mouse."""
        yaw   = float(data.get('yaw',   data.get('az', 0.0)))
        pitch = float(data.get('pitch', data.get('ay', 0.0)))

        # First sample: seed the filter
        if self._prev_yaw is None:
            self._prev_yaw   = yaw
            self._prev_pitch = pitch
            return

        # Low-pass filter to smooth jitter
        smooth_yaw   = self._alpha * yaw   + (1 - self._alpha) * self._prev_yaw
        smooth_pitch = self._alpha * pitch + (1 - self._alpha) * self._prev_pitch

        delta_yaw   = smooth_yaw   - self._prev_yaw
        delta_pitch = smooth_pitch - self._prev_pitch

        # Deadzone
        if abs(delta_yaw)   < self._deadzone:
            delta_yaw = 0.0
        if abs(delta_pitch) < self._deadzone:
            delta_pitch = 0.0

        if delta_yaw != 0.0 or delta_pitch != 0.0:
            dx = int(delta_yaw   * self._sensitivity_x)
            dy = int(delta_pitch * self._sensitivity_y)
            if dx != 0 or dy != 0:
                self._mouse.move(dx, dy)

        self._prev_yaw   = smooth_yaw
        self._prev_pitch = smooth_pitch


# ── Module-level singleton ────────────────────────────────────────────────────

_gyro_instance: Optional[GyroReceiver] = None


def get_gyro_receiver() -> GyroReceiver:
    """Get or create the global GyroReceiver singleton."""
    global _gyro_instance
    if _gyro_instance is None:
        _gyro_instance = GyroReceiver()
    return _gyro_instance


def check_uinput_available() -> bool:
    """Check if /dev/uinput is accessible without actually opening it."""
    if not os.path.exists(UINPUT_PATH):
        return False
    # Check if we can open it (needs write permission)
    try:
        fd = os.open(UINPUT_PATH, os.O_WRONLY | os.O_NONBLOCK)
        os.close(fd)
        return True
    except (OSError, PermissionError):
        return False
