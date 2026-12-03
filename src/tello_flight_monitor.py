"""Tello EDUの映像と状態を表示する"""

from __future__ import annotations

import argparse
import sys
import threading
import time
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from tello_sdk_session import SdkStatusSession, host_time
from tello_status import StatusStore
from tello_status_logger import StatusLogger
from tello_video_preview import VideoPreviewWindow


class FlightMonitorWindow(VideoPreviewWindow):
    def __init__(self, local_ip=None, store=None, logger=None, session=None):
        self.store = store or StatusStore()
        self.logger = logger or StatusLogger(Path(__file__).resolve().parent.parent / "logs" / "flight_status")
        self.session = session or SdkStatusSession(self.store, self.logger, local_ip)
        self._frame_index = 0
        self._frame_lock = threading.Lock()
        self._closing = False
        super().__init__(local_ip, window_title="Tello EDU Flight Monitor",
                         session=self.session, frame_callback=self._record_frame)
        self.details_button.hide()
        self.values = {}
        panel = QWidget()
        panel_layout = QVBoxLayout(panel)
        self.telemetry_label = QLabel("NOT STARTED")
        self.error_label = QLabel("")
        panel_layout.addWidget(self.telemetry_label)
        panel_layout.addWidget(self.error_label)
        for name, label in (
            ("pitch", "Pitch (deg)"), ("roll", "Roll (deg)"), ("yaw", "Yaw (deg)"),
            ("h", "Height (cm)"), ("tof", "TOF (cm)"),
            ("vgx", "Vgx (unit unconfirmed)"), ("vgy", "Vgy (unit unconfirmed)"),
            ("vgz", "Vgz (unit unconfirmed)"), ("bat", "Battery (%)"),
        ):
            row = QHBoxLayout()
            row.addWidget(QLabel(label))
            value = QLabel("--")
            row.addWidget(value)
            panel_layout.addLayout(row)
            self.values[name] = value
        self.record_button = QPushButton("Start recording")
        self.record_button.clicked.connect(self._toggle_recording)
        panel_layout.addWidget(self.record_button)
        self.centralWidget().layout().insertWidget(1, panel)
        self._recording = False
        self.timer = QTimer(self)
        self.timer.setInterval(50)
        self.timer.timeout.connect(self._refresh_monitor)
        self.timer.start()
        self.worker.finished.connect(self._finish_close)

    def _record_frame(self):
        timestamp = time.monotonic()
        iso = host_time()
        with self._frame_lock:
            if self.logger.frame(self._frame_index, iso, timestamp):
                self._frame_index += 1

    def _toggle_recording(self):
        if self._recording:
            self._stop_recording()
            return
        try:
            with self._frame_lock:
                self._frame_index = 0
                self.logger.start()
            self._recording = True
            self.record_button.setText("Stop recording")
        except Exception as exc:
            self.error_label.setText(f"Recording error: {exc}")

    def _stop_recording(self):
        self.record_button.setEnabled(False)
        self._recording = False
        self.record_button.setText("Start recording")
        self._stop_thread = threading.Thread(target=self.logger.stop)
        self._stop_thread.start()

    def _refresh_monitor(self):
        snapshot = self.store.snapshot()
        self.telemetry_label.setText(f"{snapshot.state}   Invalid packets: {snapshot.invalid_count}")
        error = self.logger.error or snapshot.error
        if error:
            self.error_label.setText(str(error))
        if self._recording and self.logger.error:
            self._stop_recording()
        if hasattr(self, "_stop_thread") and not self._stop_thread.is_alive():
            self.record_button.setEnabled(True)
            del self._stop_thread
            if self._closing and not self.worker.isRunning():
                self.close()
        values = snapshot.values if snapshot.state == "OK" else None
        for name, label in self.values.items():
            label.setText(f"{values[name]:g}" if values else "--")
            label.setStyleSheet("color: red;" if name == "bat" and values and values[name] < 20 else "")

    def closeEvent(self, event):
        if self._recording:
            self._stop_recording()
        if self.worker.isRunning() or (hasattr(self, "_stop_thread") and self._stop_thread.is_alive()):
            self._closing = True
            self.worker.shutdown()
            event.ignore()
            return
        super().closeEvent(event)

    def _finish_close(self):
        if self._closing and not (hasattr(self, "_stop_thread") and self._stop_thread.is_alive()):
            self.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Tello EDU flight monitor")
    parser.add_argument("--local-ip", help="PC IP address on the Tello Wi-Fi adapter")
    args = parser.parse_args(argv)
    app = QApplication(sys.argv[:1])
    window = FlightMonitorWindow(args.local_ip)
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
