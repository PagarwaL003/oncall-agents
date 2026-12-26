import os

# Unit tests never export telemetry or need a collector.
os.environ.setdefault("TELEMETRY", "off")
