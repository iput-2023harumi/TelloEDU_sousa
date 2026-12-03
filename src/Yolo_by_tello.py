"""Tello EDUの映像にYOLOの人物検出結果を重ねて表示する"""

from __future__ import annotations

import argparse
import sys
from typing import Optional

import torch
from ultralytics import YOLO
from PySide6.QtWidgets import QApplication

from tello_video_preview import VideoPreviewWindow


class PersonDetector:
    """YOLOを使い、フレーム内の人物だけを検出する"""

    def __init__(self, model_path: str) -> None:
        self.model_path = model_path
        self.model = None
        self.device = 0 if torch.cuda.is_available() else "cpu"

    def __call__(self, frame):
        if self.model is None:
            self.model = YOLO(self.model_path)
            if self.device == 0:
                print(f"YOLO device: {torch.cuda.get_device_name(0)}")
            else:
                print("YOLO device: CPU (CUDA is unavailable)")

        result = self.model.predict(
            source=frame,
            classes=[0],
            device=self.device,
            verbose=False,
        )[0]
        return result.plot()


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run YOLO person detection on the Tello EDU video stream."
    )
    parser.add_argument(
        "--model",
        default="yolo26n.pt",
        help="YOLO model weights (default: yolo26n.pt).",
    )
    parser.add_argument(
        "--local-ip",
        help="Local PC IP on the Tello Wi-Fi adapter, for example 192.168.10.2.",
    )
    args = parser.parse_args(argv)

    app = QApplication(sys.argv[:1])
    detector = PersonDetector(args.model)
    window = VideoPreviewWindow(
        local_ip=args.local_ip,
        frame_processor=detector,
        window_title="Tello EDU YOLO Person Detection",
    )
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
