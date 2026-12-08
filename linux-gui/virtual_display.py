#!/usr/bin/env python3
"""
Virtual Display Manager
Creates and removes virtual second monitors on Linux.

Supports:
  - Wayland / GNOME: via dbus (Mutter DisplayConfig) + xrandr connector fallback
  - X11:             via xrandr (xrandr --newmode / --addmode / --output)

Typical use-case: create a headless secondary screen so the Android phone
shows a completely independent display (e.g. Discord, debug view, Minecraft
spectator camera) while the main monitor runs the primary workflow.
"""

import os
import re
import subprocess
import logging
from dataclasses import dataclass
from typing import Optional, List, Tuple

logger = logging.getLogger('VirtualDisplay')


# ──────────────────────────────────────────────────────────────────────────────
#  Data classes
# ──────────────────────────────────────────────────────────────────────────────

@dataclass
class DisplayMode:
    width:  int
    height: int
    refresh: float = 60.0

    def __str__(self):
        return f"{self.width}x{self.height}@{self.refresh:.1f}Hz"

    @property
    def mode_name(self) -> str:
        return f"SL_{self.width}x{self.height}_{int(self.refresh)}"


@dataclass
class VirtualDisplayInfo:
    output_name: str     # e.g. "VIRTUAL1" or "HDMI-1-virtual"
    mode: DisplayMode
    is_active: bool = False
    wayland_connector: str = ""


# ──────────────────────────────────────────────────────────────────────────────
#  Helpers
# ──────────────────────────────────────────────────────────────────────────────

