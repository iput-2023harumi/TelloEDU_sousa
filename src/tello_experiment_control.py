"""Tello EDUの自律横移動試行を実行する。"""

from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass
from typing import Optional

from tello_experiment_recording import TrialRecording
from tello_sdk_session import SdkStatusSession
from tello_status import StatusStore


# RCを再送する間隔と、停止要求を確認する間隔。
RC_INTERVAL_SECONDS = 0.1
CONTROL_POLL_SECONDS = 0.02
# 最初の低速指令から低速を維持する最短時間。
SLOW_HOLD_SECONDS = 2.0
ACTION_TIMEOUT_SECONDS = 10.0
MIN_BATTERY_PERCENT = 20


class TrialStopped(Exception):
    pass


class EmergencyRequested(Exception):
    pass


@dataclass(frozen=True)
class Detection:
    frame_id: int
    captured_at: float
    finished_at: float
    lowest_confidence: Optional[float]


class AutonomousTrial(threading.Thread):
    def __init__(self, options) -> None:
        super().__init__(name="experiment-control")
        self.options = options
        self.store = StatusStore()
        self.recording = None
        self.phase = "CONNECTING"
        self.outcome = ""
        self.lateral_rc = 0
        self.mode = "idle"
        self.display_frame = None
        self.detection = None
        self.worker_error = None
        self.start_requested = threading.Event()
        self.cancel_requested = threading.Event()
        self.emergency_requested = threading.Event()
        self._stop_workers = threading.Event()
        self._new_frame = threading.Condition()
        self._latest_frame = None
        self._possibly_airborne = False
        self._drone = None

    @property
    def can_start(self) -> bool:
        return (self.phase == "READY" and not self.start_requested.is_set()
                and not self.cancel_requested.is_set() and self.readiness_problem() is None)

    @property
    def can_emergency_stop(self) -> bool:
        return self._possibly_airborne and not self.emergency_requested.is_set()

    def _state(self, phase: str) -> None:
        self.phase = phase
        self.recording.event("phase", time.monotonic(), phase=phase)

    def _event(self, name: str, timestamp: float, **fields) -> None:
        self.recording.event(name, timestamp, phase=self.phase, **fields)

    def _capture(self, camera) -> None:
        frame_id = 0
        try:
            while not self._stop_workers.is_set():
                try:
                    image = camera.read_cv2_image(timeout=0.2, strategy="newest")
                except queue.Empty:
                    continue
                if image is None:
                    continue
                timestamp = time.monotonic()
                phase = self.phase
                self.recording.frame("raw", frame_id, timestamp, image, phase)
                with self._new_frame:
                    self._latest_frame = (frame_id, timestamp, image, phase)
                    self._new_frame.notify()
                frame_id += 1
        except Exception as exc:
            self.worker_error = f"Camera failed: {exc}"

    def _infer(self) -> None:
        try:
            import torch
            from ultralytics import YOLO

            if self.options.device == "auto":
                device = 0 if torch.cuda.is_available() else "cpu"
            else:
                device = self.options.device
            model = YOLO(str(self.options.model))
            person_classes = [index for index, label in model.names.items() if label.lower() == "person"]
            if not person_classes:
                raise ValueError("The YOLO model has no person class")
            self._event("model_loaded", time.monotonic(), detail=f"device={device}; person={person_classes}")
            last_id = -1
            while not self._stop_workers.is_set():
                with self._new_frame:
                    # 遅い推論で古い画像がたまらないよう、最新フレームだけを取得する。
                    self._new_frame.wait_for(
                        lambda: self._stop_workers.is_set() or (
                            self._latest_frame is not None and self._latest_frame[0] != last_id
                        )
                    )
                    if self._stop_workers.is_set():
                        return
                    frame_id, captured_at, image, phase = self._latest_frame
                last_id = frame_id
                result = model.predict(source=image, classes=person_classes, conf=self.options.detect_conf,
                                       device=device, verbose=False)[0]
                boxes = []
                if result.boxes is not None:
                    prediction = result.boxes.cpu()
                    boxes = [{"xyxy": coords, "confidence": score}
                             for coords, score in zip(prediction.xyxy.tolist(), prediction.conf.tolist())]
                finished_at = time.monotonic()
                self.recording.inference(frame_id, captured_at, finished_at, boxes, phase)
                self.detection = Detection(frame_id, captured_at, finished_at,
                                           min((box["confidence"] for box in boxes), default=None))
                annotated = result.plot()
                self.recording.frame("annotated", frame_id, captured_at, annotated, phase)
                self.display_frame = annotated
        except Exception as exc:
            self.worker_error = f"YOLO failed: {exc}"

    def readiness_problem(self) -> Optional[str]:
        if self.worker_error or self.recording.error:
            return self.worker_error or self.recording.error
        snapshot = self.store.snapshot()
        if snapshot.state != "OK":
            return "Telemetry is unavailable"
        if snapshot.values["bat"] < MIN_BATTERY_PERCENT:
            return f"Battery is below {MIN_BATTERY_PERCENT}%"
        if not self.recording.ready.is_set():
            return "Waiting for the first recorded frames"
        return self._video_problem(self.detection)

    def _video_problem(self, detection: Optional[Detection]) -> Optional[str]:
        latest_frame = self._latest_frame
        now = time.monotonic()
        if latest_frame is None or now - latest_frame[1] > self.options.stale_seconds:
            return "Camera frames are stale"
        if detection is None or now - detection.captured_at > self.options.stale_seconds:
            return "YOLO results are stale"
        return None

    def _check_emergency(self) -> None:
        if self.emergency_requested.is_set():
            raise EmergencyRequested()

    def _check_trial(self) -> None:
        self._check_emergency()
        if self.cancel_requested.is_set():
            raise TrialStopped("Operator cancelled")
        problem = self.readiness_problem()
        if problem:
            raise TrialStopped(problem)

    def _wait_before_takeoff(self) -> None:
        self._state("PREVIEW")
        while not self.start_requested.is_set():
            if self.worker_error or self.recording.error:
                raise TrialStopped(self.worker_error or self.recording.error)
            phase = "PREVIEW" if self.readiness_problem() else "READY"
            if phase != self.phase:
                self._state(phase)
            if self.cancel_requested.wait(CONTROL_POLL_SECONDS):
                raise TrialStopped("Operator cancelled before takeoff")
        requested_at = time.monotonic()
        self.recording.start_trial()
        self._event("start_requested", requested_at)
        self._state("BASELINE")
        self._wait_with_checks(self.options.baseline_seconds)

    def _wait_with_checks(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while True:
            self._check_trial()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(remaining, CONTROL_POLL_SECONDS))

    def _action(self, name: str) -> None:
        self._check_emergency()
        self._event("action_requested", time.monotonic(), detail=name)
        action = getattr(self._drone.flight, name)(retry=False)
        deadline = time.monotonic() + ACTION_TIMEOUT_SECONDS
        # 離陸中の通常中止では横移動を始めず、離陸の応答を待ってから着陸する。
        while not action.is_completed and time.monotonic() < deadline:
            self._check_emergency()
            time.sleep(CONTROL_POLL_SECONDS)
        self._check_emergency()
        if not action.is_completed:
            # タイムアウトをSDKにも通知し、次の着陸アクションを発行できるようにする。
            action.wait_for_completed(timeout=0.001)
        if not action.has_succeeded:
            raise RuntimeError(f"{name} was not acknowledged ({action.state})")
        self._event("action_acknowledged", time.monotonic(), detail=name)

    def _send_rc(self, lateral: int, mode: str, detection: Optional[Detection] = None) -> float:
        self._check_emergency()
        # SDKのflight.rcは送信エラーを返さないため、同じ接続で送信結果を取得する。
        sent = self._drone.client.send(f"rc {lateral} 0 0 0")
        timestamp = time.monotonic()
        if not sent:
            self._event("rc_send_failed", timestamp, lateral_rc=lateral, mode=mode)
            raise RuntimeError("Could not send RC command")
        fields = {}
        if detection is not None:
            fields["frame_id"] = detection.frame_id
            if mode == "slow" and mode != self.mode:
                fields["inference_to_command_s"] = round(timestamp - detection.finished_at, 6)
        self._event("rc_sent", timestamp, lateral_rc=lateral, mode=mode, **fields)
        self.lateral_rc, self.mode = lateral, mode
        return timestamp

    def _move(self) -> bool:
        self._check_trial()
        self._state("MOVING")
        # Tello EDUの実機で正の横RC値は右移動だったため、負の値を左移動に使う。
        sign = -1 if self.options.direction == "left" else 1
        first_send = self._send_rc(sign * self.options.normal_rc, "normal")
        self._event("move_started", first_send)
        next_send = first_send + RC_INTERVAL_SECONDS
        deadline = first_send + self.options.move_seconds
        slow_until = first_send
        motion_reported = False
        while True:
            self._check_trial()
            now = time.monotonic()
            if now >= deadline:
                if not motion_reported:
                    self._event("motion_not_reported", now, detail="vgx/vgy stayed at zero during lateral commands")
                return motion_reported
            values = self.store.snapshot().values
            if values is not None and (values["vgx"] or values["vgy"]):
                motion_reported = True
            detection = self.detection
            # ホバリング中に取得したフレームの推論が移動開始後に終わっても使わない。
            if detection is not None and detection.captured_at <= first_send:
                detection = None
            confidence = detection.lowest_confidence if detection is not None else None
            low_confidence = confidence is not None and confidence < self.options.slow_conf
            slow = now < slow_until or low_confidence
            mode = "slow" if slow else "normal"
            mode_changed = mode != self.mode
            if now >= next_send or mode_changed:
                if self.cancel_requested.is_set():
                    raise TrialStopped("Operator cancelled")
                lateral = self.options.slow_rc if slow else self.options.normal_rc
                sent_at = self._send_rc(sign * lateral, mode, detection)
                if slow and mode_changed:
                    slow_until = sent_at + SLOW_HOLD_SECONDS
                next_send = sent_at + RC_INTERVAL_SECONDS
            time.sleep(CONTROL_POLL_SECONDS)

    def _land(self) -> None:
        self._state("LANDING")
        try:
            self._send_rc(0, "stop")
        except RuntimeError as exc:
            self._event("error", time.monotonic(), detail=str(exc))
        for attempt in range(2):
            try:
                self._action("land")
                self._possibly_airborne = False
                return
            except RuntimeError as exc:
                self._event("error", time.monotonic(), detail=str(exc))
                if attempt:
                    raise

    def _emergency_stop(self) -> None:
        self._state("EMERGENCY")
        try:
            sent = self._drone.client.send("emergency")
        except Exception as exc:
            self._event("error", time.monotonic(), detail=str(exc))
            sent = False
        event = "emergency_sent" if sent else "emergency_send_failed"
        self._event(event, time.monotonic())
        self.lateral_rc, self.mode = 0, "emergency"
        self.outcome = "Emergency command sent" if sent else "Emergency command send failed"

    def run(self) -> None:
        session = camera = None
        workers = []
        try:
            self.recording = TrialRecording(
                self.options.output, {key: str(value) if key in ("model", "output") else value
                                      for key, value in vars(self.options).items()}
            )
            self._state("CONNECTING")
            session = SdkStatusSession(self.store, self.recording, self.options.local_ip)
            self._drone = session.connect()
            if self.cancel_requested.is_set():
                raise TrialStopped("Operator cancelled before takeoff")
            camera = self._drone.camera
            if not camera.start_video_stream(display=False):
                raise RuntimeError("Could not start the Tello video stream")
            for name, target, args in (("camera", self._capture, (camera,)), ("yolo", self._infer, ())):
                worker = threading.Thread(name=f"experiment-{name}", target=target, args=args)
                worker.start()
                workers.append(worker)
            self._wait_before_takeoff()
            self._check_trial()
            self._possibly_airborne = True
            self._state("TAKEOFF")
            self._action("takeoff")
            self._state("HOVER")
            self._wait_with_checks(self.options.hover_seconds)
            if self._move():
                self.outcome = "Timed movement finished"
            else:
                self.outcome = "Timed movement finished; no horizontal motion reported"
        except EmergencyRequested:
            pass
        except TrialStopped as exc:
            self.outcome = str(exc)
        except Exception as exc:
            self.outcome = f"Trial failed: {exc}"
        finally:
            if self._possibly_airborne:
                try:
                    self._land()
                except EmergencyRequested:
                    self._emergency_stop()
                except Exception as exc:
                    self.outcome = f"{self.outcome}; landing unconfirmed: {exc}"
            if self.recording is not None:
                self._event("trial_end", time.monotonic(), detail=self.outcome)
                self._state("FINALIZING")
            self._stop_workers.set()
            with self._new_frame:
                self._new_frame.notify_all()
            for worker in workers:
                worker.join()
            try:
                if camera is not None:
                    camera.stop_video_stream()
            except Exception as exc:
                self.outcome += f"; video shutdown failed: {exc}"
            finally:
                try:
                    if session is not None:
                        session.close()
                except Exception as exc:
                    self.outcome += f"; connection shutdown failed: {exc}"
                if self.recording is not None:
                    self.recording.close(outcome=self.outcome)
                    if self.recording.error:
                        self.outcome += f"; {self.recording.error}"
            self.phase = "FINISHED"
