"""Best-available date resolution for catalog rows (GSD-301).

One priority order everywhere: a user correction override first, then EXIF,
then filename, then folder month.  The Python resolver and the SQL expression
below encode the same priority so month aggregates, On-This-Day grouping and
the neighbor-day strip never disagree about which date a frame belongs to.

User corrections are recorded, never pushed back into originals: the catalog
column and the session manifest hold the corrected date.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

#: Labels allowed in ``files.corrected_source`` (schema v3).
DATE_SOURCES = ("user-uniform", "user-frame", "exif", "filename", "folder")

#: Sources that represent an explicit user correction.
USER_SOURCES = frozenset({"user-uniform", "user-frame"})

#: Sources trusted enough to show a frame on a day without a date-fix flag.
#: Mirrors the ``confidence_label`` threshold: a date is trusted when its
#: confidence is "high" (>= 0.9) and the year is plausible.
TRUSTED_SOURCES = frozenset({"user-uniform", "user-frame", "exif", "filename"})

#: Plain-language label per date source, for the On This Day view.
DATE_SOURCE_LABELS = {
    "user-uniform": "user corrected (roll)",
    "user-frame": "user corrected (frame)",
    "exif": "camera date",
    "filename": "filename date",
    "folder": "folder month (guess)",
}

#: Default confidence per source before the epoch-year guard is applied.
SOURCE_CONFIDENCE = {
    "user-uniform": 1.0,
    "user-frame": 1.0,
    "exif": 0.95,
    "filename": 0.9,
    "folder": 0.4,
}

#: Years that read as camera-clock epoch leftovers, not real captures.
EPOCH_LOOKING_YEARS = frozenset({1, 1969, 1970})

CONFIDENCE_LOW = 0.1

#: Resolution priority as (source, column) pairs, applied after user overrides.
_FALLBACK_ORDER = (
    ("exif", "exif_dt"),
    ("filename", "filename_dt"),
    ("folder", "folder_dt"),
)

#: SQL mirror of :func:`resolve_date`; used verbatim by the bucket queries.
SQL_RESOLVED_DT = """
CASE
    WHEN corrected_source IN ('user-uniform', 'user-frame') AND corrected_dt IS NOT NULL
        THEN corrected_dt
    WHEN exif_dt IS NOT NULL THEN exif_dt
    WHEN filename_dt IS NOT NULL THEN filename_dt
    WHEN folder_dt IS NOT NULL THEN folder_dt
    ELSE corrected_dt
END
""".strip()

SQL_RESOLVED_SOURCE = """
CASE
    WHEN corrected_source IN ('user-uniform', 'user-frame') AND corrected_dt IS NOT NULL
        THEN corrected_source
    WHEN exif_dt IS NOT NULL THEN 'exif'
    WHEN filename_dt IS NOT NULL THEN 'filename'
    WHEN folder_dt IS NOT NULL THEN 'folder'
    ELSE corrected_source
