"""Tello EDUの映像を表示するプレビュー画面"""

from __future__ import annotations

import argparse
import queue
import sys
import threading
import time
from datetime import datetime
from typing import Callable, Optional

import robomaster
from PySide6.QtCore import QThread, QTimer, Qt, Signal
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)
from robomaster import robot


class VideoWorker(QThread):
    """接続と映像取得をGUIスレッドから分離して実行する"""

    status_changed = Signal(str)
    frame_ready = Signal(QImage)

    def __init__(
        self,
        local_ip: Optional[str] = None,
        frame_processor: Optional[Callable] = None,
        session=None,
        frame_callback: Optional[Callable] = None,
    ) -> None:
        super().__init__()
        self.session = session
        self.frame_callback = frame_callback
        self.local_ip = local_ip
        self.frame_processor = frame_processor
        self._start_stream = threading.Event()
        self._stop_stream = threading.Event()
        self._shutdown = threading.Event()
        self.drone = None
        self.video_streaming = False

    def start_stream(self) -> None:
        self._start_stream.set()
        self._stop_stream.clear()

    def stop_stream(self) -> None:
        self._stop_stream.set()
        self._start_stream.clear()

    def shutdown(self) -> None:
        self._shutdown.set()
        self._stop_stream.set()
        self._start_stream.clear()

    def run(self) -> None:
        drone = None
        camera = None
        streaming = False
        reset_connection_before_next_start = False
        video_command = {"name": "not sent", "response": "not sent"}
        stage = "initialization"

        def monitor_video_commands(active_camera) -> None:
            sdk_video_command = active_camera._video_stream

            def tracked_video_command(on_off=1):
                response = sdk_video_command(on_off)
                video_command["name"] = "streamon" if on_off else "streamoff"
                video_command["response"] = repr(response)
                return response

            active_camera._video_stream = tracked_video_command

        try:
            stage = "connecting to drone"
            if self.local_ip:
                robomaster.config.LOCAL_IP_STR = self.local_ip

            self.status_changed.emit("Connecting...")
            if self.session is not None:
                drone = self.session.connect()
            else:
                drone = robot.Drone()
                if not drone.initialize():
                    raise RuntimeError("Drone SDK initialization failed")
            self.drone = drone
            camera = drone.camera
            monitor_video_commands(camera)
            self.status_changed.emit("Connected")

            while not self._shutdown.is_set():
                if self._start_stream.is_set() and not streaming:
                    if reset_connection_before_next_start:
                        stage = "reconnecting after video stop"
                        self.status_changed.emit("Reconnecting...")
                        if self.session is not None:
                            self.session.close()
                        else:
                            drone.close()
                        self.drone = None
                        if self.session is not None:
                            drone = self.session.connect()
                        else:
                            drone = robot.Drone()
                            if not drone.initialize():
                                raise RuntimeError("Drone SDK initialization failed")
                        self.drone = drone
                        camera = drone.camera
                        monitor_video_commands(camera)
                        reset_connection_before_next_start = False

                    stage = "starting video stream"
                    self.status_changed.emit("Starting video...")
                    stream_started = camera.start_video_stream(display=False)
                    if not stream_started:
                        raise RuntimeError(
                            "camera.start_video_stream() returned False; "
                            f"{video_command['name']} response={video_command['response']}"
                        )
                    streaming = True
                    self.video_streaming = True
                    self._start_stream.clear()
                    self.status_changed.emit("Video streaming")

                if self._stop_stream.is_set() and streaming:
                    camera.stop_video_stream()
                    streaming = False
                    self.video_streaming = False
                    reset_connection_before_next_start = True
                    self._stop_stream.clear()
                    self.status_changed.emit("Connected")

                if streaming:
                    stage = "waiting for video frame"
                    try:
                        frame = camera.read_cv2_image(timeout=3, strategy="newest")
                    except queue.Empty as exc:
                        if self.session is not None:
                            self.status_changed.emit("No video frame in 3 seconds")
                            continue
                        liveview = getattr(camera, "_liveview", None)
                        stream_conn = getattr(liveview, "_video_stream_conn", None)
                        packet_count = getattr(stream_conn, "_recv_count", "unknown")
                        decoded_count = getattr(liveview, "_video_frame_count", "unknown")
                        camera_config = getattr(camera, "conf", None)
                        stream_addr = getattr(camera_config, "video_stream_addr", "unknown")
                        stream_proto = getattr(camera_config, "video_stream_proto", "unknown")
                        raise TimeoutError(
                            "No frame in 3 seconds; "
                            f"UDP packets received={packet_count}, "
                            f"decoded frames={decoded_count}; "
                            f"{video_command['name']} response={video_command['response']}; "
                            f"receiver={stream_addr} ({stream_proto})"
                        ) from exc
                    if frame is None:
                        time.sleep(0.01)
                        continue
                    if self.frame_callback is not None:
                        self.frame_callback()
                    if self.frame_processor is not None:
                        stage = "processing video frame"
                        frame = self.frame_processor(frame)
                    height, width, channels = frame.shape
                    image = QImage(
                        frame.data,
                        width,
                        height,
                        channels * width,
                        QImage.Format.Format_BGR888,
                    ).copy()
                    self.frame_ready.emit(image)
                else:
                    self._shutdown.wait(0.05)
        except Exception as exc:
            if self.session is not None:
                self.session.store.stop(f"{stage}: {type(exc).__name__}: {exc}")
            self.status_changed.emit(f"Error during {stage}: {type(exc).__name__}: {exc}")
        finally:
            if camera is not None and streaming:
                try:
                    camera.stop_video_stream()
                except Exception:
                    pass
            if drone is not None:
                try:
                    if self.session is not None:
                        self.session.close()
                    else:
                        drone.close()
                except Exception:
                    pass
            self.drone = None
            self.video_streaming = False
            self.status_changed.emit("Disconnected")


