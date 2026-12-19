"""Append-only log minimo delle candidature, privo di dati sensibili."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any


DEFAULT_CANDIDATURE_LOG = Path("output") / "candidature.jsonl"
_SENSITIVE_KEYS = (
    "password", "passwd", "secret", "token", "api_key", "apikey",
    "email", "telefono", "phone", "documento", "ssn", "birth",
)


def append_candidature(
    url: str = "",
    azienda: str = "",
    cv_usato: str = "",
    esito_stop: str = "",
    *,
    path: str | Path = DEFAULT_CANDIDATURE_LOG,
    timestamp: str | None = None,
) -> Path:
    """Append one safe candidature record; never accepts or stores extra fields."""
    payload = {
        "timestamp": timestamp or datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "url": str(url or ""),
        "azienda": str(azienda or ""),
        "cv_usato": str(cv_usato or ""),
        "esito_stop": str(esito_stop or ""),
    }
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
    return destination


def append_candidature_log(path: str | Path, **fields: Any) -> Path:
    """Convenience wrapper for tests and callers using keyword fields."""
    allowed = ("url", "azienda", "cv_usato", "esito_stop", "timestamp")
    safe_fields = {
        key: value for key, value in fields.items()
        if key in allowed and key not in _SENSITIVE_KEYS
    }
    return append_candidature(path=path, **safe_fields)


def log_candidature(*args: Any, **kwargs: Any) -> Path:
    return append_candidature(*args, **kwargs)


append_candidatura = append_candidature
