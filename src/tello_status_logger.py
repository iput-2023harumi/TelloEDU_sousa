"""状態とフレームの取得時刻をCSVに記録する"""

from __future__ import annotations

import csv
import queue
import threading
from datetime import datetime
from pathlib import Path

STATUS_HEADER = ("host_time_iso", "host_monotonic_s", "tello_time_s", "pitch", "roll",
                 "yaw", "height", "tof", "vgx", "vgy", "vgz", "battery",
                 "agx", "agy", "agz", "baro", "templ", "temph")
FRAME_HEADER = ("frame_index", "host_time_iso", "host_monotonic_s")


class StatusLogger:
    def __init__(self, directory: Path, queue_size: int = 8192):
        self.directory = directory
        self.queue_size = queue_size
        self.error = None
        self._queue = None
        self._thread = None
        self._lock = threading.Lock()
        self._accepting = False
        self.paths = None

    def start(self):
        with self._lock:
            if self._thread is not None:
                raise RuntimeError("Recording is already active")
            self.directory.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            index = 0
            while True:
                suffix = "" if index == 0 else f"_{index}"
                paths = (self.directory / f"flight_status_{stamp}{suffix}.csv",
                         self.directory / f"frame_times_{stamp}{suffix}.csv")
                try:
                    first = paths[0].open("x", encoding="utf-8", newline="")
                except FileExistsError:
                    index += 1
                    continue
                try:
                    second = paths[1].open("x", encoding="utf-8", newline="")
                except Exception as exc:
                    first.close()
                    paths[0].unlink()
                    if isinstance(exc, FileExistsError):
                        index += 1
                        continue
                    raise
                break
            self.error = None
            self.paths = paths
            self._queue = queue.Queue(self.queue_size)
            self._accepting = True
            self._thread = threading.Thread(target=self._write, args=(first, second))
            self._thread.start()
            return paths

    def _write(self, first, second):
        try:
            with first, second:
                writers = (csv.writer(first), csv.writer(second))
                writers[0].writerow(STATUS_HEADER)
                writers[1].writerow(FRAME_HEADER)
                while True:
                    item = self._queue.get()
                    if item is None:
                        break
                    kind, row = item
                    writers[kind].writerow(row)
                first.flush()
                second.flush()
        except Exception as exc:
            with self._lock:
                self.error = str(exc)
                self._accepting = False

    def _submit(self, kind, row):
        with self._lock:
            if not self._accepting:
                return False
            try:
                self._queue.put_nowait((kind, row))
                return True
            except queue.Full:
                self.error = "Recording queue is full"
                self._accepting = False
                return False

    def status(self, iso, monotonic, values):
        keys = ("time", "pitch", "roll", "yaw", "h", "tof", "vgx", "vgy", "vgz",
                "bat", "agx", "agy", "agz", "baro", "templ", "temph")
        return self._submit(0, (iso, monotonic, *(values.get(key, "") for key in keys)))

    def frame(self, index, iso, monotonic):
        return self._submit(1, (index, iso, monotonic))

    def stop(self):
        with self._lock:
            thread = self._thread
            self._accepting = False
        if thread is None:
            return
        while thread.is_alive():
            try:
                self._queue.put(None, timeout=0.1)
                break
            except queue.Full:
                continue
        thread.join()
        with self._lock:
            self._thread = None
