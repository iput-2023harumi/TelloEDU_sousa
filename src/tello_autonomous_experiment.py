"""Tello EDUの自律横移動試行を開始し、記録を確認する。"""

from __future__ import annotations

import argparse
import csv
import json
import math
import signal
import sys
from pathlib import Path
from statistics import mean


ROOT = Path(__file__).resolve().parent.parent


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Tello EDU lateral-motion YOLO experiment")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Open the live window and record one trial")
    # 以前の実行文との互換性のため、旧引数を任意で受け付ける。
    run.add_argument("--posture", choices=("standing", "seated", "supine"),
                     default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    run.add_argument("--direction", choices=("left", "right"), default="left")
    run.add_argument("--normal-rc", type=int, required=True, help="Normal lateral RC magnitude")
    run.add_argument("--slow-rc", type=int, help="Half of normal RC, rounded down (derived if omitted)")
    run.add_argument("--move-seconds", type=float, required=True, help="Time from first lateral command")
    run.add_argument("--detect-conf", type=float, required=True, help="Minimum YOLO detection confidence")
    run.add_argument("--slow-conf", type=float, default=0.85,
                     help="Slow down below this person confidence (default: %(default)s)")
    run.add_argument("--local-ip", help="PC IP address on the Tello Wi-Fi adapter")
    run.add_argument("--model", type=Path, default=ROOT / "yolo26n.pt")
    run.add_argument("--device", default="auto", help="YOLO inference device, e.g. auto, cpu or 0")
    run.add_argument("--baseline-seconds", type=float, default=2.0, help="Grounded recording after Start")
    run.add_argument("--hover-seconds", type=float, default=1.0,
                     help="Wait after takeoff completes, before lateral movement (default: %(default)s)")
    run.add_argument("--stale-seconds", type=float, default=1.0, help="Flight stops if video/YOLO is too old")
    run.add_argument("--output", type=Path, default=ROOT / "log",
                     help="Directory for trial logs and the numbering ledger")

    analyze = commands.add_parser("analyze", help="Report slowdown timings and speed differences from a CSV")
    analyze.add_argument("csv", type=Path, nargs="+", help="One or more trial CSV files")
    analyze.add_argument("--velocity-axis", choices=("vgx", "vgy"), required=True,
                         help="Telemetry axis confirmed to correspond to lateral movement")
    return parser


def analyze_trial(path: Path, axis: str) -> tuple:
    with path.open(encoding="utf-8", newline="") as file:
        rows = sorted(csv.DictReader(file), key=lambda row: float(row["elapsed_s"]))
    telemetry = [(float(row["elapsed_s"]), abs(float(row[axis]))) for row in rows
                 if row["event"] == "telemetry" and row[axis]]
    transitions = []
    for row in rows:
        if row["event"] == "rc_sent" and row["phase"] == "MOVING":
            if not transitions or transitions[-1]["mode"] != row["mode"]:
                transitions.append(row)
        elif row["event"] == "phase" and row["phase"] == "LANDING":
            transitions.append({**row, "mode": "stop"})

    print(f"Lateral speed: absolute {axis}, in telemetry units")
    for index, row in enumerate(transitions):
        if row["mode"] != "slow":
            continue
        timestamp = float(row["elapsed_s"])
        delay = float(row["inference_to_command_s"])
        print(f"t={timestamp:.3f} s, frame={row['frame_id']}, inference to RC={delay * 1000:.1f} ms")
        if index == 0:
            print("  Trial started at low speed. No preceding normal-speed interval.")
            continue
        normal_start = float(transitions[index - 1]["elapsed_s"])
        slow_end = (float(transitions[index + 1]["elapsed_s"])
                    if index + 1 < len(transitions) else timestamp)
        # 切替前300msと切替後200〜500msを比較し、別の指令区間を混ぜない。
        before = [speed for t, speed in telemetry if timestamp - 0.30 <= t < timestamp]
        after = [speed for t, speed in telemetry if timestamp + 0.20 <= t < timestamp + 0.50]
        if normal_start > timestamp - 0.30 or slow_end < timestamp + 0.50:
            print("  Speed difference unavailable: a command interval was too short.")
        elif min(len(before), len(after)) < 3:
            print("  Speed difference unavailable: fewer than three samples in a window.")
        else:
            print(f"  Mean {mean(before):.2f} -> {mean(after):.2f} (decrease {mean(before) - mean(after):.2f})")
    if not any(row["mode"] == "slow" for row in transitions):
        print("No low-speed command was sent during lateral movement.")

    # 試行の最初から低速で始まった場合も、別の試行の通常速度と比較できるようにする。
    speeds = {"normal": [], "slow": []}
    for current, following in zip(transitions, transitions[1:]):
        mode = current["mode"]
        start, end = float(current["elapsed_s"]), float(following["elapsed_s"])
        if mode in speeds:
            speeds[mode].extend(value for t, value in telemetry if start + 0.20 <= t < end)
    means = {mode: mean(values) for mode, values in speeds.items() if len(values) >= 3}
    for mode, average in means.items():
        print(f"  {mode} steady-window mean: {average:.2f} ({len(speeds[mode])} samples)")
    settings = next((json.loads(row["detail"]) for row in rows if row["event"] == "settings"), {})
    return settings, means


def analyze_trials(paths: list[Path], axis: str) -> None:
    results = []
    for path in paths:
        if len(paths) > 1:
            print(f"\n{path}")
        results.append(analyze_trial(path, axis))
    if len(results) < 2:
        return
    setups = {tuple(settings.get(key) for key in ("direction", "normal_rc", "slow_rc"))
              for settings, _ in results}
    if len(setups) != 1 or None in next(iter(setups)):
        print("\nAcross-trial comparison requires matching direction and RC magnitudes.")
        return
    normal = [speeds["normal"] for _, speeds in results if "normal" in speeds]
    slow = [speeds["slow"] for _, speeds in results if "slow" in speeds]
    if normal and slow:
        print(f"\nAcross-trial means: {mean(normal):.2f} ({len(normal)} normal) -> "
              f"{mean(slow):.2f} ({len(slow)} slow), decrease {mean(normal) - mean(slow):.2f}")
    else:
        print("\nAcross-trial comparison needs usable samples at both speeds.")


def run_window(options, *, trial_factory=None, title="Tello EDU | Autonomous Experiment") -> int:
    from PySide6.QtCore import QTimer, Qt
    from PySide6.QtGui import QImage, QKeySequence, QPixmap, QShortcut
    from PySide6.QtWidgets import (
        QApplication, QHBoxLayout, QLabel, QMainWindow, QPushButton, QSizePolicy, QVBoxLayout, QWidget,
    )

    if trial_factory is None:
        from tello_experiment_control import AutonomousTrial

        trial_factory = AutonomousTrial

    class ExperimentWindow(QMainWindow):
        def __init__(self) -> None:
            super().__init__()
            self.setWindowTitle(title)
            self.resize(920, 680)
            self.trial = trial_factory(options)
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
                f"RC {options.normal_rc}/{options.slow_rc} | Conf {options.detect_conf:g}/{options.slow_conf:g}"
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
    if args.command == "analyze":
        try:
            analyze_trials(args.csv, args.velocity_axis)
        except (OSError, ValueError, KeyError) as exc:
            parser.error(f"Could not analyze the trial CSV: {exc}")
        return 0

    if not 2 <= args.normal_rc <= 100:
        parser.error("--normal-rc must be between 2 and 100.")
    half_rc = args.normal_rc // 2
    if args.slow_rc is not None and args.slow_rc != half_rc:
        parser.error(f"--slow-rc must be half of --normal-rc, rounded down ({half_rc}).")
    args.slow_rc = half_rc
    if not 0 < args.detect_conf < args.slow_conf <= 1:
        parser.error("Confidence settings must satisfy 0 < detect-conf < slow-conf <= 1.")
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
