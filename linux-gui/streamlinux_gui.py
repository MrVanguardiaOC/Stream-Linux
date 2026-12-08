#!/usr/bin/env python3
"""
StreamLinux - Linux Host Control Panel
Modern GTK4/Adwaita application for controlling screen streaming to Android devices.
Redesigned with better organization and sections.
Now with real WebRTC streaming and persistent settings!
"""

import os
import sys

# Add StreamLinux library path for installed packages
# This allows imports from /usr/share/streamlinux/ when installed via RPM
# Local development directory always takes priority (sys.path[0] is set by Python
# to the script's directory); installed paths are appended so they only resolve
# modules that are NOT found locally.
_streamlinux_lib_paths = [
    '/usr/share/streamlinux',
    '/usr/local/share/streamlinux',
]
for _path in _streamlinux_lib_paths:
    if os.path.isdir(_path) and _path not in sys.path:
        sys.path.append(_path)  # Low priority: local dir wins

import gi
gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')

from gi.repository import Gtk, Adw, GLib, Gio, Gdk, GdkPixbuf
import socket
import json
import threading
import subprocess
import time
import uuid
import hashlib
from pathlib import Path
from datetime import datetime
from enum import Enum
from typing import Any, Callable, Dict, Optional

# Try to import QR code library
try:
    import qrcode
    from io import BytesIO
    HAS_QRCODE = True
except ImportError:
    HAS_QRCODE = False
    print("Warning: qrcode library not found. Install with: pip install qrcode[pil]")

# Import WebRTC streamer
try:
    from webrtc_streamer import WebRTCStreamer, StreamConfig, StreamerState
    HAS_WEBRTC = True
except ImportError:
    HAS_WEBRTC = False
    print("Warning: WebRTC streamer not available")

# Import USB Manager for ADB port forwarding
try:
    from usb_manager import USBManager, USBState, get_usb_manager
    HAS_USB = True
except ImportError:
    HAS_USB = False
    print("Warning: USB manager not available - USB streaming disabled")

# Import i18n module
try:
    from i18n import get_i18n, _, set_language, get_language
    HAS_I18N = True
except ImportError:
    HAS_I18N = False
    print("Warning: i18n module not available - using English only")
    def _(key, **kwargs): return key
    def get_i18n(): return None
    def set_language(lang): pass
    def get_language(): return 'en'

# Import Security module
try:
    from security import SecurityManager, get_security_manager, PendingConnection, AuthorizedDevice
    HAS_SECURITY = True
except ImportError:
    HAS_SECURITY = False
    print("Warning: Security module not available - connections will not be secured")


class AppConfig:
    """Persistent configuration manager using JSON file storage"""
    
    CONFIG_DIR = Path.home() / ".config" / "streamlinux"
    CONFIG_FILE = CONFIG_DIR / "settings.json"
    
    # Default settings
    DEFAULTS = {
        # Video settings
        'video_encoder': 'auto',  # auto, vaapi, nvenc, software
        'video_bitrate': 8,       # Mbps
        'video_preset': 'veryfast',  # ultrafast, veryfast, fast, medium, slow
        'video_quality': 'auto',   # auto, 1080p, 720p, 480p
        'video_fps': 60,
        
        # Capture settings
        'capture_method': 'auto',  # auto, pipewire, xdg-portal, x11
        'capture_screen': 0,       # Screen index or -1 for all
        
        # Audio settings
        'audio_enabled': True,
        'audio_source': 'system',  # system, microphone, both, application, none
        'audio_codec': 'opus',     # opus, aac
        'audio_bitrate': 510,      # kbps (510 = max Opus quality)
        'audio_app_id': None,      # PulseAudio sink-input index for application audio
        'audio_app_binary': None,  # Binary name to find sink-input dynamically
        
        # Network settings
        'port': 54321,
        'stun_server': 'stun://stun.l.google.com:19302',
        'turn_server': '',
        
        # Security settings
        'security_require_auth': True,    # Require authentication for connections
        'security_require_pin': True,     # Show PIN for new devices
        'security_auto_trust': False,     # Auto-trust devices after first connection
        'security_token_expiry': 300,     # Token validity in seconds (5 min)
        
        # Startup settings
        'autostart': False,
        'autostream': False,
        'minimize_to_tray': False,
        
        # Debug settings
        'verbose_logging': False,
        'show_stats_overlay': False,
        
        # UI settings
        'window_width': 800,
        'window_height': 600,
        'language': 'system',  # system, en, es
        
        # USB settings
        'usb_boost_enabled': True,       # Auto-boost quality for USB
        'usb_bitrate_multiplier': 2.0,   # Multiply bitrate for USB (2x)

        # ── New feature settings ──────────────────────────────────────────
        # H.265 / smart encoding
        'prefer_h265': False,            # Use H.265/HEVC if available
        'smart_encoding': True,          # Reduce bitrate on static scenes

        # Virtual display (second monitor)
        'virtual_display_enabled': False,
        'virtual_display_width': 1920,
        'virtual_display_height': 1080,
        'virtual_display_refresh': 60,

        # Audio modes
        'audio_mode': 'desktop',         # gaming, cinema, desktop

        # Gyroscope (head-look)
        'gyro_enabled': False,
        'gyro_sensitivity_x': 8.0,
        'gyro_sensitivity_y': 6.0,

        # Wake-on-LAN
        'wol_mac': '',
        'wol_broadcast': '255.255.255.255',
    }
    
    _instance = None
    _listeners: Dict[str, list] = {}
    
    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance
    
    def __init__(self):
        if self._initialized:
            return
        self._initialized = True
        self._config = dict(self.DEFAULTS)
        self._listeners = {}
        self._load()
    
    def _load(self):
        """Load configuration from file"""
        try:
            if self.CONFIG_FILE.exists():
                with open(self.CONFIG_FILE, 'r') as f:
                    saved = json.load(f)
                    # Merge with defaults (to handle new settings)
                    for key, value in saved.items():
                        if key in self.DEFAULTS:
                            self._config[key] = value
                print(f"Loaded config from {self.CONFIG_FILE}")
        except Exception as e:
            print(f"Error loading config: {e}")
    
    def _save(self):
        """Save configuration to file"""
        try:
            # Security: Create directory with restricted permissions (vuln-0008)
            self.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            import os
            os.chmod(self.CONFIG_DIR, 0o700)  # Only owner can access directory

            # Atomic write: write to temp file then rename to avoid corruption on crash
            tmp_file = self.CONFIG_FILE.with_suffix('.tmp')
            with open(tmp_file, 'w') as f:
                json.dump(self._config, f, indent=2)
            os.replace(tmp_file, self.CONFIG_FILE)

            # Security: Set restrictive file permissions (vuln-0008)
            os.chmod(self.CONFIG_FILE, 0o600)  # Only owner can read/write
            print(f"Saved config to {self.CONFIG_FILE}")
        except Exception as e:
            print(f"Error saving config: {e}")
    
    def get(self, key: str, default: Any = None) -> Any:
        """Get a configuration value"""
        return self._config.get(key, default if default is not None else self.DEFAULTS.get(key))
    
    def set(self, key: str, value: Any, save: bool = True):
        """Set a configuration value"""
        old_value = self._config.get(key)
        self._config[key] = value
        if save:
            self._save()
        # Notify listeners
        if key in self._listeners and old_value != value:
            for callback in self._listeners[key]:
                try:
                    callback(key, value)
                except Exception as e:
                    print(f"Error in config listener: {e}")
    
    def add_listener(self, key: str, callback: Callable[[str, Any], None]):
        """Add a listener for configuration changes"""
        if key not in self._listeners:
            self._listeners[key] = []
        self._listeners[key].append(callback)
    
    def remove_listener(self, key: str, callback: Callable[[str, Any], None]):
        """Remove a listener"""
        if key in self._listeners and callback in self._listeners[key]:
            self._listeners[key].remove(callback)
    
    def reset_to_defaults(self):
        """Reset all settings to defaults"""
        self._config = dict(self.DEFAULTS)
        self._save()
        # Notify all listeners
        for key, listeners in self._listeners.items():
            for callback in listeners:
                try:
                    callback(key, self._config.get(key))
                except Exception as e:
                    print(f"Error in config listener: {e}")
    
    @property
    def all(self) -> dict:
        """Get all configuration values"""
        return dict(self._config)


def get_audio_applications(include_all_clients: bool = True) -> list:
    """
    Get list of applications for audio capture.
    
    Args:
        include_all_clients: If True, include all PulseAudio/PipeWire clients,
                            not just those currently playing audio.
    
    Returns list of dicts with 'id', 'name', 'app_name', 'is_playing', and 'client_id' keys.
    Works with both PulseAudio and PipeWire in any locale.
    """
    apps = []
    playing_binaries = set()  # Track which apps are playing audio
    
    # Force English output for consistent parsing
    env = os.environ.copy()
    env['LC_ALL'] = 'C'
    env['LANG'] = 'C'
    
    try:
        # First, get sink-inputs (apps currently playing audio)
        result = subprocess.run(
            ['pactl', 'list', 'sink-inputs'],
            capture_output=True, text=True, timeout=5,
            env=env
        )
        
        if result.returncode == 0:
            current_app = {}
            in_properties = False
            
            for line in result.stdout.splitlines():
                stripped = line.strip()
                
                # New sink-input entry
                if stripped.startswith('Sink Input #'):
                    if current_app.get('id'):
                        current_app['is_playing'] = True
                        apps.append(current_app)
                        if current_app.get('binary'):
                            playing_binaries.add(current_app['binary'])
                    sink_id = stripped.split('#')[1].strip()
                    current_app = {'id': sink_id, 'name': '', 'app_name': '', 'is_playing': True, 'binary': ''}
                    in_properties = False
                
                elif stripped == 'Properties:':
                    in_properties = True
                
                elif in_properties and '=' in stripped:
                    key, _, value = stripped.partition('=')
                    key = key.strip()
                    value = value.strip().strip('"')
                    
                    if key == 'application.name':
                        current_app['app_name'] = value
                        if not current_app['name']:
                            current_app['name'] = value
                    elif key == 'media.name' and value and value != 'Playback':
                        current_app['name'] = value
                    elif key == 'application.process.binary':
                        current_app['binary'] = value
                        if not current_app.get('app_name'):
                            current_app['app_name'] = value
                    elif key == 'application.icon_name':
                        current_app['icon'] = value
            
            # Don't forget the last one
            if current_app.get('id'):
                current_app['is_playing'] = True
                apps.append(current_app)
                if current_app.get('binary'):
                    playing_binaries.add(current_app['binary'])
        
        # Now get all clients (applications connected to PulseAudio/PipeWire)
        if include_all_clients:
            result = subprocess.run(
                ['pactl', 'list', 'clients'],
                capture_output=True, text=True, timeout=5,
                env=env
            )
            
            if result.returncode == 0:
                # System/internal processes to filter out
                system_processes = {
                    'pipewire', 'wireplumber', 'pulseaudio', 'pactl', 'pw-cli',
                    'uresourced', 'gsd-media-keys', 'xdg-desktop-portal',
                    'gnome-shell', 'kwin', 'plasmashell', 'pipewire-pulse'
                }
                
                current_client = {}
                in_properties = False
                
                for line in result.stdout.splitlines():
                    stripped = line.strip()
                    
                    if stripped.startswith('Client #'):
                        if current_client.get('client_id') and current_client.get('binary'):
                            # Only add if not a system process and not already playing
                            binary = current_client.get('binary', '').lower()
                            if binary not in system_processes and binary not in playing_binaries:
                                current_client['is_playing'] = False
                                current_client['id'] = f"client_{current_client['client_id']}"
                                apps.append(current_client)
                        
                        client_id = stripped.split('#')[1].strip()
                        current_client = {'client_id': client_id, 'name': '', 'app_name': '', 'binary': ''}
                        in_properties = False
                    
                    elif stripped == 'Properties:':
                        in_properties = True
                    
                    elif in_properties and '=' in stripped:
                        key, _, value = stripped.partition('=')
                        key = key.strip()
                        value = value.strip().strip('"')
                        
                        if key == 'application.name':
                            current_client['app_name'] = value
                            if not current_client['name']:
                                current_client['name'] = value
                        elif key == 'application.process.binary':
                            current_client['binary'] = value
                            if not current_client.get('app_name'):
                                current_client['app_name'] = value
                
                # Don't forget the last client
                if current_client.get('client_id') and current_client.get('binary'):
                    binary = current_client.get('binary', '').lower()
                    if binary not in system_processes and binary not in playing_binaries:
                        current_client['is_playing'] = False
                        current_client['id'] = f"client_{current_client['client_id']}"
                        apps.append(current_client)
        
        # Clean up - set display names
        for app in apps:
            if not app.get('name') and app.get('app_name'):
                app['name'] = app['app_name']
            elif not app.get('name') and app.get('binary'):
                app['name'] = app['binary'].title()
            elif not app.get('name'):
                app['name'] = f"App #{app.get('id', '?')}"
            
            # Create display string with playing indicator
            playing_indicator = "🔊 " if app.get('is_playing') else "   "
            if app.get('app_name') and app['app_name'] != app['name']:
                app['display'] = f"{playing_indicator}{app['app_name']}: {app['name']}"
            else:
                app['display'] = f"{playing_indicator}{app['name']}"
                
    except Exception as e:
        print(f"Error getting audio applications: {e}")
    
    return apps


class StreamState(Enum):
    STOPPED = "stopped"
    STARTING = "starting"
    STREAMING = "streaming"
    ERROR = "error"


class StreamLinuxApp(Adw.Application):
    """Main application class"""
    
    def __init__(self):
        super().__init__(
            application_id='com.streamlinux.host',
            flags=Gio.ApplicationFlags.FLAGS_NONE
        )
        self.window = None
        
    def do_activate(self):
        if not self.window:
            self.window = MainWindow(application=self)
        self.window.present()
        
    def do_startup(self):
        Adw.Application.do_startup(self)
        
        # Load language setting from config
        config = AppConfig()
        lang = config.get('language')
        if lang and lang != 'system':
            set_language(lang)
        
        # Create app menu actions
        self.create_action('about', self.on_about)
        self.create_action('preferences', self.on_preferences)
        self.create_action('quit', self.on_quit)
        
    def create_action(self, name, callback):
        action = Gio.SimpleAction.new(name, None)
        action.connect('activate', callback)
        self.add_action(action)
        
    def on_about(self, action, param):
        self.window.show_about()
        
    def on_preferences(self, action, param):
        self.window.show_preferences()
        
    def on_quit(self, action, param):
        self.quit()