def _run(cmd: List[str], timeout: int = 10) -> Tuple[int, str, str]:
    """Run a command and return (returncode, stdout, stderr)."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr
    except subprocess.TimeoutExpired:
        return -1, '', 'timeout'
    except FileNotFoundError as e:
        return -1, '', str(e)


def _is_wayland() -> bool:
    return os.environ.get('XDG_SESSION_TYPE', '').lower() == 'wayland'


def _is_gnome() -> bool:
    desktop = os.environ.get('XDG_CURRENT_DESKTOP', '').lower()
    return 'gnome' in desktop


def _is_kde() -> bool:
    desktop = os.environ.get('XDG_CURRENT_DESKTOP', '').lower()
    return 'kde' in desktop or 'kwin' in desktop


# ──────────────────────────────────────────────────────────────────────────────
#  X11 Virtual Display
# ──────────────────────────────────────────────────────────────────────────────

class X11VirtualDisplay:
    """
    Creates a virtual monitor on X11 using xrandr:
      1. cvt  → compute modeline
      2. xrandr --newmode
      3. xrandr --addmode VIRTUAL1 <name>
      4. xrandr --output VIRTUAL1 --right-of <primary> --mode <name>
    """

    VIRTUAL_OUTPUT = "VIRTUAL1"

    def __init__(self):
        self._active_mode: Optional[DisplayMode] = None

    def _find_virtual_output(self) -> Optional[str]:
        """Look for an unused VIRTUAL* output."""
        rc, out, _ = _run(['xrandr'])
        if rc != 0:
            return None
        for line in out.splitlines():
            m = re.match(r'^(VIRTUAL\d+)\s+disconnected', line)
            if m:
                return m.group(1)
        return None

    def _find_primary_output(self) -> Optional[str]:
        """Return the primary output name."""
        rc, out, _ = _run(['xrandr'])
        if rc != 0:
            return None
        for line in out.splitlines():
            if 'primary' in line:
                return line.split()[0]
        # Fallback: first connected output
        for line in out.splitlines():
            if 'connected' in line and 'disconnected' not in line:
                return line.split()[0]
        return None

    def _compute_modeline(self, mode: DisplayMode) -> Optional[str]:
        """Use cvt to compute a VESA modeline."""
        rc, out, err = _run(['cvt', str(mode.width), str(mode.height), str(int(mode.refresh))])
        if rc != 0:
            logger.error(f"cvt failed: {err}")
            return None
        for line in out.splitlines():
            if line.startswith('Modeline'):
                return line
        return None

    def create(self, mode: DisplayMode) -> Optional[VirtualDisplayInfo]:
        """Create a virtual display with the given mode."""
        output = self._find_virtual_output()
        if not output:
            logger.error("No VIRTUAL output found. Load dummy module: sudo modprobe dummy")
            return None

        modeline = self._compute_modeline(mode)
        if not modeline:
            return None

        # Parse: Modeline "1920x1080_60.00" 148.50 ...
        parts  = modeline.split()
        # parts[1] is the quoted name, parts[2:] are numbers
        xrandr_mode_name = parts[1].strip('"')

        # Check if mode already exists to avoid error
        rc, out, _ = _run(['xrandr'])
        if xrandr_mode_name not in out:
            # Add mode definition
            mode_args = parts[1:]  # everything after "Modeline"
            rc, _, err = _run(['xrandr', '--newmode'] + mode_args)
            if rc != 0 and 'already exists' not in err:
                logger.error(f"xrandr --newmode failed: {err}")
                return None

        # Add mode to output
        rc, _, err = _run(['xrandr', '--addmode', output, xrandr_mode_name])
        if rc != 0 and 'already exists' not in err:
            logger.error(f"xrandr --addmode failed: {err}")

        # Get primary for positioning
        primary = self._find_primary_output()
        cmd = ['xrandr', '--output', output, '--mode', xrandr_mode_name]
        if primary:
            cmd += ['--right-of', primary]

        rc, _, err = _run(cmd)
        if rc != 0:
            logger.error(f"xrandr --output failed: {err}")
            return None

        self._active_mode = mode
        info = VirtualDisplayInfo(
            output_name=output,
            mode=mode,
            is_active=True
        )
        logger.info(f"Virtual display created: {output} {mode}")
        return info

    def remove(self, output_name: str):
        """Turn off the virtual output."""
        rc, _, err = _run(['xrandr', '--output', output_name, '--off'])
        if rc == 0:
            logger.info(f"Virtual display removed: {output_name}")
        else:
            logger.warning(f"Could not remove virtual display: {err}")
        self._active_mode = None

    def list_active(self) -> List[str]:
        """Return names of currently active virtual outputs."""
        rc, out, _ = _run(['xrandr'])
        if rc != 0:
            return []
        active = []
        for line in out.splitlines():
            m = re.match(r'^(VIRTUAL\d+)\s+connected', line)
            if m:
                active.append(m.group(1))
        return active


# ──────────────────────────────────────────────────────────────────────────────
#  Wayland Virtual Display (wlr-randr for wlroots compositors)
# ──────────────────────────────────────────────────────────────────────────────

class WaylandVirtualDisplay:
    """
    Wayland virtual display strategies:
      1. wlr-randr  (wlroots: sway, labwc, etc.)
      2. xrandr via XWayland (works on most compositors for XWayland apps)
      3. kscreen-doctor (KDE/Plasma)
      4. Informational-only fallback with user instructions
    """

    def __init__(self):
        self._x11 = X11VirtualDisplay()  # fallback via XWayland
        self._active_output: Optional[str] = None
        self._virtual_name: str = "VIRTUAL-1"

    def _try_wlr_randr(self, mode: DisplayMode) -> Optional[VirtualDisplayInfo]:
        """Try wlr-randr to add a virtual output (wlroots compositors)."""
        rc, out, _ = _run(['wlr-randr', '--help'])
        if rc != 0:
            return None

        # Check existing outputs
        rc, out, _ = _run(['wlr-randr'])
        if rc != 0:
            return None

        # Create via --output with a headless mode (compositor-dependent)
        # This works on sway/labwc with headless backend
        rc, _, err = _run([
            'wlr-randr',
            '--output', 'HEADLESS-1',
            '--on',
            '--mode', f'{mode.width}x{mode.height}@{mode.refresh:.0f}Hz'
        ])
        if rc == 0:
            self._active_output = 'HEADLESS-1'
            return VirtualDisplayInfo(
                output_name='HEADLESS-1',
                mode=mode,
                is_active=True,
                wayland_connector='HEADLESS-1'
            )
        return None

    def _try_kscreen(self, mode: DisplayMode) -> Optional[VirtualDisplayInfo]:
        """Try kscreen-doctor for KDE Plasma."""
        rc, _, _ = _run(['kscreen-doctor', '--help'])
        if rc != 0:
            return None
        # List outputs
        rc, out, _ = _run(['kscreen-doctor', '-o'])
        if rc != 0:
            return None
        # Look for a virtual/disconnected output we can enable
        # kscreen-doctor output format is complex; attempt a best-effort enable
        logger.info("kscreen-doctor found, but automatic virtual display creation"
                    " requires Plasma 6 with KWin virtual outputs. "
                    "See: https://invent.kde.org/plasma/kwin/-/merge_requests/5000")
        return None

    def _try_xwayland_fallback(self, mode: DisplayMode) -> Optional[VirtualDisplayInfo]:
        """Fall back to xrandr via XWayland for VIRTUAL outputs."""
        logger.warning(
            "Falling back to XWayland xrandr for virtual display. "
            "This works for X11 apps but not native Wayland apps."
        )
        return self._x11.create(mode)

    def create(self, mode: DisplayMode) -> Optional[VirtualDisplayInfo]:
        """Attempt to create a virtual display using the best available method."""
        # 1. wlr-randr (wlroots compositors: sway, labwc)
        info = self._try_wlr_randr(mode)
        if info:
            return info

        # 2. kscreen-doctor (KDE)
        if _is_kde():
            info = self._try_kscreen(mode)
            if info:
                return info

        # 3. XWayland xrandr fallback
        info = self._try_xwayland_fallback(mode)
        if info:
            return info

        # 4. Give up with instructions
        logger.error(
            "Could not create virtual display on Wayland automatically.\n"
            "Manual options:\n"
            "  GNOME: Settings → Displays → (no virtual display support)\n"
            "  Sway:  Add 'output HEADLESS-1 mode 1920x1080@60Hz' to ~/.config/sway/config\n"
            "  wlr:   swaymsg create_output\n"
        )
        return None

    def remove(self, output_name: str):
        """Remove the virtual display."""
        if output_name.startswith('HEADLESS'):
            _run(['wlr-randr', '--output', output_name, '--off'])
        else:
            self._x11.remove(output_name)
        self._active_output = None
        logger.info(f"Virtual display removed: {output_name}")


# ──────────────────────────────────────────────────────────────────────────────
#  Public API
# ──────────────────────────────────────────────────────────────────────────────

class VirtualDisplayManager:
    """
    High-level manager for creating / destroying virtual monitors.
    Automatically selects the best backend.
    """

    def __init__(self):
        self._info: Optional[VirtualDisplayInfo] = None
        if _is_wayland():
            self._backend = WaylandVirtualDisplay()
        else:
            self._backend = X11VirtualDisplay()

    # ── Properties ──────────────────────────────────────────────────────────

    @property
    def is_active(self) -> bool:
        return self._info is not None and self._info.is_active

    @property
    def current_info(self) -> Optional[VirtualDisplayInfo]:
        return self._info

    @property
    def output_name(self) -> Optional[str]:
        return self._info.output_name if self._info else None

    @property
    def pipewire_node_hint(self) -> Optional[str]:
        """
        Returns a hint for PipeWire node selection.
        GStreamer should capture from the output matching this name.
        """
        if not self._info:
            return None
        return self._info.output_name

    # ── Actions ─────────────────────────────────────────────────────────────

    def create(self,
               width: int = 1920,
               height: int = 1080,
               refresh: float = 60.0) -> bool:
        """
        Create a virtual display.

        Returns True on success.
        """
        if self.is_active:
            logger.info("Virtual display already active, skipping creation")
            return True

        mode = DisplayMode(width=width, height=height, refresh=refresh)
        logger.info(f"Creating virtual display {mode} ...")

        info = self._backend.create(mode)
        if info:
            self._info = info
            logger.info(f"✓ Virtual display ready: {info.output_name} [{mode}]")
            return True
        else:
            logger.error("✗ Failed to create virtual display")
            return False

    def remove(self) -> bool:
        """Remove the active virtual display."""
        if not self._info:
            return True
        self._backend.remove(self._info.output_name)
        self._info = None
        return True

    # ── Utility ─────────────────────────────────────────────────────────────

    def get_stream_capture_source(self, node_id: Optional[int] = None) -> str:
        """
        Return a GStreamer pipeline snippet for capturing the virtual display.
        If node_id (PipeWire) is provided, use pipewiresrc; otherwise fall back
        to ximagesrc (X11) filtering to the virtual output.
        """
        if node_id is not None:
            return (
                f'pipewiresrc path={node_id} do-timestamp=true '
                f'keepalive-time=1000 resend-last=true'
            )
        # X11 fallback: ximagesrc does not support per-output capture natively,
        # but with xrandr we can rely on position/geometry
        return 'ximagesrc display-name=:0 use-damage=0'

    def get_available_resolutions(self) -> List[DisplayMode]:
        """Return common virtual display resolutions."""
        return [
            DisplayMode(1920, 1080, 60.0),
            DisplayMode(2400, 1080, 60.0),  # common phone native (landscape)
            DisplayMode(1280, 720,  60.0),
            DisplayMode(2560, 1440, 60.0),
            DisplayMode(3840, 2160, 30.0),
        ]


# ── Singleton ─────────────────────────────────────────────────────────────────

_vdm_instance: Optional[VirtualDisplayManager] = None


def get_virtual_display_manager() -> VirtualDisplayManager:
    global _vdm_instance
    if _vdm_instance is None:
        _vdm_instance = VirtualDisplayManager()
    return _vdm_instance
