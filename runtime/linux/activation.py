"""Take ownership of the exact named descriptors supplied by systemd."""

import os
import socket


def listeners(expected):
    if (os.environ.pop("LISTEN_PID", "") != str(os.getpid())
            or os.environ.pop("LISTEN_FDS", "") != str(len(expected))):
        raise OSError("invalid systemd activation")
    names = os.environ.pop("LISTEN_FDNAMES", "").split(":")
    if len(set(names)) != len(names) or set(names) != set(expected):
        raise OSError("unexpected activated sockets")
    result = {}
    try:
        for fd, name in enumerate(names, 3):
            os.set_inheritable(fd, False)
            channel = socket.socket(fileno=fd)
            result[name] = channel
            address = expected[name]
            family = socket.AF_INET if isinstance(address, tuple) else socket.AF_UNIX
            if (channel.family != family or channel.type != socket.SOCK_STREAM
                    or (family == socket.AF_INET and
                        channel.getsockopt(socket.SOL_SOCKET, socket.SO_PROTOCOL) != socket.IPPROTO_TCP)
                    or not channel.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)
                    or channel.getsockname() != (address if family == socket.AF_INET else str(address))):
                raise OSError("invalid activated listener")
        return result
    except BaseException:
        for channel in result.values():
            channel.close()
        raise
