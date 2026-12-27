"""Friendly LAN name for the server: http://attendance.local:<port>

Announces `<MDNS_NAME>.local` over multicast DNS (Bonjour / zeroconf) pointing at this PC's private LAN
addresses, so employees never need the IP address. Nothing leaves the local network; the name follows
the PC even when the router re-assigns its IP. Windows 10/11, macOS, iOS, Linux and current Android /
Chrome resolve `.local` names natively.
"""
from __future__ import annotations

import ipaddress
import logging
import socket
import threading
from datetime import datetime

from ..config import settings

log = logging.getLogger("lapt.mdns")

_state = {"zc": None, "info": None, "ips": [], "started": None, "error": "", "lock": threading.Lock()}


def lan_ips() -> list[str]:
    """Private IPv4 addresses of this machine (excluding loopback / link-local), most useful first."""
    found: list[str] = []
    try:
        for fam, _, _, _, addr in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = addr[0]
            if ip not in found:
                found.append(ip)
    except OSError:
        pass
    # The address used to reach the LAN gateway, discovered without sending anything
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        if ip not in found:
            found.insert(0, ip)
    except OSError:
        pass
    out = []
    for ip in found:
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if a.is_private and not a.is_loopback and not a.is_link_local:
            out.append(ip)
    return out


def _build_info(ips: list[str]):
    from zeroconf import ServiceInfo
    name = settings.MDNS_NAME
    return ServiceInfo(
        "_http._tcp.local.", f"{settings.APP_NAME}._http._tcp.local.",
        addresses=[socket.inet_aton(ip) for ip in ips], port=settings.PORT,
        properties={"path": "/"}, server=f"{name}.local.",
    )


def start() -> None:
    """Begin announcing the name. Safe to call when zeroconf is missing or the network is down."""
    if not settings.ENABLE_MDNS:
        return
    with _state["lock"]:
        if _state["zc"] is not None:
            return
        try:
            from zeroconf import IPVersion, Zeroconf
        except ImportError:
            _state["error"] = "the 'zeroconf' package is not installed (run.bat installs it; restart the app)"
            log.warning("mDNS disabled: %s", _state["error"])
            return
        ips = lan_ips()
        if not ips:
            _state["error"] = "no LAN address found yet"
            log.warning("mDNS not started: %s", _state["error"])
            return
        try:
            zc = Zeroconf(ip_version=IPVersion.V4Only)
            info = _build_info(ips)
            zc.register_service(info, allow_name_change=True)
            _state.update(zc=zc, info=info, ips=ips, started=datetime.utcnow(), error="")
            log.info("mDNS: announcing %s.local -> %s on port %s", settings.MDNS_NAME, ips, settings.PORT)
        except Exception as ex:  # never let a network hiccup stop the app
            _state["error"] = str(ex)
            log.warning("mDNS failed to start: %s", ex)


def refresh() -> None:
    """Re-announce when this PC's LAN address changed (router reset, new DHCP lease)."""
    if not settings.ENABLE_MDNS:
        return
    with _state["lock"]:
        zc, info = _state["zc"], _state["info"]
    if zc is None:
        start()
        return
    ips = lan_ips()
    if ips and ips != _state["ips"]:
        try:
            zc.unregister_service(info)
            new_info = _build_info(ips)
            zc.register_service(new_info, allow_name_change=True)
            with _state["lock"]:
                _state.update(info=new_info, ips=ips, error="")
            log.info("mDNS: address changed, now %s.local -> %s", settings.MDNS_NAME, ips)
        except Exception as ex:
            _state["error"] = str(ex)
            log.warning("mDNS refresh failed: %s", ex)


def stop() -> None:
    with _state["lock"]:
        zc, info = _state["zc"], _state["info"]
        _state.update(zc=None, info=None)
    if zc is not None:
        try:
            if info is not None:
                zc.unregister_service(info)
            zc.close()
        except Exception:
            pass


def status() -> dict:
    """For the admin Settings page."""
    return {
        "enabled": settings.ENABLE_MDNS, "name": f"{settings.MDNS_NAME}.local", "port": settings.PORT,
        "active": _state["zc"] is not None, "ips": _state["ips"] or lan_ips(), "error": _state["error"],
        "url": f"http://{settings.MDNS_NAME}.local:{settings.PORT}",
    }
