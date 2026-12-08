"""
logger.py - Structured JSON logger for full pipeline observability.
"""
import json
import logging
import sys
from datetime import datetime
from pathlib import Path
from engine.run_workspace import artifact_path


if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


class StructuredLogger:
    """Emits JSON log lines for machine-parseable observability."""

    def __init__(self, agent_name: str, log_dir: str = "output/logs"):
        self.agent_name = agent_name
        self.log_dir = Path(log_dir)
        self.log_file = self.log_dir / f"pipeline_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jsonl"

    def _write(self, level: str, event: str, **kwargs):
        entry = {
            "ts": datetime.now().isoformat(),
            "agent": self.agent_name,
            "level": level,
            "event": event,
            **kwargs
        }
        line = json.dumps(entry, ensure_ascii=False)
        msg = f"[{level}] [{self.agent_name}] {event}" + (f" | {kwargs}" if kwargs else "")
        try:
            print(msg)
        except UnicodeEncodeError:
            encoding = sys.stdout.encoding or "utf-8"
            print(msg.encode(encoding, errors="replace").decode(encoding, errors="replace"))
        try:
            output_file = artifact_path(self.log_file)
        except ValueError:
            return  # A rejected/corrupt owner must not receive even diagnostic writes.
        output_file.parent.mkdir(parents=True, exist_ok=True)
        with open(output_file, "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def debug(self, event: str, **kwargs):
        self._write("DEBUG", event, **kwargs)

    def info(self, event: str, **kwargs):
        self._write("INFO", event, **kwargs)

    def warning(self, event: str, **kwargs):
        self._write("WARN", event, **kwargs)

    def error(self, event: str, **kwargs):
        self._write("ERROR", event, **kwargs)

    def success(self, event: str, **kwargs):
        self._write("OK", event, **kwargs)
