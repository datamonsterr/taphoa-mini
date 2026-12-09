"""Fine-tune a class-agnostic YOLO11s/n edge detector at 640 px and export it (issue #502, W1).

Data: W2 detector corpus (1,960 Phase-3 cut-paste + 280 ``photoreal_train`` scenes, 100 synthetic
validation scenes). No ``val_dev`` / ``locked_test`` / ``unseen_index_test`` image is used.
Export: ONNX opset 17, static 1x3x640x640 input, NMS inside the graph (class-agnostic, one class),
output ``[1, 100, 6]`` = ``x1, y1, x2, y2, score, cls`` in letterboxed 640 px input coordinates.

    PY=~/.cache/taphoa-ml/venv-gpu-cu126/bin/python
    $PY ml/edge/train_detector.py train --name y11s_640 --weights <init.pt>
    $PY ml/edge/train_detector.py export --weights <run>/weights/best.pt
"""

from __future__ import annotations

import argparse
from pathlib import Path

CACHE = Path("/media/storage/cache/taphoa-ml")
DATA = CACHE / "opus_w2_detector_scale" / "corpus" / "hybrid" / "detector.yaml"
RUNS = CACHE / "edge_w1" / "detector_runs"
INIT = CACHE / "opus_w2_detector_scale" / "A_partial_epoch43" / "best.pt"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("train", "export"))
    parser.add_argument("--weights", type=Path, default=INIT)
    parser.add_argument("--data", type=Path, default=DATA)
    parser.add_argument("--name", default="y11s_640")
    parser.add_argument("--imgsz", type=int, default=640)
    parser.add_argument("--epochs", type=int, default=40)
    parser.add_argument("--batch", type=int, default=16)
    parser.add_argument("--lr0", type=float, default=0.0008)
    parser.add_argument("--conf", type=float, default=0.25, help="in-graph NMS score floor")
    parser.add_argument("--iou", type=float, default=0.30, help="in-graph NMS IoU")
    args = parser.parse_args()

    from ultralytics import YOLO

    model = YOLO(str(args.weights))
    if args.command == "train":
        model.train(
            data=str(args.data), imgsz=args.imgsz, epochs=args.epochs, batch=args.batch, workers=4,
            project=str(RUNS), name=args.name, exist_ok=True, amp=False, cache="ram", seed=502,
            optimizer="AdamW", lr0=args.lr0, lrf=0.05, cos_lr=True, warmup_epochs=1.0,
            mosaic=0.5, close_mosaic=8, fliplr=0.5, degrees=5.0, scale=0.5, hsv_v=0.4,
            single_cls=True, plots=False,
        )
    else:
        path = model.export(format="onnx", imgsz=args.imgsz, opset=17, nms=True, conf=args.conf,
                            iou=args.iou, agnostic_nms=True, max_det=100, simplify=True, dynamic=False, batch=1)
        print(path)


if __name__ == "__main__":
    main()
