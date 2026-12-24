"""Session folder model and session.yaml."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

import yaml

SESSION_FILENAME = "session.yaml"
RAW_DIR = "raw"
PROOF_NEUTRAL_DIR = "proof/neutral"
SELECTS_DIR = "selects"
REJECTS_DIR = "rejects"
EXPORT_PRINT_DIR = "export/print"
EXPORT_WEB_DIR = "export/web"
LOGS_DIR = "logs"
GRADED_DIR = "graded"  # intermediate full-res graded JPEG before meta/export split

# Dual-variant layout (GSD-308): every kept frame gets a monochrome grade
# (session.stock, tune overlay allowed) and a color grade (session.color_stock,
# no tune overlay).  Sessions without a color_stock stay on the flat legacy
# layout, exactly as before.
VARIANT_MONO = "mono"
VARIANT_COLOR = "color"
VARIANTS = (VARIANT_MONO, VARIANT_COLOR)
OUTPUT_KINDS = {"graded": GRADED_DIR, "print": EXPORT_PRINT_DIR, "web": EXPORT_WEB_DIR}
EXPORT_SUFFIXES = ("_print", "_web")


def frame_stem(path: Path | str) -> str:
    """Frame stem from a graded or exported JPEG name (drops _print/_web)."""
    stem = (path.stem if isinstance(path, Path) else Path(path).stem)
    for suffix in EXPORT_SUFFIXES:
        stem = stem.removesuffix(suffix)
    return stem


def list_jpegs(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    return sorted(directory.glob("*.jpg")) + sorted(directory.glob("*.JPG"))


@dataclass
class SessionStages:
    imported: bool = False
    proofed: bool = False
    graded: bool = False
    meta_applied: bool = False
    exported: bool = False


def _cooling_off_override(value: Any) -> int | None:
    """Per-shoot cooling-off override: junk is ignored (falls back to config)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return None


