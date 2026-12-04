"""試行内の映像、検出結果、飛行データを共通の時刻で記録する。"""

from __future__ import annotations

import csv
import json
import queue
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import mkdtemp

import cv2


STATUS_FIELDS = ("pitch", "roll", "yaw", "h", "tof", "vgx", "vgy", "vgz", "bat")
VIDEO_NAMES = {"raw": "camera.mp4", "annotated": "detections.mp4"}
CSV_FIELDS = (
    "trial_number", "event", "elapsed_s", "host_time_iso", "phase", "frame_id", "video_frame_index",
    "source_elapsed_s", "persons_json", "mode", "lateral_rc", "inference_to_command_s",
    *STATUS_FIELDS, "detail",
)
CREATE_TRIALS_TABLE = """CREATE TABLE IF NOT EXISTS trials (
    number INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    direction TEXT NOT NULL,
    temporary_path TEXT NOT NULL UNIQUE,
    final_path TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    outcome TEXT
)"""


# 旧台帳の姿勢ラベルと採番履歴を保ちながら、新規行では姿勢の省略を許す。
def _prepare_trial_table(ledger: sqlite3.Connection) -> None:
    ledger.execute(CREATE_TRIALS_TABLE)
    required_posture = ledger.execute(
        "SELECT 1 FROM pragma_table_info('trials') WHERE name = 'posture' AND [notnull] = 1"
    ).fetchone()
    if required_posture is None:
        return

    previous_sequence = ledger.execute("SELECT seq FROM sqlite_sequence WHERE name = 'trials'").fetchone()
    ledger.execute("ALTER TABLE trials RENAME TO trials_with_required_posture")
    ledger.execute(CREATE_TRIALS_TABLE)
    ledger.execute("ALTER TABLE trials ADD COLUMN posture TEXT")
    ledger.execute("""INSERT INTO trials
        (number, started_at, direction, temporary_path, final_path, status, outcome, posture)
        SELECT number, started_at, direction, temporary_path, final_path, status, outcome, posture
        FROM trials_with_required_posture""")
    ledger.execute("DROP TABLE trials_with_required_posture")
    if previous_sequence is not None:
        ledger.execute("DELETE FROM sqlite_sequence WHERE name = 'trials'")
        ledger.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('trials', ?)", previous_sequence)


