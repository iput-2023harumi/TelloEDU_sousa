"""人物検出の信頼度がしきい値を下回ったときに右移動を試す。"""

from __future__ import annotations

import argparse
import math
import signal
import sys
import time
from pathlib import Path

from tello_experiment_control import (
    CONTROL_POLL_SECONDS,
    RC_INTERVAL_SECONDS,
    AutonomousTrial,
    TrialStopped,
)


ROOT = Path(__file__).resolve().parent.parent
# 最初の右RC送信から右移動を続ける時間。
RIGHT_MOVE_SECONDS = 2.0


class RightMoveTrial(AutonomousTrial):
    def _move(self) -> bool:
        self._check_trial()
        self._state("MOVING")
        # 実機では正の横RCが右、負の横RCが左に対応する。
        right_rc = self.options.normal_rc
        normal_rc = -right_rc if self.options.direction == "left" else right_rc
        first_send = self._send_rc(normal_rc, "normal")
        self._event("move_started", first_send)
        deadline = first_send + self.options.move_seconds
        next_send = first_send + RC_INTERVAL_SECONDS
        right_until = first_send
        right_armed = True
        motion_reported = False

        while True:
            self._check_trial()
            now = time.monotonic()
            right_active = now < right_until
            # 終了間際に始めた右移動も、異常や中止がなければ2秒間続ける。
            if now >= deadline and not right_active:
                if not motion_reported:
                    self._event("motion_not_reported", now, detail="vgx/vgy stayed at zero during lateral commands")
                return motion_reported

            values = self.store.snapshot().values
            if values is not None and (values["vgx"] or values["vgy"]):
                motion_reported = True
            detection = self.detection
            # 離陸後のホバリング中に撮ったフレームは判定に使わない。
            if detection is not None and detection.captured_at <= first_send:
                detection = None
            confidence = detection.lowest_confidence if detection is not None else None
            low_confidence = confidence is not None and confidence < self.options.right_conf
            # 右移動後にしきい値以上または未検出に戻ってから、次の右移動を許可する。
            if not right_active and not low_confidence:
                right_armed = True
            start_right = right_armed and low_confidence
            mode = "right" if right_active or start_right else "normal"

            if now >= next_send or mode != self.mode:
                if self.cancel_requested.is_set():
                    raise TrialStopped("Operator cancelled")
                lateral_rc = right_rc if mode == "right" else normal_rc
                sent_at = self._send_rc(lateral_rc, mode, detection)
                if start_right:
                    right_until = sent_at + RIGHT_MOVE_SECONDS
                    right_armed = False
                    self._event(
                        "right_move_started", sent_at, frame_id=detection.frame_id, mode=mode,
                        lateral_rc=lateral_rc,
                        inference_to_command_s=round(sent_at - detection.finished_at, 6),
                    )
                next_send = sent_at + RC_INTERVAL_SECONDS

            interval_end = right_until if mode == "right" else deadline
            remaining = min(next_send, interval_end) - time.monotonic()
            time.sleep(max(0.0, min(CONTROL_POLL_SECONDS, remaining)))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Tello EDU low-confidence right-move experiment")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Open the live window and record one trial")
    run.add_argument("--direction", choices=("left", "right"), default="left",
                     help="Normal movement direction (default: %(default)s)")
    run.add_argument("--normal-rc", type=int, required=True, help="Lateral RC magnitude")
    run.add_argument("--move-seconds", type=float, required=True, help="Time window for starting right moves")
    run.add_argument("--detect-conf", type=float, required=True, help="Minimum YOLO detection confidence")
    run.add_argument("--right-conf", "--slow-conf", type=float, default=0.85,
                     help="Move right below this person confidence (default: %(default)s)")
    run.add_argument("--local-ip", help="PC IP address on the Tello Wi-Fi adapter")
    run.add_argument("--model", type=Path, default=ROOT / "yolo26n.pt")
    run.add_argument("--device", default="auto", help="YOLO inference device, e.g. auto, cpu or 0")
    run.add_argument("--baseline-seconds", type=float, default=2.0, help="Grounded recording after Start")
    run.add_argument("--hover-seconds", type=float, default=1.0,
                     help="Wait after takeoff completes, before lateral movement (default: %(default)s)")
    run.add_argument("--stale-seconds", type=float, default=1.0, help="Flight stops if video/YOLO is too old")
    run.add_argument("--output", type=Path, default=ROOT / "log" / "right-move",
                     help="Directory for trial logs and the numbering ledger")
    return parser