@dataclass
class Session:
    name: str
    date: str  # YYYY-MM-DD
    path: str  # absolute session dir
    camera: str = "X-E3"
    stock: str = "acros"
    # Color look for the second (color) variant, e.g. "pro-neg-hi" / "astia" /
    # "velvia".  None = legacy single-stock session: one grade, flat folders.
    color_stock: str | None = None
    source: str = ""
    source_mode: str = "copied"  # "copied" (new shoot) or "referenced" (backlog, in place)
    source_paths: dict[str, str] = field(default_factory=dict)  # stem -> absolute original
    keywords: list[str] = field(default_factory=list)
    gps: str | None = None  # "lat,lon" or None
    strip_gps: bool = False
    frame_gps: dict[str, str] = field(default_factory=dict)  # stem -> "lat,lon"
    frame_keywords: dict[str, list[str]] = field(default_factory=dict)  # stem -> tags
    # Per-shoot cooling-off override in days (GSD-306). None = use config.
    cooling_off_days: int | None = None
    time_shift: str | None = None  # normalized "+H:MM:SS" applied to capture dates
    original_first_dt: str | None = None  # EXIF of first RAF before correction
    corrected_first_dt: str | None = None  # user-confirmed capture datetime
    dt_offset_seconds: int = 0  # corrected - original, applied to all dts at import
    date_correction_source: str | None = None  # e.g. 'user-uniform' after a date correction
    date_correction_confidence: float | None = None
    frame_corrections: dict[str, dict] = field(default_factory=dict)  # stem -> {corrected_dt, source, confidence}
    stages: SessionStages = field(default_factory=SessionStages)
    counts: dict[str, int] = field(default_factory=dict)
    checksums: dict[str, str] = field(default_factory=dict)  # basename -> sha256
    sync: dict[str, Any] = field(default_factory=dict)  # NAS sync state + per-file manifest (GSD-303)
    raw_backup: dict[str, Any] = field(default_factory=dict)  # NAS RAW backup provenance (GSD-311)
    # Catalog provenance for frames resolved through the catalog (GSD-337):
    # catalog relative_path -> {source, relative_path, sha256, nas_path}.
    catalog_provenance: dict[str, dict[str, Any]] = field(default_factory=dict)
    created_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))

    def root(self) -> Path:
        return Path(self.path)

    def raw_dir(self) -> Path:
        return self.root() / RAW_DIR

    def proof_neutral_dir(self) -> Path:
        return self.root() / PROOF_NEUTRAL_DIR

    def selects_dir(self) -> Path:
        return self.root() / SELECTS_DIR

    def rejects_dir(self) -> Path:
        return self.root() / REJECTS_DIR

    def export_print_dir(self) -> Path:
        return self.root() / EXPORT_PRINT_DIR

    def export_web_dir(self) -> Path:
        return self.root() / EXPORT_WEB_DIR

    def logs_dir(self) -> Path:
        return self.root() / LOGS_DIR

    def graded_dir(self) -> Path:
        return self.root() / GRADED_DIR

    def dual_variant(self) -> bool:
        """True when this session carries a color stock (mono + color outputs)."""
        return bool((self.color_stock or "").strip())

    def variant_rel_dir(self, kind: str, variant: str | None = None) -> Path:
        """Relative folder for one output kind and variant.

        Dual sessions use ``<kind>/<variant>`` (graded/mono, export/print/color,
        ...). Legacy single-stock sessions keep the flat ``<kind>`` folder.
        This is the ONLY place the variant folder names live: the eventual
        Plex layout decision (GSD-304) changes this function and nothing else.
        """
        if kind not in OUTPUT_KINDS:
            raise ValueError(f"unknown output kind {kind!r}; want {sorted(OUTPUT_KINDS)}")
        base = Path(OUTPUT_KINDS[kind])
        if not self.dual_variant():
            return base
        return base / (variant or VARIANT_MONO)

    def variant_dirs(self, kind: str) -> dict[str, Path]:
        """Folder per variant for one output kind. Legacy = mono only."""
        if self.dual_variant():
            return {v: self.root() / self.variant_rel_dir(kind, v) for v in VARIANTS}
        return {VARIANT_MONO: self.root() / self.variant_rel_dir(kind, VARIANT_MONO)}

    def graded_variant_dir(self, variant: str = VARIANT_MONO) -> Path:
        return self.root() / self.variant_rel_dir("graded", variant)

    def export_print_variant_dir(self, variant: str = VARIANT_MONO) -> Path:
        return self.root() / self.variant_rel_dir("print", variant)

    def export_web_variant_dir(self, variant: str = VARIANT_MONO) -> Path:
        return self.root() / self.variant_rel_dir("web", variant)

    def output_counts(self) -> dict[str, int]:
        """Live counts for graded/export_print/export_web plus per variant.

        The bare keys (``graded``, ``export_print``, ``export_web``) keep the
        legacy meaning: how many frames have an output.  The ``_mono`` /
        ``_color`` keys count files in each variant folder (0 for color on a
        legacy single-stock session).
        """
        out: dict[str, int] = {}
        pairs = (("graded", "graded"), ("export_print", "print"), ("export_web", "web"))
        for name, kind in pairs:
            by_variant = {v: list_jpegs(d) for v, d in self.variant_dirs(kind).items()}
            frames = {frame_stem(p) for files in by_variant.values() for p in files}
            out[name] = len(frames)
            out[f"{name}_{VARIANT_MONO}"] = len(by_variant.get(VARIANT_MONO, []))
            out[f"{name}_{VARIANT_COLOR}"] = len(by_variant.get(VARIANT_COLOR, []))
        return out

    def ensure_dirs(self) -> None:
        for d in (
            self.raw_dir(),
            self.proof_neutral_dir(),
            self.selects_dir(),
            self.rejects_dir(),
            self.export_print_dir(),
            self.export_web_dir(),
            self.logs_dir(),
            self.graded_dir(),
        ):
            d.mkdir(parents=True, exist_ok=True)

    def list_raws(self) -> list[Path]:
        if self.source_mode == "referenced":
            # Backlog session: frames stay where they are (read-only originals).
            paths = [Path(p) for p in self.source_paths.values()]
            return sorted(
                (p for p in paths if p.is_file()), key=lambda p: p.name.lower()
            )
        files = sorted(self.raw_dir().glob("*.RAF")) + sorted(self.raw_dir().glob("*.raf"))
        # Copied stills from the sessionizer's JPG path land in raw/ too (GSD-333).
        extra_exts = (".cr2", ".CR2", ".nef", ".NEF", ".jpg", ".JPG", ".jpeg", ".JPEG")
        for ext in extra_exts:
            files += sorted(self.raw_dir().glob(f"*{ext}"))
        # de-dupe case
        seen: set[str] = set()
        out: list[Path] = []
        for p in files:
            key = p.name.lower()
            if key not in seen:
                seen.add(key)
                out.append(p)
        return out

    def select_stems(self) -> list[str] | None:
        """Return stems to process, or None meaning all raws."""
        sel = self.selects_dir()
        if not sel.is_dir():
            return None
        entries = [
            p
            for p in sel.iterdir()
            if p.is_file() or p.is_symlink()
        ]
        # ignore hidden and session junk
        entries = [p for p in entries if not p.name.startswith(".")]
        if not entries:
            return None
        stems: list[str] = []
        for p in entries:
            name = p.name
            # allow DSCF6123, full renamed stem, or foo.RAF
            stem = Path(name).stem
            # if someone dropped .jpg proofs, still use stem
            stems.append(stem)
        return sorted(set(stems))

    def reject_stems(self) -> set[str]:
        """Stems marked reject. Always excluded from grade/export targets."""
        rej = self.rejects_dir()
        if not rej.is_dir():
            return set()
        out: set[str] = set()
        for p in rej.iterdir():
            if p.name.startswith("."):
                continue
            if p.is_file() or p.is_symlink():
                out.add(Path(p.name).stem)
        return out

    def _is_rejected(self, stem: str, orig: str, rejected: set[str]) -> bool:
        return bool(rejected) and any(
            r == stem or r == orig or stem.endswith(r) for r in rejected
        )

    def target_raws(self) -> list[Path]:
        raws = self.list_raws()
        rejected = self.reject_stems()
        stems = self.select_stems()
        if stems is None:
            candidates = raws
        else:
            # match if select stem equals full stem or original DSCF part
            candidates = []
            for raw in raws:
                stem = raw.stem
                orig = stem.split("_")[-1] if "_" in stem else stem
                for s in stems:
                    if s == stem or s == orig or stem.endswith(s) or s in stem:
                        candidates.append(raw)
                        break
        if not rejected:
            return candidates
        out = []
        for raw in candidates:
            stem = raw.stem
            orig = stem.split("_")[-1] if "_" in stem else stem
            if not self._is_rejected(stem, orig, rejected):
                out.append(raw)
        return out

    def grading_raws(self) -> list[Path]:
        """All non-rejected RAWs, including both picked and undecided frames."""
        rejected = self.reject_stems()
        return [
            raw for raw in self.list_raws()
            if not self._is_rejected(
                raw.stem,
                raw.stem.split("_")[-1] if "_" in raw.stem else raw.stem,
                rejected,
            )
        ]

    def frame_locations(self) -> dict[str, dict[str, Any]]:
        """Per-frame RAW location, the FrameRef input (GSD-311).

        The local copy is preferred while it is present.  After an eviction the
        verified NAS copy is the accepted location, so frame resolution keeps
        working with the local ``raw/`` folder gone.
        """
        block = self.raw_backup or {}
        nas_dir = block.get("nas")
        verified = bool(block.get("verified"))
        out: dict[str, dict[str, Any]] = {}
        for raw in self.list_raws():
            out[raw.stem] = {
                "local": str(raw),
                "nas": f"{nas_dir}/{raw.name}" if nas_dir else None,
                "prefer": "local",
            }
        if verified and nas_dir:
            for name in self.checksums:
                stem = Path(name).stem
                if stem not in out:
                    out[stem] = {
                        "local": None,
                        "nas": f"{nas_dir}/{name}",
                        "prefer": "nas",
                    }
        return out

    def frame_raw_source(self, stem_or_name: str) -> dict[str, Any] | None:
        """One frame's RAW location: local copy first, verified NAS copy after."""
        name = Path(stem_or_name).name
        stem = Path(name).stem
        locs = self.frame_locations()
        if stem in locs:
            return locs[stem]
        for key, entry in locs.items():
            nas = entry.get("nas")
            if nas and Path(nas).name == f"{stem}{self.raw_suffix(name)}":
                return entry
            if key.endswith(stem) or stem.endswith(key):
                return entry
        return None

    @staticmethod
    def raw_suffix(name: str) -> str:
        return Path(name).suffix or ".RAF"

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Session:
        stages_data = data.get("stages") or {}
        stages = SessionStages(
            imported=bool(stages_data.get("imported")),
            proofed=bool(stages_data.get("proofed")),
            graded=bool(stages_data.get("graded")),
            meta_applied=bool(stages_data.get("meta_applied")),
            exported=bool(stages_data.get("exported")),
        )
        source_mode = str(data.get("source_mode") or "copied")
        if source_mode not in ("copied", "referenced"):
            raise ValueError(
                f"unknown source_mode {source_mode!r}; want 'copied' or 'referenced'"
            )
        return cls(
            name=str(data["name"]),
            date=str(data["date"]),
            path=str(data["path"]),
            camera=str(data.get("camera") or "X-E3"),
            stock=str(data.get("stock") or "acros"),
            color_stock=(
                str(data["color_stock"]).strip().lower()
                if str(data.get("color_stock") or "").strip()
                else None
            ),
            source=str(data.get("source") or ""),
            source_mode=source_mode,
            source_paths={
                str(k): str(v) for k, v in (data.get("source_paths") or {}).items()
            },
            keywords=list(data.get("keywords") or []),
            gps=data.get("gps"),
            strip_gps=bool(data.get("strip_gps") or False),
            frame_gps=dict(data.get("frame_gps") or {}),
            frame_keywords={k: list(v or []) for k, v in (data.get("frame_keywords") or {}).items()},
            cooling_off_days=_cooling_off_override(data.get("cooling_off_days")),
            time_shift=data.get("time_shift"),
            original_first_dt=data.get("original_first_dt"),
            corrected_first_dt=data.get("corrected_first_dt"),
            dt_offset_seconds=int(data.get("dt_offset_seconds") or 0),
            date_correction_source=data.get("date_correction_source"),
            date_correction_confidence=(
                float(data["date_correction_confidence"])
                if data.get("date_correction_confidence") is not None
                else None
            ),
            frame_corrections={
                str(k): dict(v or {})
                for k, v in (data.get("frame_corrections") or {}).items()
            },
            stages=stages,
            counts=dict(data.get("counts") or {}),
            checksums=dict(data.get("checksums") or {}),
            sync=dict(data.get("sync") or {}),
            raw_backup=dict(data.get("raw_backup") or {}),
            catalog_provenance={
                str(k): dict(v or {})
                for k, v in (data.get("catalog_provenance") or {}).items()
            },
            created_at=str(data.get("created_at") or datetime.now().isoformat(timespec="seconds")),
        )


