"""Keep Packet's live service credential separate from the migration file."""
from __future__ import annotations

import io
import os
from pathlib import Path

from dotenv.parser import parse_stream


NAME = "PACKET_API_KEY"


def service_key():
    value = os.environ.get(NAME, "")
    if (not value or not value.isascii() or not value.isprintable()
            or any(ch.isspace() for ch in value) or value.startswith(("PASTE_", "'", '"'))):
        return ""
    return value


def bindings(text):
    # Parse complete assignments, including quoted multiline values and exports.
    for binding in parse_stream(io.StringIO(text.lstrip("\ufeff"))):
        if binding.error:
            raise ValueError("Invalid recovery configuration")
        yield binding


def recovery_env(text):
    result = "".join(b.original.string for b in bindings(text)
                     if (b.key or "").upper() != NAME)
    key = service_key()
    if key and key in result:
        raise ValueError("Service credential found in recovery configuration")
    return result


def source_status(directory):
    """Report only provenance. Never persist a credential, suffix or hash."""
    key = service_key()
    status = {"source": "service_variable" if key else "unavailable",
              "file_fallback": False, "different_from_file": None}
    path = Path(os.environ.get("ARB_ENV_FILE", str(directory / ".env")))
    if key and path.is_file():
        try:
            previous = [entry.value.strip() for entry in bindings(path.read_text(encoding="utf-8-sig"))
                        if (entry.key or "").upper() == NAME and entry.value]
            if previous:
                status["different_from_file"] = key not in previous
        except (OSError, ValueError):
            pass
    return status