END
""".strip()


def sql_trusted_condition(dt_expr: str, source_expr: str) -> str:
    """SQL mirror of "this resolved date is trusted" (confidence label high).

    A date is trusted when the source is one of :data:`TRUSTED_SOURCES` and
    the year is plausible (not an epoch leftover, not in the future).  This
    mirrors :func:`_confidence_for` so coverage counts agree with the
    per-frame confidence labels.
    """
    epoch_years = ", ".join(str(year) for year in sorted(EPOCH_LOOKING_YEARS))
    sources = ", ".join(f"'{source}'" for source in sorted(TRUSTED_SOURCES))
    year = f"CAST(substr({dt_expr}, 1, 4) AS INTEGER)"
    return (
        f"({dt_expr} IS NOT NULL AND {dt_expr} != '' "
        f"AND {source_expr} IN ({sources}) "
        f"AND {year} BETWEEN 1900 AND CAST(strftime('%Y', 'now') AS INTEGER) + 1 "
        f"AND {year} NOT IN ({epoch_years}))"
    )


def date_source_label(source: str | None) -> str:
    """Plain-language label for a date source (for the On This Day view)."""
    if not source:
        return "no date"
    return DATE_SOURCE_LABELS.get(source, str(source))


def is_trusted_date(resolved: ResolvedDate) -> bool:
    """True when a resolved date comes from a trusted source with high confidence."""
    return bool(
        resolved.dt
        and resolved.source in TRUSTED_SOURCES
        and resolved.label == "high"
    )


@dataclass(frozen=True)
class ResolvedDate:
    """Best-available capture date for one catalog row."""

    dt: str | None  # normalized ISO 'YYYY-MM-DDTHH:MM:SS' (or date-only fallback)
    source: str | None
    confidence: float | None
    label: str | None  # 'high' | 'medium' | 'low'

    def as_dict(self) -> dict[str, Any]:
        return {
            "dt": self.dt,
            "source": self.source,
            "confidence": self.confidence,
            "label": self.label,
        }


def normalize_dt(value: str | None) -> str | None:
    """Normalize a stored datetime string to 'YYYY-MM-DDTHH:MM:SS'.

    Accepts ISO with 'T' or space, EXIF ':' separators, and bare dates (which
    become midnight).  Returns None when the value is missing or unparseable.
    """
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    head = text.replace("/", "-")
    if len(head) >= 10 and head[4] == ":" and head[7] == ":":
        head = head[:4] + "-" + head[5:7] + "-" + text[8:]
    head = head.replace(" ", "T", 1) if " " in head[:11] else head
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(head[:19], fmt)
        except ValueError:
            continue
        return dt.strftime("%Y-%m-%dT%H:%M:%S")
    return None


def parse_dt(value: str) -> datetime:
    """Parse a normalized or raw datetime string into a naive datetime."""
    normalized = normalize_dt(value)
    if normalized is None:
        raise ValueError(f"bad datetime {value!r}: want ISO 'YYYY-MM-DD HH:MM[:SS]'")
    return datetime.strptime(normalized, "%Y-%m-%dT%H:%M:%S")


def confidence_label(confidence: float | None) -> str | None:
    if confidence is None:
        return None
    if confidence >= 0.9:
        return "high"
    if confidence >= 0.4:
        return "medium"
    return "low"


def _confidence_for(source: str, dt: str, stored: float | None) -> float:
    base = stored if stored is not None else SOURCE_CONFIDENCE.get(source, CONFIDENCE_LOW)
    year = int(dt[:4]) if dt[:4].isdigit() else 0
    # Epoch leftovers and implausible future years cannot be trusted dates.
    if (
        year in EPOCH_LOOKING_YEARS
        or year < 1900
        or year > datetime.now().year + 1
    ):
        return CONFIDENCE_LOW
    return float(base)


def resolve_date(row: Mapping[str, Any]) -> ResolvedDate:
    """Pick the best-available date for one catalog row.

    Priority: user override (``corrected_source`` in USER_SOURCES), then
    ``exif_dt``, ``filename_dt``, ``folder_dt``, then any leftover
    ``corrected_dt``.  Surfaces the source label and a confidence value.
    """
    corrected_dt = normalize_dt(row.get("corrected_dt"))
    corrected_source = row.get("corrected_source")
    stored_conf = row.get("confidence")
    stored_conf = float(stored_conf) if stored_conf is not None else None

    if corrected_dt and corrected_source in USER_SOURCES:
        conf = _confidence_for(str(corrected_source), corrected_dt, stored_conf)
        return ResolvedDate(corrected_dt, str(corrected_source), conf, confidence_label(conf))

    for source, column in _FALLBACK_ORDER:
        dt = normalize_dt(row.get(column))
        if dt is None:
            continue
        stored = stored_conf if corrected_source == source else None
        conf = _confidence_for(source, dt, stored)
        return ResolvedDate(dt, source, conf, confidence_label(conf))

    if corrected_dt:
        source = str(corrected_source or "filename")
        conf = _confidence_for(source, corrected_dt, stored_conf)
        return ResolvedDate(corrected_dt, source, conf, confidence_label(conf))

    return ResolvedDate(None, None, None, None)


def resolve_dt(value: str, offset_seconds: int) -> str:
    """Shift a normalized datetime string by ``offset_seconds``."""
    from datetime import timedelta

    shifted = parse_dt(value) + timedelta(seconds=int(offset_seconds))
    return shifted.strftime("%Y-%m-%dT%H:%M:%S")
