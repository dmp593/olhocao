"""Fail closed for outbound networking in the isolated demo and E2E server."""

import socket


def _blocked_connection(*args, **kwargs):
    raise OSError("Outbound connections are disabled in the isolated test server.")


_original_getaddrinfo = socket.getaddrinfo


def _local_addresses_only(host, *args, **kwargs):
    if host not in (None, "localhost", "127.0.0.1", "::1"):
        raise socket.gaierror("DNS is disabled in the isolated test server.")
    return _original_getaddrinfo(host, *args, **kwargs)


socket.socket.connect = _blocked_connection
socket.socket.connect_ex = _blocked_connection
socket.socket.sendto = _blocked_connection
socket.create_connection = _blocked_connection
socket.getaddrinfo = _local_addresses_only
