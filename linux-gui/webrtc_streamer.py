#!/usr/bin/env python3
"""
WebRTC Streamer - Screen streaming with Wayland/X11 support
Uses xdg-desktop-portal for Wayland, ximagesrc for X11
"""

import gi
gi.require_version('Gst', '1.0')

# Check for GstWebRTC before importing
try:
    gi.require_version('GstWebRTC', '1.0')
    gi.require_version('GstSdp', '1.0')
except ValueError as e:
    import sys
    print("=" * 60)
    print("ERROR: GStreamer WebRTC support not found!")
    print("=" * 60)
    print()
    print("This is required for streaming to work.")
    print()
    print("To fix on Ubuntu/Debian/Mint:")
    print("  sudo apt install gir1.2-gst-plugins-bad-1.0")
    print("  sudo apt install gstreamer1.0-plugins-bad gstreamer1.0-nice")
    print()
    print("To fix on Fedora:")
    print("  sudo dnf install gstreamer1-plugins-bad-free")
    print()
    print("To fix on Arch:")
    print("  sudo pacman -S gst-plugins-bad")
    print()
    print("=" * 60)
    raise ImportError(f"GstWebRTC not available: {e}")

from gi.repository import Gst, GstWebRTC, GstSdp, GLib
import json
import threading
import websocket
import ssl
import os
import subprocess
import random
from dataclasses import dataclass
from typing import Callable, Optional, Dict, Any
from enum import Enum
import logging

# Setup logging
logging.basicConfig(level=logging.INFO, format='%(levelname)s:%(name)s:%(message)s')
logger = logging.getLogger('WebRTCStreamer')

# Initialize GStreamer
Gst.init(None)

# Try to import portal screencast for Wayland
try:
    from portal_screencast import PortalScreencast, is_wayland
    PORTAL_AVAILABLE = True
except ImportError:
    PORTAL_AVAILABLE = False
    def is_wayland():
        return os.environ.get('XDG_SESSION_TYPE', '').lower() == 'wayland'
    logger.warning("portal_screencast not available - Wayland capture limited")


class StreamerState(Enum):
    STOPPED = "stopped"
    CONNECTING = "connecting"
    WAITING = "waiting"
    STREAMING = "streaming"
    ERROR = "error"


@dataclass
class StreamConfig:
    """Streaming configuration"""
    width: int = 1280
    height: int = 720
    fps: int = 30
    bitrate: int = 2000  # kbps
    audio: bool = True  # Enable audio
    audio_source: str = "system"  # system, microphone, both, application, none
    audio_bitrate: int = 128  # kbps for audio
    audio_app_id: str = None  # Sink-input ID for application-specific audio
    audio_app_binary: str = None  # Binary name for application audio (used to find sink-input)
    hw_encoding: bool = False
    capture_method: str = "auto"
    stun_server: str = "stun://stun.l.google.com:19302"
    capture_screen: int = 0  # 0=primary, -1=all, -2=specific window
    window_xid: int = 0  # X11 window ID for specific window capture
    # ── New feature flags added ────────────────────────────────────────────
    prefer_h265: bool = False     # Use H.265/HEVC encoder instead of VP8
    smart_encoding: bool = True   # Reduce bitrate on static desktop scenes
    gyro_enabled: bool = False    # Accept gyro data channel from Android
    video_preset: str = 'veryfast'  # Encoding speed preset (affects CPU/quality tradeoff)


# Validación de servidor STUN/TURN
import re
import ipaddress

def validate_stun_server(stun_server: str) -> str:
    """
    Valida y sanitiza URL de servidor STUN/TURN.
    Previene inyección de pipeline GStreamer y SSRF.
    """
    if not stun_server:
        return "stun://stun.l.google.com:19302"  # Default seguro
    
    # Rechazar caracteres de inyección GStreamer
    forbidden_chars = ['!', '|', '&', ';', '$', '`', '(', ')', '{', '}', '<', '>', '\n', '\r']
    for char in forbidden_chars:
        if char in stun_server:
            raise ValueError(f"STUN server contains forbidden character: '{char}'")
    
    # Validar formato: stun://host:port o turn://host:port
    pattern = r'^(stun|stuns|turn|turns)://[a-zA-Z0-9][a-zA-Z0-9.-]*:[0-9]{1,5}$'
    if not re.match(pattern, stun_server):
        raise ValueError(f"Invalid STUN server format: {stun_server}")
    
    # Extraer host y validar que no sea IP privada (SSRF protection - vuln-0001 fix)
    try:
        host_part = stun_server.split('://')[1].split(':')[0]
        
        # También bloquear hostnames conocidos de metadata
        blocked_hostnames = ['metadata', 'metadata.google.internal', 'instance-data']
        if host_part.lower() in blocked_hostnames:
            raise ValueError(f"STUN server cannot use cloud metadata hostname: {host_part}")
        
        # Verificar si es una IP
        try:
            ip = ipaddress.ip_address(host_part)
            # Validación de IP privada - NO capturar este error
            if ip.is_private or ip.is_loopback or ip.is_link_local:
                raise ValueError(f"STUN server cannot use private/local IP: {host_part}")
        except ValueError as e:
            # Si el error es de seguridad (IP privada), re-lanzarlo
            if "private" in str(e) or "local" in str(e) or "metadata" in str(e):
                raise
            # Si es porque no es una IP válida (es hostname), está OK
            pass
    except ValueError:
        raise  # Re-lanzar errores de seguridad
    except Exception:
        pass  # Otros errores de parsing están OK
    
    return stun_server


