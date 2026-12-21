"""Stage E6: the companion's thresholds agree with the GCS rules (E0 item 3).

The companion and the GCS are configured separately. This holds the
companion's defaults *and* its deployment example to the GCS rules, so a
change on one side that silently breaks the other fails here:

* tracker ``min_hits`` == GCS ``min_track_frames``: fewer and every track the
  companion sends would be refused as TRACK_TOO_SHORT; more and the GCS rule
  is weaker than the evidence actually sent;
* companion ``min_score`` <= GCS ``min_confidence``: the companion never hides
  a detection the GCS would accept. Detections between the two are sent,
  refused by the GCS and recorded (visible in the evidence chain), by design.

Reads files only; no configuration is changed and nothing is loaded from .env.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import yaml

from app.core.config import SurvivorConfig

ROOT = Path(__file__).resolve().parents[2]
COMPANION = ROOT / "companion" / "rescueswarm_companion" / "config.py"
EXAMPLE = ROOT / "companion" / "deploy" / "companion.example.yaml"


def _companion_config_module():
    spec = importlib.util.spec_from_file_location("_companion_config_e6", COMPANION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve their module by name
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
    return module


def _sources():
    module = _companion_config_module()
    defaults = module.CompanionConfig()
    example = module.CompanionConfig.from_dict(
        yaml.safe_load(EXAMPLE.read_text(encoding="utf-8")) or {})
    return {"defaults": defaults, "deployment example": example}


def test_companion_track_length_equals_the_gcs_minimum() -> None:
    gcs = SurvivorConfig().min_track_frames
    for name, config in _sources().items():
        assert config.tracker.min_hits == gcs, (
            f"companion {name}: tracker.min_hits={config.tracker.min_hits} but the GCS "
            f"requires min_track_frames={gcs}")


def test_companion_never_hides_a_detection_the_gcs_would_accept() -> None:
    gcs = SurvivorConfig().min_confidence
    for name, config in _sources().items():
        assert config.filter.min_score <= gcs, (
            f"companion {name}: filter.min_score={config.filter.min_score} drops detections "
            f"the GCS would accept (min_confidence={gcs})")