def run_window(options) -> int:
    from PySide6.QtCore import QTimer, Qt
    from PySide6.QtGui import QImage, QKeySequence, QPixmap, QShortcut
    from PySide6.QtWidgets import (
        QApplication, QHBoxLayout, QLabel, QMainWindow, QPushButton, QSizePolicy, QVBoxLayout, QWidget,
    )

    class ExperimentWindow(QMainWindow):
        def __init__(self) -> None:
            super().__init__()
            self.setWindowTitle("Tello EDU | Right-Move Experiment")
            self.resize(920, 680)
            self.trial = RightMoveTrial(options)
            self._closing = False
            self._displayed_frame = None
            self._displayed_size = None

            self.video = QLabel("Connecting and starting camera...")
            self.video.setMinimumSize(580, 326)
            self.video.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
            self.video.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.video.setStyleSheet("background: #171717; color: #eeeeee;")
            self.status = QLabel("Connecting...")
            self.status.setWordWrap(True)
            self.telemetry = QLabel("Waiting for telemetry")
            self.telemetry.setWordWrap(True)
            self.trial_info = QLabel(
                f"{options.direction} | {options.move_seconds:g} s | "
                f"RC {options.normal_rc} | Right {RIGHT_MOVE_SECONDS:g} s below {options.right_conf:g} "
                f"| Detect conf {options.detect_conf:g}"
            )
            self.output = QLabel("")
            self.output.setWordWrap(True)
            self.output.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

            self.start_trial = QPushButton("試行開始")
            self.cancel_trial = QPushButton("中止・着陸 (Esc)")
            self.emergency_stop = QPushButton("緊急停止")
            self.emergency_stop.setStyleSheet("QPushButton:enabled { background: #a92332; color: white; }")
            self.start_trial.clicked.connect(self._start)
            self.cancel_trial.clicked.connect(self._cancel)
            self.emergency_stop.clicked.connect(self._emergency)
            self.escape = QShortcut(QKeySequence("Esc"), self)
            self.escape.activated.connect(self._cancel)

            buttons = QHBoxLayout()
            for button in (self.start_trial, self.cancel_trial, self.emergency_stop):
                button.setEnabled(False)
                buttons.addWidget(button)
            central = QWidget()
            layout = QVBoxLayout(central)
            layout.addWidget(self.video, 1)
            for label in (self.trial_info, self.status, self.telemetry, self.output):
                layout.addWidget(label)
            layout.addLayout(buttons)
            self.setCentralWidget(central)
            self.timer = QTimer(self)
            self.timer.setInterval(50)
            self.timer.timeout.connect(self._refresh)
            self.trial.start()
            self.timer.start()

        def _start(self) -> None:
            if self.trial.can_start:
                self.trial.start_requested.set()
                self.start_trial.setEnabled(False)

        def _cancel(self) -> None:
            if self.cancel_trial.isEnabled():
                self.trial.cancel_requested.set()

        def _emergency(self) -> None:
            if self.emergency_stop.isEnabled() and self.trial.can_emergency_stop:
                self.trial.emergency_requested.set()
                self.emergency_stop.setEnabled(False)

        def _refresh(self) -> None:
            trial = self.trial
            if self._closing and not trial.is_alive():
                self.close()
                return
            phase = trial.phase
            self.start_trial.setEnabled(not self._closing and trial.can_start)
            self.cancel_trial.setEnabled(
                trial.is_alive() and phase not in ("LANDING", "EMERGENCY", "FINALIZING", "FINISHED")
                and not trial.cancel_requested.is_set()
            )
            self.emergency_stop.setEnabled(
                trial.can_emergency_stop and phase not in ("FINALIZING", "FINISHED")
            )
            status = f"{phase} | RC {trial.lateral_rc:+d} ({trial.mode})"
            if phase == "PREVIEW":
                problem = trial.readiness_problem()
                if problem:
                    status += f" | {problem}"
            if trial.outcome:
                status += f" | {trial.outcome}"
            if self._closing:
                status += " | Waiting for shutdown"
            self.status.setText(status)

            snapshot = trial.store.snapshot()
            if snapshot.state == "OK":
                data = snapshot.values
                self.telemetry.setText(
                    f"Battery {data['bat']:g}% | H/ToF {data['h']:g}/{data['tof']:g} cm | "
                    f"Pitch/roll/yaw {data['pitch']:g}/{data['roll']:g}/{data['yaw']:g} | "
                    f"VGX/VGY/VGZ {data['vgx']:g}/{data['vgy']:g}/{data['vgz']:g}"
                )
            else:
                self.telemetry.setText(f"Telemetry: {snapshot.state}")
            if trial.recording is not None:
                number = trial.recording.trial_number
                prefix = f"Trial {number:04d} | " if number is not None else "Preview | "
                self.output.setText(f"{prefix}{trial.recording.directory}")

            frame = trial.display_frame
            size = self.video.size()
            if frame is not None and (frame is not self._displayed_frame or size != self._displayed_size):
                height, width = frame.shape[:2]
                image = QImage(frame.data, width, height, frame.strides[0], QImage.Format.Format_BGR888)
                pixmap = QPixmap.fromImage(image).scaled(size, Qt.AspectRatioMode.KeepAspectRatio)
                self.video.setPixmap(pixmap)
                self._displayed_frame, self._displayed_size = frame, size

        def closeEvent(self, event) -> None:
            if self.trial.is_alive():
                self._closing = True
                self.trial.cancel_requested.set()
                event.ignore()
            else:
                self.timer.stop()
                event.accept()

    app = QApplication(sys.argv[:1])
    window = ExperimentWindow()
    previous_handler = signal.signal(signal.SIGINT, lambda *_: window.close())
    try:
        window.show()
        return app.exec()
    finally:
        signal.signal(signal.SIGINT, previous_handler)
        window.trial.cancel_requested.set()
        window.trial.join()


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not 2 <= args.normal_rc <= 100:
        parser.error("--normal-rc must be between 2 and 100.")
    if not 0 < args.detect_conf < args.right_conf <= 1:
        parser.error("Confidence settings must satisfy 0 < detect-conf < right-conf <= 1.")
    for name in ("move_seconds", "hover_seconds", "baseline_seconds", "stale_seconds"):
        value = getattr(args, name)
        if not math.isfinite(value) or value <= 0:
            parser.error(f"--{name.replace('_', '-')} must be a finite positive number.")
    args.model = args.model.resolve()
    args.output = args.output.resolve()
    if not args.model.is_file():
        parser.error(f"YOLO model file not found: {args.model}")
    try:
        return run_window(args)
    except ImportError as exc:
        parser.error(f"A runtime dependency is unavailable: {exc}")


if __name__ == "__main__":
    raise SystemExit(main())