class TrialRecording:
    def __init__(self, output: Path, settings: dict) -> None:
        self._start_time = time.monotonic()
        self._wall_time = datetime.now().astimezone()
        output = output.resolve()
        self._output = output
        self._ledger = output / "trial_index.sqlite3"
        self._settings = settings.copy()
        self._settings.pop("posture", None)
        previews = output / "previews"
        previews.mkdir(parents=True, exist_ok=True)
        prefix = self._wall_time.strftime("preview_%Y%m%d_%H%M%S_")
        self.directory = Path(mkdtemp(prefix=prefix, dir=previews))
        self.trial_number = None
        self._final_directory = None
        self._pending = queue.Queue(maxsize=96)
        self._closed = threading.Event()
        self._writer_failed = threading.Event()
        self.ready = threading.Event()
        self.error = None
        self._thread = threading.Thread(target=self._write, name="experiment-recording")
        self.event("settings", self._start_time, detail=json.dumps(self._settings, ensure_ascii=False))
        self._thread.start()

    def start_trial(self) -> None:
        if self.trial_number is not None:
            return
        started = datetime.now().astimezone()
        temporary_path = self.directory.relative_to(self._output).as_posix()
        with closing(sqlite3.connect(self._ledger)) as ledger, ledger:
            # 台帳の移行と試行番号の割り当てをまとめて確定する。
            ledger.execute("BEGIN IMMEDIATE")
            _prepare_trial_table(ledger)
            direction = self._settings["direction"]
            cursor = ledger.execute("""INSERT INTO trials (started_at, direction, temporary_path)
                                       VALUES (?, ?, ?)""",
                                    (started.isoformat(timespec="seconds"), direction, temporary_path))
            number = cursor.lastrowid
            stamp = started.strftime("%Y%m%d_%H%M%S")
            folder = f"trial_{number:04d}_{stamp}_{direction}"
            ledger.execute("UPDATE trials SET final_path = ? WHERE number = ?", (folder, number))
        self._final_directory = self._output / folder
        self.trial_number = number

    def _elapsed(self, timestamp: float) -> float:
        return round(timestamp - self._start_time, 6)

    def _submit(self, row: dict, image=None) -> None:
        if self._writer_failed.is_set() or self._closed.is_set():
            return
        # 映像の書き込みが遅れても、停止指令などのログ用にキューの空きを残す。
        if image is not None and (self.error or self._pending.qsize() >= 64):
            self.error = self.error or "Recording queue is full. Trial data are incomplete."
            return
        try:
            self._pending.put_nowait((row, image))
        except queue.Full:
            self.error = "Recording queue is full. Trial data are incomplete."

    def event(self, event: str, timestamp: float, *, image=None, **fields) -> None:
        elapsed = self._elapsed(timestamp)
        wall = self._wall_time + timedelta(seconds=elapsed)
        self._submit(dict(event=event, elapsed_s=elapsed,
                          host_time_iso=wall.isoformat(timespec="milliseconds"), **fields), image)

    def status(self, iso: str, timestamp: float, values) -> None:
        # SdkStatusSessionから有効な状態パケットを受信するたびに呼ばれる。
        self._submit(dict(event="telemetry", elapsed_s=self._elapsed(timestamp),
                          host_time_iso=iso, **{key: values[key] for key in STATUS_FIELDS}))

    def frame(self, kind: str, frame_id: int, timestamp: float, image, phase: str) -> None:
        self.event(kind, timestamp, image=image, phase=phase, frame_id=frame_id)

    def inference(self, frame_id: int, captured: float, timestamp: float, boxes, phase: str) -> None:
        self.event("inference", timestamp, phase=phase, frame_id=frame_id,
                   source_elapsed_s=self._elapsed(captured), persons_json=json.dumps(boxes))

    def _write(self) -> None:
        videos = {}
        indices = {"raw": 0, "annotated": 0}
        # MP4の再生レートは固定とし、取得間隔と照合にはCSVの時刻を使う。
        rates = {"raw": 30.0, "annotated": 10.0}
        size = None
        try:
            with (self.directory / "trial.csv").open("x", encoding="utf-8", newline="") as file:
                writer = csv.DictWriter(file, fieldnames=CSV_FIELDS)
                writer.writeheader()
                while True:
                    try:
                        row, image = self._pending.get(timeout=0.1)
                    except queue.Empty:
                        if self._closed.is_set():
                            break
                        continue
                    if image is not None:
                        height, width = image.shape[:2]
                        if size is None:
                            size = (width, height)
                            for kind, name in VIDEO_NAMES.items():
                                video = cv2.VideoWriter(str(self.directory / name),
                                                        cv2.VideoWriter_fourcc(*"mp4v"),
                                                        rates[kind], size)
                                videos[kind] = video
                                if not video.isOpened():
                                    raise RuntimeError(f"Could not open {name}")
                        if size != (width, height):
                            raise RuntimeError("Camera frame size changed during recording")
                        kind = row["event"]
                        videos[kind].write(image)
                        row["video_frame_index"] = indices[kind]
                        indices[kind] += 1
                    row["trial_number"] = self.trial_number
                    writer.writerow(row)
                    if all(indices.values()):
                        self.ready.set()
                    if row["event"] == "phase":
                        file.flush()
        except Exception as exc:
            self.error = f"Recording failed: {exc}"
            self._writer_failed.set()
        finally:
            for video in videos.values():
                video.release()

    def _publish(self) -> None:
        if self.directory == self._final_directory:
            return
        prefix = f"trial_{self.trial_number:04d}"
        source_csv = self.directory / "trial.csv"
        numbered_csv = self.directory / f"{prefix}.csv"
        if source_csv.exists():
            # 開始ボタンを押す前に記録した行にも、確定した試行番号を付ける。
            temporary_csv = self.directory / "numbered.csv.tmp"
            with source_csv.open(encoding="utf-8", newline="") as source, \
                    temporary_csv.open("w", encoding="utf-8", newline="") as target:
                reader = csv.DictReader(source)
                writer = csv.DictWriter(target, fieldnames=CSV_FIELDS)
                writer.writeheader()
                for row in reader:
                    row["trial_number"] = self.trial_number
                    writer.writerow(row)
            temporary_csv.replace(numbered_csv)
            source_csv.unlink()
        missing = [] if numbered_csv.is_file() else [numbered_csv.name]
        for name in VIDEO_NAMES.values():
            path = self.directory / name
            numbered_video = self.directory / f"{prefix}_{name}"
            if path.exists():
                path.rename(numbered_video)
            elif not numbered_video.is_file():
                missing.append(numbered_video.name)
        # Windowsで移動できるよう、録画・CSVを閉じてから公開フォルダに移す。
        self.directory = self.directory.rename(self._final_directory)
        if missing:
            raise FileNotFoundError(f"Missing files: {', '.join(missing)}")

    def close(self, outcome: str = "") -> None:
        # 入力スレッドと状態受信が終わってからキューを空にする。
        self._closed.set()
        self._thread.join()
        if self.trial_number is None:
            return
        try:
            self._publish()
        except (OSError, UnicodeError, csv.Error) as exc:
            message = f"Could not finalize trial files: {exc}"
            self.error = f"{self.error}; {message}" if self.error else message
        status = "incomplete" if self.error else "saved"
        detail = f"{outcome}; {self.error}" if outcome and self.error else outcome or self.error
        try:
            with closing(sqlite3.connect(self._ledger)) as ledger, ledger:
                ledger.execute("UPDATE trials SET status = ?, outcome = ? WHERE number = ?",
                               (status, detail, self.trial_number))
        except sqlite3.Error as exc:
            message = f"Could not update the trial ledger: {exc}"
            self.error = f"{self.error}; {message}" if self.error else message
