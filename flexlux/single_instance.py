import os
import time
import getpass
import hashlib
import logging
import platform

from PyQt5.QtCore import QObject, QLockFile, QDir, pyqtSignal
from PyQt5.QtNetwork import QLocalServer, QLocalSocket

log = logging.getLogger("FlexLux")

SHOW = b"show"
_ACK = b"ok"

# Results of SingleInstance.send()
ACKNOWLEDGED = "acknowledged"
# Written to the running copy, which had not answered yet (it may still be
# starting up and will read it once its event loop runs).
QUEUED = "queued"
UNREACHABLE = "unreachable"


class SingleInstanceError(Exception):
    pass


def _user_key():
    if platform.system() == "Windows":
        user = getpass.getuser()
    else:
        user = str(os.getuid())
    return hashlib.sha1(user.encode("utf-8")).hexdigest()[:12]


class SingleInstance(QObject):
    """One FlexLux per user: a lock file decides which process runs, and a
    local socket lets later launches reach it."""

    message_received = pyqtSignal(bytes)

    def __init__(self, key, lock_dir):
        super().__init__()
        self._key = key
        # Stale time 0: a lock is only taken over once its owning process is
        # gone, never because it is old.
        self._lock = QLockFile(os.path.join(lock_dir, key + ".lock"))
        self._lock.setStaleLockTime(0)
        self._server = None

    @classmethod
    def for_current_user(cls):
        return cls(f"flexlux-{_user_key()}", QDir.tempPath())

    def acquire(self):
        """True if this process is now the running copy, False if another one
        holds the lock."""
        if self._lock.tryLock(0):
            self._listen()
            return True
        error = self._lock.error()
        if error == QLockFile.LockFailedError:
            return False
        raise SingleInstanceError(f"could not create the instance lock {self._lock.fileName()} (error {error})")

    def _listen(self):
        # The lock is held, so any existing socket file is left over from a
        # crashed copy.
        QLocalServer.removeServer(self._key)
        server = QLocalServer(self)
        server.setSocketOptions(QLocalServer.UserAccessOption)
        if not server.listen(self._key):
            log.warning("Single-instance listener failed (%s); opening FlexLux again will report it as "
                        "not responding instead of showing this panel", server.errorString())
            return
        server.newConnection.connect(self._on_new_connection)
        self._server = server

    def _on_new_connection(self):
        while self._server.hasPendingConnections():
            sock = self._server.nextPendingConnection()
            sock.readyRead.connect(lambda s=sock: self._read(s))
            sock.disconnected.connect(sock.deleteLater)
            self._read(sock)

    def _read(self, sock):
        if not sock.canReadLine():
            return
        message = bytes(sock.readLine()).strip()
        sock.write(_ACK + b"\n")
        sock.flush()
        sock.disconnectFromServer()
        self.message_received.emit(message)

    def send(self, message, timeout_ms=5000):
        """Deliver message to the running copy; returns ACKNOWLEDGED, QUEUED
        or UNREACHABLE."""
        deadline = time.monotonic() + timeout_ms / 1000
        # Retries cover the moment between the running copy taking the lock
        # and starting to listen.
        while True:
            sock = QLocalSocket()
            sock.connectToServer(self._key)
            if sock.waitForConnected(500):
                break
            if time.monotonic() >= deadline:
                return UNREACHABLE
            time.sleep(0.2)
        sock.write(message + b"\n")
        if not sock.waitForBytesWritten(1000):
            sock.abort()
            return UNREACHABLE
        remaining_ms = max(500, int((deadline - time.monotonic()) * 1000))
        acknowledged = sock.waitForReadyRead(remaining_ms) and bytes(sock.readLine()).strip() == _ACK
        sock.disconnectFromServer()
        return ACKNOWLEDGED if acknowledged else QUEUED
