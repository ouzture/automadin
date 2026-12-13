"""A bounded, prewarmed Android input channel for one moving-target gesture."""

import subprocess
from contextlib import suppress
from queue import Empty, Queue
from threading import Thread
from time import monotonic


class MovingTargetInput:
    SWIPE_MS = 35
    ACK_TIMEOUT = 1.5

    def __init__(self, adb: str, serial: str):
        self._responses: Queue[bytes] = Queue()
        self._process = subprocess.Popen(
            [adb, "-s", serial, "shell", "-T"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self._reader = Thread(target=self._read, daemon=True, name="moving-target-input")
        self._reader.start()
        self._sent = False

    def _read(self):
        try:
            while line := self._process.stdout.readline():
                self._responses.put(line.strip())
        finally:
            self._responses.put(b"")

    def _exchange(self, command: str) -> float:
        started = monotonic()
        payload = command + "; printf 'AUTOMADIN_INPUT:%s\\n' \"$?\"\n"
        self._process.stdin.write(payload.encode("ascii"))
        self._process.stdin.flush()
        try:
            response = self._responses.get(timeout=self.ACK_TIMEOUT)
        except Empty as exc:
            raise RuntimeError("Android input shell did not acknowledge the command") from exc
        if response != b"AUTOMADIN_INPUT:0":
            raise RuntimeError("Android input command failed or the connection closed")
        return monotonic() - started

    def probe(self) -> float:
        return self._exchange("cmd input help >/dev/null 2>&1")

    def swipe_once(self, x: int, y: int) -> float:
        if self._sent:
            raise RuntimeError("A gesture was already sent")
        self._sent = True
        return self._exchange(f"cmd input swipe {int(x)} {int(y)} {int(x)} {int(y)} {self.SWIPE_MS}")

    def close(self):
        with suppress(OSError):
            if self._process.poll() is None:
                self._process.kill()
        with suppress(OSError, subprocess.TimeoutExpired):
            self._process.wait(timeout=1)
        self._reader.join(timeout=1)
        with suppress(OSError):
            self._process.stdin.close()
        if not self._reader.is_alive():
            with suppress(OSError):
                self._process.stdout.close()
