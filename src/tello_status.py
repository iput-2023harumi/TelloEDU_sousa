"""Tello状態パケットの解析と通信状態の管理"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass
from types import MappingProxyType
from typing import Callable, Mapping, Optional

TIMEOUT_SECONDS = 1.0
MAX_PACKET_BYTES = 4096
REQUIRED_FIELDS = frozenset(("pitch", "roll", "yaw", "h", "tof", "vgx", "vgy", "vgz", "bat"))
OPTIONAL_FIELDS = frozenset(("agx", "agy", "agz", "baro", "templ", "temph", "time"))


def parse_status(data: bytes) -> Optional[Mapping[str, float]]:
    if not data or len(data) > MAX_PACKET_BYTES:
        return None
    try:
        text = data.decode("utf-8").strip().rstrip(";")
        fields = {}
        for part in text.split(";"):
            name, value = part.split(":", 1)
            name = name.strip()
            if not name or not value.strip():
                return None
            if name in REQUIRED_FIELDS or name in OPTIONAL_FIELDS:
                if name in fields:
                    return None
                number = float(value)
                if not math.isfinite(number):
                    return None
                fields[name] = number
        if not REQUIRED_FIELDS.issubset(fields):
            return None
        return MappingProxyType(fields)
    except (UnicodeDecodeError, ValueError):
        return None


@dataclass(frozen=True)
class Snapshot:
    state: str
    values: Optional[Mapping[str, float]]
    received_monotonic: Optional[float]
    age_seconds: Optional[float]
    invalid_count: int
    error: Optional[str]


class StatusStore:
    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._generation = 0
        self._started = None
        self._received = None
        self._values = None
        self._invalid = 0
        self._error = None

    def start(self) -> int:
        with self._lock:
            self._generation += 1
            self._started = self._clock()
            self._received = None
            self._values = None
            self._error = None
            return self._generation

    def stop(self, error: Optional[str] = None) -> None:
        with self._lock:
            self._generation += 1
            self._started = None
            self._received = None
            self._values = None
            self._error = error

    def receive(self, data: bytes, generation: int, timestamp: Optional[float] = None):
        values = parse_status(data)
        with self._lock:
            if generation != self._generation or self._started is None:
                return None
            if values is None:
                self._invalid += 1
                return None
            self._received = self._clock() if timestamp is None else timestamp
            self._values = values
            return values

    def snapshot(self) -> Snapshot:
        with self._lock:
            now = self._clock()
            if self._started is None:
                state, age = "NOT STARTED", None
            elif self._received is None:
                age = now - self._started
                state = "WAITING" if age <= TIMEOUT_SECONDS else "LOST"
            else:
                age = now - self._received
                state = "OK" if age <= TIMEOUT_SECONDS else "LOST"
            return Snapshot(state, self._values, self._received, age, self._invalid, self._error)