class VideoPreviewWindow(QMainWindow):
    def __init__(
        self,
        local_ip: Optional[str] = None,
        frame_processor: Optional[Callable] = None,
        window_title: str = "Tello EDU Video Preview",
        session=None,
        frame_callback: Optional[Callable] = None,
    ) -> None:
        super().__init__()
        self.setWindowTitle(window_title)
        self.resize(900, 620)

        self.video_label = QLabel("Connect to Tello EDU to begin")
        self.video_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.video_label.setMinimumSize(640, 360)
        self.video_label.setStyleSheet("background-color: #171717; color: #eeeeee;")

        self.status_label = QLabel("Disconnected")
        self.history_log = QPlainTextEdit()
        self.history_log.setReadOnly(True)
        self.history_log.setMaximumBlockCount(200)
        self.history_log.setPlaceholderText("Execution history")
        self.history_log.setMaximumHeight(140)
        self.connect_button = QPushButton("Connect")
        self.start_button = QPushButton("Start video")
        self.stop_button = QPushButton("Stop video")
        self.details_button = QPushButton("Drone status")
        self.start_button.setEnabled(False)
        self.stop_button.setEnabled(False)
        self.details_button.setEnabled(False)

        button_row = QHBoxLayout()
        button_row.addWidget(self.connect_button)
        button_row.addWidget(self.start_button)
        button_row.addWidget(self.stop_button)
        button_row.addWidget(self.details_button)

        layout = QVBoxLayout()
        layout.addWidget(self.video_label, stretch=1)
        layout.addWidget(self.status_label)
        layout.addWidget(self.history_log)
        layout.addLayout(button_row)

        central = QWidget()
        central.setLayout(layout)
        self.setCentralWidget(central)

        self.worker = VideoWorker(local_ip, frame_processor, session, frame_callback)
        self.worker.status_changed.connect(self._on_status_changed)
        self.worker.frame_ready.connect(self._on_frame_ready)
        self.worker.finished.connect(self._on_worker_finished)
        self.connect_button.clicked.connect(self._connect)
        self.start_button.clicked.connect(self._start_video)
        self.stop_button.clicked.connect(self._stop_video)
        self.details_button.clicked.connect(self._show_drone_status)
        self.status_window = None

    def _connect(self) -> None:
        self.connect_button.setEnabled(False)
        self.worker.start()

    def _start_video(self) -> None:
        self.start_button.setEnabled(False)
        self.stop_button.setEnabled(True)
        self.worker.start_stream()

    def _stop_video(self) -> None:
        self.stop_button.setEnabled(False)
        self.worker.stop_stream()

    def _on_status_changed(self, status: str) -> None:
        self.status_label.setText(status)
        timestamp = datetime.now().strftime("%H:%M:%S")
        self.history_log.appendPlainText(f"[{timestamp}] {status}")
        self.history_log.ensureCursorVisible()
        connected = status in ("Connected", "Starting video...", "Video streaming")
        self.details_button.setEnabled(connected)
        self.connect_button.setEnabled(not connected and not self.worker.isRunning())
        self.start_button.setEnabled(status == "Connected")
        if status != "Video streaming":
            self.stop_button.setEnabled(False)
        elif status == "Video streaming":
            self.stop_button.setEnabled(True)

    def _on_frame_ready(self, image: QImage) -> None:
        pixmap = QPixmap.fromImage(image).scaled(
            self.video_label.size(),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        self.video_label.setPixmap(pixmap)

    def _on_worker_finished(self) -> None:
        self.connect_button.setEnabled(True)
        self.start_button.setEnabled(False)
        self.stop_button.setEnabled(False)
        self.details_button.setEnabled(False)
        if self.status_window is not None:
            self.status_window.close()
            self.status_window = None

    def _show_drone_status(self) -> None:
        if self.status_window is None:
            self.status_window = DroneStatusWindow(self.worker)
            self.status_window.destroyed.connect(self._on_status_window_destroyed)
        self.status_window.show()
        self.status_window.raise_()
        self.status_window.activateWindow()

    def _on_status_window_destroyed(self) -> None:
        self.status_window = None

    def closeEvent(self, event) -> None:
        if self.status_window is not None:
            self.status_window.close()
        if self.worker.isRunning():
            self.worker.shutdown()
            self.worker.wait(3000)
        event.accept()


class DroneStatusWindow(QMainWindow):
    """受信済みの機体状態を表示する独立ウィンドウ"""

    def __init__(self, worker: VideoWorker) -> None:
        super().__init__()
        self.worker = worker
        self.setWindowTitle("Tello EDU Drone Status")
        self.setMinimumWidth(340)
        self.values = {}

        layout = QVBoxLayout()
        self.telemetry_label = QLabel("Telemetry: waiting")
        layout.addWidget(self.telemetry_label)
        for key, title in (
            ("connection", "Connection / Video"),
            ("flight", "Estimated flight state"),
            ("battery", "Battery"),
            ("height", "Height (h / tof)"),
            ("attitude", "Attitude (pitch / roll / yaw)"),
            ("velocity", "Velocity (vgx / vgy / vgz)"),
        ):
            row = QHBoxLayout()
            row.addWidget(QLabel(title))
            value = QLabel("--")
            value.setMinimumWidth(150)
            row.addWidget(value)
            layout.addLayout(row)
            self.values[key] = value

        central = QWidget()
        central.setLayout(layout)
        self.setCentralWidget(central)

        self.timer = QTimer(self)
        self.timer.setInterval(500)
        self.timer.timeout.connect(self._refresh)
        self.timer.start()
        self._refresh()

    def _refresh(self) -> None:
        drone = self.worker.drone
        if drone is None or not self.worker.isRunning():
            self.telemetry_label.setText("Telemetry: disconnected")
            return

        try:
            data = {name: drone.get_status(name) for name in (
                "bat", "h", "tof", "pitch", "roll", "yaw", "vgx", "vgy", "vgz"
            )}
        except Exception as exc:
            self.telemetry_label.setText(f"Telemetry: unavailable ({type(exc).__name__})")
            return

        number = lambda name: float(data[name])
        battery = number("bat")
        height = number("h")
        tof = number("tof")
        pitch, roll, yaw = (number(name) for name in ("pitch", "roll", "yaw"))
        vgx, vgy, vgz = (number(name) for name in ("vgx", "vgy", "vgz"))
        self.telemetry_label.setText(
            "Telemetry: receiving" if battery > 0 else "Telemetry: waiting for first update"
        )
        self.values["connection"].setText(
            f"Connected / {'Video on' if self.worker.video_streaming else 'Video off'}"
        )
        speed = (vgx * vgx + vgy * vgy + vgz * vgz) ** 0.5
        if battery <= 0:
            flight = "Unknown"
        elif height > 15 or abs(vgz) > 15:
            flight = "Airborne (estimated)"
        elif height <= 10 and speed < 10:
            flight = "Grounded (estimated)"
        elif speed >= 10:
            flight = "Moving (estimated)"
        else:
            flight = "Hovering / unknown (estimated)"
        self.values["flight"].setText(flight)
        self.values["battery"].setText(f"{battery:.0f}%" if battery > 0 else "--")
        self.values["height"].setText(f"{height:.0f} cm / {tof:.0f} cm")
        self.values["attitude"].setText(
            f"{pitch:.0f}° / {roll:.0f}° / {yaw:.0f}°"
        )
        self.values["velocity"].setText(
            f"{vgx:.0f} / {vgy:.0f} / {vgz:.0f} cm/s"
        )


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Tello EDU video preview.")
    parser.add_argument(
        "--local-ip",
        help="Local PC IP on the Tello Wi-Fi adapter, for example 192.168.10.2.",
    )
    args = parser.parse_args(argv)

    app = QApplication(sys.argv[:1])
    window = VideoPreviewWindow(args.local_ip)
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
