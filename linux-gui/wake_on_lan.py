#!/usr/bin/env python3
"""
Wake-on-LAN (WoL) Module
Sends a Magic Packet to wake up a suspended/off PC on the local network.

Used together with mDNS: when the Android client discovers that the host is
not responding, it can trigger WoL from here (or from the signaling server).

The magic packet is a broadcast UDP datagram containing:
  6 × 0xFF followed by 16 repetitions of the target MAC address.
"""

import re
import socket
import struct
import logging
from typing import Optional

logger = logging.getLogger('WakeOnLAN')


# ─────────────────────────────────────────────────────────────────────────────
# WoL packet helpers
# ─────────────────────────────────────────────────────────────────────────────

def _normalize_mac(mac: str) -> bytes:
    """
    Normalize a MAC address string to 6 raw bytes.
    Accepts: "AA:BB:CC:DD:EE:FF", "AA-BB-CC-DD-EE-FF", "AABBCCDDEEFF"
    """
    mac_clean = re.sub(r'[:\-\.]', '', mac).upper()
    if len(mac_clean) != 12 or not re.fullmatch(r'[0-9A-F]{12}', mac_clean):
        raise ValueError(f"Invalid MAC address: '{mac}'")
    return bytes.fromhex(mac_clean)


def build_magic_packet(mac: str) -> bytes:
    """Build a Wake-on-LAN magic packet for the given MAC address."""
    mac_bytes = _normalize_mac(mac)
    return b'\xFF' * 6 + mac_bytes * 16


def send_magic_packet(
    mac: str,
    broadcast: str = '255.255.255.255',
    port: int = 9,
    interface_ip: Optional[str] = None
) -> bool:
    """
    Send a WoL magic packet.

    Args:
        mac:          Target MAC address.
        broadcast:    Broadcast or directed-broadcast address. For LAN you can
                      use the subnet broadcast (e.g. 192.168.1.255) which is
                      more reliable than 255.255.255.255 through routers.
        port:         UDP destination port (9 = discard, 0 or 7 also common).
        interface_ip: Bind to this local IP to select the correct interface.

    Returns True if the packet was sent without error (does not confirm wake).
    """
    try:
        packet = build_magic_packet(mac)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            if interface_ip:
                sock.bind((interface_ip, 0))
            sock.sendto(packet, (broadcast, port))
        logger.info(f"WoL magic packet sent → MAC={mac} via {broadcast}:{port}")
        return True
    except OSError as e:
        logger.error(f"Failed to send WoL packet: {e}")
        return False


def send_magic_packet_repeated(
    mac: str,
    broadcast: str = '255.255.255.255',
    port: int = 9,
    times: int = 3,
    interface_ip: Optional[str] = None
) -> bool:
    """
    Send the magic packet `times` times for higher reliability.
    Some NICs need multiple packets if the first arrives during power-on.
    """
    success = False
    for _ in range(times):
        if send_magic_packet(mac, broadcast, port, interface_ip):
            success = True
    return success


# ─────────────────────────────────────────────────────────────────────────────
# Subnet broadcast calculation
# ─────────────────────────────────────────────────────────────────────────────

def get_subnet_broadcast(ip: str, netmask: str = '255.255.255.0') -> str:
    """
    Calculate the directed broadcast for an IP/netmask pair.
    More reliable than 255.255.255.255 on some networks.

    Example:
        get_subnet_broadcast('192.168.1.50') → '192.168.1.255'
    """
    ip_parts   = [int(x) for x in ip.split('.')]
    mask_parts = [int(x) for x in netmask.split('.')]
    bcast = [
        (ip_parts[i] | (~mask_parts[i] & 0xFF))
        for i in range(4)
    ]
    return '.'.join(str(x) for x in bcast)


def get_local_ip() -> Optional[str]:
    """Get the primary local LAN IP address (quick UDP trick)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(('8.8.8.8', 80))
            return s.getsockname()[0]
    except OSError:
        return None


# ─────────────────────────────────────────────────────────────────────────────
# WoL Config persistence
# ─────────────────────────────────────────────────────────────────────────────

import json
from pathlib import Path

_WOL_CONFIG_FILE = Path.home() / '.config' / 'streamlinux' / 'wol.json'


def load_wol_config() -> dict:
    """Load saved WoL targets (MAC + broadcast)."""
    try:
        if _WOL_CONFIG_FILE.exists():
            with open(_WOL_CONFIG_FILE, 'r') as f:
                return json.load(f)
    except Exception:
        pass
    return {}


def save_wol_config(config: dict):
    """Persist WoL configuration atomically."""
    try:
        _WOL_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        import os
        tmp_path = _WOL_CONFIG_FILE.with_suffix('.tmp')
        with open(tmp_path, 'w') as f:
            json.dump(config, f, indent=2)
        os.chmod(tmp_path, 0o600)
        tmp_path.replace(_WOL_CONFIG_FILE)
    except Exception as e:
        logger.warning(f"Could not save WoL config: {e}")


def wake_host(hostname: str) -> bool:
    """
    Wake a host by its hostname using saved WoL configuration.
    Returns True if packet was sent, False if no config found.
    """
    config = load_wol_config()
    entry = config.get(hostname)
    if not entry:
        logger.warning(f"No WoL config for host '{hostname}'")
        return False

    mac       = entry.get('mac', '')
    broadcast = entry.get('broadcast', '255.255.255.255')
    port      = int(entry.get('port', 9))

    if not mac:
        logger.warning(f"No MAC address configured for host '{hostname}'")
        return False

    return send_magic_packet_repeated(mac, broadcast, port)


def register_host_mac(hostname: str, mac: str, broadcast: str = ''):
    """
    Save a host's MAC address for future WoL use.
    broadcast: if empty, uses the local subnet broadcast.
    """
    if not broadcast:
        local_ip = get_local_ip()
        broadcast = get_subnet_broadcast(local_ip) if local_ip else '255.255.255.255'

    config = load_wol_config()
    config[hostname] = {'mac': mac, 'broadcast': broadcast, 'port': 9}
    save_wol_config(config)
    logger.info(f"Registered WoL: {hostname} → MAC={mac}, broadcast={broadcast}")


# ─────────────────────────────────────────────────────────────────────────────
# Signaling server endpoint handler (called from hub.go via HTTP if needed)
# Alternatively: the Android client can call a /wol REST endpoint
# ─────────────────────────────────────────────────────────────────────────────

def handle_wol_request_json(body: str) -> dict:
    """
    Process a WoL request from JSON (e.g. from REST endpoint or data channel).

    Expected JSON: {"action": "wake", "mac": "AA:BB:CC:DD:EE:FF",
                    "broadcast": "192.168.1.255"}
    """
    try:
        data      = json.loads(body)
        action    = data.get('action', '')
        mac       = data.get('mac', '')
        hostname  = data.get('hostname', '')
        broadcast = data.get('broadcast', '255.255.255.255')

        if action == 'wake':
            if mac:
                ok = send_magic_packet_repeated(mac, broadcast)
            elif hostname:
                ok = wake_host(hostname)
            else:
                return {'success': False, 'error': 'No MAC or hostname provided'}
            return {'success': ok}

        elif action == 'register':
            if not mac or not hostname:
                return {'success': False, 'error': 'mac and hostname required'}
            register_host_mac(hostname, mac, broadcast)
            return {'success': True}

        elif action == 'list':
            return {'success': True, 'hosts': load_wol_config()}

        else:
            return {'success': False, 'error': f'Unknown action: {action}'}

    except Exception as e:
        return {'success': False, 'error': str(e)}