class WebRTCStreamer:
    """
    WebRTC streamer using GStreamer webrtcbin.
    Supports both Wayland (via xdg-desktop-portal) and X11 (via ximagesrc).
    """
    
    def __init__(self, config: StreamConfig = None):
        self.config = config or StreamConfig()
        self.pipeline = None
        self.webrtc = None
        self.signaling_ws = None
        self.ws_thread = None
        self.state = StreamerState.STOPPED
        self.peer_id = None
        self.my_id = None
        
        # Wayland portal
        self._portal = None
        self._pipewire_node_id = None
        
        # Application audio capture
        self._original_app_sink = None  # Original sink of the app before moving
        self._moved_sink_input_id = None  # ID of the sink-input we moved
        self._null_sink_module = None
        self._loopback_module = None    # Loopback so user still hears the app
        
        # Connection management - only ONE active stream at a time
        self._pipeline_lock = threading.Lock()
        self._active_peer_id = None  # Currently streaming to this peer
        self._ice_connected = False  # Track if ICE has connected successfully
        self._peer_codec_pref = None  # Codec preference requested by current viewer (e.g. 'vp8')

        # Reconnection management
        self._stop_requested = False        # True when stop() is called intentionally
        self._signaling_url = None           # Last URL used to connect
        self._reconnect_attempts = 0         # WS reconnect back-off counter
        self._ice_restart_pending = False    # Guard against double ICE-restart
        self._pipeline_error_retry = False   # True after first pipeline error retry

        # Callbacks
        self.on_state_changed: Optional[Callable[[StreamerState], None]] = None
        self.on_stats_update: Optional[Callable[[Dict], None]] = None
        self.on_client_connected: Optional[Callable[[str], None]] = None
        self.on_client_disconnected: Optional[Callable[[str], None]] = None
        self.on_error: Optional[Callable[[str], None]] = None
        
        # Stats
        self.stats_timer_id = None
    
    def _is_local_connection(self, url: str) -> bool:
        """Check if URL points to a local/LAN address"""
        try:
            from urllib.parse import urlparse
            parsed = urlparse(url)
            host = parsed.hostname or ''
            
            # Check for localhost
            if host in ('localhost', '127.0.0.1', '::1'):
                return True
            
            # Check for private IP ranges
            try:
                ip = ipaddress.ip_address(host)
                return ip.is_private or ip.is_loopback or ip.is_link_local
            except ValueError:
                # Not an IP, check if it's a .local domain
                return host.endswith('.local')
        except Exception:
            return False
    
    def setup_wayland_capture(self) -> bool:
        """
        Initialize Wayland screen capture via portal.
        Must be called before starting the stream on Wayland.
        Returns True if successful.
        """
        if not is_wayland():
            logger.info("Not running on Wayland, skipping portal setup")
            return True
        
        if not PORTAL_AVAILABLE:
            logger.error("Portal screencast module not available")
            return False
        
        logger.info("Setting up Wayland screen capture via portal...")
        
        try:
            self._portal = PortalScreencast()
            if self._portal.start_capture():
                self._pipewire_node_id = self._portal.pipewire_node_id
                logger.info(f"✓ Wayland capture ready, PipeWire node: {self._pipewire_node_id}")
                return True
            else:
                logger.error("Failed to start portal screencast")
                return False
        except Exception as e:
            logger.error(f"Portal setup failed: {e}")
            return False
        
    def _set_state(self, state: StreamerState):
        """Update state and notify"""
        old_state = self.state
        self.state = state
        logger.info(f"State changed: {old_state.value} -> {state.value}")
        if self.on_state_changed:
            GLib.idle_add(self.on_state_changed, state)

    def start(self, signaling_url: str):
        """Start the WebRTC streamer"""
        logger.info(f"Starting WebRTC streamer, connecting to: {signaling_url}")
        self._stop_requested = False
        self._signaling_url = signaling_url
        self._reconnect_attempts = 0
        self._ice_restart_pending = False
        self._set_state(StreamerState.CONNECTING)
        
        try:
            # Connect to signaling server with host authentication headers
            self.signaling_ws = websocket.WebSocketApp(
                signaling_url,
                on_open=self._on_ws_open,
                on_message=self._on_ws_message,
                on_error=self._on_ws_error,
                on_close=self._on_ws_close,
                header=["X-Client-Type: host"]  # Identify as host for token registration
            )
            
            # Configuración SSL segura - validar certificados en producción
            # Para LAN con certificados auto-firmados, usar CA bundle local
            ssl_opts = {
                "cert_reqs": ssl.CERT_REQUIRED,
                "check_hostname": True,
            }
            # Intentar usar certifi si está disponible
            try:
                import certifi
                ssl_opts["ca_certs"] = certifi.where()
            except ImportError:
                # Fallback: usar bundle del sistema
                ssl_opts["ca_certs"] = "/etc/ssl/certs/ca-certificates.crt"
            
            # Para conexiones locales (LAN), permitir self-signed con advertencia
            if self._is_local_connection(signaling_url):
                logger.warning("Local connection detected - using relaxed SSL for self-signed certs")
                ssl_opts = {"cert_reqs": ssl.CERT_NONE}
            
            self.ws_thread = threading.Thread(
                target=lambda: self.signaling_ws.run_forever(sslopt=ssl_opts),
                daemon=True
            )
            self.ws_thread.start()
            
        except Exception as e:
            logger.error(f"Failed to start: {e}")
            self._set_state(StreamerState.ERROR)
            if self.on_error:
                self.on_error(str(e))

    def stop(self):
        """Stop streaming and cleanup all resources"""
        logger.info("Stopping streamer...")
        self._stop_requested = True
        self._pipeline_error_retry = False  # Reset for next run
        
        # Remove stats timer first
        if self.stats_timer_id:
            GLib.source_remove(self.stats_timer_id)
            self.stats_timer_id = None
        
        # Stop GStreamer pipeline
        if self.pipeline:
            logger.debug("Stopping GStreamer pipeline...")
            self.pipeline.set_state(Gst.State.NULL)
            # Wait for state change to complete — use 3 s timeout to avoid hanging
            self.pipeline.get_state(3 * Gst.SECOND)
            self.pipeline = None
            self.webrtc = None
        
        # Cleanup application audio capture resources — always, unconditionally.
        # _cleanup_app_audio_capture checks internally whether there is anything to do.
        # This prevents null-sink / loopback modules from leaking into PulseAudio.
        self._cleanup_app_audio_capture()
        
        # Stop Wayland portal capture
        if self._portal:
            logger.debug("Stopping portal screencast...")
            try:
                self._portal.stop()
            except Exception as e:
                logger.debug(f"Error stopping portal: {e}")
            self._portal = None
        self._pipewire_node_id = None
        
        # Close WebSocket connection
        if self.signaling_ws:
            # Notify signaling server that streaming has stopped before disconnecting
            try:
                self._send_signaling({'type': 'streaming_status', 'streaming': False})
            except Exception:
                pass
            logger.debug("Closing WebSocket connection...")
            try:
                self.signaling_ws.close()
            except Exception as e:
                logger.debug(f"Error closing WebSocket: {e}")
            self.signaling_ws = None
        
        # Wait for WebSocket thread to finish
        if self.ws_thread and self.ws_thread.is_alive():
            logger.debug("Waiting for WebSocket thread to finish...")
            self.ws_thread.join(timeout=2.0)
        self.ws_thread = None
        
        # Reset all connection and identity state
        self._active_peer_id = None
        self._ice_connected = False
        self.peer_id = None
        self.my_id = None
        
        logger.info("Streamer stopped and cleaned up")
        self._set_state(StreamerState.STOPPED)

    def _on_ws_open(self, ws):
        """WebSocket connected"""
        logger.info("WebSocket connected to signaling server")
        # Reset reconnect counter so every successful connection starts fresh.
        # Without this, accumulated failure counts from previous drops are kept and
        # the MAX_RECONNECT limit can be hit prematurely on subsequent WS drops.
        self._reconnect_attempts = 0
        # Register as host
        self._send_signaling({
            'type': 'register',
            'role': 'host',
            'name': os.uname().nodename
        })
        self._set_state(StreamerState.WAITING)

    def _on_ws_message(self, ws, message):
        """Handle signaling message"""
        try:
            data = json.loads(message)
            msg_type = data.get('type', '')
            
            logger.debug(f"Received signaling message: {msg_type} - {data}")
            
            if msg_type == 'registered':
                self.my_id = data.get('peerId') or data.get('id')
                logger.info(f"Registered with ID: {self.my_id}")
                
            elif msg_type == 'peer-joined':
                # A peer joined - if it's a client/viewer, start streaming to them
                peer_id = data.get('peerId')
                peer_name = data.get('name', 'Unknown')
                peer_role = data.get('role', 'client')
                
                # Stream to clients and viewers, not other hosts
                if peer_role in ('client', 'viewer'):
                    # Check if we already have an active streaming session
                    if self._active_peer_id and self._ice_connected:
                        logger.info(f"Ignoring new viewer {peer_name} ({peer_id}) - already streaming to {self._active_peer_id}")
                        return
                    
                    # Store viewer's codec preference (VP8 = Android libwebrtc; H265 = capable client)
                    codec_pref = data.get('codec_pref', None)
                    if codec_pref:
                        self._peer_codec_pref = codec_pref.lower()
                        logger.info(f"Viewer codec preference: {self._peer_codec_pref}")
                    else:
                        self._peer_codec_pref = None
                    
                    logger.info(f"Client/Viewer connected: {peer_name} ({peer_id})")
                    GLib.idle_add(self._start_pipeline_for_peer, peer_id)
                else:
                    logger.info(f"Peer joined (role={peer_role}): {peer_name}")
                
            elif msg_type == 'viewer-connected':
                # Legacy format — reset codec pref (legacy clients don't advertise it)
                self._peer_codec_pref = None
                peer_id = data.get('viewerId')
                peer_name = data.get('viewerName', 'Unknown')
                logger.info(f"Viewer connected (legacy): {peer_name} ({peer_id})")
                GLib.idle_add(self._start_pipeline_for_peer, peer_id)
                
            elif msg_type == 'answer':
                sdp = data.get('sdp')
                peer_id = data.get('from')
                logger.info(f"Received answer from: {peer_id}")
                GLib.idle_add(self._handle_answer, sdp)
                
            elif msg_type == 'ice-candidate':
                candidate = data.get('candidate')
                sdp_mid = data.get('sdpMid', '0')
                sdp_mline_index = data.get('sdpMLineIndex', 0)
                logger.debug(f"Received ICE candidate")
                GLib.idle_add(self._handle_ice_candidate, candidate, sdp_mid, sdp_mline_index)
                
            elif msg_type == 'peer-left' or msg_type == 'viewer-disconnected':
                peer_id = data.get('peerId') or data.get('viewerId')
                logger.info(f"Peer disconnected: {peer_id}")
                
                # Reset active peer if this is our streaming target
                if peer_id == self._active_peer_id:
                    logger.info(f"Active streaming peer {peer_id} disconnected, stopping pipeline")
                    self._active_peer_id = None
                    self._ice_connected = False
                    self._peer_codec_pref = None
                    self._pipeline_error_retry = False  # Reset for next peer session
                    # Notify signaling server that streaming stopped (waiting for next viewer)
                    self._send_signaling({'type': 'streaming_status', 'streaming': False})
                    # BUG-1 FIX: stop the running pipeline so we don't keep capturing/encoding
                    # for a departed peer; a new pipeline will be built for the next viewer.
                    if self.pipeline:
                        self.pipeline.set_state(Gst.State.NULL)
                        self.pipeline.get_state(3 * Gst.SECOND)
                        self.pipeline = None
                        self.webrtc = None
                        logger.info("Pipeline stopped after peer disconnect")
                        # Release any app audio capture resources (null sink + loopback)
                        # so PulseAudio is clean while waiting for the next viewer.
                        self._cleanup_app_audio_capture()
                    
                if self.on_client_disconnected:
                    GLib.idle_add(self.on_client_disconnected, peer_id)
                    
        except json.JSONDecodeError as e:
            logger.error(f"Invalid JSON message: {e}")
        except Exception as e:
            logger.error(f"Error handling message: {e}")
            import traceback
            traceback.print_exc()

    def _on_ws_error(self, ws, error):
        """WebSocket error"""
        logger.error(f"WebSocket error: {error}")
        if self.on_error:
            GLib.idle_add(self.on_error, str(error))

    def _on_ws_close(self, ws, close_status, close_msg):
        """WebSocket closed"""
        logger.info(f"WebSocket closed: {close_status} - {close_msg}")

        if self._stop_requested or not self._signaling_url:
            # Intentional stop — just mark stopped
            self._set_state(StreamerState.STOPPED)
            return

        # Unexpected drop — schedule a reconnect attempt
        MAX_RECONNECT = 8
        if self._reconnect_attempts >= MAX_RECONNECT:
            logger.error("Signaling WebSocket: max reconnect attempts reached, giving up")
            self._set_state(StreamerState.ERROR)
            if self.on_error:
                GLib.idle_add(self.on_error, "Lost connection to signaling server")
            return

        # Exponential back-off: 2 s, 4 s, 8 s … capped at 30 s
        delay_ms = min(2000 * (2 ** self._reconnect_attempts), 30000)
        self._reconnect_attempts += 1
        logger.warning(
            f"Signaling WS lost — reconnecting in {delay_ms // 1000}s "
            f"(attempt {self._reconnect_attempts}/{MAX_RECONNECT})"
        )

        if self._ice_connected:
            # Media is still flowing; only reconnect the WS so we can accept the
            # next peer — don't touch the running pipeline.
            self._set_state(StreamerState.STREAMING)  # keep UI green
        else:
            self._set_state(StreamerState.CONNECTING)

        GLib.timeout_add(delay_ms, self._do_ws_reconnect)

    def _do_ws_reconnect(self) -> bool:
        """Attempt to reconnect the signaling WebSocket (called from GLib timer)."""
        if self._stop_requested or not self._signaling_url:
            return False  # Don't repeat

        logger.info(f"Reconnecting to signaling server: {self._signaling_url}")
        try:
            self.signaling_ws = websocket.WebSocketApp(
                self._signaling_url,
                on_open=self._on_ws_open,
                on_message=self._on_ws_message,
                on_error=self._on_ws_error,
                on_close=self._on_ws_close,
                header=["X-Client-Type: host"]
            )

            ssl_opts = {"cert_reqs": ssl.CERT_NONE} if self._is_local_connection(self._signaling_url) else {
                "cert_reqs": ssl.CERT_REQUIRED,
                "check_hostname": True,
            }

            self.ws_thread = threading.Thread(
                target=lambda: self.signaling_ws.run_forever(sslopt=ssl_opts),
                daemon=True,
                name="ws-reconnect"
            )
            self.ws_thread.start()
        except Exception as e:
            logger.error(f"Reconnect attempt failed: {e}")
            # Will be retried via the next _on_ws_close call
        return False  # Don't repeat this GLib timer

    def _try_ice_restart(self) -> bool:
        """Ask webrtcbin to restart ICE by re-creating an offer (called from GLib timer)."""
        if self._ice_restart_pending:
            self._ice_restart_pending = False  # Allow future restarts
        if not self.webrtc or not self.pipeline or self._stop_requested:
            return False
        if not self._active_peer_id:
            return False

        logger.info("Triggering ICE restart …")
        try:
            # emit restart-ice so the next offer carries ice-restart
            self.webrtc.emit('restart-ice')
            # Force re-negotiation
            promise = Gst.Promise.new_with_change_func(self._on_offer_created, None)
            self.webrtc.emit('create-offer', None, promise)
        except Exception as e:
            logger.error(f"ICE restart failed: {e}")
        return False  # Don't repeat

    def _build_video_encoder(self) -> str:
        """
        Select the best available video encoder based on config flags.

        Priority:
        1. VAAPI H.265  (prefer_h265 + hw_encoding) – best quality/bandwidth ratio
        2. x265enc      (prefer_h265, software fallback)
        3. VAAPI H.264  (hw_encoding) – hardware-accelerated, widely supported
        4. x264enc      (software H.264) – better quality/bitrate than VP8
        5. VP8          (universal fallback, all WebRTC stacks)

        H.265 payloads use pt=99 / config-interval=1 as expected by WebRTC stacks
        that support H.265 (Chrome 115+, VLC, LibWebRTC 114+).
        H.264 payloads use pt=102 / config-interval=1.
        """
        bitrate_bps = self.config.bitrate * 1000

        # Respect viewer's codec preference: if viewer requested VP8 (e.g. Android libwebrtc
        # which has no H.265 decoder), override the H.265 config setting.
        viewer_wants_vp8 = (self._peer_codec_pref == 'vp8')
        if viewer_wants_vp8 and self.config.prefer_h265:
            logger.info("Viewer requested VP8 (H.265 not supported by client) — using VP8")

        # ── H.265 path ────────────────────────────────────────────────────────
        if self.config.prefer_h265 and not viewer_wants_vp8:
            if self.config.hw_encoding and self._is_vaapi_functional('vaapih265enc'):
                logger.info("Using VAAPI H.265 encoder (hardware)")
                return (
                    f'vaapih265enc bitrate={self.config.bitrate} keyframe-period=30 quality-level=4 '
                    f'! rtph265pay pt=99 config-interval=1'
                )
            elif self._has_element('x265enc'):
                logger.info("Using x265 encoder (software H.265)")
                speed = self.config.video_preset or 'superfast'
                return (
                    f'x265enc bitrate={self.config.bitrate} key-int-max=30 speed-preset={speed} '
                    f'tune=zerolatency option-string="bframes=0:ref=1" '
                    f'! rtph265pay pt=99 config-interval=1'
                )
            else:
                logger.warning("H.265 encoder not available, falling back to H.264/VP8")

        # ── H.264 path (hardware first, then software) ─────────────────────
        if not viewer_wants_vp8:
            if self.config.hw_encoding and self._is_vaapi_functional('vaapih264enc'):
                logger.info("Using VAAPI H.264 encoder (hardware)")
                return (
                    f'vaapih264enc bitrate={self.config.bitrate} keyframe-period=30 quality-level=4 '
                    f'! h264parse '
                    f'! rtph264pay pt=102 config-interval=1'
                )
            elif self._has_element('x264enc'):
                logger.info("Using x264 encoder (software H.264)")
                speed = self.config.video_preset or 'veryfast'
                return (
                    f'x264enc bitrate={self.config.bitrate} key-int-max=30 speed-preset={speed} '
                    f'tune=zerolatency bframes=0 ref=1 '
                    f'! h264parse '
                    f'! rtph264pay pt=102 config-interval=1'
                )

        # ── VP8 universal fallback ─────────────────────────────────────────
        logger.info("Using VP8 encoder (universal WebRTC fallback)")
        return (
            f'vp8enc deadline=1 target-bitrate={bitrate_bps} keyframe-max-dist=30 '
            f'cpu-used=4 threads=4 error-resilient=1 '
            f'! rtpvp8pay pt=96 picture-id-mode=1'
        )

    @staticmethod
    def _has_element(name: str) -> bool:
        """Return True if a GStreamer plugin element is available in the registry.
        Results are cached per-process to avoid repeated registry lookups."""
        cache = WebRTCStreamer.__dict__.get('_element_cache')
        if cache is None:
            WebRTCStreamer._element_cache: dict = {}
            cache = WebRTCStreamer._element_cache
        if name not in cache:
            cache[name] = Gst.ElementFactory.find(name) is not None
        return cache[name]

    @staticmethod
    def _is_vaapi_functional(name: str) -> bool:
        """Check if a VAAPI encoder element is truly usable on this system.

        gstreamer1-vaapi may be installed (making the factory visible) but fail
        at runtime when there is no compatible VA-API driver or DRM device.
        We probe by trying to advance the element to GST_STATE_READY — VAAPI
        elements open the display / DRM device at that stage, so a FAILURE here
        means the hardware path will not work and we should fall back to software.
        Results are cached to avoid repeated slow probes.
        """
        cache_key = f'_vaapi_ok_{name}'
        cache = WebRTCStreamer.__dict__.get('_element_cache')
        if cache is None:
            WebRTCStreamer._element_cache = {}
            cache = WebRTCStreamer._element_cache
        if cache_key in cache:
            return cache[cache_key]

        result = False
        if Gst.ElementFactory.find(name):
            try:
                elem = Gst.ElementFactory.make(name)
                if elem is not None:
                    ret = elem.set_state(Gst.State.READY)
                    elem.set_state(Gst.State.NULL)
                    result = (ret != Gst.StateChangeReturn.FAILURE)
                    logger.info(f"VAAPI probe {name}: {'OK' if result else 'FAILED (no driver/device)'}")
            except Exception as e:
                logger.info(f"VAAPI probe {name}: exception → {e}")

        cache[cache_key] = result
        return result

    def _build_capture_source(self, display: str) -> str:
        """Build the GStreamer capture source element based on configuration"""
        screen = self.config.capture_screen
        
        # Check if we have Wayland portal capture ready
        if self._pipewire_node_id:
            logger.info(f"Using Wayland portal capture with PipeWire node: {self._pipewire_node_id}")
            return f'pipewiresrc path={self._pipewire_node_id} do-timestamp=true keepalive-time=1000 resend-last=true'
        
        # Check if running on Wayland without portal setup
        if is_wayland():
            logger.warning("=" * 60)
            logger.warning("WAYLAND SESSION - Portal not initialized")
            logger.warning("Call setup_wayland_capture() before starting stream")
            logger.warning("Falling back to XWayland capture (limited)")
            logger.warning("=" * 60)
        
        # X11 or XWayland fallback
        show_ptr = "true" if getattr(self.config, 'show_cursor', True) else "false"
        if screen == -2 and self.config.window_xid > 0:
            logger.info(f"Capturing specific window XID: {self.config.window_xid}")
            return f'ximagesrc display-name={display} xid={self.config.window_xid} use-damage=true show-pointer={show_ptr}'
        elif screen == -1:
            logger.info("Capturing all screens")
            return f'ximagesrc display-name={display} use-damage=true show-pointer={show_ptr}'
        else:
            logger.info(f"Capturing primary screen (display={display})")
            return f'ximagesrc display-name={display} use-damage=true show-pointer={show_ptr}'
    
    def _build_audio_source(self) -> Optional[str]:
        """Build the GStreamer audio source element based on configuration"""
        audio_source = self.config.audio_source
        
        if audio_source == 'none':
            return None
        
        # Check if PulseAudio/PipeWire is available
        if not self._check_pulseaudio():
            logger.warning("PulseAudio not available - audio disabled")
            return None
        
        if audio_source == 'system':
            # Capture system audio (what you hear) - use PulseAudio monitor
            monitor_source = self._get_default_monitor()
            if monitor_source:
                logger.info(f"Using PulseAudio monitor: {monitor_source}")
                # Use buffer-time and latency-time for better sync
                return f'pulsesrc device="{monitor_source}" buffer-time=20000 latency-time=10000'
            else:
                # Fallback: try default pulsesrc (PipeWire may handle this)
                logger.warning("No monitor found - trying default audio source")
                return 'pulsesrc buffer-time=20000 latency-time=10000'
                
        elif audio_source == 'microphone':
            # Capture microphone input - default source
            logger.info("Using default microphone input")
            return 'pulsesrc buffer-time=20000 latency-time=10000'
                
        elif audio_source == 'both':
            # Handled via _build_both_audio_pipeline() which needs a different pipeline topology
            logger.info("Both audio sources: handled via audiomixer pipeline")
            return None
        
        elif audio_source == 'application':
            # Capture audio from a specific application
            app_id = self.config.audio_app_id
            app_binary = self.config.audio_app_binary
            
            # If app_id is a client ID (starts with 'client_'), we need to find sink-input by binary
            if app_id and app_id.startswith('client_'):
                app_id = None  # Will search by binary
            
            if not app_id and not app_binary:
                logger.warning("Application audio selected but no app_id or binary specified - falling back to system")
                return self._get_default_monitor_source()
            
            # Setup application audio capture using null sink + loopback
            app_monitor = self._setup_app_audio_capture(app_id, app_binary)
            if app_monitor:
                logger.info(f"Using application audio capture: {app_monitor}")
                return f'pulsesrc device="{app_monitor}" buffer-time=20000 latency-time=10000'
            else:
                logger.warning("Failed to setup app audio capture - falling back to system")
                return self._get_default_monitor_source()
        
        return None
    
    def _get_default_monitor_source(self) -> Optional[str]:
        """Helper to get default monitor as pulsesrc string"""
        monitor_source = self._get_default_monitor()
        if monitor_source:
            return f'pulsesrc device="{monitor_source}" buffer-time=20000 latency-time=10000'
        return 'pulsesrc buffer-time=20000 latency-time=10000'

    def _build_both_audio_pipeline(self) -> str:
        """
        Build a complete GStreamer audio pipeline that mixes system audio (monitor)
        and microphone input using audiomixer, then encodes with Opus.
        Returns a pipeline fragment string starting from 'audiomixer' through 'webrtc.'
        plus the two pulsesrc branch lines.
        """
        monitor = self._get_default_monitor()
        monitor_arg = f'device="{monitor}" ' if monitor else ''
        bitrate = self.config.audio_bitrate * 1000
        logger.info(f"Building both-audio pipeline: monitor={'yes' if monitor else 'default'}, mic=default, bitrate={bitrate}b/s")
        return f'''
            audiomixer name=amix_both latency=20000000
            ! audioconvert
            ! audio/x-raw,format=F32LE,channels=2,layout=interleaved
            ! audiocheblimit mode=high-pass cutoff=25 poles=4 type=1
            ! equalizer-3bands band0=-1.0 band1=0.0 band2=-0.5
            ! audiodynamic mode=compressor characteristics=soft-knee ratio=2.0 threshold=0.125
            ! audiodynamic mode=compressor characteristics=hard-knee ratio=20.0 threshold=0.89
            ! audioresample quality=10
            ! audio/x-raw,rate=48000,channels=2
            ! queue max-size-buffers=2 leaky=downstream
            ! opusenc bitrate={bitrate} audio-type=generic bandwidth=fullband
            ! rtpopuspay pt=97
            ! queue max-size-time=100000000 leaky=downstream
            ! webrtc.
            pulsesrc {monitor_arg}buffer-time=20000 latency-time=10000
            ! audioconvert ! audioresample ! audio/x-raw,channels=2,rate=48000 ! amix_both.
            pulsesrc buffer-time=20000 latency-time=10000
            ! audioconvert ! audioresample ! audio/x-raw,channels=2,rate=48000 ! amix_both.
        '''

    def _setup_app_audio_capture(self, app_id: str, app_binary: str = None) -> Optional[str]:
        """
        Setup audio capture for a specific application.
        Creates a null sink and loopback to capture the app's audio without 
        interrupting normal playback.
        
        Args:
            app_id: The sink-input ID (e.g., "108") or None to search by binary
            app_binary: The application binary name to search for sink-inputs
        
        Returns the monitor source name for the null sink, or None on failure.
        """
        try:
            # If no app_id, try to find sink-input by binary name
            if not app_id and app_binary:
                logger.info(f"Searching for sink-input by binary: {app_binary}")
                app_id = self._find_sink_input_by_binary(app_binary)
                if not app_id:
                    logger.error(f"No active sink-input found for binary: {app_binary}")
                    logger.info("The application may not be playing audio yet")
                    return None
                logger.info(f"Found sink-input {app_id} for binary {app_binary}")
            
            if not app_id:
                logger.error("No app_id and no binary specified")
                return None
            
            # Create a unique null sink for this capture session
            sink_name = f"streamlinux_capture_{app_id}"
            
            # First, check if sink already exists and remove it
            self._cleanup_app_audio_capture(sink_name)
            
            # Create null sink (audio goes nowhere, but we can monitor it)
            logger.info(f"Creating null sink: {sink_name}")
            result = subprocess.run(
                ['pactl', 'load-module', 'module-null-sink',
                 f'sink_name={sink_name}',
                 'sink_properties=device.description=StreamLinux_Capture'],
                capture_output=True, text=True, timeout=5
            )
            if result.returncode != 0:
                logger.error(f"Failed to create null sink: {result.stderr}")
                return None
            
            self._null_sink_module = result.stdout.strip()
            logger.info(f"Created null sink module: {self._null_sink_module}")
            
            # Get the current sink of the application BEFORE moving it
            app_sink = self._get_sink_input_sink(app_id)
            if not app_sink:
                logger.warning(f"Could not find current sink for app {app_id}, continuing anyway")
            else:
                # Save original sink so we can restore it later
                self._original_app_sink = app_sink
                logger.info(f"Saved original sink: {app_sink}")
            
            # Move the sink-input to our null sink (this isolates the app's audio)
            logger.info(f"Moving sink-input {app_id} to {sink_name}")
            result = subprocess.run(
                ['pactl', 'move-sink-input', app_id, sink_name],
                capture_output=True, text=True, timeout=5
            )
            if result.returncode != 0:
                logger.error(f"Failed to move sink-input: {result.stderr}")
                # Cleanup the null sink
                self._cleanup_app_audio_capture(sink_name)
                return None
            
            # Save the sink-input ID so we can restore it later
            self._moved_sink_input_id = app_id
            logger.info(f"Successfully moved app audio to isolated sink")

            # Create a loopback so user still hears the app during streaming
            if self._original_app_sink:
                loopback_result = subprocess.run(
                    ['pactl', 'load-module', 'module-loopback',
                     f'source={sink_name}.monitor',
                     f'sink={self._original_app_sink}',
                     'latency_msec=1'],
                    capture_output=True, text=True, timeout=5
                )
                if loopback_result.returncode == 0:
                    self._loopback_module = loopback_result.stdout.strip()
                    logger.info(f"Loopback created to {self._original_app_sink} so user still hears app")
                else:
                    logger.warning(f"Could not create audio loopback: {loopback_result.stderr}")

            # Return the monitor of our null sink (now contains ONLY this app's audio)
            return f"{sink_name}.monitor"
            
        except Exception as e:
            logger.error(f"Error setting up app audio capture: {e}")
            return None
    
    def _get_sink_input_sink(self, app_id: str) -> Optional[str]:
        """Get the sink name that a sink-input is connected to"""
        try:
            env = os.environ.copy()
            env['LC_ALL'] = 'C'
            result = subprocess.run(
                ['pactl', 'list', 'sink-inputs'],
                capture_output=True, text=True, timeout=5, env=env
            )
            if result.returncode != 0:
                return None
            
            current_id = None
            for line in result.stdout.splitlines():
                line = line.strip()
                if line.startswith('Sink Input #'):
                    current_id = line.split('#')[1].strip()
                elif current_id == app_id and line.startswith('Sink:'):
                    # Get sink index
                    sink_idx = line.split(':')[1].strip().split()[0]
                    # Now get the sink name
                    return self._get_sink_name_by_index(sink_idx)
            
            return None
        except Exception as e:
            logger.error(f"Error getting sink for app {app_id}: {e}")
            return None
    
    def _find_sink_input_by_binary(self, binary_name: str) -> Optional[str]:
        """Find a sink-input ID by the application's binary name"""
        try:
            env = os.environ.copy()
            env['LC_ALL'] = 'C'
            result = subprocess.run(
                ['pactl', 'list', 'sink-inputs'],
                capture_output=True, text=True, timeout=5, env=env
            )
            if result.returncode != 0:
                logger.error(f"pactl list sink-inputs failed: {result.stderr}")
                return None
            
            current_id = None
            current_binary = None
            
            for line in result.stdout.splitlines():
                line = line.strip()
                if line.startswith('Sink Input #'):
                    # Save previous match if we had one
                    current_id = line.split('#')[1].strip()
                    current_binary = None
                elif 'application.process.binary' in line:
                    # Extract binary: application.process.binary = "brave"
                    if '=' in line:
                        binary = line.split('=')[1].strip().strip('"')
                        if binary.lower() == binary_name.lower():
                            logger.info(f"Found matching sink-input #{current_id} for {binary_name}")
                            return current_id
                elif 'application.name' in line and current_id:
                    # Fallback: check application.name
                    if '=' in line:
                        app_name = line.split('=')[1].strip().strip('"')
                        if binary_name.lower() in app_name.lower():
                            logger.info(f"Found matching sink-input #{current_id} by app name {app_name}")
                            return current_id
            
            return None
        except Exception as e:
            logger.error(f"Error finding sink-input by binary {binary_name}: {e}")
            return None
    
    def _get_sink_name_by_index(self, sink_idx: str) -> Optional[str]:
        """Get sink name from its index"""
        try:
            result = subprocess.run(
                ['pactl', 'list', 'sinks', 'short'],
                capture_output=True, text=True, timeout=5
            )
            if result.returncode != 0:
                return None
            
            for line in result.stdout.splitlines():
                parts = line.split('\t')
                if len(parts) >= 2 and parts[0] == sink_idx:
                    return parts[1]
            
            return None
        except Exception as e:
            logger.error(f"Error getting sink name for index {sink_idx}: {e}")
            return None
    
    def _cleanup_app_audio_capture(self, sink_name: str = None):
        """Clean up the null sink and restore the application to its original sink"""
        try:
            # Unload loopback first (stops duplicate audio before restoring the sink)
            if hasattr(self, '_loopback_module') and self._loopback_module:
                subprocess.run(['pactl', 'unload-module', self._loopback_module],
                              capture_output=True, timeout=5)
                self._loopback_module = None

            # Restore the sink-input to its original sink if we moved it
            if hasattr(self, '_moved_sink_input_id') and self._moved_sink_input_id:
                if hasattr(self, '_original_app_sink') and self._original_app_sink:
                    logger.info(f"Restoring sink-input {self._moved_sink_input_id} to original sink: {self._original_app_sink}")
                    result = subprocess.run(
                        ['pactl', 'move-sink-input', self._moved_sink_input_id, self._original_app_sink],
                        capture_output=True, text=True, timeout=5
                    )
                    if result.returncode != 0:
                        logger.warning(f"Could not restore sink-input (app may have closed): {result.stderr}")
                else:
                    logger.debug("No original sink saved, skipping restore")
                    
                # Clear tracking variables
                self._moved_sink_input_id = None
                self._original_app_sink = None
            
            # Unload null sink module if exists
            if hasattr(self, '_null_sink_module') and self._null_sink_module:
                logger.info(f"Unloading null sink module: {self._null_sink_module}")
                subprocess.run(['pactl', 'unload-module', self._null_sink_module],
                              capture_output=True, timeout=5)
                self._null_sink_module = None
            
            # Also try to unload by sink name pattern (cleanup old sessions)
            if sink_name:
                result = subprocess.run(
                    ['pactl', 'list', 'modules', 'short'],
                    capture_output=True, text=True, timeout=5
                )
                if result.returncode == 0:
                    for line in result.stdout.splitlines():
                        if sink_name in line:
                            module_id = line.split('\t')[0]
                            logger.debug(f"Cleaning up orphaned module: {module_id}")
                            subprocess.run(['pactl', 'unload-module', module_id],
                                          capture_output=True, timeout=5)
                            
        except Exception as e:
            logger.warning(f"Error cleaning up audio capture: {e}")
    
    def _get_default_monitor(self) -> Optional[str]:
        """Get the monitor source for the default audio sink"""
        # Try multiple methods for different distros/setups
        
        # Method 1: pactl get-default-sink (newer pactl)
        try:
            result = subprocess.run(
                ['pactl', 'get-default-sink'],
                capture_output=True, text=True, timeout=2
            )
            if result.returncode == 0:
                default_sink = result.stdout.strip()
                if default_sink:
                    monitor = f"{default_sink}.monitor"
                    logger.info(f"Default audio monitor (method 1): {monitor}")
                    return monitor
        except Exception as e:
            logger.debug(f"Method 1 failed: {e}")
        
        # Method 2: Parse pactl info (older systems)
        try:
            result = subprocess.run(
                ['pactl', 'info'],
                capture_output=True, text=True, timeout=2
            )
            if result.returncode == 0:
                for line in result.stdout.splitlines():
                    if 'Default Sink:' in line:
                        default_sink = line.split(':', 1)[1].strip()
                        if default_sink:
                            monitor = f"{default_sink}.monitor"
                            logger.info(f"Default audio monitor (method 2): {monitor}")
                            return monitor
        except Exception as e:
            logger.debug(f"Method 2 failed: {e}")
        
        # Method 3: List sources and find a monitor
        try:
            result = subprocess.run(
                ['pactl', 'list', 'sources', 'short'],
                capture_output=True, text=True, timeout=2
            )
            if result.returncode == 0:
                for line in result.stdout.splitlines():
                    parts = line.split('\t')
                    if len(parts) >= 2:
                        source_name = parts[1]
                        if '.monitor' in source_name:
                            logger.info(f"Default audio monitor (method 3): {source_name}")
                            return source_name
        except Exception as e:
            logger.debug(f"Method 3 failed: {e}")
        
        # Method 4: PipeWire - try to get default through pw-cli
        try:
            result = subprocess.run(
                ['pw-cli', 'info', 'default.audio.sink'],
                capture_output=True, text=True, timeout=2
            )
            if result.returncode == 0:
                # PipeWire uses node names - just use pulsesrc without device
                logger.info("PipeWire detected - using default audio source")
                return None  # Will use default pulsesrc
        except Exception as e:
            logger.debug(f"PipeWire method failed: {e}")
        
        logger.warning("Could not find default audio monitor - audio may not work")
        return None
    
    def _build_audio_source_for_type(self, source_type: str) -> Optional[str]:
        """Helper to build audio source for a specific type"""
        if source_type == 'system':
            monitor = self._get_default_monitor()
            if monitor:
                return f'pulsesrc device="{monitor}"'
        elif source_type == 'microphone':
            return 'pulsesrc'
        return None
    
    def _check_pipewire_audio(self) -> bool:
        """Check if PipeWire audio is available"""
        try:
            result = subprocess.run(['pw-cli', 'info', '0'], 
                                    capture_output=True, text=True, timeout=2)
            return result.returncode == 0
        except:
            return False
    
    def _check_pulseaudio(self) -> bool:
        """Check if PulseAudio is available"""
        try:
            result = subprocess.run(['pactl', 'info'], 
                                    capture_output=True, text=True, timeout=2)
            return result.returncode == 0
        except:
            return False

    def _send_signaling(self, data: dict):
        """Send message to signaling server"""
        if self.signaling_ws:
            try:
                msg = json.dumps(data)
                self.signaling_ws.send(msg)
                logger.debug(f"Sent signaling message: {data.get('type')}")
            except Exception as e:
                logger.error(f"Failed to send signaling message: {e}")

    def _start_pipeline_for_peer(self, peer_id: str):
        """Create and start the GStreamer pipeline for a peer"""
        
        # Use lock to prevent race conditions
        with self._pipeline_lock:
            # Double-check we're not already streaming
            if self._active_peer_id and self._ice_connected:
                logger.info(f"Already streaming to {self._active_peer_id}, ignoring {peer_id}")
                return False
            
            self.peer_id = peer_id
            self._active_peer_id = peer_id
            self._ice_connected = False
            logger.info(f"Starting pipeline for peer: {peer_id}")
        
        try:
            # Stop existing pipeline if any
            if self.pipeline:
                logger.info("Stopping existing pipeline...")
                self.pipeline.set_state(Gst.State.NULL)
                self.pipeline.get_state(3 * Gst.SECOND)  # wait with timeout (BUG-11)
                self.pipeline = None
                self.webrtc = None
            
            # Cleanup any previous app audio capture before starting new one
            if hasattr(self, '_moved_sink_input_id') and self._moved_sink_input_id:
                logger.info("Cleaning up previous app audio capture...")
                self._cleanup_app_audio_capture()
                
            # Get display
            display = os.environ.get('DISPLAY', ':0')
            
            # Build capture source based on settings
            capture_src = self._build_capture_source(display)
            
            # Security: Validate STUN server to prevent injection (vuln-0011)
            try:
                validated_stun = validate_stun_server(self.config.stun_server)
            except ValueError as e:
                logger.error(f"Invalid STUN server: {e}")
                validated_stun = "stun://stun.l.google.com:19302"
            
            # Use VP8 by default - it's more reliable and works well with Android
            logger.info("Using VP8 encoder (reliable for WebRTC)")
            video_enc = self._build_video_encoder()
            
            # Build audio pipeline if enabled
            audio_pipeline = ""
            if self.config.audio and self.config.audio_source != 'none':
                if self.config.audio_source == 'both':
                    # audiomixer topology: needs two source branches → dedicated builder
                    audio_pipeline = self._build_both_audio_pipeline()
                    logger.info("Audio enabled: system + microphone mix via audiomixer")
                else:
                    audio_src = self._build_audio_source()
                    if audio_src:
                        # Professional audio preprocessing chain for optimal codec quality:
                        # 1. Convert to float32 for processing headroom
                        # 2. High-pass @ 25Hz (remove sub-bass rumble and DC offset)
                        # 3. 3-band EQ: tighten bass, neutral mids, smooth highs
                        # 4. Soft compression 2:1 @ -18dBFS (gentle dynamic control)
                        # 5. Brick-wall limiter @ -1dBFS (prevent clipping)
                        # 6. High-quality resample to 48kHz (optimal for Opus fullband)
                        audio_pipeline = f'''
                    {audio_src}
                    ! audioconvert
                    ! audio/x-raw,format=F32LE,channels=2,layout=interleaved
                    ! audiocheblimit mode=high-pass cutoff=25 poles=4 type=1
                    ! equalizer-3bands band0=-1.0 band1=0.0 band2=-0.5
                    ! audiodynamic mode=compressor characteristics=soft-knee ratio=2.0 threshold=0.125
                    ! audiodynamic mode=compressor characteristics=hard-knee ratio=20.0 threshold=0.89
                    ! audioresample quality=10
                    ! audio/x-raw,rate=48000,channels=2
                    ! queue max-size-buffers=2 leaky=downstream
                    ! opusenc bitrate={self.config.audio_bitrate * 1000} audio-type=generic bandwidth=fullband
                    ! rtpopuspay pt=97
                    ! queue max-size-time=100000000 leaky=downstream
                    ! webrtc.
                '''
                        logger.info(f"Audio enabled with professional preprocessing: {self.config.audio_source}")
                    else:
                        logger.warning("Audio source not available - continuing without audio")
            
            # Pipeline with webrtcbin defined first, then linked
            # Using leaky queues to prevent buffer overflows
            # Security: Using validated STUN server (vuln-0011)
            pipeline_str = f'''
                webrtcbin name=webrtc bundle-policy=max-bundle stun-server={validated_stun}
                {capture_src}
                ! videoconvert
                ! videoscale
                ! videorate
                ! video/x-raw,width={self.config.width},height={self.config.height},framerate={self.config.fps}/1
                ! queue max-size-buffers=2 leaky=downstream
                ! {video_enc}
                ! queue max-size-time=100000000 leaky=downstream
                ! webrtc.
                {audio_pipeline}
            '''
            
            logger.info("Creating pipeline...")
            logger.debug(f"Pipeline: {pipeline_str}")
            
            try:
                self.pipeline = Gst.parse_launch(pipeline_str)
            except GLib.Error as e:
                # If audio fails, try without audio
                if audio_pipeline and 'pulsesrc' in str(e):
                    logger.warning(f"Audio pipeline failed: {e}, trying without audio")
                    pipeline_str = f'''
                        webrtcbin name=webrtc bundle-policy=max-bundle stun-server={validated_stun}
                        {capture_src}
                        ! videoconvert
                        ! videoscale
                        ! videorate
                        ! video/x-raw,width={self.config.width},height={self.config.height},framerate={self.config.fps}/1
                        ! queue max-size-buffers=2 leaky=downstream
                        ! {video_enc}
                        ! queue max-size-time=100000000 leaky=downstream
                        ! webrtc.
                    '''
                    self.pipeline = Gst.parse_launch(pipeline_str)
                else:
                    raise
            
            # Get webrtcbin element
            self.webrtc = self.pipeline.get_by_name('webrtc')
            if not self.webrtc:
                raise RuntimeError("Failed to get webrtcbin element")
            
            # Connect webrtcbin signals
            self.webrtc.connect('on-negotiation-needed', self._on_negotiation_needed)
            self.webrtc.connect('on-ice-candidate', self._on_ice_candidate)
            self.webrtc.connect('notify::ice-connection-state', self._on_ice_connection_state)
            self.webrtc.connect('notify::ice-gathering-state', self._on_ice_gathering_state)

            # Create control DataChannel for receiving gyro / eco messages from Android
            if self.config.gyro_enabled:
                try:
                    channel = self.webrtc.emit(
                        'create-data-channel', 'control',
                        Gst.Structure.new_empty('application/webrtc-datachannel')
                    )
                    if channel:
                        channel.connect('on-message-string', self._on_data_channel_message)
                        logger.info("Control DataChannel created for gyro input")
                    else:
                        logger.warning("DataChannel creation returned None; gyro disabled")
                except Exception as e:
                    logger.warning(f"DataChannel creation failed: {e}")
            
            # Setup bus for messages
            bus = self.pipeline.get_bus()
            bus.add_signal_watch()
            bus.connect('message::error', self._on_bus_error)
            bus.connect('message::eos', self._on_bus_eos)
            bus.connect('message::state-changed', self._on_bus_state_changed)
            
            # Start pipeline
            ret = self.pipeline.set_state(Gst.State.PLAYING)
            if ret == Gst.StateChangeReturn.FAILURE:
                raise RuntimeError("Failed to set pipeline to PLAYING")
                
            logger.info(f"Pipeline started, state change returned: {ret}")
            
            self._set_state(StreamerState.STREAMING)
            # Notify signaling server that this host is now actively streaming
            self._send_signaling({'type': 'streaming_status', 'streaming': True})
            
            if self.on_client_connected:
                self.on_client_connected(peer_id)
                
            # Start stats timer
            self.stats_timer_id = GLib.timeout_add(1000, self._update_stats)
            
        except Exception as e:
            logger.error(f"Pipeline creation failed: {e}")
            import traceback
            traceback.print_exc()
            self._set_state(StreamerState.ERROR)
            if self.on_error:
                self.on_error(str(e))

    def _on_negotiation_needed(self, webrtc):
        """Called when negotiation is needed - create offer"""
        logger.info("Negotiation needed, creating offer...")
        promise = Gst.Promise.new_with_change_func(self._on_offer_created, None)
        self.webrtc.emit('create-offer', None, promise)

    def _on_offer_created(self, promise, user_data):
        """Offer created, set local description and send to peer"""
        logger.info("Offer created")
        
        reply = promise.get_reply()
        if not reply:
            logger.error("No reply from create-offer promise")
            return
            
        offer = reply.get_value('offer')
        if not offer:
            logger.error("No offer in reply")
            return
            
        # Set local description
        promise2 = Gst.Promise.new()
        self.webrtc.emit('set-local-description', offer, promise2)
        promise2.interrupt()
        
        # Get SDP text and send to peer
        sdp_text = offer.sdp.as_text()
        logger.info(f"Sending offer to peer {self.peer_id}")
        logger.debug(f"SDP Offer:\n{sdp_text[:500]}...")
        
        self._send_signaling({
            'type': 'offer',
            'to': self.peer_id,
            'sdp': sdp_text
        })

    def _on_ice_candidate(self, webrtc, mline_index, candidate):
        """ICE candidate gathered, send to peer"""
        logger.debug(f"ICE candidate gathered: mline={mline_index}")
        
        self._send_signaling({
            'type': 'ice-candidate',
            'to': self.peer_id,
            'candidate': candidate,
            'sdpMLineIndex': mline_index,
            'sdpMid': str(mline_index)
        })

    def _on_ice_connection_state(self, webrtc, pspec):
        """ICE connection state changed"""
        state = webrtc.get_property('ice-connection-state')
        state_name = GstWebRTC.WebRTCICEConnectionState(state).value_nick
        logger.info(f"ICE connection state: {state_name}")
        
        if state == GstWebRTC.WebRTCICEConnectionState.CONNECTED:
            self._ice_connected = True
            self._reconnect_attempts = 0  # reset back-off on success
            logger.info("✓ ICE Connected - Media should be flowing!")
        elif state == GstWebRTC.WebRTCICEConnectionState.COMPLETED:
            self._ice_connected = True
            self._reconnect_attempts = 0
            logger.info("✓ ICE Completed - Connection fully established!")
        elif state == GstWebRTC.WebRTCICEConnectionState.FAILED:
            logger.error("✗ ICE Connection Failed!")
            self._ice_connected = False
            # Try ICE restart immediately (don't clear active_peer_id yet)
            if not self._ice_restart_pending and self._active_peer_id and not self._stop_requested:
                self._ice_restart_pending = True
                logger.info("Scheduling immediate ICE restart …")
                GLib.timeout_add(500, self._try_ice_restart)
            else:
                # Restart already scheduled or no peer — give up on this peer
                self._active_peer_id = None
                if self.on_error:
                    GLib.idle_add(self.on_error, "ICE connection failed")
        elif state == GstWebRTC.WebRTCICEConnectionState.DISCONNECTED:
            logger.warning("ICE Disconnected - attempting restart in 3 s …")
            self._ice_connected = False
            # Give the network 3 seconds to recover; if it doesn't, trigger restart
            if not self._ice_restart_pending and self._active_peer_id and not self._stop_requested:
                self._ice_restart_pending = True
                GLib.timeout_add(3000, self._try_ice_restart)
        elif state == GstWebRTC.WebRTCICEConnectionState.CLOSED:
            logger.info("ICE Closed")
            self._ice_connected = False
            self._active_peer_id = None

    def _on_ice_gathering_state(self, webrtc, pspec):
        """ICE gathering state changed"""
        state = webrtc.get_property('ice-gathering-state')
        state_name = GstWebRTC.WebRTCICEGatheringState(state).value_nick
        logger.info(f"ICE gathering state: {state_name}")

    def _handle_answer(self, sdp_text: str):
        """Handle SDP answer from peer"""
        logger.info("Processing SDP answer...")
        
        if not self.webrtc:
            logger.error("No webrtc element!")
            return
            
        try:
            res, sdp_msg = GstSdp.SDPMessage.new_from_text(sdp_text)
            if res != GstSdp.SDPResult.OK:
                logger.error(f"Failed to parse SDP: {res}")
                return
                
            answer = GstWebRTC.WebRTCSessionDescription.new(
                GstWebRTC.WebRTCSDPType.ANSWER, sdp_msg
            )
            
            promise = Gst.Promise.new()
            self.webrtc.emit('set-remote-description', answer, promise)
            promise.interrupt()
            
            logger.info("Remote description set successfully")
            
        except Exception as e:
            logger.error(f"Error handling answer: {e}")
            import traceback
            traceback.print_exc()

    def _handle_ice_candidate(self, candidate: str, sdp_mid: str, sdp_mline_index: int):
        """Handle ICE candidate from peer"""
        if not self.webrtc:
            logger.error("No webrtc element for ICE candidate!")
            return
            
        try:
            # Handle None values
            if sdp_mline_index is None:
                sdp_mline_index = 0
            if sdp_mid is None:
                sdp_mid = "0"
                
            logger.debug(f"Adding ICE candidate: mline={sdp_mline_index}, mid={sdp_mid}")
            self.webrtc.emit('add-ice-candidate', sdp_mline_index, candidate)
            
        except Exception as e:
            logger.error(f"Error adding ICE candidate: {e}")

    def _on_data_channel_message(self, channel, message: str):
        """
        Handle incoming string message from the Android DataChannel.
        Gyro messages are forwarded to gyro_receiver for uinput virtual mouse movement.
        Eco messages are used to soft-cap the bitrate.
        """
        try:
            import json as _json
            data = _json.loads(message)
            msg_type = data.get('type', '')

            if msg_type == 'gyro':
                # Forward raw message to gyro receiver
                try:
                    from gyro_receiver import get_gyro_receiver
                    get_gyro_receiver().process_message(message)
                except Exception as e:
                    logger.debug(f"Gyro routing error: {e}")

            elif msg_type == 'eco':
                # Android requests a bitrate cap due to battery
                max_kbps = data.get('maxBitrateKbps', 0)
                if max_kbps > 0 and max_kbps < self.config.bitrate:
                    logger.info(f"Eco mode bitrate cap from Android: {max_kbps} kbps")
                    self.set_bitrate(max_kbps)

            elif msg_type in ('pause', 'resume', 'request_keyframe', 'set_quality', 'set_bitrate',
                               'audio_enable', 'audio_disable'):
                # Relay to existing handlers
                if msg_type == 'request_keyframe':
                    self.request_keyframe()
                elif msg_type == 'set_bitrate':
                    kbps = data.get('payload', {}).get('bitrate', 0)
                    if kbps > 0:
                        self.set_bitrate(kbps)
                elif msg_type == 'set_quality':
                    preset = data.get('payload', {}).get('preset', 'medium')
                    self.set_quality(preset)
                elif msg_type == 'audio_enable':
                    self.config.audio = True
                elif msg_type == 'audio_disable':
                    self.config.audio = False

        except Exception as e:
            logger.debug(f"DataChannel message parse error: {e}")

    def _on_bus_error(self, bus, message):
        """Handle GStreamer bus error.

        On the first pipeline error we automatically retry using the safe VP8
        software encoder so the user sees a stream instead of a cryptic toast.
        If the retry also fails (or there is no active peer), we surface the
        error normally.
        """
        err, debug = message.parse_error()
        logger.error(f"Pipeline error: {err.message}")
        logger.error(f"Debug info: {debug}")

        # First error with an active peer → try falling back to VP8 once
        if not self._pipeline_error_retry and self._active_peer_id and not self._stop_requested:
            logger.warning("Pipeline error on first attempt — retrying with VP8 software encoder")
            self._pipeline_error_retry = True
            # Force VP8 for this peer regardless of config/pref
            self._peer_codec_pref = 'vp8'
            peer_id = self._active_peer_id
            # Tear down the failing pipeline
            self._active_peer_id = None
            self._ice_connected = False
            if self.pipeline:
                self.pipeline.set_state(Gst.State.NULL)
                self.pipeline.get_state(3 * Gst.SECOND)
                self.pipeline = None
                self.webrtc = None
            # Restart with VP8
            GLib.idle_add(self._start_pipeline_for_peer, peer_id)
            return

        self._set_state(StreamerState.ERROR)
        if self.on_error:
            GLib.idle_add(self.on_error, err.message)

    def _on_bus_eos(self, bus, message):
        """Handle end of stream — restart pipeline so viewer doesn't see a frozen frame"""
        logger.warning("Pipeline received EOS (capture source ended)")
        self._set_state(StreamerState.ERROR)
        if self.on_error:
            GLib.idle_add(self.on_error, "Capture source ended unexpectedly (EOS)")
        # Release app audio capture resources before tearing down pipeline
        self._cleanup_app_audio_capture()
        # Tear down the pipeline; the GUI can restart streaming if desired
        if self.pipeline:
            self.pipeline.set_state(Gst.State.NULL)
            self.pipeline.get_state(3 * Gst.SECOND)
            self.pipeline = None
            self.webrtc = None
        self._active_peer_id = None
        self._ice_connected = False

    def _on_bus_state_changed(self, bus, message):
        """Handle state change"""
        if message.src == self.pipeline:
            old, new, pending = message.parse_state_changed()
            logger.debug(f"Pipeline state: {old.value_nick} -> {new.value_nick}")

    def _update_stats(self) -> bool:
        """Update and report statistics, with dynamic bitrate adaptation"""
        if not self.pipeline or self.state != StreamerState.STREAMING:
            return False

        # Determine the codec name for display — must reflect actual encoder used,
        # not just the config flag (viewer may have requested VP8 override, BUG-6)
        viewer_wants_vp8 = (self._peer_codec_pref == 'vp8')
        if self.config.prefer_h265 and not viewer_wants_vp8:
            codec_name = 'H.265 (VAAPI)' if self.config.hw_encoding and self._has_element('vaapih265enc') \
                         else 'H.265 (x265)' if self._has_element('x265enc') else 'VP8'
        else:
            codec_name = 'VP8'

        try:
            stats = {
                'connected_clients': 1 if self._active_peer_id and self._ice_connected else 0,
                'bitrate': 0,
                'fps': 0,
                'resolution': f"{self.config.width}x{self.config.height}",
                'audio_enabled': self.config.audio and self.config.audio_source != 'none',
                'encoding': codec_name,
                'latency_ms': 0,
                'bytes_sent': 0,
                'packets_sent': 0
            }
            
            # Try to get real stats from webrtcbin
            if self.webrtc:
                try:
                    promise = Gst.Promise.new()
                    self.webrtc.emit('get-stats', None, promise)
                    promise.wait()
                    
                    reply = promise.get_reply()
                    if reply:
                        # Parse WebRTC stats
                        stats.update(self._parse_webrtc_stats(reply))
                except Exception as e:
                    logger.debug(f"Could not get WebRTC stats: {e}")
            
            # Get video encoder stats for bitrate/fps
            if self.pipeline:
                try:
                    # Look for vp8enc element
                    enc = self.pipeline.get_by_name('webrtc')
                    if enc:
                        # Get position and duration for elapsed time
                        ret, position = self.pipeline.query_position(Gst.Format.TIME)
                        if ret and position > 0:
                            stats['stream_time'] = position // Gst.SECOND
                except Exception as e:
                    logger.debug(f"Could not get encoder stats: {e}")
            
            # Use configured values as fallback
            if stats['bitrate'] == 0:
                stats['bitrate'] = self.config.bitrate
            if stats['fps'] == 0:
                stats['fps'] = self.config.fps

            # ── Dynamic bitrate adaptation ─────────────────────────────────
            # Adjust bitrate based on measured RTT:
            #   RTT < 20 ms  → allow up to configured max
            #   RTT 20-50 ms → reduce to 70%
            #   RTT > 50 ms  → reduce to 50%
            if self.config.smart_encoding:
                rtt = stats.get('latency_ms', 0)
                cur = self.config.bitrate
                if rtt > 50 and cur > 500:
                    self.set_bitrate(max(500, int(cur * 0.5)))
                elif rtt > 20 and cur > 800:
                    self.set_bitrate(max(800, int(cur * 0.7)))
                # Track bytes for static-scene detection
                cur_bytes = stats.get('bytes_sent', 0)
                prev_bytes = getattr(self, '_prev_bytes_for_scene', 0)
                if prev_bytes > 0:
                    delta = cur_bytes - prev_bytes
                    # If very few bytes sent in last second, scene is static → drop bitrate
                    if delta < 5000 and cur > 200:
                        self.set_bitrate(max(200, int(cur * 0.3)))
                        logger.debug("Static scene detected – reduced bitrate to save GPU/CPU")
                self._prev_bytes_for_scene = cur_bytes

            if self.on_stats_update:
                self.on_stats_update(stats)
                
        except Exception as e:
            logger.error(f"Stats update error: {e}")
            
        return True  # Continue timer
    
    def _parse_webrtc_stats(self, stats_struct) -> dict:
        """Parse WebRTC statistics from GstStructure"""
        result = {}
        
        try:
            n_fields = stats_struct.n_fields()
            total_bytes_sent = 0
            total_packets_sent = 0
            
            for i in range(n_fields):
                field_name = stats_struct.nth_field_name(i)
                value = stats_struct.get_value(field_name)
                
                # Each stat is a GstStructure with type and values
                if hasattr(value, 'get_string'):
                    stat_type = value.get_string('type')
                    
                    if stat_type in ['outbound-rtp', 'remote-inbound-rtp']:
                        # Get bytes sent
                        bytes_sent = value.get_uint64('bytes-sent')
                        if bytes_sent:
                            total_bytes_sent += bytes_sent[1] if isinstance(bytes_sent, tuple) else bytes_sent
                            
                        # Get packets sent
                        packets_sent = value.get_uint64('packets-sent')
                        if packets_sent:
                            total_packets_sent += packets_sent[1] if isinstance(packets_sent, tuple) else packets_sent
                            
                        # Get bitrate from remote stats (more accurate)
                        if stat_type == 'remote-inbound-rtp':
                            rtt = value.get_double('round-trip-time')
                            if rtt:
                                result['latency_ms'] = int((rtt[1] if isinstance(rtt, tuple) else rtt) * 1000)
                    
                    elif stat_type == 'candidate-pair' and value.get_string('state') == 'succeeded':
                        # Get current bitrate from active candidate pair
                        current_rtt = value.get_double('current-round-trip-time')
                        if current_rtt:
                            result['latency_ms'] = int((current_rtt[1] if isinstance(current_rtt, tuple) else current_rtt) * 1000)
            
            result['bytes_sent'] = total_bytes_sent
            result['packets_sent'] = total_packets_sent
            
            # Calculate approximate bitrate from bytes sent
            if total_bytes_sent > 0 and hasattr(self, '_last_bytes_sent'):
                bytes_diff = total_bytes_sent - self._last_bytes_sent
                result['bitrate'] = int((bytes_diff * 8) / 1000)  # kbps
            self._last_bytes_sent = total_bytes_sent
            
        except Exception as e:
            logger.debug(f"Error parsing WebRTC stats: {e}")
            
        return result

    def set_bitrate(self, bitrate_kbps: int):
        """Dynamically change the video bitrate for VP8, x265, or VAAPI H.265"""
        self.config.bitrate = bitrate_kbps
        if self.pipeline:
            try:
                enc = None
                enc_factory = None
                iterator = self.pipeline.iterate_elements()
                while True:
                    result, element = iterator.next()
                    if result == Gst.IteratorResult.DONE:
                        break
                    if result == Gst.IteratorResult.OK:
                        factory_name = element.get_factory().get_name()
                        if factory_name in ('vp8enc', 'x265enc', 'vaapih265enc', 'vaapih264enc'):
                            enc = element
                            enc_factory = factory_name
                            break

                if enc and enc_factory == 'vp8enc':
                    enc.set_property('target-bitrate', bitrate_kbps * 1000)
                    logger.info(f"VP8 bitrate updated to {bitrate_kbps} kbps")
                    return True
                elif enc and enc_factory == 'x265enc':
                    enc.set_property('bitrate', bitrate_kbps)
                    logger.info(f"x265 bitrate updated to {bitrate_kbps} kbps")
                    return True
                elif enc and enc_factory in ('vaapih265enc', 'vaapih264enc'):
                    enc.set_property('bitrate', bitrate_kbps)
                    logger.info(f"VAAPI H.265 bitrate updated to {bitrate_kbps} kbps")
                    return True
                else:
                    logger.warning("No known video encoder found for bitrate update")
            except Exception as e:
                logger.error(f"Failed to update bitrate: {e}")
        return False
    
    def set_quality(self, preset: str):
        """Set quality preset: low, medium, high, ultra"""
        presets = {
            'low': {'width': 854, 'height': 480, 'fps': 30, 'bitrate': 1500},
            'medium': {'width': 1280, 'height': 720, 'fps': 30, 'bitrate': 3000},
            'high': {'width': 1920, 'height': 1080, 'fps': 30, 'bitrate': 6000},
            'ultra': {'width': 1920, 'height': 1080, 'fps': 60, 'bitrate': 12000},
        }
        
        if preset not in presets:
            logger.warning(f"Unknown quality preset: {preset}")
            return False
        
        settings = presets[preset]
        self.config.width = settings['width']
        self.config.height = settings['height']
        self.config.fps = settings['fps']
        self.config.bitrate = settings['bitrate']
        
        # Update bitrate immediately if streaming
        if self.pipeline and self.state == StreamerState.STREAMING:
            self.set_bitrate(settings['bitrate'])
            logger.info(f"Quality preset set to {preset}: {settings}")
        
        return True
    
    def request_keyframe(self):
        """Request a keyframe from the video encoder"""
        if self.pipeline:
            try:
                # Send force-keyunit event
                event = Gst.Event.new_custom(
                    Gst.EventType.CUSTOM_UPSTREAM,
                    Gst.Structure.new_from_string("GstForceKeyUnit")
                )
                self.pipeline.send_event(event)
                logger.info("Keyframe requested")
                return True
            except Exception as e:
                logger.error(f"Failed to request keyframe: {e}")
        return False
    
    def set_audio_enabled(self, enabled: bool):
        """Enable or disable audio streaming"""
        self.config.audio = enabled
        # Do NOT overwrite audio_source here — the user may have configured
        # 'microphone', 'both', or 'application'. Just use 'none' as disabled marker.
        if not enabled:
            self._audio_source_before_disable = self.config.audio_source
            self.config.audio_source = 'none'
        else:
            # Restore the previously configured source (defaults to 'system')
            self.config.audio_source = getattr(self, '_audio_source_before_disable', 'system')
        logger.info(f"Audio {'enabled' if enabled else 'disabled'} (source={self.config.audio_source})")
        return True