def session_yaml_path(root: Path) -> Path:
    return root / SESSION_FILENAME


def save_session(session: Session) -> None:
    root = session.root()
    root.mkdir(parents=True, exist_ok=True)
    path = session_yaml_path(root)
    path.write_text(
        yaml.safe_dump(session.to_dict(), sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )


def load_session(path: str | Path) -> Session:
    root = Path(path).expanduser().resolve()
    if root.is_file() and root.name == SESSION_FILENAME:
        root = root.parent
    yml = session_yaml_path(root)
    if not yml.is_file():
        raise FileNotFoundError(f"Not a session (missing {SESSION_FILENAME}): {root}")
    data = yaml.safe_load(yml.read_text(encoding="utf-8")) or {}
    # keep path current if moved
    data["path"] = str(root)
    return Session.from_dict(data)


def make_session_dir(archive_root: Path, shoot_date: date, slug: str) -> Path:
    slug = _slugify(slug)
    folder = f"{shoot_date.isoformat()}-{slug}"
    path = archive_root / f"{shoot_date.year:04d}" / folder
    path.mkdir(parents=True, exist_ok=True)
    return path.resolve()


def _slugify(value: str) -> str:
    out = []
    for ch in value.strip().lower().replace(" ", "-"):
        if ch.isalnum() or ch in "-_":
            out.append(ch)
    slug = "".join(out).strip("-_") or "shoot"
    while "--" in slug:
        slug = slug.replace("--", "-")
    return slug
