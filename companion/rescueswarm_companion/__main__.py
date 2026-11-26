"""Command line.

    python -m rescueswarm_companion run   --config companion.yaml
    python -m rescueswarm_companion bench --model models/yolox_nano.onnx --size 416 \
        --images testdata/ [--frames 50]
    python -m rescueswarm_companion outbox --config companion.yaml

``run``    camera -> pipeline -> outbox, and a separate uplink thread to the GCS.
``bench``  measured inference latency on *these* images on *this* machine;
           numbers from a laptop say nothing about a Jetson or a Pi.
``outbox`` counts of queued / sent / rejected events.
"""

from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import threading
import time
from pathlib import Path

log = logging.getLogger("rescueswarm_companion")


def _run(args: argparse.Namespace) -> int:
    from rescueswarm_companion.camera import open_camera
    from rescueswarm_companion.config import CompanionConfig
    from rescueswarm_companion.detector import build_detector
    from rescueswarm_companion.health import host_health
    from rescueswarm_companion.outbox import Outbox
    from rescueswarm_companion.pipeline import DetectionPipeline
    from rescueswarm_companion.pose import MavlinkPoseSource, StaticPoseSource
    from rescueswarm_companion.uplink import GcsUplink

    cfg = CompanionConfig.load(args.config)
    up = cfg.uplink
    api_key = Path(up.api_key_file).read_text(encoding="utf-8").strip()
    outbox = Outbox(up.outbox_path, up.retry_initial_s, up.retry_max_s, up.max_attempts)
    pose = (MavlinkPoseSource(cfg.pose.endpoint, cfg.pose.system_id, cfg.pose.max_pose_age_s)
            if cfg.pose.kind == "mavlink" else StaticPoseSource(**cfg.pose.static))
    detector = build_detector(cfg.detector)
    camera = open_camera(cfg.camera)
    pipeline = DetectionPipeline(cfg, detector, pose, outbox, up.drone_id)
    uplink = GcsUplink(up.gcs_url, up.drone_id, api_key, outbox,
                       verify=up.ca_file or up.verify_tls, timeout_s=up.timeout_s)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())

    def send_loop() -> None:
        while not stop.is_set():
            try:
                uplink.flush()
            except Exception:
                log.exception("uplink pass failed")
            stop.wait(1.0)

    threading.Thread(target=send_loop, daemon=True, name="uplink").start()
    last_health = 0.0
    log.info("running: drone %s camera %s model %s", up.drone_id, cfg.camera.camera_id,
             detector.name)
    try:
        for frame in camera.frames():
            if stop.is_set():
                break
            pipeline.process(frame)
            if time.monotonic() - last_health > cfg.health_interval_s:
                last_health = time.monotonic()
                log.info("health %s", json.dumps({
                    "host": host_health(), "camera": camera.health.__dict__,
                    "pose": pose.health(), "outbox": outbox.counts(),
                    "pipeline": pipeline.metrics.summary(), "uplink": {
                        k: v for k, v in uplink.stats.items() if k != "latency_ms"}},
                    default=str))
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        camera.close()
        pose.close()
        uplink.close()
        outbox.close()
    return 0


def _bench(args: argparse.Namespace) -> int:
    import numpy as np
    from PIL import Image

    from rescueswarm_companion.config import DetectorConfig
    from rescueswarm_companion.detector import YoloxOnnxDetector
    from rescueswarm_companion.health import host_health

    det = YoloxOnnxDetector(DetectorConfig(model_path=args.model, input_size=args.size,
                                           tile_size=args.tile))
    paths = sorted(p for p in Path(args.images).iterdir()
                   if p.suffix.lower() in (".jpg", ".jpeg", ".png"))
    images = [np.asarray(Image.open(p).convert("RGB")) for p in paths]
    if not images:
        print("no images")
        return 1
    det.detect(images[0])  # warm-up
    times, found = [], []
    for i in range(args.frames):
        img = images[i % len(images)]
        t = time.perf_counter()
        out = det.detect(img, args.min_score)
        times.append((time.perf_counter() - t) * 1000)
        found.append(len(out))
    times.sort()
    print(json.dumps({
        "model": args.model, "input_size": args.size, "tile": args.tile,
        "providers": det.providers, "images": [p.name for p in paths], "frames": args.frames,
        "latency_ms": {"mean": round(sum(times) / len(times), 2),
                       "p50": round(times[len(times) // 2], 2),
                       "p95": round(times[int(len(times) * 0.95) - 1], 2),
                       "max": round(times[-1], 2)},
        "fps": round(1000 / (sum(times) / len(times)), 1),
        "persons_per_frame": found[: len(images)], "host": host_health()}, indent=2))
    return 0


def _outbox(args: argparse.Namespace) -> int:
    from rescueswarm_companion.config import CompanionConfig
    from rescueswarm_companion.outbox import Outbox

    cfg = CompanionConfig.load(args.config)
    print(json.dumps(Outbox(cfg.uplink.outbox_path).counts()))
    return 0


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    p = argparse.ArgumentParser(prog="rescueswarm_companion")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--config", required=True)
    b = sub.add_parser("bench")
    b.add_argument("--model", required=True)
    b.add_argument("--size", type=int, default=416)
    b.add_argument("--tile", type=int, default=0)
    b.add_argument("--images", required=True)
    b.add_argument("--frames", type=int, default=50)
    b.add_argument("--min-score", type=float, default=0.25)
    o = sub.add_parser("outbox")
    o.add_argument("--config", required=True)
    args = p.parse_args()
    sys.exit({"run": _run, "bench": _bench, "outbox": _outbox}[args.cmd](args))


if __name__ == "__main__":
    main()
