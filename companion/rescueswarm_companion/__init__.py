"""RescueSwarm companion-computer survivor detection.

Runs on the scout's onboard Linux computer next to its camera. It never sends
a flight command: its only MAVLink use is *listening* to the autopilot for the
vehicle pose, and its only GCS interface is the detection endpoint.

    camera -> preprocess -> detector -> filter -> tracker -> geolocation
           -> evidence -> message (schema v1) -> outbox (SQLite) -> GCS uplink
"""

__version__ = "0.1.0"
SCHEMA_VERSION = "2"  # v2 (Stage E1): track_frames, track_best_confidence
