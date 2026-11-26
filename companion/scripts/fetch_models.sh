#!/usr/bin/env sh
# Fetch the YOLOX ONNX models (Apache-2.0, Megvii-BaseDetection/YOLOX release 0.1.1rc0)
# and the COCO test photo used by the model-inference test. Verifies SHA-256.
set -eu
cd "$(dirname "$0")/.."
mkdir -p models testdata
base=https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0
curl -fL -o models/yolox_nano.onnx "$base/yolox_nano.onnx"
curl -fL -o models/yolox_s.onnx "$base/yolox_s.onnx"
curl -fL -o testdata/coco_000000397133.jpg http://images.cocodataset.org/val2017/000000397133.jpg
sha256sum -c <<SUMS
c789161ed43c8269fcd4e67c67eeeb4e80c622da2eb296a20bc6007bd18a0b7d  models/yolox_nano.onnx
c5c2d13e59ae883e6af3b45daea64af4833a4951c92d116ec270d9ddbe998063  models/yolox_s.onnx
09e1d25c75f7879bdaa69c327fece5cabacd53939c8c2ef9e87f1c97a2e478c4  testdata/coco_000000397133.jpg
SUMS