class MainWindow(Adw.ApplicationWindow):
    """Main application window with organized sections"""
    
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        
        self.set_title("StreamLinux")
        
        # State
        self.stream_state = StreamState.STOPPED
        self.stream_process = None
        self.signaling_process = None
        self.start_time = None
        self.connected_clients = []
        self.current_session_token = None  # Token for signaling auth

        # Stats update coalescing (prevents idle_add queue buildup on fast stat ticks)
        self._stats_update_pending = False
        self._pending_stats: dict = {}
        # CSS guard — skip redundant remove/add work when stream state hasn't changed
        self._last_ui_state = None
        # update_ui guard — skip repeated zero-label writes when already stopped
        self._stats_cleared = True

        # WebRTC Streamer
        self.streamer = None
        
        # Security Manager
        self.security_manager = None
        if HAS_SECURITY:
            self.security_manager = get_security_manager()
            self.security_manager.on_connection_request = self._on_connection_request
            self.security_manager.on_connection_authorized = self._on_connection_authorized
            self.security_manager.on_connection_rejected = self._on_connection_rejected
        
        # USB Manager for ADB port forwarding
        self.usb_manager = None
        if HAS_USB:
            self.usb_manager = get_usb_manager()
            self.usb_manager.on_device_connected = self._on_usb_device_connected
            self.usb_manager.on_device_disconnected = self._on_usb_device_disconnected
            self.usb_manager.on_state_changed = self._on_usb_state_changed
        
        # Load persistent configuration
        self.config = AppConfig()
        
        # Set window size from config
        self.set_default_size(
            self.config.get('window_width'),
            self.config.get('window_height')
        )
        
        # Track window size changes
        self.connect('notify::default-width', self._on_window_size_changed)
        self.connect('notify::default-height', self._on_window_size_changed)
        
        # Handle window close to clean up resources
        self.connect('close-request', self._on_close_request)
        
        # Get local IP
        self.local_ip = self.get_local_ip()
        
        # Build UI
        self.build_ui()
        
        # Start update timer
        GLib.timeout_add(1000, self.update_ui)
        
        # Auto-start signaling server
        self.start_signaling_server()
        
        # Auto-stream if configured
        if self.config.get('autostream'):
            GLib.timeout_add(1000, self._delayed_autostart)
    
    def _on_window_size_changed(self, *args):
        """Save window size when changed"""
        width, height = self.get_default_size()
        if width > 0 and height > 0:
            self.config.set('window_width', width, save=False)
            self.config.set('window_height', height)
    
    def _delayed_autostart(self):
        """Start streaming after a short delay (for autostream)"""
        if self.config.get('autostream') and self.stream_state == StreamState.STOPPED:
            self.start_streaming()
        return False  # Don't repeat
    
    def _on_close_request(self, window):
        """Handle window close request - cleanup all resources"""
        # If streaming and minimize_to_tray enabled, just hide instead of closing
        if (self.config.get('minimize_to_tray')
                and self.stream_state != StreamState.STOPPED):
            self.set_visible(False)
            toast = Adw.Toast.new("StreamLinux en segundo plano — transmisión activa")
            toast.set_timeout(3)
            self.toast_overlay.add_toast(toast)
            return True  # Prevent close

        print("🔄 Cerrando aplicación...")
        
        # Stop streaming first
        if self.stream_state != StreamState.STOPPED:
            print("  ⏹️ Deteniendo streaming...")
            if self.streamer:
                self.streamer.stop()
                self.streamer = None
        
        # Stop USB manager
        if hasattr(self, 'usb_manager') and self.usb_manager:
            print("  🔌 Limpiando USB manager...")
            self.usb_manager.stop_device_monitor()
        
        # Stop signaling server
        if hasattr(self, 'signaling_process') and self.signaling_process:
            print("  🌐 Deteniendo servidor de señalización...")
            try:
                self.signaling_process.terminate()
                self.signaling_process.wait(timeout=2)
            except:
                self.signaling_process.kill()
            self.signaling_process = None
        
        # Save window state
        width = self.get_default_size()[0]
        height = self.get_default_size()[1]
        if width > 0 and height > 0:
            self.config.set('window_width', width, save=False)
            self.config.set('window_height', height)
        
        print("✅ Aplicación cerrada correctamente")
        return False  # Allow window to close
        
    def get_local_ip(self):
        """Get the local IP address"""
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            s.close()
            return ip
        except:
            return "127.0.0.1"
    
    def build_ui(self):
        """Build the main UI with navigation"""
        # Main layout
        self.main_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.set_content(self.main_box)
        
        # Header bar
        header = Adw.HeaderBar()

        title_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=7)
        title_box.set_valign(Gtk.Align.CENTER)

        icon = Gtk.Image.new_from_icon_name("video-display-symbolic")
        icon.set_pixel_size(16)
        icon.add_css_class("app-title-icon")
        title_box.append(icon)

        wordmark = Gtk.Label(label="StreamLinux")
        wordmark.add_css_class("app-wordmark")
        title_box.append(wordmark)

        header.set_title_widget(title_box)
        
        # Menu button
        menu_button = Gtk.MenuButton()
        menu_button.set_icon_name("open-menu-symbolic")
        menu_button.set_tooltip_text(_('tooltip_settings'))
        
        menu = Gio.Menu()
        menu.append(_('preferences'), "app.preferences")
        menu.append(_('about'), "app.about")
        menu.append(_('close'), "app.quit")
        menu_button.set_menu_model(menu)
        header.pack_end(menu_button)
        
        self.main_box.append(header)
        
        # Toast overlay
        self.toast_overlay = Adw.ToastOverlay()
        self.main_box.append(self.toast_overlay)
        
        # Navigation view
        self.nav_view = Adw.NavigationView()
        self.toast_overlay.set_child(self.nav_view)
        
        # Main page
        main_page = self.create_main_page()
        self.nav_view.push(main_page)
        
    def create_main_page(self):
        """Create the main dashboard page"""
        page = Adw.NavigationPage()
        page.set_title("Inicio")

        # Scrolled content
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        page.set_child(scrolled)

        # Clamp for responsive width
        clamp = Adw.Clamp()
        clamp.set_maximum_size(820)
        clamp.set_margin_start(16)
        clamp.set_margin_end(16)
        clamp.set_margin_top(20)
        clamp.set_margin_bottom(20)
        scrolled.set_child(clamp)

        # Main content box
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20)
        clamp.set_child(content)

        # 1 ── Hero status / control card ────────────────────────
        content.append(self.create_status_section())

        # 2 ── Metric bar (stats) ────────────────────────────────
        content.append(self.create_stats_section())

        # 3 ── Two-column grid: QR  |  Settings + New Features ──
        columns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        columns.set_homogeneous(False)
        content.append(columns)

        left_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        left_col.set_hexpand(True)
        columns.append(left_col)
        left_col.append(self.create_qr_section())

        right_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        right_col.set_hexpand(True)
        columns.append(right_col)
        right_col.append(self.create_quick_settings_section())
        right_col.append(self._create_new_features_section())

        # 4 ── USB section (only when hardware available) ────────
        if HAS_USB:
            content.append(self.create_usb_section())

        # 5 ── Connection info ───────────────────────────────────
        content.append(self.create_connection_section())

        return page
    
    def create_status_section(self):
        """Hero card — left: state title + IP + chip  |  right: toggle button"""
        self.hero_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.hero_card.add_css_class("hero-card")
        self.hero_card.add_css_class("hero-card-idle")

        # ── Main row ──────────────────────────────────────────────
        main_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        main_row.set_margin_start(24)
        main_row.set_margin_end(20)
        main_row.set_margin_top(24)
        main_row.set_margin_bottom(24)

        # ── Left side ─────────────────────────────────────────────
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        left.set_hexpand(True)
        left.set_valign(Gtk.Align.CENTER)

        # State title (e.g. "Transmisión detenida")
        self.hero_state_title = Gtk.Label(label="Transmisión detenida")
        self.hero_state_title.add_css_class("hero-state-title")
        self.hero_state_title.set_halign(Gtk.Align.START)
        left.append(self.hero_state_title)

        # IP:Port address line
        port = self.config.get('port', 54321)
        self.hero_address_label = Gtk.Label(
            label=f"{self.local_ip}:{port}")
        self.hero_address_label.add_css_class("hero-address")
        self.hero_address_label.set_halign(Gtk.Align.START)
        self.hero_address_label.set_selectable(True)
        left.append(self.hero_address_label)

        # Status chip row
        self.status_badge_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.status_badge_box.set_valign(Gtk.Align.CENTER)
        self.status_badge_box.set_halign(Gtk.Align.START)
        self.status_badge_box.add_css_class("status-chip")
        self.status_badge_box.add_css_class("status-chip-offline")
        self.status_badge_box.set_margin_top(4)

        self.status_dot = Gtk.Box()
        self.status_dot.set_size_request(11, 11)
        self.status_dot.set_halign(Gtk.Align.CENTER)
        self.status_dot.set_valign(Gtk.Align.CENTER)
        self.status_dot.add_css_class("status-dot")
        self.status_dot.add_css_class("status-stopped")
        self.status_badge_box.append(self.status_dot)

        self.status_chip_label = Gtk.Label(label="Offline")
        self.status_chip_label.add_css_class("status-chip-text")
        self.status_badge_box.append(self.status_chip_label)
        left.append(self.status_badge_box)

        # Keep hero_sub_label for compat (hidden)
        self.hero_sub_label = Gtk.Label(label="")
        self.hero_sub_label.set_visible(False)
        left.append(self.hero_sub_label)

        main_row.append(left)

        # ── Right side: toggle button ──────────────────────────────
        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        right.set_valign(Gtk.Align.CENTER)
        right.set_halign(Gtk.Align.END)

        self.toggle_btn = Gtk.Button()
        self.toggle_btn.add_css_class("suggested-action")
        self.toggle_btn.add_css_class("pill")
        self.toggle_btn.add_css_class("hero-btn")
        self.toggle_btn.connect("clicked", self.on_toggle_streaming)

        btn_inner = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        btn_inner.set_margin_start(24)
        btn_inner.set_margin_end(24)
        btn_inner.set_margin_top(12)
        btn_inner.set_margin_bottom(12)

        self.toggle_icon = Gtk.Image.new_from_icon_name(
            "media-playback-start-symbolic")
        self.toggle_icon.set_pixel_size(17)
        btn_inner.append(self.toggle_icon)

        self.toggle_label = Gtk.Label(label=_('start_stream'))
        self.toggle_label.add_css_class("heading")
        btn_inner.append(self.toggle_label)

        self.toggle_btn.set_child(btn_inner)
        right.append(self.toggle_btn)

        main_row.append(right)
        self.hero_card.append(main_row)

        # ── Uptime footer (hidden until live) ──────────────────────
        self.uptime_row = Adw.ActionRow()
        self.uptime_row.set_title(_('stream_time'))
        self.uptime_row.set_subtitle("--:--:--")
        self.uptime_row.add_prefix(
            Gtk.Image.new_from_icon_name("preferences-system-time-symbolic"))
        self.uptime_row.add_css_class("hero-uptime-row")
        self.uptime_row.set_visible(False)
        self.hero_card.append(self.uptime_row)

        return self.hero_card
    
    def create_qr_section(self):
        """Create QR code section"""
        group = Adw.PreferencesGroup()
        group.set_title(_('connection_qr'))
        group.set_description(_('msg_qr_scan'))
        
        # QR container
        qr_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        qr_box.set_halign(Gtk.Align.CENTER)
        qr_box.set_margin_top(8)
        qr_box.set_margin_bottom(8)
        
        # QR Frame
        qr_frame = Gtk.Frame()
        qr_frame.add_css_class("card")
        
        qr_inner = Gtk.Box()
        qr_inner.add_css_class("qr-container")
        qr_inner.set_margin_start(16)
        qr_inner.set_margin_end(16)
        qr_inner.set_margin_top(16)
        qr_inner.set_margin_bottom(16)
        
        self.qr_image = Gtk.Picture()
        self.qr_image.set_size_request(180, 180)
        self.qr_image.set_content_fit(Gtk.ContentFit.CONTAIN)
        qr_inner.append(self.qr_image)
        
        qr_frame.set_child(qr_inner)
        qr_box.append(qr_frame)

        # Connection URL shown below the QR
        port = self.config.get('port', 54321)
        self.qr_url_label = Gtk.Label(
            label=f"{self.local_ip}:{port}")
        self.qr_url_label.add_css_class("qr-url-label")
        self.qr_url_label.set_selectable(True)
        qr_box.append(self.qr_url_label)

        # Regenerate button
        self.regen_qr_btn = Gtk.Button(label=_('connection_show_qr'))
        self.regen_qr_btn.set_halign(Gtk.Align.CENTER)
        self.regen_qr_btn.add_css_class("flat")
        self.regen_qr_btn.connect("clicked", lambda b: self._safe_regenerate_qr())
        qr_box.append(self.regen_qr_btn)
        
        # Add to group
        row = Adw.ActionRow()
        row.set_activatable(False)
        row.set_child(qr_box)
        group.add(row)
        
        # Generate initial QR and start refresh timer
        self.update_qr_code()
        self._start_qr_refresh_timer()
        
        return group
    
    def create_quick_settings_section(self):
        """Create quick settings section with persistent configuration"""
        group = Adw.PreferencesGroup()
        group.set_title(_('section_stream_settings'))
        group.set_description(_('app_subtitle'))
        
        # Quality
        self.quality_row = Adw.ComboRow()
        self.quality_row.set_title(_('video_quality'))
        self.quality_row.set_subtitle(_('resolution'))
        quality_options = [_('quality_auto'), "1080p", "720p", "480p"]
        self.quality_row.set_model(Gtk.StringList.new(quality_options))
        # Set from config
        quality_val = self.config.get('video_quality')
        quality_idx = {'auto': 0, '1080p': 1, '720p': 2, '480p': 3}.get(quality_val, 0)
        self.quality_row.set_selected(quality_idx)
        self.quality_row.add_prefix(Gtk.Image.new_from_icon_name("video-display-symbolic"))
        self.quality_row.connect("notify::selected", self._on_quality_changed)
        group.add(self.quality_row)
        
        # FPS
        self.fps_row = Adw.ComboRow()
        self.fps_row.set_title(_('fps'))
        self.fps_row.set_subtitle(_('video_fps'))
        self.fps_row.set_model(Gtk.StringList.new(["60 FPS", "30 FPS", "24 FPS"]))
        fps_val = self.config.get('video_fps')
        fps_idx = {60: 0, 30: 1, 24: 2}.get(fps_val, 0)
        self.fps_row.set_selected(fps_idx)
        self.fps_row.add_prefix(Gtk.Image.new_from_icon_name("view-refresh-symbolic"))
        self.fps_row.connect("notify::selected", self._on_fps_changed)
        group.add(self.fps_row)
        
        # Audio
        self.audio_row = Adw.SwitchRow()
        self.audio_row.set_title(_('audio_system'))
        self.audio_row.set_subtitle(_('audio_enabled'))
        self.audio_row.set_active(self.config.get('audio_enabled'))
        self.audio_row.add_prefix(Gtk.Image.new_from_icon_name("audio-speakers-symbolic"))
        self.audio_row.connect("notify::active", self._on_audio_changed)
        group.add(self.audio_row)
        
        # Hardware encoding
        self.hw_row = Adw.SwitchRow()
        self.hw_row.set_title(_('encoder'))
        self.hw_row.set_subtitle("VAAPI / NVENC")
        hw_enabled = self.config.get('video_encoder') in ['auto', 'vaapi', 'nvenc']
        self.hw_row.set_active(hw_enabled)
        self.hw_row.add_prefix(Gtk.Image.new_from_icon_name("applications-games-symbolic"))
        self.hw_row.connect("notify::active", self._on_hw_encoding_changed)
        group.add(self.hw_row)
        
        # More settings button
        more_row = Adw.ActionRow()
        more_row.set_title(_('preferences'))
        more_row.set_activatable(True)
        more_row.add_prefix(Gtk.Image.new_from_icon_name("emblem-system-symbolic"))
        more_row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
        more_row.connect("activated", lambda r: self.show_preferences())
        group.add(more_row)

        return group

    def _create_new_features_section(self):
        """Create section with new feature quick-toggles (H.265, virtual display, audio mode)"""
        group = Adw.PreferencesGroup()
        group.set_title("Funciones Nuevas")
        group.set_description("H.265, monitor virtual, modo audio, giroscopio")

        # Audio mode (Gaming / Cinema / Desktop)
        self.audio_mode_row = Adw.ComboRow()
        self.audio_mode_row.set_title("Modo Audio")
        self.audio_mode_row.set_subtitle("Fuente optimizada por uso")
        audio_mode_opts = ["Desktop (Sistema)", "Gaming (App por app)", "Cinema (Navegador)"]
        self.audio_mode_row.set_model(Gtk.StringList.new(audio_mode_opts))
        mode_idx = {'desktop': 0, 'gaming': 1, 'cinema': 2}.get(
            self.config.get('audio_mode', 'desktop'), 0)
        self.audio_mode_row.set_selected(mode_idx)
        self.audio_mode_row.add_prefix(Gtk.Image.new_from_icon_name("audio-headphones-symbolic"))
        self.audio_mode_row.connect("notify::selected", self._on_audio_mode_changed)
        group.add(self.audio_mode_row)

        # H.265 encoding toggle
        self.h265_row = Adw.SwitchRow()
        self.h265_row.set_title("H.265 / HEVC")
        self.h265_row.set_subtitle("Mitad de ancho de banda vs VP8")
        self.h265_row.set_active(self.config.get('prefer_h265', False))
        self.h265_row.add_prefix(Gtk.Image.new_from_icon_name("video-x-generic-symbolic"))
        self.h265_row.connect("notify::active", self._on_h265_changed)
        group.add(self.h265_row)

        # Virtual display toggle
        self.virt_display_row = Adw.SwitchRow()
        self.virt_display_row.set_title("Monitor Virtual")
        self.virt_display_row.set_subtitle("Crear pantalla secundaria en el PC")
        self.virt_display_row.set_active(self.config.get('virtual_display_enabled', False))
        self.virt_display_row.add_prefix(Gtk.Image.new_from_icon_name("video-display-symbolic"))
        self.virt_display_row.connect("notify::active", self._on_virtual_display_toggled)
        group.add(self.virt_display_row)

        # Virtual display resolution
        self.virt_res_row = Adw.ComboRow()
        self.virt_res_row.set_title("Resolución Monitor Virtual")
        virt_res_opts = ["1920×1080 @ 60 Hz", "2400×1080 @ 60 Hz", "1280×720 @ 60 Hz"]
        self.virt_res_row.set_model(Gtk.StringList.new(virt_res_opts))
        virt_res_map = {(1920, 1080): 0, (2400, 1080): 1, (1280, 720): 2}
        virt_res_idx = virt_res_map.get(
            (self.config.get('virtual_display_width', 1920),
             self.config.get('virtual_display_height', 1080)), 0)
        self.virt_res_row.set_selected(virt_res_idx)
        self.virt_res_row.add_prefix(Gtk.Image.new_from_icon_name("monitor-symbolic"))
        self.virt_res_row.connect("notify::selected", self._on_virt_res_changed)
        group.add(self.virt_res_row)

        # Gyroscope enable toggle
        self.gyro_row = Adw.SwitchRow()
        self.gyro_row.set_title("Giroscopio (Head-look)")
        self.gyro_row.set_subtitle("Controla el ratón con el teléfono")
        self.gyro_row.set_active(self.config.get('gyro_enabled', False))
        self.gyro_row.add_prefix(Gtk.Image.new_from_icon_name("input-gaming-symbolic"))
        self.gyro_row.connect("notify::active", self._on_gyro_changed)
        group.add(self.gyro_row)

        return group

    # ── Live config hot-apply helpers ─────────────────────────────────

    def _hot_restart_streamer(self, label: str = ""):
        """Restart the running streamer to apply new config without user interaction."""
        if self.stream_state != StreamState.STREAMING:
            return
        msg = f"↻ Aplicando {label}…" if label else "↻ Aplicando cambios…"
        toast = Adw.Toast.new(msg)
        toast.set_timeout(2)
        self.toast_overlay.add_toast(toast)
        if self.streamer:
            try:
                self.streamer.stop()
            except Exception:
                pass
            self.streamer = None
        # Brief pause so GStreamer pipeline can fully tear down
        GLib.timeout_add(600, self._hot_restart_delayed)

    def _hot_restart_delayed(self):
        """GLib timer callback – restart stream after short pause."""
        # User may have manually stopped during the 600ms window
        if self.stream_state == StreamState.STOPPED:
            return False
        self.start_streaming()
        return False  # don't repeat

    # ── Config change handlers ─────────────────────────────────────────

    def _on_audio_mode_changed(self, row, _param):
        """Handle audio mode selection change"""
        idx = row.get_selected()
        mode_map = {0: 'desktop', 1: 'gaming', 2: 'cinema'}
        mode = mode_map.get(idx, 'desktop')
        self.config.set('audio_mode', mode)
        source_map = {'desktop': 'system', 'gaming': 'application', 'cinema': 'system'}
        self.config.set('audio_source', source_map[mode])
        self._show_setting_changed_toast("Modo Audio")
        if mode == 'gaming':
            # Check if the user has already selected an app binary
            if not self.config.get('audio_app_binary'):
                # No app saved yet — guide the user
                toast = Adw.Toast.new("🎮 Gaming: elige la app en Preferencias → Audio")
                toast.set_timeout(5)
                toast.set_button_label("Abrir")
                toast.connect("button-clicked", lambda t: self.show_preferences())
                self.toast_overlay.add_toast(toast)
                return  # Don't hot-restart with no app selected
        self._hot_restart_streamer("modo audio")

    def _on_virtual_display_toggled(self, row, _param):
        """Enable/disable virtual secondary display"""
        enabled = row.get_active()
        self.config.set('virtual_display_enabled', enabled)
        try:
            from virtual_display import get_virtual_display_manager
            mgr = get_virtual_display_manager()
            if enabled:
                w = self.config.get('virtual_display_width', 1920)
                h = self.config.get('virtual_display_height', 1080)
                r = self.config.get('virtual_display_refresh', 60)
                ok = mgr.create(w, h, r)
                if not ok:
                    self._show_toast_error("No se pudo crear el monitor virtual")
                    row.set_active(False)
                    return
            else:
                mgr.remove()
        except Exception as e:
            self._show_toast_error(f"Error monitor virtual: {e}")
        self._show_setting_changed_toast("Monitor Virtual")

    def _on_virt_res_changed(self, row, _param):
        """Handle virtual display resolution change"""
        idx = row.get_selected()
        res_map = {0: (1920, 1080, 60), 1: (2400, 1080, 60), 2: (1280, 720, 60)}
        w, h, r = res_map.get(idx, (1920, 1080, 60))
        self.config.set('virtual_display_width', w)
        self.config.set('virtual_display_height', h)
        self.config.set('virtual_display_refresh', r)

    def _show_toast_error(self, message: str):
        """Show an error toast with a distinct error prefix"""
        try:
            toast = Adw.Toast.new(f"⚠ {message}")
            toast.set_timeout(3)
            self.toast_overlay.add_toast(toast)
        except Exception:
            pass
    
    def _on_quality_changed(self, row, param):
        """Handle quality setting change — apply bitrate immediately if streaming."""
        idx = row.get_selected()
        quality_map = {0: 'auto', 1: '1080p', 2: '720p', 3: '480p'}
        q = quality_map.get(idx, 'auto')
        self.config.set('video_quality', q)
        self._show_setting_changed_toast("Calidad")
        # If streaming, push bitrate change live (no restart needed)
        if self.stream_state == StreamState.STREAMING and self.streamer:
            bitrate_map = {'auto': 8000, '1080p': 8000, '720p': 4000, '480p': 2000}
            self.streamer.set_bitrate(bitrate_map.get(q, 8000))

    def _on_fps_changed(self, row, param):
        """Handle FPS setting change — needs pipeline restart to take effect."""
        idx = row.get_selected()
        fps_map = {0: 60, 1: 30, 2: 24}
        self.config.set('video_fps', fps_map.get(idx, 60))
        self._show_setting_changed_toast("FPS")
        self._hot_restart_streamer("FPS")

    def _on_audio_changed(self, row, param):
        """Handle audio toggle — apply immediately if streaming."""
        enabled = row.get_active()
        self.config.set('audio_enabled', enabled)
        self._show_setting_changed_toast("Audio")
        if self.stream_state == StreamState.STREAMING and self.streamer:
            self.streamer.set_audio_enabled(enabled)

    def _on_hw_encoding_changed(self, row, param):
        """Handle hardware encoding toggle — needs pipeline restart."""
        self.config.set('video_encoder', 'auto' if row.get_active() else 'software')
        self._show_setting_changed_toast("Codificación")
        self._hot_restart_streamer("codec")
    
    def _on_h265_changed(self, row, _param):
        """H.265 toggle — needs pipeline restart to switch codec."""
        self.config.set('prefer_h265', row.get_active())
        self._show_setting_changed_toast("H.265")
        self._hot_restart_streamer("codec H.265")

    def _on_gyro_changed(self, row, _param):
        """Gyro toggle — sent via control channel, no stream restart needed."""
        self.config.set('gyro_enabled', row.get_active())
        self._show_setting_changed_toast("Giroscopio")

    def _show_setting_changed_toast(self, setting_name: str):
        """Show toast when setting changes"""
        toast = Adw.Toast.new(f"✓ {setting_name} actualizado")
        toast.set_timeout(1)
        self.toast_overlay.add_toast(toast)
    
    def create_connection_section(self):
        """Compact network summary card"""
        port = self.config.get('port', 54321)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        outer.add_css_class("card")
        outer.add_css_class("net-card")

        # ── Header row: icon + title + copy button ──────────────
        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        hdr.set_margin_start(18)
        hdr.set_margin_end(12)
        hdr.set_margin_top(16)
        hdr.set_margin_bottom(10)

        net_icon = Gtk.Image.new_from_icon_name("network-wireless-symbolic")
        net_icon.set_pixel_size(18)
        net_icon.add_css_class("dim-label")
        hdr.append(net_icon)

        hdr_lbl = Gtk.Label(label="Red local")
        hdr_lbl.add_css_class("heading")
        hdr_lbl.set_hexpand(True)
        hdr_lbl.set_halign(Gtk.Align.START)
        hdr.append(hdr_lbl)

        copy_btn = Gtk.Button(icon_name="edit-copy-symbolic")
        copy_btn.add_css_class("flat")
        copy_btn.set_tooltip_text("Copiar IP")
        copy_btn.connect("clicked", lambda b: self.copy_to_clipboard(self.local_ip))
        hdr.append(copy_btn)

        outer.append(hdr)

        # ── Big IP display ──────────────────────────────────────
        ip_lbl = Gtk.Label(label=self.local_ip)
        ip_lbl.add_css_class("net-ip-value")
        ip_lbl.set_selectable(True)
        ip_lbl.set_margin_start(18)
        ip_lbl.set_margin_bottom(14)
        ip_lbl.set_halign(Gtk.Align.START)
        outer.append(ip_lbl)

        # ── Three-field sub-row: PORT · HOSTNAME · PROTOCOL ────
        fields = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        fields.set_homogeneous(True)
        fields.set_margin_start(18)
        fields.set_margin_end(18)
        fields.set_margin_bottom(16)

        def _field(key, val):
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            k = Gtk.Label(label=key)
            k.add_css_class("net-field-label")
            k.set_halign(Gtk.Align.START)
            v = Gtk.Label(label=val)
            v.add_css_class("net-field-value")
            v.set_halign(Gtk.Align.START)
            v.set_selectable(True)
            box.append(k)
            box.append(v)
            return box

        fields.append(_field("PUERTO", str(port)))
        fields.append(_field("HOST", socket.gethostname()))
        fields.append(_field("PROTOCOLO", "WebRTC"))
        outer.append(fields)

        # Dummy port_row attribute so _on_preferences_closed doesn't crash
        self.port_row = Adw.ActionRow()
        self.port_row.set_visible(False)

        return outer
    
    def create_stats_section(self):
        """Four-metric strip placed directly on the page (no group wrapper)"""
        strip = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        strip.set_homogeneous(True)

        self.fps_stat = self.create_stat_card(
            "0", "FPS", "video-display-symbolic",
            accent="metric-fps", val_class="metric-val-fps")
        self.bitrate_stat = self.create_stat_card(
            "0", "Mbps", "network-transmit-symbolic",
            accent="metric-bps", val_class="metric-val-bps")
        self.clients_stat = self.create_stat_card(
            "0", "Clientes", "phone-symbolic",
            accent="metric-clients", val_class="metric-val-clients")
        self.latency_stat = self.create_stat_card(
            "--", "ms latencia", "preferences-system-time-symbolic",
            accent="metric-latency", val_class="metric-val-latency")

        for card in (self.fps_stat, self.bitrate_stat,
                     self.clients_stat, self.latency_stat):
            strip.append(card)

        return strip
    
    def create_stat_card(self, value, label, icon_name,
                          accent="", val_class="title-1"):
        """Single metric card with optional per-metric accent colour"""
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        card.add_css_class("card")
        card.add_css_class("stat-card")
        if accent:
            card.add_css_class(accent)
        card.set_size_request(100, 96)

        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        inner.set_margin_start(14)
        inner.set_margin_end(14)
        inner.set_margin_top(14)
        inner.set_margin_bottom(14)
        inner.set_halign(Gtk.Align.CENTER)
        inner.set_valign(Gtk.Align.CENTER)
        inner.set_vexpand(True)

        # Icon (small, dim)
        icon = Gtk.Image.new_from_icon_name(icon_name)
        icon.set_pixel_size(16)
        icon.add_css_class("dim-label")
        inner.append(icon)

        # Value — accent-coloured
        value_label = Gtk.Label(label=value)
        value_label.add_css_class(val_class)
        inner.append(value_label)

        # Label
        name_label = Gtk.Label(label=label)
        name_label.add_css_class("caption")
        inner.append(name_label)

        card.append(inner)
        card.value_label = value_label
        return card
    
    def create_usb_section(self):
        """Create USB connection section"""
        group = Adw.PreferencesGroup()
        group.set_title(_('connection_usb'))
        group.set_description(_('usb_boost_desc'))
        
        # USB Status row
        self.usb_status_row = Adw.ActionRow()
        self.usb_status_row.set_title(_('connection_usb'))
        self.usb_status_row.set_subtitle(_('usb_disconnected'))
        
        self.usb_status_icon = Gtk.Image.new_from_icon_name("phone-symbolic")
        self.usb_status_row.add_prefix(self.usb_status_icon)
        
        # USB indicator dot
        self.usb_dot = Gtk.Box()
        self.usb_dot.set_size_request(11, 11)
        self.usb_dot.set_halign(Gtk.Align.CENTER)
        self.usb_dot.set_valign(Gtk.Align.CENTER)
        self.usb_dot.add_css_class("status-dot")
        self.usb_dot.add_css_class("status-stopped")
        self.usb_status_row.add_suffix(self.usb_dot)
        
        group.add(self.usb_status_row)
        
        # Port forwarding row
        self.usb_forward_row = Adw.SwitchRow()
        self.usb_forward_row.set_title(_('usb_port_forward'))
        self.usb_forward_row.set_subtitle(_('usb_port_forward_desc'))
        self.usb_forward_row.set_active(False)
        self.usb_forward_row.set_sensitive(False)  # Enabled when device connected
        self.usb_forward_row.add_prefix(Gtk.Image.new_from_icon_name("network-transmit-symbolic"))
        self.usb_forward_row.connect("notify::active", self._on_usb_forward_toggled)
        group.add(self.usb_forward_row)
        
        # USB Quality Boost row
        self.usb_boost_row = Adw.SwitchRow()
        self.usb_boost_row.set_title(_('usb_boost'))
        self.usb_boost_row.set_subtitle(_('usb_boost_subtitle'))
        self.usb_boost_row.set_active(self.config.get('usb_boost_enabled'))
        self.usb_boost_row.add_prefix(Gtk.Image.new_from_icon_name("applications-multimedia-symbolic"))
        self.usb_boost_row.connect("notify::active", self._on_usb_boost_toggled)
        group.add(self.usb_boost_row)
        
        # Info about USB connection
        info_row = Adw.ActionRow()
        info_row.set_title(_('usb_benefits'))
        info_row.set_subtitle(_('usb_benefits_desc'))
        info_row.add_prefix(Gtk.Image.new_from_icon_name("dialog-information-symbolic"))
        group.add(info_row)
        
        # Start USB monitoring
        if self.usb_manager:
            self.usb_manager.start_device_monitor()
            GLib.timeout_add(500, self._update_usb_status_initial)
        
        return group
    
    def _on_usb_boost_toggled(self, row, param):
        """Handle USB boost toggle"""
        self.config.set('usb_boost_enabled', row.get_active())
        state = _('enabled') if row.get_active() else _('disabled')
        toast = Adw.Toast.new(f"{_('usb_quality')} {state}")
        toast.set_timeout(2)
        self.toast_overlay.add_toast(toast)
    
    def _update_usb_status_initial(self):
        """Initial USB status check"""
        if self.usb_manager:
            self._update_usb_ui()
        return False  # Don't repeat
    
    def _update_usb_ui(self):
        """Update USB UI based on current state"""
        if not self.usb_manager or not hasattr(self, 'usb_status_row'):
            return
        
        state = self.usb_manager.state
        devices = self.usb_manager.connected_devices
        is_forwarding = self.usb_manager.is_forwarding
        
        # Update status based on state
        if devices:
            device = list(devices.values())[0]
            device_name = device.model or device.serial
            
            if is_forwarding:
                self.usb_status_row.set_title(_('usb_connected'))
                self.usb_status_row.set_subtitle(f"{device_name} • {_('usb_port_forward_active')}")
                self.usb_dot.remove_css_class("status-stopped")
                self.usb_dot.add_css_class("status-running")
                self.usb_status_icon.set_from_icon_name("phone-symbolic")
            else:
                self.usb_status_row.set_title(_('usb_device_detected'))
                self.usb_status_row.set_subtitle(f"{device_name} • {_('usb_activate_forward')}")
                self.usb_dot.remove_css_class("status-stopped")
                self.usb_dot.add_css_class("status-warning")
                
            self.usb_forward_row.set_sensitive(True)
            self.usb_forward_row.set_active(is_forwarding)
        else:
            self.usb_status_row.set_title(_('usb_no_devices'))
            self.usb_status_row.set_subtitle(_('usb_connect_android'))
            self.usb_dot.remove_css_class("status-running")
            self.usb_dot.remove_css_class("status-warning")
            self.usb_dot.add_css_class("status-stopped")
            self.usb_forward_row.set_sensitive(False)
            self.usb_forward_row.set_active(False)
    
    def _on_usb_forward_toggled(self, row, param):
        """Handle USB port forward toggle"""
        if not self.usb_manager:
            return
        
        if row.get_active():
            # Get the first connected device serial (if any)
            devices = self.usb_manager.connected_devices
            device_serial = list(devices.keys())[0] if devices else None
            
            success = self.usb_manager.start_port_forwarding(device_serial)
            if success:
                toast = Adw.Toast.new(_('usb_forward_enabled'))
                toast.set_timeout(3)
                self.toast_overlay.add_toast(toast)
            else:
                row.set_active(False)
                toast = Adw.Toast.new(_('usb_forward_error'))
                toast.set_timeout(3)
                self.toast_overlay.add_toast(toast)
        else:
            self.usb_manager.stop_port_forwarding()
            toast = Adw.Toast.new(_('usb_forward_disabled'))
            toast.set_timeout(2)
            self.toast_overlay.add_toast(toast)
        
        self._update_usb_ui()
    
    def _on_usb_device_connected(self, device):
        """Callback when USB device is connected"""
        GLib.idle_add(self._handle_usb_connected, device)
    
    def _handle_usb_connected(self, device):
        """Handle USB device connection on main thread"""
        device_name = device.model or device.serial
        toast = Adw.Toast.new(f"📱 {_('usb_android_connected')}: {device_name}")
        toast.set_timeout(3)
        toast.set_button_label(_('usb_activate'))
        toast.connect("button-clicked", lambda t: self._activate_usb_forwarding())
        self.toast_overlay.add_toast(toast)
        self._update_usb_ui()
        return False
    
    def _activate_usb_forwarding(self):
        """Activate USB port forwarding"""
        if hasattr(self, 'usb_forward_row'):
            self.usb_forward_row.set_active(True)
    
    def _on_usb_device_disconnected(self, serial):
        """Callback when USB device is disconnected"""
        GLib.idle_add(self._handle_usb_disconnected, serial)
    
    def _handle_usb_disconnected(self, serial):
        """Handle USB device disconnection on main thread"""
        toast = Adw.Toast.new(_('usb_android_disconnected'))
        toast.set_timeout(3)
        self.toast_overlay.add_toast(toast)
        self._update_usb_ui()
        return False
    
    def _on_usb_state_changed(self, new_state):
        """Callback when USB state changes"""
        GLib.idle_add(self._update_usb_ui)

    # === Security Callbacks ===
    
    def _on_connection_request(self, pending):
        """Called when a new device tries to connect and needs authorization"""
        GLib.idle_add(self._show_auth_dialog, pending)
    
    def _show_auth_dialog(self, pending):
        """Show authorization dialog for pending connection"""
        dialog = Adw.AlertDialog()
        dialog.set_heading(_('security_connection_request'))
        dialog.set_body(
            f"{_('security_device_wants_connect')}\n\n"
            f"📱 {_('device')}: {pending.device_name}\n"
            f"🔑 PIN: {pending.pin}\n\n"
            f"{_('security_enter_pin_on_device')}"
        )
        
        dialog.add_response("reject", _('btn_reject'))
        dialog.add_response("approve", _('btn_approve'))
        dialog.set_response_appearance("reject", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_response_appearance("approve", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("approve")
        dialog.set_close_response("reject")
        
        # Store pending info for callback
        dialog._pending = pending
        dialog.connect("response", self._on_auth_dialog_response)
        dialog.present(self)
        
        # Also show a toast with the PIN
        toast = Adw.Toast.new(f"🔐 PIN: {pending.pin}")
        toast.set_timeout(30)
        self.toast_overlay.add_toast(toast)
        
        return False
    
    def _on_auth_dialog_response(self, dialog, response):
        """Handle authorization dialog response"""
        pending = dialog._pending
        if response == "approve":
            if self.security_manager:
                self.security_manager.approve_pending_connection(pending.connection_id)
        else:
            if self.security_manager:
                self.security_manager.reject_pending_connection(pending.connection_id)
    
    def _on_connection_authorized(self, device_id, device_name):
        """Called when a device is authorized"""
        GLib.idle_add(self._handle_connection_authorized, device_id, device_name)
    
    def _handle_connection_authorized(self, device_id, device_name):
        """Handle authorized connection on main thread"""
        toast = Adw.Toast.new(f"✅ {_('security_device_authorized')}: {device_name}")
        toast.set_timeout(5)
        self.toast_overlay.add_toast(toast)
        return False
    
    def _on_connection_rejected(self, device_id, reason):
        """Called when a connection is rejected"""
        GLib.idle_add(self._handle_connection_rejected, device_id, reason)
    
    def _handle_connection_rejected(self, device_id, reason):
        """Handle rejected connection on main thread"""
        toast = Adw.Toast.new(f"❌ {_('security_connection_rejected')}: {reason}")
        toast.set_timeout(5)
        self.toast_overlay.add_toast(toast)
        return False

    def _get_machine_id(self) -> str:
        """Get unique machine identifier"""
        try:
            # Try to read machine-id
            with open('/etc/machine-id', 'r') as f:
                return f.read().strip()[:16]
        except:
            # Fallback to hostname hash
            return hashlib.md5(socket.gethostname().encode()).hexdigest()[:16]
    
    def _generate_session_token(self) -> str:
        """Generate unique session token for this machine"""
        machine_id = self._get_machine_id()
        timestamp = int(time.time() // 60)  # Changes every minute
        token_data = f"{machine_id}-{timestamp}"
        return hashlib.sha256(token_data.encode()).hexdigest()[:12]
    
    def update_qr_code(self):
        """Generate and display QR code with secure token"""
        if not HAS_QRCODE:
            return
        
        # Use security manager for secure tokens if available
        if HAS_SECURITY and self.security_manager:
            connection_info = self.security_manager.generate_connection_info(
                host_ip=self.local_ip,
                port=self.config.get('port'),
                hostname=socket.gethostname()
            )
            # Inject the configured STUN server so Android can use it
            connection_info['stun_server'] = self.config.get('stun_server', 'stun://stun.l.google.com:19302').replace('stun://', 'stun:')
            data = json.dumps(connection_info)
            # Store full token for signaling auth
            self.current_session_token = connection_info.get('token', '')
            session_token = self.current_session_token[:12]
        else:
            # Fallback to old method (less secure)
            session_token = self._generate_session_token()
            self.current_session_token = session_token
            data = json.dumps({
                "version": 1,
                "name": socket.gethostname(),
                "address": self.local_ip,
                "port": self.config.get('port'),
                "machine_id": self._get_machine_id(),
                "token": session_token,
                "timestamp": int(time.time()),
                "stun_server": self.config.get('stun_server', 'stun://stun.l.google.com:19302').replace('stun://', 'stun:'),
            })
        
        # Generate QR code
        qr = qrcode.QRCode(
            version=1,
            error_correction=qrcode.constants.ERROR_CORRECT_L,
            box_size=8,
            border=2,
        )
        qr.add_data(data)
        qr.make(fit=True)
        
        # Create image
        img = qr.make_image(fill_color="#6C63FF", back_color="white")
        
        # Convert to GdkPixbuf
        buffer = BytesIO()
        img.save(buffer, format='PNG')
        buffer.seek(0)
        
        loader = GdkPixbuf.PixbufLoader.new_with_type('png')
        loader.write(buffer.read())
        loader.close()
        pixbuf = loader.get_pixbuf()
        
        # Set to image widget
        try:
            texture = Gdk.Texture.new_for_pixbuf(pixbuf)
        except AttributeError:
            texture = Gdk.Texture.new_for_pixbuf(pixbuf)
        self.qr_image.set_paintable(texture)
        
        print(f"🔒 QR updated with secure token: {session_token}...")
    
    def _start_qr_refresh_timer(self):
        """Start timer to refresh QR code every minute"""
        if hasattr(self, '_qr_timer_id') and self._qr_timer_id:
            GLib.source_remove(self._qr_timer_id)
        self._qr_timer_id = GLib.timeout_add_seconds(60, self._on_qr_refresh_timer)
    
    def _safe_regenerate_qr(self):
        """Regenerate QR only if not streaming"""
        if self.stream_state == StreamState.STREAMING or self.stream_state == StreamState.STARTING:
            toast = Adw.Toast.new(_('stop_streaming_first') if hasattr(self, '_') else "Stop streaming first to regenerate QR")
            toast.set_timeout(2)
            self.toast_overlay.add_toast(toast)
            return
        self.update_qr_code()
    
    def _on_qr_refresh_timer(self) -> bool:
        """Timer callback to refresh QR code"""
        # DON'T regenerate QR while streaming - it would change the token
        # and break authentication for clients trying to connect
        if self.stream_state == StreamState.STREAMING or self.stream_state == StreamState.STARTING:
            print("⏸️ QR refresh skipped - streaming in progress")
            return True  # Continue timer but don't regenerate
        self.update_qr_code()
        return True  # Continue timer
    
    def on_toggle_streaming(self, button):
        """Toggle streaming on/off"""
        if self.stream_state == StreamState.STOPPED:
            self.start_streaming()
        else:
            self.stop_streaming()
    
    def start_signaling_server(self):
        """Start the signaling server if not running"""
        # Find the signaling server binary - check multiple locations
        possible_paths = [
            Path("/usr/lib64/streamlinux/signaling-server"),  # Fedora 64-bit RPM (actual location)
            Path("/usr/lib64/signaling-server/signaling-server"),  # Fedora 64-bit RPM (legacy)
            Path("/usr/lib/signaling-server/signaling-server"),    # Other RPM distros
            Path("/usr/local/lib/signaling-server/signaling-server"),  # Manual install
            Path(__file__).parent.parent / "signaling-server" / "signaling-server",  # Dev
            Path(__file__).parent / "signaling-server",  # Same dir
            Path("/usr/share/streamlinux/signaling-server"),  # Alternative install
        ]
        
        server_path = None
        for path in possible_paths:
            if path.exists():
                server_path = path
                break
        
        port = self.config.get('port')
        
        if server_path is None:
            print(f"Signaling server not found in any of: {possible_paths}")
            return
            
        # Check if already running on port
        try:
            import socket
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            result = s.connect_ex(('127.0.0.1', port))
            s.close()
            
            if result == 0:
                print("Signaling server already running")
                return
        except:
            pass
            
        # Start the server
        try:
            self.signaling_process = subprocess.Popen(
                [str(server_path), '-port', str(port), '-allow-insecure', 'true'],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True
            )
            print(f"Started signaling server on port {port}")
        except Exception as e:
            print(f"Failed to start signaling server: {e}")
    
    def start_streaming(self):
        """Start the streaming service with real WebRTC using persistent config"""
        if not HAS_WEBRTC:
            toast = Adw.Toast.new(_('error_webrtc_unavailable'))
            toast.set_timeout(3)
            self.toast_overlay.add_toast(toast)
            return
        
        # Regenerate QR code to ensure we have a fresh token for authentication
        self.update_qr_code()
        
        # Safety check: ensure clean state before starting
        if self.streamer is not None:
            print("Warning: Streamer already exists, cleaning up first...")
            try:
                self.streamer.stop()
            except Exception:
                pass
            self.streamer = None
        
        # Reset portal singleton to ensure fresh capture session
        try:
            from portal_screencast import reset_portal
            reset_portal()
        except ImportError:
            pass
        except Exception as e:
            print(f"Warning: Could not reset portal: {e}")
            
        self.stream_state = StreamState.STARTING
        self.start_time = datetime.now()
        
        # Update UI to starting state
        self.update_status_ui()
        
        # Get settings from config
        quality = self.config.get('video_quality')
        fps = self.config.get('video_fps')
        bitrate = self.config.get('video_bitrate')
        audio_enabled = self.config.get('audio_enabled')
        audio_source = self.config.get('audio_source')
        audio_bitrate = self.config.get('audio_bitrate')
        encoder = self.config.get('video_encoder')
        capture_method = self.config.get('capture_method')
        
        # USB quality boost: if USB is connected and boost is enabled
        usb_active = False
        if HAS_USB and self.usb_manager and self.usb_manager.is_forwarding:
            usb_active = True
            if self.config.get('usb_boost_enabled'):
                multiplier = self.config.get('usb_bitrate_multiplier')
                bitrate = int(bitrate * multiplier)  # Double bitrate for USB
                audio_bitrate = min(int(audio_bitrate * 1.5), 510)  # Boost audio too, max 510kbps
                print(f"🚀 USB boost enabled: bitrate={bitrate}Mbps, audio={audio_bitrate}kbps")
                
                toast = Adw.Toast.new(f"⚡ USB Mode: {_('usb_quality_improved')} ({bitrate}Mbps)")
                toast.set_timeout(3)
                self.toast_overlay.add_toast(toast)
        
        # Calculate resolution
        if quality == 'auto' or quality == '1080p':
            width, height = 1920, 1080
        elif quality == '720p':
            width, height = 1280, 720
        elif quality == '480p':
            width, height = 854, 480
        else:
            width, height = 1920, 1080
        
        # Determine hw encoding
        hw_encoding = encoder in ['auto', 'vaapi', 'nvenc']
        
        # Get capture settings
        capture_screen = self.config.get('capture_screen')
        audio_app_id = self.config.get('audio_app_id')
        audio_app_binary = self.config.get('audio_app_binary')

        # Warn if application mode but no app binary saved (will fall back to system audio)
        if audio_enabled and audio_source == 'application' and not audio_app_binary:
            toast = Adw.Toast.new("⚠ Modo App: ninguna app seleccionada → usando audio de sistema")
            toast.set_timeout(4)
            toast.set_button_label("Ajustes")
            toast.connect("button-clicked", lambda t: self.show_preferences())
            self.toast_overlay.add_toast(toast)
        
        # Create streamer config
        config = StreamConfig(
            width=width,
            height=height,
            fps=fps,
            bitrate=bitrate * 1000,  # Convert to kbps
            audio=audio_enabled,
            audio_source=audio_source,
            audio_bitrate=audio_bitrate,
            audio_app_id=audio_app_id,
            audio_app_binary=audio_app_binary,
            hw_encoding=hw_encoding,
            capture_method=capture_method,
            capture_screen=capture_screen,
            stun_server=self.config.get('stun_server', 'stun://stun.l.google.com:19302'),
            video_preset=self.config.get('video_preset', 'veryfast'),
            # New feature flags
            prefer_h265=self.config.get('prefer_h265', False),
            smart_encoding=self.config.get('smart_encoding', True),
            gyro_enabled=self.config.get('gyro_enabled', False),
        )
        
        # Log if verbose
        if self.config.get('verbose_logging'):
            usb_label = " [USB BOOST]" if usb_active else ""
            print(f"Starting stream with config: {width}x{height}@{fps}fps, {bitrate}Mbps, audio={audio_enabled} ({audio_source}), hw={hw_encoding}, screen={capture_screen}{usb_label}")
        
        # Create streamer
        self.streamer = WebRTCStreamer(config)
        
        # Check if we're on Wayland and need to setup portal first
        from webrtc_streamer import is_wayland
        if is_wayland():
            print("Wayland session detected - initializing screen capture portal...")
            toast = Adw.Toast.new(_('wayland_select_screen'))
            toast.set_timeout(5)
            self.toast_overlay.add_toast(toast)
            
            # Setup Wayland capture - this will show a dialog
            if not self.streamer.setup_wayland_capture():
                toast = Adw.Toast.new(_('error_screen_capture'))
                toast.set_timeout(5)
                self.toast_overlay.add_toast(toast)
                self.stream_state = StreamState.ERROR
                self.update_status_ui()
                return
            
            print("✓ Wayland capture initialized successfully")
        
        # Set up callbacks
        self.streamer.on_state_changed = self._on_streamer_state_changed
        self.streamer.on_stats_update = self._on_stats_update
        self.streamer.on_client_connected = self._on_client_connected
        self.streamer.on_client_disconnected = self._on_client_disconnected
        self.streamer.on_error = self._on_streamer_error
        
        # Connect to signaling server with authentication token
        port = self.config.get('port')
        # Host must include token and is_host=true for server to register the token
        token = self.current_session_token or ''
        # Host streamer is on the same machine as the signaling server → always use localhost
        signaling_url = f"ws://localhost:{port}/ws/signaling?is_host=true&token={token}"
        print(f"🔑 HOST CONNECTING with token: {token[:12] if token else 'NONE'}...")
        print(f"🔗 Signaling URL: {signaling_url}")

        # Ensure the signaling server is ready before handing off to the streamer.
        # The server is started via Popen (async) so it may not be bound yet.
        # We use a GLib timer-based retry loop (non-blocking, main-thread safe).
        self._start_when_server_ready(signaling_url, port, attempts=0)
        
    def _start_when_server_ready(self, signaling_url: str, port: int, attempts: int):
        """
        Non-blocking retry loop (GLib timer-based) that waits for the signaling
        server to accept TCP connections before starting the WebRTC streamer.

        Called from the GTK main thread; returns control immediately each tick.
        Retries every 200 ms for up to 4 seconds (20 attempts).
        """
        # Guard: user may have stopped streaming while we were waiting
        if self.stream_state not in (StreamState.STARTING,):
            return

        # Check if the port is accepting connections
        port_ready = False
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(0.05)
            port_ready = (s.connect_ex(('127.0.0.1', port)) == 0)
            s.close()
        except Exception:
            pass

        if port_ready:
            print(f"✅ Signaling server ready after {attempts} retries ({attempts * 200} ms)")
            self.streamer.start(signaling_url)
            toast = Adw.Toast.new(_('connecting'))
            toast.set_timeout(2)
            self.toast_overlay.add_toast(toast)
            return

        MAX_RETRIES = 20  # 20 × 200 ms = 4 seconds
        if attempts >= MAX_RETRIES:
            print(f"❌ Signaling server did not start within {MAX_RETRIES * 200} ms")
            # Try to start it one more time (handles zombie / crashed case)
            self.start_signaling_server()
            # Still no luck → surface error to the user
            self.stream_state = StreamState.ERROR
            self.update_status_ui()
            if self.streamer:
                try:
                    self.streamer.stop()
                except Exception:
                    pass
                self.streamer = None
            toast = Adw.Toast.new(_('error') + ": servidor de señalización no inició")
            toast.set_timeout(5)
            self.toast_overlay.add_toast(toast)
            return

        # Not ready yet — try to (re)start the server on the first attempt,
        # then just wait on subsequent attempts.
        if attempts == 0:
            self.start_signaling_server()

        # Schedule next check in 200 ms
        GLib.timeout_add(200, lambda: self._start_when_server_ready(signaling_url, port, attempts + 1) or False)

    def _on_streamer_state_changed(self, state: 'StreamerState'):
        """Handle streamer state changes"""
        GLib.idle_add(self._update_from_streamer_state, state)
        
    def _update_from_streamer_state(self, state: 'StreamerState'):
        """Update UI from streamer state (in main thread)"""
        if state == StreamerState.STOPPED:
            self.stream_state = StreamState.STOPPED
        elif state == StreamerState.CONNECTING:
            self.stream_state = StreamState.STARTING
        elif state == StreamerState.WAITING:
            self.stream_state = StreamState.STREAMING
            toast = Adw.Toast.new(_('waiting_connections'))
            toast.set_timeout(2)
            self.toast_overlay.add_toast(toast)
        elif state == StreamerState.STREAMING:
            self.stream_state = StreamState.STREAMING
            toast = Adw.Toast.new(_('streaming'))
            toast.set_timeout(2)
            self.toast_overlay.add_toast(toast)
        elif state == StreamerState.ERROR:
            self.stream_state = StreamState.ERROR
            
        self.update_status_ui()
        
    def _on_stats_update(self, stats: dict):
        """Handle stats update — coalesce rapid callbacks into a single UI refresh."""
        self._pending_stats = stats
        if not self._stats_update_pending:
            self._stats_update_pending = True
            GLib.idle_add(self._flush_pending_stats)

    def _flush_pending_stats(self):
        """Apply the latest pending stats to the UI (deduplicates idle_add queue entries)."""
        self._stats_update_pending = False
        self._apply_stats(self._pending_stats)
        return False

    def _apply_stats(self, stats: dict):
        """Apply stats to UI (in main thread)"""
        # FPS
        fps = stats.get('fps', 0)
        self.fps_stat.value_label.set_label(str(fps))
        
        # Bitrate (in kbps)
        bitrate = stats.get('bitrate', 0)
        if bitrate >= 1000:
            self.bitrate_stat.value_label.set_label(f"{bitrate/1000:.1f} Mbps")
        else:
            self.bitrate_stat.value_label.set_label(f"{bitrate} kbps")
        
        # Connected clients
        clients = stats.get('connected_clients', 0)
        self.clients_stat.value_label.set_label(str(clients))
        
        # Latency
        latency = stats.get('latency_ms', 0)
        if latency > 0:
            self.latency_stat.value_label.set_label(f"{latency} ms")
        else:
            self.latency_stat.value_label.set_label("--")
        
        # Update stats in status bar if streaming
        if self.stream_state == StreamState.STREAMING:
            resolution = stats.get('resolution', '')
            audio = "🔊" if stats.get('audio_enabled', False) else "🔇"
            encoding = stats.get('encoding', 'VP8')
            
            # Format bytes sent
            bytes_sent = stats.get('bytes_sent', 0)
            if bytes_sent >= 1024 * 1024 * 1024:
                data_str = f"{bytes_sent / (1024*1024*1024):.1f} GB"
            elif bytes_sent >= 1024 * 1024:
                data_str = f"{bytes_sent / (1024*1024):.1f} MB"
            elif bytes_sent >= 1024:
                data_str = f"{bytes_sent / 1024:.1f} KB"
            else:
                data_str = f"{bytes_sent} B"
            
            # Show stream time if available
            stream_time = stats.get('stream_time', 0)
            if stream_time > 0:
                minutes = stream_time // 60
                seconds = stream_time % 60
                time_str = f"{minutes:02d}:{seconds:02d}"
            else:
                time_str = ""
            
            # Update window subtitle with live stats
            subtitle_parts = [resolution, f"{encoding}", audio]
            if data_str != "0 B":
                subtitle_parts.append(f"📤 {data_str}")
            if time_str:
                subtitle_parts.append(f"⏱️ {time_str}")
            
            # self.set_subtitle(" | ".join(subtitle_parts))
        
    def _on_client_connected(self, peer_id: str):
        """Handle client connected"""
        GLib.idle_add(self._show_client_connected, peer_id)
        
    def _show_client_connected(self, peer_id: str):
        """Show client connected notification"""
        self.connected_clients.append(peer_id)
        self.clients_stat.value_label.set_label(str(len(self.connected_clients)))
        
        toast = Adw.Toast.new(_('client_connected'))
        toast.set_timeout(3)
        self.toast_overlay.add_toast(toast)
        
    def _on_client_disconnected(self, peer_id: str):
        """Handle client disconnected"""
        GLib.idle_add(self._show_client_disconnected, peer_id)
        
    def _show_client_disconnected(self, peer_id: str):
        """Show client disconnected notification"""
        if peer_id in self.connected_clients:
            self.connected_clients.remove(peer_id)
        self.clients_stat.value_label.set_label(str(len(self.connected_clients)))
        
        toast = Adw.Toast.new(_('client_disconnected'))
        toast.set_timeout(2)
        self.toast_overlay.add_toast(toast)
        
    def _on_streamer_error(self, error: str):
        """Handle streamer error"""
        GLib.idle_add(self._show_error, error)
        
    def _show_error(self, error: str):
        """Show error notification"""
        self.stream_state = StreamState.ERROR
        self.update_status_ui()
        
        msg = error if len(error) <= 80 else error[:77] + "..."
        toast = Adw.Toast.new(f"{_('error')}: {msg}")
        toast.set_timeout(5)
        self.toast_overlay.add_toast(toast)
        
    def stop_streaming(self):
        """Stop the streaming service and cleanup all resources"""
        print("Stopping streaming service...")
        
        # Stop WebRTC streamer (this will also stop portal capture)
        if self.streamer:
            try:
                self.streamer.stop()
            except Exception as e:
                print(f"Warning: Error stopping streamer: {e}")
            finally:
                self.streamer = None
        
        # Reset portal singleton if available (ensures fresh state for next start)
        try:
            from portal_screencast import reset_portal
            reset_portal()
        except ImportError:
            pass
        except Exception as e:
            print(f"Warning: Error resetting portal: {e}")
        
        # Reset state
        self.stream_state = StreamState.STOPPED
        self.start_time = None
        self.connected_clients.clear()
        
        # Reset stats display
        self.fps_stat.value_label.set_label("0")
        self.bitrate_stat.value_label.set_label("0")
        self.latency_stat.value_label.set_label("--")
        self.clients_stat.value_label.set_label("0")
        
        # Update UI
        self.update_status_ui()
        
        print("✓ Streaming stopped and resources cleaned up")
        
        # Show toast
        toast = Adw.Toast.new(_('streaming_stopped'))
        toast.set_timeout(2)
        self.toast_overlay.add_toast(toast)
    
    def update_status_ui(self):
        """Drive hero card to match current stream state"""
        # Skip all CSS work when nothing changed (called from multiple hot paths)
        if self.stream_state == self._last_ui_state:
            return
        self._last_ui_state = self.stream_state

        # dot
        self.status_dot.remove_css_class("status-stopped")
        self.status_dot.remove_css_class("status-starting")
        self.status_dot.remove_css_class("status-streaming")
        # button
        self.toggle_btn.remove_css_class("suggested-action")
        self.toggle_btn.remove_css_class("destructive-action")
        # chip
        self.status_badge_box.remove_css_class("status-chip-offline")
        self.status_badge_box.remove_css_class("status-chip-starting")
        self.status_badge_box.remove_css_class("status-chip-live")
        # card state bar
        self.hero_card.remove_css_class("hero-card-idle")
        self.hero_card.remove_css_class("hero-card-starting")
        self.hero_card.remove_css_class("hero-card-live")
        # title live color
        self.hero_state_title.remove_css_class("hero-state-title-live")

        if self.stream_state == StreamState.STOPPED:
            self.status_dot.add_css_class("status-stopped")
            self.status_badge_box.add_css_class("status-chip-offline")
            self.hero_card.add_css_class("hero-card-idle")
            self.status_chip_label.set_label("Offline")
            self.hero_state_title.set_label("Transmisión detenida")
            self.toggle_icon.set_from_icon_name("media-playback-start-symbolic")
            self.toggle_label.set_label(_('start'))
            self.toggle_btn.add_css_class("suggested-action")
            self.toggle_btn.set_sensitive(True)
            self.uptime_row.set_visible(False)

        elif self.stream_state == StreamState.STARTING:
            self.status_dot.add_css_class("status-starting")
            self.status_badge_box.add_css_class("status-chip-starting")
            self.hero_card.add_css_class("hero-card-starting")
            self.status_chip_label.set_label("Iniciando…")
            self.hero_state_title.set_label("Iniciando stream…")
            self.toggle_icon.set_from_icon_name("content-loading-symbolic")
            self.toggle_label.set_label(_('starting'))
            self.toggle_btn.set_sensitive(False)

        elif self.stream_state == StreamState.STREAMING:
            self.status_dot.add_css_class("status-streaming")
            self.status_badge_box.add_css_class("status-chip-live")
            self.hero_card.add_css_class("hero-card-live")
            self.status_chip_label.set_label("En vivo")
            self.hero_state_title.set_label("Transmitiendo en vivo")
            self.hero_state_title.add_css_class("hero-state-title-live")
            self.toggle_icon.set_from_icon_name("media-playback-stop-symbolic")
            self.toggle_label.set_label(_('stop'))
            self.toggle_btn.add_css_class("destructive-action")
            self.toggle_btn.set_sensitive(True)
            self.uptime_row.set_visible(True)

        elif self.stream_state == StreamState.ERROR:
            self.status_dot.add_css_class("status-stopped")
            self.status_badge_box.add_css_class("status-chip-offline")
            self.hero_card.add_css_class("hero-card-idle")
            self.status_chip_label.set_label("Error")
            self.hero_state_title.set_label("Error en la transmisión")
            self.toggle_icon.set_from_icon_name("media-playback-start-symbolic")
            self.toggle_label.set_label(_('start'))
            self.toggle_btn.add_css_class("suggested-action")
            self.toggle_btn.set_sensitive(True)
            self.uptime_row.set_visible(False)

    def update_ui(self):
        """Periodic UI update"""
        if self.stream_state == StreamState.STREAMING:
            self._stats_cleared = False
            # Update uptime
            if self.start_time:
                elapsed = datetime.now() - self.start_time
                hours, remainder = divmod(int(elapsed.total_seconds()), 3600)
                minutes, seconds = divmod(remainder, 60)
                self.uptime_row.set_subtitle(f"{hours:02d}:{minutes:02d}:{seconds:02d}")
            # Stats are updated via streamer callbacks
        elif not self._stats_cleared:
            # Only reset labels once when transitioning to stopped/error
            self.fps_stat.value_label.set_label("0")
            self.bitrate_stat.value_label.set_label("0")
            self.latency_stat.value_label.set_label("--")
            self.clients_stat.value_label.set_label("0")
            self._stats_cleared = True

        return True
    
    def copy_to_clipboard(self, text):
        """Copy text to clipboard"""
        clipboard = Gdk.Display.get_default().get_clipboard()
        clipboard.set(text)
        
        toast = Adw.Toast.new(_('success'))
        toast.set_timeout(2)
        self.toast_overlay.add_toast(toast)
    
    def show_preferences(self):
        """Show preferences dialog"""
        dialog = PreferencesDialog(transient_for=self)
        dialog.connect("close-request", self._on_preferences_closed)
        dialog.present()
    
    def _on_preferences_closed(self, dialog):
        """Refresh UI when preferences are closed"""
        # Refresh quick settings to match any changes in preferences
        self._refresh_quick_settings()
        # Update QR code in case port changed
        self.update_qr_code()
        # Update port display (port_row is a hidden dummy — silently succeeds)
        self.port_row.set_subtitle(str(self.config.get('port')))
        # Update QR URL label
        port = self.config.get('port', 54321)
        if hasattr(self, 'qr_url_label'):
            self.qr_url_label.set_label(f"{self.local_ip}:{port}")
        return False
    
    def _refresh_quick_settings(self):
        """Refresh quick settings UI from config"""
        # Quality
        quality_val = self.config.get('video_quality')
        quality_idx = {'auto': 0, '1080p': 1, '720p': 2, '480p': 3}.get(quality_val, 0)
        self.quality_row.set_selected(quality_idx)
        
        # FPS
        fps_val = self.config.get('video_fps')
        fps_idx = {60: 0, 30: 1, 24: 2}.get(fps_val, 0)
        self.fps_row.set_selected(fps_idx)
        
        # Audio
        self.audio_row.set_active(self.config.get('audio_enabled'))
        
        # Hardware encoding
        encoder = self.config.get('video_encoder')
        self.hw_row.set_active(encoder in ['auto', 'vaapi', 'nvenc'])
    
    def show_about(self):
        """Show about dialog"""
        about = Adw.AboutWindow(
            transient_for=self,
            application_name="StreamLinux",
            application_icon="video-display",
            developer_name="Vanguardia Studio",
            version="2.1.0",
            copyright="© 2026 Vanguardia Studio",
            license_type=Gtk.License.MIT_X11,
            website="https://vanguardiastudio.us/",
            issue_url="https://github.com/MrVanguardia/streamlinux/issues",
            comments=_('about_description')
        )
        about.add_credit_section(_('about_technologies'), ["GTK4", "libadwaita", "WebRTC", "GStreamer", "PipeWire"])
        about.add_credit_section(_('about_developer'), ["MrVanguardia - Vanguardia Studio"])
        about.add_link(_('about_website'), "https://vanguardiastudio.us/")
        about.add_link(_('about_github'), "https://github.com/MrVanguardia/streamlinux")
        about.present()


class PreferencesDialog(Adw.PreferencesWindow):
    """Preferences dialog with organized sections and persistent settings"""
    
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        
        self.set_title(_('preferences'))
        self.set_default_size(600, 500)
        self.set_modal(True)
        
        # Get config instance
        self.config = AppConfig()
        
        # General page (with language selector)
        self.add(self.create_general_page())
        
        # Video page
        self.add(self.create_video_page())
        
        # Audio page
        self.add(self.create_audio_page())
        
        # Network page
        self.add(self.create_network_page())
        
        # Advanced page
        self.add(self.create_advanced_page())
    
    def create_general_page(self):
        """Create general settings page with language selector"""
        page = Adw.PreferencesPage()
        page.set_title(_('pref_general'))
        page.set_icon_name("preferences-system-symbolic")
        
        # Language group
        lang_group = Adw.PreferencesGroup()
        lang_group.set_title(_('language'))
        lang_group.set_description(_('language_desc'))
        page.add(lang_group)
        
        # Language selector
        self.language_row = Adw.ComboRow()
        self.language_row.set_title(_('language'))
        self.language_row.set_subtitle(_('language_subtitle'))
        self.language_row.set_model(Gtk.StringList.new([
            _('language_system'),
            "English",
            "Español"
        ]))
        
        # Get current language setting
        lang_val = self.config.get('language')
        lang_idx = {'system': 0, 'en': 1, 'es': 2}.get(lang_val, 0)
        self.language_row.set_selected(lang_idx)
        self.language_row.connect("notify::selected", self._on_language_changed)
        lang_group.add(self.language_row)
        
        # Note about restart
        restart_label = Gtk.Label(label=_('language_restart'))
        restart_label.add_css_class("dim-label")
        restart_label.add_css_class("caption")
        restart_label.set_margin_top(8)
        
        restart_row = Adw.ActionRow()
        restart_row.set_activatable(False)
        restart_row.set_child(restart_label)
        lang_group.add(restart_row)
        
        return page
    
    def _on_language_changed(self, row, param):
        """Handle language selection change"""
        idx = row.get_selected()
        lang_map = {0: 'system', 1: 'en', 2: 'es'}
        lang = lang_map.get(idx, 'system')
        self.config.set('language', lang)
        
        # Apply language immediately
        from i18n import set_language
        set_language(lang)
    
    def create_video_page(self):
        """Create video settings page"""
        page = Adw.PreferencesPage()
        page.set_title(_('pref_video'))
        page.set_icon_name("video-display-symbolic")
        
        # Encoder group
        encoder_group = Adw.PreferencesGroup()
        encoder_group.set_title(_('pref_encoding'))
        encoder_group.set_description(_('pref_encoding_desc'))
        page.add(encoder_group)
        
        # Encoder selection
        self.encoder_row = Adw.ComboRow()
        self.encoder_row.set_title(_('pref_encoder'))
        self.encoder_row.set_subtitle(_('pref_encoder_desc'))
        self.encoder_row.set_model(Gtk.StringList.new([
            _('encoder_auto'),
            _('encoder_vaapi'),
            _('encoder_nvenc'),
            _('encoder_software')
        ]))
        encoder_val = self.config.get('video_encoder')
        encoder_idx = {'auto': 0, 'vaapi': 1, 'nvenc': 2, 'software': 3}.get(encoder_val, 0)
        self.encoder_row.set_selected(encoder_idx)
        self.encoder_row.connect("notify::selected", self._on_encoder_changed)
        encoder_group.add(self.encoder_row)
        
        # Bitrate
        self.bitrate_row = Adw.SpinRow.new_with_range(1, 50, 1)
        self.bitrate_row.set_title(_('pref_bitrate'))
        self.bitrate_row.set_subtitle(_('pref_bitrate_desc'))
        self.bitrate_row.set_value(self.config.get('video_bitrate'))
        self.bitrate_row.connect("notify::value", self._on_bitrate_changed)
        encoder_group.add(self.bitrate_row)
        
        # Preset
        self.preset_row = Adw.ComboRow()
        self.preset_row.set_title(_('pref_preset'))
        self.preset_row.set_subtitle(_('pref_preset_desc'))
        self.preset_row.set_model(Gtk.StringList.new([
            _('preset_ultrafast'),
            _('preset_veryfast'),
            _('preset_fast'),
            _('preset_medium'),
            _('preset_slow')
        ]))
        preset_val = self.config.get('video_preset')
        preset_idx = {'ultrafast': 0, 'veryfast': 1, 'fast': 2, 'medium': 3, 'slow': 4}.get(preset_val, 1)
        self.preset_row.set_selected(preset_idx)
        self.preset_row.connect("notify::selected", self._on_preset_changed)
        encoder_group.add(self.preset_row)
        
        # Capture group
        capture_group = Adw.PreferencesGroup()
        capture_group.set_title(_('pref_capture'))
        capture_group.set_description(_('pref_capture_desc'))
        page.add(capture_group)
        
        # Capture method
        self.capture_row = Adw.ComboRow()
        self.capture_row.set_title(_('pref_capture_method'))
        self.capture_row.set_subtitle(_('pref_capture_method_desc'))
        self.capture_row.set_model(Gtk.StringList.new([
            _('capture_auto'),
            _('capture_pipewire'),
            _('capture_portal'),
            _('capture_x11')
        ]))
        capture_val = self.config.get('capture_method')
        capture_idx = {'auto': 0, 'pipewire': 1, 'xdg-portal': 2, 'x11': 3}.get(capture_val, 0)
        self.capture_row.set_selected(capture_idx)
        self.capture_row.connect("notify::selected", self._on_capture_changed)
        capture_group.add(self.capture_row)
        
        # Screen selection
        self.screen_row = Adw.ComboRow()
        self.screen_row.set_title(_('pref_screen'))
        self.screen_row.set_model(Gtk.StringList.new([
            _('screen_primary'),
            _('screen_all'),
            _('screen_window')
        ]))
        screen_val = self.config.get('capture_screen')
        screen_idx = {0: 0, -1: 1, -2: 2}.get(screen_val, 0)
        self.screen_row.set_selected(screen_idx)
        self.screen_row.connect("notify::selected", self._on_screen_changed)
        capture_group.add(self.screen_row)
        
        return page
    
    def _on_encoder_changed(self, row, param):
        idx = row.get_selected()
        encoder_map = {0: 'auto', 1: 'vaapi', 2: 'nvenc', 3: 'software'}
        self.config.set('video_encoder', encoder_map.get(idx, 'auto'))
    
    def _on_bitrate_changed(self, row, param):
        self.config.set('video_bitrate', int(row.get_value()))
    
    def _on_preset_changed(self, row, param):
        idx = row.get_selected()
        preset_map = {0: 'ultrafast', 1: 'veryfast', 2: 'fast', 3: 'medium', 4: 'slow'}
        self.config.set('video_preset', preset_map.get(idx, 'veryfast'))
    
    def _on_capture_changed(self, row, param):
        idx = row.get_selected()
        capture_map = {0: 'auto', 1: 'pipewire', 2: 'xdg-portal', 3: 'x11'}
        self.config.set('capture_method', capture_map.get(idx, 'auto'))
    
    def _on_screen_changed(self, row, param):
        idx = row.get_selected()
        screen_map = {0: 0, 1: -1, 2: -2}  # 0=primary, -1=all, -2=window
        self.config.set('capture_screen', screen_map.get(idx, 0))
    
    def create_audio_page(self):
        """Create audio settings page"""
        page = Adw.PreferencesPage()
        page.set_title(_('pref_audio'))
        page.set_icon_name("audio-speakers-symbolic")
        
        # Capture group
        capture_group = Adw.PreferencesGroup()
        capture_group.set_title(_('pref_audio_capture'))
        page.add(capture_group)
        
        # Audio source
        self.audio_source_row = Adw.ComboRow()
        self.audio_source_row.set_title(_('pref_audio_source'))
        self.audio_source_row.set_model(Gtk.StringList.new([
            _('audio_system'),
            _('audio_microphone'),
            _('audio_both'),
            _('audio_application'),
            _('audio_none')
        ]))
        source_val = self.config.get('audio_source')
        source_idx = {'system': 0, 'microphone': 1, 'both': 2, 'application': 3, 'none': 4}.get(source_val, 0)
        self.audio_source_row.set_selected(source_idx)
        self.audio_source_row.connect("notify::selected", self._on_audio_source_changed)
        capture_group.add(self.audio_source_row)
        
        # Application selection group (shown only when 'application' is selected)
        self.app_audio_group = Adw.PreferencesGroup()
        self.app_audio_group.set_title(_('audio_select_app'))
        self.app_audio_group.set_description(_('audio_select_app_desc'))
        page.add(self.app_audio_group)
        
        # Application selector row
        self.audio_app_row = Adw.ComboRow()
        self.audio_app_row.set_title(_('audio_select_app'))
        self.audio_apps_list = []  # Store app data
        self._refresh_audio_apps()
        self.audio_app_row.connect("notify::selected", self._on_audio_app_changed)
        self.app_audio_group.add(self.audio_app_row)
        
        # Refresh button
        refresh_row = Adw.ActionRow()
        refresh_row.set_title(_('audio_refresh_apps'))
        refresh_row.set_activatable(True)
        refresh_row.add_suffix(Gtk.Image.new_from_icon_name("view-refresh-symbolic"))
        refresh_row.connect("activated", lambda r: self._refresh_audio_apps())
        self.app_audio_group.add(refresh_row)
        
        # Show/hide app selection based on current source
        self.app_audio_group.set_visible(source_val == 'application')
        
        # Quality group
        quality_group = Adw.PreferencesGroup()
        quality_group.set_title(_('pref_audio_quality'))
        page.add(quality_group)
        
        # Codec — WebRTC standard mandates Opus; AAC is not supported by the Android
        # WebRTC library (stream-webrtc-android / libwebrtc). Opus at 510 kbps is
        # transparent quality, so there is no need for AAC.
        self.audio_codec_row = Adw.ActionRow()
        self.audio_codec_row.set_title(_('pref_codec'))
        self.audio_codec_row.set_subtitle("Opus (WebRTC estándar, alta calidad)")
        codec_label = Gtk.Label(label="Opus")
        codec_label.add_css_class("dim-label")
        self.audio_codec_row.add_suffix(codec_label)
        quality_group.add(self.audio_codec_row)
        
        # Bitrate
        self.audio_bitrate_row = Adw.ComboRow()
        self.audio_bitrate_row.set_title(_('pref_quality'))
        self.audio_bitrate_row.set_model(Gtk.StringList.new([
            "Ultra (510 kbps)",
            _('quality_high') + " (320 kbps)",
            _('quality_medium') + " (192 kbps)",
            _('quality_low') + " (128 kbps)"
        ]))
        bitrate_val = self.config.get('audio_bitrate')
        bitrate_idx = {510: 0, 320: 1, 192: 2, 128: 3}.get(bitrate_val, 0)
        self.audio_bitrate_row.set_selected(bitrate_idx)
        self.audio_bitrate_row.connect("notify::selected", self._on_audio_bitrate_changed)
        quality_group.add(self.audio_bitrate_row)
        
        return page
    
    def _refresh_audio_apps(self):
        """Refresh the list of applications playing audio"""
        self.audio_apps_list = get_audio_applications()
        
        if self.audio_apps_list:
            app_names = [app['display'] for app in self.audio_apps_list]
        else:
            app_names = [_('audio_no_apps')]
        
        self.audio_app_row.set_model(Gtk.StringList.new(app_names))
        
        # Restore selection: binary match first (survives app restarts), then ID match
        saved_binary = self.config.get('audio_app_binary')
        saved_app_id = self.config.get('audio_app_id')
        selected_idx = None
        if saved_binary:
            for i, app in enumerate(self.audio_apps_list):
                if app.get('binary', '').lower() == saved_binary.lower():
                    selected_idx = i
                    break
        if selected_idx is None and saved_app_id:
            for i, app in enumerate(self.audio_apps_list):
                if app['id'] == saved_app_id:
                    selected_idx = i
                    break
        if selected_idx is not None:
            self.audio_app_row.set_selected(selected_idx)
    
    def _on_audio_app_changed(self, row, param):
        """Handle audio application selection change"""
        idx = row.get_selected()
        if self.audio_apps_list and idx < len(self.audio_apps_list):
            app = self.audio_apps_list[idx]
            app_id = app['id']
            app_binary = app.get('binary', None)
            self.config.set('audio_app_id', app_id)
            self.config.set('audio_app_binary', app_binary)
            # Apply immediately if streaming
            win = self.get_transient_for()
            if win and hasattr(win, '_hot_restart_streamer'):
                win._hot_restart_streamer(app.get('app_name', app_binary or 'App'))
    
    def _on_audio_source_changed(self, row, param):
        idx = row.get_selected()
        source_map = {0: 'system', 1: 'microphone', 2: 'both', 3: 'application', 4: 'none'}
        source = source_map.get(idx, 'system')
        self.config.set('audio_source', source)
        # Also update audio_enabled based on selection
        self.config.set('audio_enabled', idx != 4)
        # Show/hide app selection group
        self.app_audio_group.set_visible(source == 'application')
        # Refresh app list when application mode is selected
        if source == 'application':
            self._refresh_audio_apps()
    
    def _on_audio_codec_changed(self, row, param):
        # Opus is the only supported codec in WebRTC (libwebrtc / stream-webrtc-android)
        self.config.set('audio_codec', 'opus')
    
    def _on_audio_bitrate_changed(self, row, param):
        idx = row.get_selected()
        bitrate_map = {0: 510, 1: 320, 2: 192, 3: 128}
        self.config.set('audio_bitrate', bitrate_map.get(idx, 510))
    
    def create_network_page(self):
        """Create network settings page"""
        page = Adw.PreferencesPage()
        page.set_title(_('pref_network'))
        page.set_icon_name("network-wired-symbolic")
        
        # Server group
        server_group = Adw.PreferencesGroup()
        server_group.set_title(_('pref_server'))
        page.add(server_group)
        
        # Port
        self.port_row = Adw.SpinRow.new_with_range(1024, 65535, 1)
        self.port_row.set_title(_('pref_port'))
        self.port_row.set_subtitle(_('pref_port_desc'))
        self.port_row.set_value(self.config.get('port'))
        self.port_row.connect("notify::value", self._on_port_changed)
        server_group.add(self.port_row)
        
        # Note about restart
        restart_label = Gtk.Label(label=_('pref_port_restart'))
        restart_label.add_css_class("dim-label")
        restart_label.add_css_class("caption")
        restart_label.set_margin_top(8)
        
        restart_row = Adw.ActionRow()
        restart_row.set_activatable(False)
        restart_row.set_child(restart_label)
        server_group.add(restart_row)
        
        # WebRTC group
        webrtc_group = Adw.PreferencesGroup()
        webrtc_group.set_title("WebRTC")
        page.add(webrtc_group)
        
        # STUN server
        self.stun_row = Adw.EntryRow()
        self.stun_row.set_title(_('pref_stun'))
        self.stun_row.set_text(self.config.get('stun_server'))
        self.stun_row.connect("changed", self._on_stun_changed)
        webrtc_group.add(self.stun_row)
        
        # TURN server (optional)
        self.turn_row = Adw.EntryRow()
        self.turn_row.set_title(_('pref_turn'))
        self.turn_row.set_text(self.config.get('turn_server'))
        self.turn_row.connect("changed", self._on_turn_changed)
        webrtc_group.add(self.turn_row)

        # ── Wake-on-LAN group ─────────────────────────────────────────────
        wol_group = Adw.PreferencesGroup()
        wol_group.set_title("Wake-on-LAN")
        wol_group.set_description(
            "Enciende el PC durmiente cuando el Android intenta conectarse")
        page.add(wol_group)

        self.wol_mac_row = Adw.EntryRow()
        self.wol_mac_row.set_title("Dirección MAC del host")
        self.wol_mac_row.set_text(self.config.get('wol_mac', ''))
        self.wol_mac_row.set_show_apply_button(True)
        self.wol_mac_row.connect("apply", lambda r:
            self.config.set('wol_mac', r.get_text().strip()))
        wol_group.add(self.wol_mac_row)

        self.wol_bcast_row = Adw.EntryRow()
        self.wol_bcast_row.set_title("Broadcast IP")
        self.wol_bcast_row.set_text(self.config.get('wol_broadcast', '255.255.255.255'))
        self.wol_bcast_row.set_show_apply_button(True)
        self.wol_bcast_row.connect("apply", lambda r:
            self.config.set('wol_broadcast', r.get_text().strip()))
        wol_group.add(self.wol_bcast_row)

        # Test WoL button
        wol_test_row = Adw.ActionRow()
        wol_test_row.set_title("Enviar paquete WoL ahora")
        wol_test_row.set_subtitle("Prueba que el MAC es correcto")
        wol_test_row.set_activatable(True)
        wol_test_row.add_suffix(Gtk.Image.new_from_icon_name("network-wireless-symbolic"))
        wol_test_row.connect("activated", self._on_wol_test_clicked)
        wol_group.add(wol_test_row)

        return page

    def _on_wol_test_clicked(self, row):
        """Send a test WoL magic packet"""
        mac = self.config.get('wol_mac', '').strip()
        if not mac:
            return
        try:
            from wake_on_lan import send_magic_packet_repeated
            send_magic_packet_repeated(mac,
                                       broadcast=self.config.get('wol_broadcast', '255.255.255.255'),
                                       times=3)
        except Exception as e:
            pass  # Toast not available here; packet was best-effort
    
    def _on_port_changed(self, row, param):
        self.config.set('port', int(row.get_value()))
    
    def _on_stun_changed(self, row):
        value = row.get_text().strip()
        # Normalize: ensure stun:// prefix so validate_stun_server accepts it
        if value and not value.startswith(('stun://', 'stuns://', 'turn://', 'turns://')):
            value = 'stun://' + value.lstrip('stun:').lstrip('/')
        self.config.set('stun_server', value)
    
    def _on_turn_changed(self, row):
        self.config.set('turn_server', row.get_text())
    
    def create_advanced_page(self):
        """Create advanced settings page"""
        page = Adw.PreferencesPage()
        page.set_title(_('pref_advanced'))
        page.set_icon_name("applications-system-symbolic")
        
        # Startup group
        startup_group = Adw.PreferencesGroup()
        startup_group.set_title(_('pref_startup'))
        page.add(startup_group)
        
        # Auto-start
        self.autostart_row = Adw.SwitchRow()
        self.autostart_row.set_title(_('pref_autostart'))
        self.autostart_row.set_subtitle(_('pref_autostart_desc'))
        self.autostart_row.set_active(self.config.get('autostart'))
        self.autostart_row.connect("notify::active", self._on_autostart_changed)
        startup_group.add(self.autostart_row)
        
        # Auto-stream
        self.autostream_row = Adw.SwitchRow()
        self.autostream_row.set_title(_('pref_autostream'))
        self.autostream_row.set_subtitle(_('pref_autostream_desc'))
        self.autostream_row.set_active(self.config.get('autostream'))
        self.autostream_row.connect("notify::active", self._on_autostream_changed)
        startup_group.add(self.autostream_row)
        
        # Minimize to tray
        self.tray_row = Adw.SwitchRow()
        self.tray_row.set_title(_('pref_tray'))
        self.tray_row.set_subtitle(_('pref_tray_desc'))
        self.tray_row.set_active(self.config.get('minimize_to_tray'))
        self.tray_row.connect("notify::active", self._on_tray_changed)
        startup_group.add(self.tray_row)

        # ── Gyroscope / head-look group ───────────────────────────────────
        gyro_group = Adw.PreferencesGroup()
        gyro_group.set_title("Giroscopio (Head-look)")
        gyro_group.set_description("Mueve el ratón del PC con el giroscopio del teléfono")
        page.add(gyro_group)

        self.gyro_pref_row = Adw.SwitchRow()
        self.gyro_pref_row.set_title("Activar giroscopio")
        self.gyro_pref_row.set_subtitle("Requiere permiso uinput en el host")
        self.gyro_pref_row.set_active(self.config.get('gyro_enabled', False))
        self.gyro_pref_row.connect("notify::active", lambda row, _:
            self.config.set('gyro_enabled', row.get_active()))
        gyro_group.add(self.gyro_pref_row)

        self.gyro_sens_x_row = Adw.SpinRow.new_with_range(1.0, 20.0, 0.5)
        self.gyro_sens_x_row.set_title("Sensibilidad horizontal (X)")
        self.gyro_sens_x_row.set_value(self.config.get('gyro_sensitivity_x', 8.0))
        self.gyro_sens_x_row.connect("notify::value", lambda row, _:
            self.config.set('gyro_sensitivity_x', row.get_value()))
        gyro_group.add(self.gyro_sens_x_row)

        self.gyro_sens_y_row = Adw.SpinRow.new_with_range(1.0, 20.0, 0.5)
        self.gyro_sens_y_row.set_title("Sensibilidad vertical (Y)")
        self.gyro_sens_y_row.set_value(self.config.get('gyro_sensitivity_y', 6.0))
        self.gyro_sens_y_row.connect("notify::value", lambda row, _:
            self.config.set('gyro_sensitivity_y', row.get_value()))
        gyro_group.add(self.gyro_sens_y_row)

        # ── Smart encoding group ──────────────────────────────────────────
        enc_group = Adw.PreferencesGroup()
        enc_group.set_title("Codificación Inteligente")
        enc_group.set_description("Ajuste automático de calidad según la red y la escena")
        page.add(enc_group)

        self.smart_enc_row = Adw.SwitchRow()
        self.smart_enc_row.set_title("Smart Encoding")
        self.smart_enc_row.set_subtitle("Reduce bitrate en escenas estáticas (ahorra GPU)")
        self.smart_enc_row.set_active(self.config.get('smart_encoding', True))
        self.smart_enc_row.connect("notify::active", lambda row, _:
            self.config.set('smart_encoding', row.get_active()))
        enc_group.add(self.smart_enc_row)

        # Debug group
        debug_group = Adw.PreferencesGroup()
        debug_group.set_title(_('pref_debug'))
        page.add(debug_group)
        
        # Verbose logging
        self.log_row = Adw.SwitchRow()
        self.log_row.set_title(_('pref_verbose'))
        self.log_row.set_subtitle(_('pref_verbose_desc'))
        self.log_row.set_active(self.config.get('verbose_logging'))
        self.log_row.connect("notify::active", self._on_log_changed)
        debug_group.add(self.log_row)
        
        # Show stats overlay
        self.stats_row = Adw.SwitchRow()
        self.stats_row.set_title(_('pref_stats_overlay'))
        self.stats_row.set_subtitle(_('pref_stats_overlay_desc'))
        self.stats_row.set_active(self.config.get('show_stats_overlay'))
        self.stats_row.connect("notify::active", self._on_stats_changed)
        debug_group.add(self.stats_row)
        
        # Reset group
        reset_group = Adw.PreferencesGroup()
        reset_group.set_title(_('pref_data'))
        page.add(reset_group)
        
        # Reset to defaults
        reset_row = Adw.ActionRow()
        reset_row.set_title(_('pref_reset'))
        reset_row.set_subtitle(_('pref_reset_desc'))
        reset_row.set_activatable(True)
        reset_row.add_prefix(Gtk.Image.new_from_icon_name("edit-clear-all-symbolic"))
        reset_row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
        reset_row.connect("activated", self._on_reset_clicked)
        reset_group.add(reset_row)
        
        return page
    
    def _on_autostart_changed(self, row, param):
        enabled = row.get_active()
        self.config.set('autostart', enabled)
        # Actually set up autostart
        self._setup_autostart(enabled)
    
    def _setup_autostart(self, enabled: bool):
        """Set up or remove autostart desktop entry"""
        autostart_dir = Path.home() / ".config" / "autostart"
        desktop_file = autostart_dir / "com.streamlinux.host.desktop"
        
        if enabled:
            autostart_dir.mkdir(parents=True, exist_ok=True)
            content = f"""[Desktop Entry]
Type=Application
Name=StreamLinux
Comment=Stream your Linux screen to Android
Exec=python3 {Path(__file__).resolve()}
Icon=video-display
Terminal=false
Categories=Network;AudioVideo;
X-GNOME-Autostart-enabled=true
"""
            tmp = desktop_file.with_suffix('.tmp')
            tmp.write_text(content)
            tmp.replace(desktop_file)
            print(f"Created autostart entry: {desktop_file}")
        else:
            if desktop_file.exists():
                desktop_file.unlink()
                print(f"Removed autostart entry: {desktop_file}")
    
    def _on_autostream_changed(self, row, param):
        self.config.set('autostream', row.get_active())
    
    def _on_tray_changed(self, row, param):
        self.config.set('minimize_to_tray', row.get_active())
    
    def _on_log_changed(self, row, param):
        self.config.set('verbose_logging', row.get_active())
    
    def _on_stats_changed(self, row, param):
        self.config.set('show_stats_overlay', row.get_active())
    
    def _on_reset_clicked(self, row):
        """Show confirmation dialog for reset"""
        dialog = Adw.MessageDialog(
            transient_for=self,
            heading=_('reset_confirm_title'),
            body=_('reset_confirm_body')
        )
        dialog.add_response("cancel", _('cancel'))
        dialog.add_response("reset", _('reset'))
        dialog.set_response_appearance("reset", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.connect("response", self._on_reset_response)
        dialog.present()
    
    def _on_reset_response(self, dialog, response):
        if response == "reset":
            self.config.reset_to_defaults()
            # Close and reopen preferences to refresh values
            self.close()


# Custom CSS
CSS = """
/*
  StreamLinux — GNOME Refined Dark
  Window  #1e1e20   Card  #2a2a2c   Raised  #323234
  Border  rgba(255,255,255,0.08)
  Accent  #3d84e8   Green  #33d17a   Amber  #e5a50a   Red  #ed333b
*/

/* ══ Palette variables ══════════════════════════════════════ */
@define-color accent_bg_color  #3d84e8;
@define-color accent_fg_color  #ffffff;
@define-color accent_color     #78aeed;

/* ══ Base ════════════════════════════════════════════════════ */
window.background,
.navigation-view-page {
    background-color: #1e1e20;
}

scrolledwindow > undershoot,
scrolledwindow > overshoot { background: none; }

/* ══ Header bar ══════════════════════════════════════════════ */
headerbar, .headerbar {
    background-color: #1e1e20;
    border-bottom: 1px solid rgba(255,255,255,0.07);
    box-shadow: none;
}

.app-wordmark {
    font-size: 13px;
    font-weight: 700;
    color: rgba(255,255,255,0.90);
}

.app-title-icon {
    color: rgba(255,255,255,0.55);
}

/* ══ Hero card ═══════════════════════════════════════════════ */
.hero-card {
    background-color: #2a2a2c;
    border-radius: 16px;
    border: 1px solid rgba(255,255,255,0.08);
}

/* Left-edge state bar (inset shadow, 3 px wide) */
.hero-card-idle     { box-shadow: inset 4px 0 0 rgba(255,255,255,0.12); }
.hero-card-starting { box-shadow: inset 4px 0 0 #e5a50a; }
.hero-card-live     {
    box-shadow: inset 4px 0 0 #33d17a;
    border-color: rgba(51,209,122,0.18);
}

/* ── Status title (big) ── */
.hero-state-title {
    font-size: 20px;
    font-weight: 700;
    color: rgba(255,255,255,0.88);
    letter-spacing: -0.3px;
}
.hero-state-title-live { color: #33d17a; }

/* IP address display */
.hero-address {
    font-family: monospace;
    font-size: 13px;
    font-weight: 500;
    color: rgba(255,255,255,0.45);
    letter-spacing: 0.4px;
}

.hero-sub {
    font-size: 11.5px;
    color: rgba(255,255,255,0.35);
}

/* Status chip */
.status-chip {
    border-radius: 6px;
    padding: 2px 8px;
    border: 1px solid transparent;
}
.status-chip-offline  {
    background: rgba(237,51,59,0.10);
    border-color: rgba(237,51,59,0.28);
}
.status-chip-starting {
    background: rgba(229,165,10,0.12);
    border-color: rgba(229,165,10,0.32);
}
.status-chip-live {
    background: rgba(51,209,122,0.11);
    border-color: rgba(51,209,122,0.30);
}

.status-chip-text {
    font-size: 10px;
    font-weight: 800;
    letter-spacing: 0.9px;
    color: rgba(255,255,255,0.75);
    text-transform: uppercase;
}

/* Uptime row in hero footer */
row.hero-uptime-row,
row.hero-uptime-row:hover {
    background: transparent;
    border-top: 1px solid rgba(255,255,255,0.06);
    border-radius: 0 0 16px 16px;
}

/* ══ Status dots ══════════════════════════════════════════════ */
.status-dot {
    border-radius: 50%;
    min-width:  11px;
    min-height: 11px;
}

/* Each color: solid fill + very subtle inner top-highlight and
   bottom-shadow to give a gentle spherical depth — no neon,
   just shape.                                                  */
.status-stopped {
    background-color: #e0342a;
    box-shadow:
        inset 0  1px 0 rgba(255,255,255,0.28),
        inset 0 -1px 0 rgba(0,0,0,0.22);
    border: 1px solid rgba(0,0,0,0.30);
}
.status-starting {
    background-color: #d4930a;
    box-shadow:
        inset 0  1px 0 rgba(255,255,255,0.30),
        inset 0 -1px 0 rgba(0,0,0,0.20);
    border: 1px solid rgba(0,0,0,0.28);
}
.status-streaming {
    background-color: #2ec07a;
    box-shadow:
        inset 0  1px 0 rgba(255,255,255,0.32),
        inset 0 -1px 0 rgba(0,0,0,0.20);
    border: 1px solid rgba(0,0,0,0.26);
}
.status-running {
    background-color: #3d84e8;
    box-shadow:
        inset 0  1px 0 rgba(255,255,255,0.28),
        inset 0 -1px 0 rgba(0,0,0,0.22);
    border: 1px solid rgba(0,0,0,0.28);
}
.status-warning {
    background-color: #d4930a;
    box-shadow:
        inset 0  1px 0 rgba(255,255,255,0.28),
        inset 0 -1px 0 rgba(0,0,0,0.20);
    border: 1px solid rgba(0,0,0,0.28);
}

/* ══ Toggle buttons ══════════════════════════════════════════ */
button.suggested-action.pill {
    background-color: #3d84e8;
    color: white;
    border: none;
    box-shadow: inset 0 1px 0 rgba(255,255,255,0.14);
    transition: background-color 120ms ease;
    min-height: 46px;
}
button.suggested-action.pill:hover {
    background-color: #5494f0;
}
button.suggested-action.pill:active {
    background-color: #2a6fd4;
    box-shadow: none;
}

button.destructive-action.pill {
    background-color: #c0392b;
    color: white;
    border: none;
    box-shadow: inset 0 1px 0 rgba(255,255,255,0.10);
    transition: background-color 120ms ease;
    min-height: 46px;
}
button.destructive-action.pill:hover {
    background-color: #e74c3c;
}
button.destructive-action.pill:active {
    background-color: #a93226;
    box-shadow: none;
}

button.hero-btn { min-width: 200px; }

/* ══ Cards ════════════════════════════════════════════════════ */
.card {
    border-radius: 12px;
    border: 1px solid rgba(255,255,255,0.08);
    background-color: #2a2a2c;
}

/* ── Metric tiles ── */
.stat-card {
    border-radius: 12px;
    border: 1px solid rgba(255,255,255,0.08);
    background: #2a2a2c;
    transition: background 140ms ease;
}

.metric-fps     { border-top: 2px solid #78aeed; }
.metric-bps     { border-top: 2px solid #5bc8f5; }
.metric-clients { border-top: 2px solid #33d17a; }
.metric-latency { border-top: 2px solid #e5a50a; }

.stat-card:hover { background: #313133; }

.metric-val-fps     { color: #78aeed; font-size: 26px; font-weight: 700; letter-spacing: -0.5px; }
.metric-val-bps     { color: #5bc8f5; font-size: 26px; font-weight: 700; letter-spacing: -0.5px; }
.metric-val-clients { color: #33d17a; font-size: 26px; font-weight: 700; letter-spacing: -0.5px; }
.metric-val-latency { color: #e5a50a; font-size: 26px; font-weight: 700; letter-spacing: -0.5px; }

/* ── QR frame ── */
.qr-container {
    border-radius: 10px;
    border: 1px solid rgba(255,255,255,0.10);
    background: white;
}
.qr-url-label {
    font-family: monospace;
    font-size: 10.5px;
    color: rgba(255,255,255,0.40);
    letter-spacing: 0.4px;
}

/* ══ Preference groups + rows ════════════════════════════════ */
preferencesgroup > box > label.title {
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 1.0px;
    color: rgba(255,255,255,0.32);
    text-transform: uppercase;
}

row { border-radius: 10px; }
row:hover { background: rgba(255,255,255,0.04); }

/* ══ Network card ════════════════════════════════════════════ */
.net-card {
    border-radius: 12px;
    border: 1px solid rgba(255,255,255,0.08);
    background: #2a2a2c;
}
.net-ip-value {
    font-size: 18px;
    font-weight: 600;
    color: rgba(255,255,255,0.90);
}
.net-field-label {
    font-size: 9px;
    font-weight: 700;
    letter-spacing: 1px;
    text-transform: uppercase;
    color: rgba(255,255,255,0.30);
}
.net-field-value {
    font-size: 12px;
    color: rgba(255,255,255,0.60);
}

/* ══ Typography ══════════════════════════════════════════════ */
.title-1 {
    font-size: 24px;
    font-weight: 700;
    color: rgba(255,255,255,0.87);
}
.caption {
    font-size: 11px;
    color: rgba(255,255,255,0.45);
}

/* ══ Utility ═════════════════════════════════════════════════ */
.boost-active-label { color: #5bc8f5; font-weight: 600; }
.stream-live-value  { color: #33d17a; font-weight: 700; }

.clients-badge {
    border-radius: 6px;
    padding: 1px 8px;
    background: rgba(51,209,122,0.10);
    border: 1px solid rgba(51,209,122,0.25);
}
.clients-badge-text {
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 0.5px;
    color: #33d17a;
}

button.flat {
    border-radius: 8px;
    transition: background 120ms ease;
}
button.flat:hover { background: rgba(255,255,255,0.07); }
"""


def main():
    """Main entry point"""
    # Force dark colour scheme
    Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)

    # Load CSS
    css_provider = Gtk.CssProvider()
    css_provider.load_from_data(CSS.encode())
    Gtk.StyleContext.add_provider_for_display(
        Gdk.Display.get_default(),
        css_provider,
        Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
    )
    
    # Run application
    app = StreamLinuxApp()
    return app.run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
