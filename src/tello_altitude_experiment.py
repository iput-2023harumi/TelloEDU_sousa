"""人物検出に合わせて横移動を減速し、高度を下げてから戻す。"""

from __future__ import annotations

import argparse
import math
import time
from collections import deque
from pathlib import Path
from typing import Optional

from tello_autonomous_experiment import run_window
from tello_experiment_control import (
    CONTROL_POLL_SECONDS,
    RC_INTERVAL_SECONDS,
    AutonomousTrial,
    Detection,
    TrialStopped,
)
from tello_status import Snapshot


ROOT = Path(__file__).resolve().parent.parent
INITIAL_CLIMB_CM = 10
DROP_CM = 20
# 平坦な床を基準にToFを使う。到達は許容幅内に連続した受信値が入ったときに判定する。
HEIGHT_TOLERANCE_CM = 3
HEIGHT_SAMPLE_COUNT = 3
# 実機では上下RC 6〜9で追加上昇が止まったため、許容幅の外では最低指令値を使う。
DEFAULT_MIN_VERTICAL_RC = 12
MAX_VERTICAL_RC = 20
# 急激なToFの変化を追って昇降しない。
MAX_TOF_JUMP_CM = 15
# 高度制御では、機体の通常の状態受信間隔より十分長い欠測を中止条件とする。
MAX_ALTITUDE_SAMPLE_AGE_SECONDS = 0.35
MIN_CONFIGURABLE_HEIGHT_CM = 30


