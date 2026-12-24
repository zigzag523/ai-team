#!/usr/bin/env python3
"""Offline network guard for the NIGHT QA harness.

Installed as ``sitecustomize.py`` in a private directory that is placed first on
``PYTHONPATH`` for every child process.  It blocks DNS resolution and TCP
connections to anything that is not loopback, so a "offline" run cannot quietly
fall back to a provider, GitHub or any other network endpoint.

The guard deliberately allows loopback (tests that use a local fixture server)
and refuses everything else, including literal public IPs and host names.
"""

from __future__ import annotations

import ipaddress
import socket
from typing import Any

ALLOWED_HOSTS = {
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
    "broadcasthost",
}


class NetworkAccessDenied(RuntimeError):
    """Raised when a process tries to leave the machine in offline mode."""


def _is_allowed_host(host: Any) -> bool:
    if not isinstance(host, str) or not host:
        return False
    value = host.strip().strip("[]").lower()
    if value in ALLOWED_HOSTS:
        return True
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_unspecified


def _check_target(target: Any) -> None:
    if isinstance(target, str):
        host: Any = target
    elif isinstance(target, tuple) and target:
        host = target[0]
    else:
        return
    if not _is_allowed_host(host):
        raise NetworkAccessDenied(
            f"offline mode: blocked network access to {host!r} "
            "(only loopback is allowed)"
        )


_original_connect = socket.socket.connect
_original_connect_ex = socket.socket.connect_ex
_original_sendto = socket.socket.sendto
_original_create_connection = socket.create_connection
_original_getaddrinfo = socket.getaddrinfo
_original_gethostbyname = socket.gethostbyname
_original_gethostbyname_ex = socket.gethostbyname_ex
_original_gethostbyaddr = socket.gethostbyaddr


def _connect(self, address):  # noqa: ANN001 - socket API
    _check_target(address)
    return _original_connect(self, address)


def _connect_ex(self, address):  # noqa: ANN001
    _check_target(address)
    return _original_connect_ex(self, address)


def _create_connection(address, *args, **kwargs):  # noqa: ANN002
    _check_target(address)
    return _original_create_connection(address, *args, **kwargs)


def _sendto(self, data, *args):  # noqa: ANN001 - socket API
    # sendto(data, address) or sendto(data, flags, address)
    if len(args) >= 1 and isinstance(args[-1], tuple):
        _check_target(args[-1])
    return _original_sendto(self, data, *args)


def _getaddrinfo(host, port, *args, **kwargs):  # noqa: ANN001
    _check_target(host)
    return _original_getaddrinfo(host, port, *args, **kwargs)


def _gethostbyname(host):  # noqa: ANN001
    _check_target(host)
    return _original_gethostbyname(host)


def _gethostbyname_ex(host):  # noqa: ANN001
    _check_target(host)
    return _original_gethostbyname_ex(host)


def _gethostbyaddr(host):  # noqa: ANN001
    _check_target(host)
    return _original_gethostbyaddr(host)


def install() -> None:
    socket.socket.connect = _connect  # type: ignore[assignment]
    socket.socket.connect_ex = _connect_ex  # type: ignore[assignment]
    socket.socket.sendto = _sendto  # type: ignore[assignment]
    socket.create_connection = _create_connection  # type: ignore[assignment]
    socket.getaddrinfo = _getaddrinfo  # type: ignore[assignment]
    socket.gethostbyname = _gethostbyname  # type: ignore[assignment]
    socket.gethostbyname_ex = _gethostbyname_ex  # type: ignore[assignment]
    socket.gethostbyaddr = _gethostbyaddr  # type: ignore[assignment]


install()