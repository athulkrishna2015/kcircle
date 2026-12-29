"""Cross-platform user identity and POSIX Unix-domain relaunch relay."""

import atexit
import getpass
import os
import queue
import re
import socket
import sys
import threading

from . import config

_RELAUNCH_REQUESTS = queue.SimpleQueue()


def _user_id() -> str:
    """Stable per-user token safe for IPC names on Linux, macOS, and Windows."""
    if hasattr(os, "getuid"):
        return str(os.getuid())
    raw = getpass.getuser() or "user"
    return re.sub(r"[^A-Za-z0-9._-]", "_", raw)


_HAVE_UNIX_RELAY = (
    sys.platform != "win32"
    and hasattr(socket, "AF_UNIX")
    and hasattr(os, "getuid")
)

# No /tmp fallback: with XDG_RUNTIME_DIR unset the predictable path in a
# world-writable sticky directory could be pre-planted by another user, and
# the launcher would happily hand its "new search" to their listener. The
# QLocalServer IPC path still works without the relay (and handles Windows
# and macOS natively), so disable the Unix relay when unavailable.
_RELAY_SOCKET = (
    os.path.join(os.environ["XDG_RUNTIME_DIR"], f"kcircle-{_user_id()}.sock")
    if _HAVE_UNIX_RELAY and os.environ.get("XDG_RUNTIME_DIR")
    else None
)

# Only the process that bound the relay socket may remove it. The atexit
# handler is registered at import time, so without this guard a second
# instance that merely hands off to the resident one (or a short-lived
# import, e.g. the test suite) deletes the live instance's socket file on
# exit and silently breaks the fast launcher path until the next restart.
_RELAY_OWNED = False
_RELAY_IDENTITY = None  # (st_dev, st_ino) of the file we bound
_RELAY_SERVER = None


def _relay_ping(path) -> bool:
    """True when something is accepting connections on the relay socket."""
    if not _HAVE_UNIX_RELAY:
        return False
    probe = None
    try:
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(0.2)
        probe.connect(path)
        return True
    except OSError:
        return False
    finally:
        if probe is not None:
            try:
                probe.close()
            except OSError:
                pass


def _start_relay_socket() -> None:
    """Accept fast relaunch requests without importing Qt in the client.

    Bind synchronously on the main thread so os.umask() never races with
    concurrent file creation and _RELAY_OWNED/_RELAY_IDENTITY are settled
    before this function returns.
    """
    global _RELAY_OWNED, _RELAY_IDENTITY, _RELAY_SERVER
    if not _HAVE_UNIX_RELAY or _RELAY_SOCKET is None:
        if config.logg:
            config.logg.debug("relay disabled on this platform/session")
        return
    if _relay_ping(_RELAY_SOCKET):
        if config.logg:
            config.logg.warning("relay socket already served; leaving it in place")
        return
    try:
        os.unlink(_RELAY_SOCKET)
    except FileNotFoundError:
        pass
    except OSError:
        return

    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        # Tighten umask around bind so the socket is never briefly
        # world-connectable between bind() and chmod().
        old_umask = os.umask(0o077)
        try:
            server.bind(_RELAY_SOCKET)
        finally:
            os.umask(old_umask)
        os.chmod(_RELAY_SOCKET, 0o600)
        server.listen(8)
        st = os.stat(_RELAY_SOCKET)
        _RELAY_IDENTITY = (st.st_dev, st.st_ino)
        _RELAY_OWNED = True
        _RELAY_SERVER = server
    except OSError as exc:
        try:
            server.close()
        except OSError:
            pass
        if config.logg:
            config.logg.debug("relay socket unavailable: %s", exc)
        return

    def serve():
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            try:
                conn.settimeout(0.35)
                token = conn.recv(64)
            except OSError:
                token = b""
            finally:
                try:
                    conn.close()
                except OSError:
                    pass
            # Token check: pings and stray connections must not trigger a
            # capture; only the launcher's "new-search" does.
            if token.startswith(b"new-search"):
                _RELAUNCH_REQUESTS.put(True)

    threading.Thread(target=serve, name="kcircle-relay", daemon=True).start()


def _stop_relay_socket() -> None:
    global _RELAY_SERVER, _RELAY_OWNED
    if _RELAY_SERVER is not None:
        try:
            _RELAY_SERVER.close()
        except OSError:
            pass
        _RELAY_SERVER = None
    if not _RELAY_OWNED or _RELAY_SOCKET is None:
        return
    _RELAY_OWNED = False
    if _RELAY_IDENTITY is not None:
        try:
            st = os.stat(_RELAY_SOCKET)
            if (st.st_dev, st.st_ino) != _RELAY_IDENTITY:
                return  # a replacement bound its own socket here since
        except OSError:
            return
    try:
        os.unlink(_RELAY_SOCKET)
    except (FileNotFoundError, OSError):
        pass


atexit.register(_stop_relay_socket)