class AltitudeTrial(AutonomousTrial):
    def __init__(self, options) -> None:
        super().__init__(options)
        self._next_rc_at = 0.0
        self._last_vertical_rc = 0
        self._previous_sample = None
        self._motion_reported = False

    def _send_rc(
        self, lateral: int, mode: str, detection: Optional[Detection] = None, *, vertical: int = 0,
    ) -> float:
        # 着陸時の停止指令は中止要求の後も送る。
        self._check_emergency()
        if mode != "stop" and self.cancel_requested.is_set():
            raise TrialStopped("Operator cancelled")
        sent = self._drone.client.send(f"rc {lateral} 0 {vertical} 0")
        sent_at = time.monotonic()
        fields = {"lateral_rc": lateral, "mode": mode, "detail": f"vertical_rc={vertical}"}
        if not sent:
            self._event("rc_send_failed", sent_at, **fields)
            raise RuntimeError("Could not send RC command")
        if detection is not None and mode != self.mode:
            fields["frame_id"] = detection.frame_id
            fields["inference_to_command_s"] = round(sent_at - detection.finished_at, 6)
        self._event("rc_sent", sent_at, **fields)
        self.lateral_rc, self.mode = lateral, mode
        self._last_vertical_rc = vertical
        self._next_rc_at = sent_at + RC_INTERVAL_SECONDS
        return sent_at

    def _drive(self, lateral: int, vertical: int, mode: str, detection: Optional[Detection] = None) -> None:
        # 許容幅に入ったら、次の定期送信を待たずに上下の指令を止める。
        stop_vertical = vertical == 0 and self._last_vertical_rc != 0
        if mode != self.mode or stop_vertical or time.monotonic() >= self._next_rc_at:
            self._send_rc(lateral, mode, detection, vertical=vertical)

    def _flight_sample(self) -> Snapshot:
        self._check_trial()
        sample = self.store.snapshot()
        if sample.state != "OK" or sample.values is None or sample.received_monotonic is None:
            raise TrialStopped("Altitude telemetry is unavailable")
        if time.monotonic() - sample.received_monotonic > MAX_ALTITUDE_SAMPLE_AGE_SECONDS:
            raise TrialStopped("Altitude telemetry is stale")
        height = sample.values["tof"]
        if height <= self.options.min_height_cm:
            raise TrialStopped(f"ToF {height:g} cm reached the minimum flight height")
        previous = self._previous_sample
        if (previous is not None and sample.received_monotonic != previous.received_monotonic
                and abs(height - previous.values["tof"]) > MAX_TOF_JUMP_CM):
            raise TrialStopped("Sudden ToF change during flight")
        self._previous_sample = sample
        if self.phase == "MOVING" and (sample.values["vgx"] or sample.values["vgy"]):
            self._motion_reported = True
        return sample

    def _stable_takeoff_height(self) -> float:
        samples = deque(maxlen=HEIGHT_SAMPLE_COUNT)
        last_sample_at = time.monotonic()
        deadline = last_sample_at + self.options.height_timeout_seconds
        while time.monotonic() < deadline:
            sample = self._flight_sample()
            if sample.received_monotonic > last_sample_at:
                last_sample_at = sample.received_monotonic
                samples.append(sample.values["tof"])
                if len(samples) == HEIGHT_SAMPLE_COUNT and max(samples) - min(samples) <= HEIGHT_TOLERANCE_CM:
                    return sum(samples) / len(samples)
            self._drive(0, 0, "measure_takeoff")
            time.sleep(CONTROL_POLL_SECONDS)
        raise TrialStopped("Takeoff height did not stabilize")

    def _vertical_rc(self, target: float, height: float) -> int:
        error = target - height
        if abs(error) <= HEIGHT_TOLERANCE_CM:
            return 0
        magnitude = min(MAX_VERTICAL_RC, max(self.options.min_vertical_rc, round(abs(error))))
        return magnitude if error > 0 else -magnitude

    # 上昇復帰では、指定時間をかけて現在高度から目標高度へ指令の基準値を移す。
    def _fly_to_height(
        self, target: float, lateral: int, mode: str, *,
        ramp_from: Optional[float] = None, ramp_seconds: float = 0.0,
        movement_deadline: float = math.inf, detection: Optional[Detection] = None,
    ) -> None:
        started_at = time.monotonic()
        ramp_end = started_at + ramp_seconds
        deadline = min(ramp_end + self.options.height_timeout_seconds, movement_deadline)
        last_sample_at = started_at
        stable = 0
        height = None
        while time.monotonic() < deadline:
            sample = self._flight_sample()
            now = time.monotonic()
            height = sample.values["tof"]
            if now >= deadline:
                break
            setpoint = target
            if ramp_from is not None and now < ramp_end:
                progress = (now - started_at) / ramp_seconds
                setpoint = ramp_from + (target - ramp_from) * progress
            if sample.received_monotonic > last_sample_at:
                last_sample_at = sample.received_monotonic
                if last_sample_at >= ramp_end and abs(target - height) <= HEIGHT_TOLERANCE_CM:
                    stable += 1
                else:
                    stable = 0
                if stable == HEIGHT_SAMPLE_COUNT:
                    self._event("height_target_reached", now, mode=mode,
                                detail=f"target_cm={target:.2f}; tof_cm={height:g}")
                    return
            self._drive(lateral, self._vertical_rc(setpoint, height), mode, detection)
            time.sleep(CONTROL_POLL_SECONDS)
        measured = f"{height:g} cm" if height is not None else "unavailable"
        raise TrialStopped(f"Height target was not reached during {mode} "
                           f"(target {target:.2f} cm, last ToF {measured})")

    def _hold_low_height(self, target: float, lateral: int, movement_deadline: float) -> float:
        hold_until = None
        while True:
            sample = self._flight_sample()
            now = time.monotonic()
            height = sample.values["tof"]
            if now >= movement_deadline:
                raise TrialStopped("Movement time expired during the low-height hold")
            if hold_until is None:
                sent_at = self._send_rc(lateral, "low_hold", vertical=self._vertical_rc(target, height))
                hold_until = sent_at + self.options.hold_seconds
            elif now >= hold_until:
                return height
            else:
                self._drive(lateral, self._vertical_rc(target, height), "low_hold")
            time.sleep(CONTROL_POLL_SECONDS)

    def _move(self) -> bool:
        self._state("INITIAL_CLIMB")
        takeoff_height = self._stable_takeoff_height()
        reference = takeoff_height + INITIAL_CLIMB_CM
        low_target = reference - DROP_CM
        self._event("height_reference", time.monotonic(),
                    detail=f"takeoff_cm={takeoff_height:.2f}; reference_cm={reference:.2f}; low_cm={low_target:.2f}")
        self._fly_to_height(reference, 0, "initial_climb")

        self._state("MOVING")
        # 実機の横RCは負が左、正が右に対応する。
        sign = -1 if self.options.direction == "left" else 1
        normal_rc = sign * self.options.normal_rc
        slow_rc = sign * self.options.slow_rc
        first_send = self._send_rc(normal_rc, "normal")
        self._event("move_started", first_send)
        deadline = first_send + self.options.move_seconds
        cycle_budget = (self.options.hold_seconds + self.options.recover_seconds
                        + 2 * self.options.height_timeout_seconds + 2 * RC_INTERVAL_SECONDS)
        detection_after = first_send
        last_frame_id = None
        armed = True
        while time.monotonic() < deadline:
            sample = self._flight_sample()
            now = time.monotonic()
            if now >= deadline:
                break
            detection = self.detection
            if (detection is not None and detection.frame_id != last_frame_id
                    and detection.captured_at > detection_after):
                last_frame_id = detection.frame_id
                confidence = detection.lowest_confidence
                if confidence is None or confidence >= self.options.slow_conf:
                    armed = True
                elif armed:
                    armed = False
                    if now + cycle_budget > deadline:
                        self._event("altitude_cycle_skipped", now, frame_id=detection.frame_id,
                                    detail="Insufficient movement time")
                    elif (low_target <= self.options.min_height_cm + HEIGHT_TOLERANCE_CM
                          or sample.values["tof"] <= low_target + HEIGHT_TOLERANCE_CM):
                        self._event("altitude_cycle_skipped", now, frame_id=detection.frame_id,
                                    detail="Insufficient clearance for the low-height target")
                    else:
                        self._fly_to_height(low_target, slow_rc, "descending",
                                            movement_deadline=deadline, detection=detection)
                        recovery_start = self._hold_low_height(low_target, slow_rc, deadline)
                        self._fly_to_height(reference, slow_rc, "recovering", ramp_from=recovery_start,
                                            ramp_seconds=self.options.recover_seconds, movement_deadline=deadline)
                        # 上昇中に撮ったフレームも、通常飛行に戻った後の判定から外す。
                        detection_after = self._send_rc(normal_rc, "normal")
            self._drive(normal_rc, 0, "normal")
            time.sleep(CONTROL_POLL_SECONDS)
        if not self._motion_reported:
            self._event("motion_not_reported", time.monotonic(), detail="vgx/vgy stayed at zero during lateral commands")
        return self._motion_reported


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Tello EDU altitude and lateral-speed experiment")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Open the live window and record one trial")
    run.add_argument("--direction", choices=("left", "right"), default="left")
    run.add_argument("--normal-rc", required=True, type=int, help="Normal lateral RC magnitude")
    run.add_argument("--slow-rc", type=int, help="Reduced lateral RC magnitude (default: half of normal)")
    run.add_argument("--move-seconds", required=True, type=float, help="Total lateral movement time")
    run.add_argument("--detect-conf", required=True, type=float, help="Minimum YOLO detection confidence")
    run.add_argument("--slow-conf", type=float, default=0.85,
                     help="Trigger below this person confidence (default: %(default)s)")
    run.add_argument("--hold-seconds", "--slow-seconds", type=float, default=2.0,
                     help="Reduced-speed hold at the lower altitude (default: %(default)s)")
    run.add_argument("--recover-seconds", type=float, default=2.0,
                     help="Time to raise the altitude target back to its reference (default: %(default)s)")
    run.add_argument("--height-timeout-seconds", type=float, default=4.0,
                     help="Time allowed to confirm each altitude, after the ramp if used (default: %(default)s)")
    run.add_argument("--min-vertical-rc", type=int, default=DEFAULT_MIN_VERTICAL_RC,
                     help="Minimum vertical RC outside the height tolerance (default: %(default)s)")
    run.add_argument("--min-height-cm", type=float, default=40.0,
                     help="Minimum ToF floor clearance in cm (default: %(default)s)")
    run.add_argument("--local-ip", help="PC IP address on the Tello Wi-Fi adapter")
    run.add_argument("--model", type=Path, default=ROOT / "yolo26n.pt")
    run.add_argument("--device", default="auto", help="YOLO inference device, e.g. auto, cpu or 0")
    run.add_argument("--baseline-seconds", type=float, default=2.0, help="Grounded recording after Start")
    run.add_argument("--hover-seconds", type=float, default=1.0, help="Hover time before measuring takeoff height")
    run.add_argument("--stale-seconds", type=float, default=1.0, help="Maximum age of video/YOLO results")
    run.add_argument("--output", type=Path, default=ROOT / "log" / "altitude",
                     help="Directory for trial logs and the numbering ledger")
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not 2 <= args.normal_rc <= 100:
        parser.error("--normal-rc must be between 2 and 100.")
    if args.slow_rc is None:
        args.slow_rc = args.normal_rc // 2
    if not 1 <= args.slow_rc < args.normal_rc:
        parser.error("--slow-rc must be positive and smaller than --normal-rc.")
    if not 1 <= args.min_vertical_rc <= MAX_VERTICAL_RC:
        parser.error(f"--min-vertical-rc must be between 1 and {MAX_VERTICAL_RC}.")
    if not 0 < args.detect_conf < args.slow_conf <= 1:
        parser.error("Confidence settings must satisfy 0 < detect-conf < slow-conf <= 1.")
    for name in ("move_seconds", "hold_seconds", "recover_seconds", "height_timeout_seconds",
                 "baseline_seconds", "hover_seconds", "stale_seconds"):
        value = getattr(args, name)
        if not math.isfinite(value) or value <= 0:
            parser.error(f"--{name.replace('_', '-')} must be a finite positive number.")
    if not math.isfinite(args.min_height_cm) or args.min_height_cm < MIN_CONFIGURABLE_HEIGHT_CM:
        parser.error(f"--min-height-cm must be finite and at least {MIN_CONFIGURABLE_HEIGHT_CM}.")
    args.model = args.model.resolve()
    args.output = args.output.resolve()
    if not args.model.is_file():
        parser.error(f"YOLO model file not found: {args.model}")
    try:
        return run_window(args, trial_factory=AltitudeTrial, title="Tello EDU | Altitude Experiment")
    except ImportError as exc:
        parser.error(f"A runtime dependency is unavailable: {exc}")


if __name__ == "__main__":
    raise SystemExit(main())
