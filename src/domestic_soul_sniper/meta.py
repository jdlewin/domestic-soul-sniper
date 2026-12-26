"""Metadata apply via exiftool."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from .config import UserConfig
from .session import Session, frame_stem, list_jpegs, save_session


def _exiftool(cfg: UserConfig) -> str:
    path = cfg.tools.get("exiftool") or shutil.which("exiftool")
    if not path:
        raise RuntimeError("exiftool not found")
    return path


def _graded_files(session: Session) -> list[Path]:
    """Every graded JPEG across variants (mono first, then color)."""
    out: list[Path] = []
    for directory in session.variant_dirs("graded").values():
        out.extend(list_jpegs(directory))
    return out


def _targets(session: Session, stems: list[str] | None = None) -> list[Path]:
    """Resolve selected JPEGs, or graded/proof targets. Never tag RAF masters."""
    if stems is not None:
        return _gps_targets(session, stems)
    graded = _graded_files(session)
    if graded:
        if session.select_stems() is not None:
            targets = {p.stem for p in session.target_raws()}
            graded = [g for g in graded if frame_stem(g) in targets]
        if graded:
            return graded

    # Time/GPS fixes are needed during culling too, long before a grade exists.
    # Apply to every proof, not just picks, so all displayed dates agree.
    proofs = list_jpegs(session.proof_neutral_dir())
    if proofs:
        return proofs
    raise FileNotFoundError(
        "No graded or proof JPEGs — run photo proof first (raws are never tagged)"
    )


def _gps_targets(session: Session, stems: list[str]) -> list[Path]:
    """Resolve selected frame stems to their best available JPEGs.

    Dual-variant sessions have two graded files per frame (mono + color);
    both are returned so the policy reaches every variant.
    """
    wanted = {Path(stem).stem for stem in stems if stem}
    if not wanted:
        return []
    graded: dict[str, list[Path]] = {}
    for path in _graded_files(session):
        graded.setdefault(frame_stem(path), []).append(path)
    proofs = {frame_stem(p): p for p in list_jpegs(session.proof_neutral_dir())}
    targets: list[Path] = []
    missing: list[str] = []
    for stem in sorted(wanted):
        if graded.get(stem):
            targets.extend(graded[stem])
        elif stem in proofs:
            targets.append(proofs[stem])
        else:
            missing.append(stem)
    if missing:
        raise FileNotFoundError(f"no proof or graded JPEG for selected frames: {missing}")
    return targets


def run_meta(
    cfg: UserConfig,
    session: Session,
    *,
    keywords: list[str] | None = None,
    gps: str | None = None,
    strip_gps: bool = False,
    time_shift: str | None = None,
    gps_stems: list[str] | None = None,
    stems: list[str] | None = None,
    clear_keywords: bool = False,
) -> Session:
    selected = list(dict.fromkeys(Path(stem).stem for stem in (stems or []) if stem)) if stems is not None else None
    if selected is not None and not selected:
        raise ValueError("select at least one image before applying metadata")
    if clear_keywords:
        session.keywords = []
        session.frame_keywords = {}
    if selected is None:
        if keywords:
            merged = list(session.keywords)
            for k in keywords:
                if k not in merged:
                    merged.append(k)
            session.keywords = merged
    else:
        legacy_keywords = list(session.keywords)
        for stem in selected:
            current = list(session.frame_keywords.get(stem, legacy_keywords))
            for k in keywords or []:
                if k not in current:
                    current.append(k)
            if current or keywords or stem in session.frame_keywords:
                session.frame_keywords[stem] = current
        session.keywords = []
    if gps is not None:
        lat_s, lon_s = parse_gps_input(gps)
        normalized_gps = f"{lat_s},{lon_s}"
        gps_targets = selected if selected is not None else gps_stems
        if gps_targets is None:
            session.gps = normalized_gps
        else:
            if not gps_targets:
                raise ValueError("select at least one image before applying GPS")
            session.gps = None
            for stem in gps_targets:
                session.frame_gps[Path(stem).stem] = normalized_gps
        session.strip_gps = False
    if strip_gps:
        session.strip_gps = True
        session.gps = None
    shift = normalize_time_shift(time_shift) if time_shift else None
    if shift:
        session.time_shift = shift

    # The session YAML is the durable source of truth for the UI. Save before
    # invoking external tools so a failed tagging run or app restart cannot
    # discard the user's location and keyword edits.
    save_session(session)

    files = _targets(session, selected)
    if clear_keywords:
        output_dirs = [session.proof_neutral_dir()]
        for kind in ("graded", "print", "web"):
            output_dirs.extend(session.variant_dirs(kind).values())
        files = sorted({p for directory in output_dirs
                        for pattern in ("*.jpg", "*.JPG")
                        for p in directory.glob(pattern)})
    if not files:
        raise FileNotFoundError("No files to tag (grade first or import raws)")

    et = _exiftool(cfg)
    logs: list[str] = []

    # Base pass: identity, keywords, date shift, and (optionally) GPS strip.
    base_cmd: list[str] = [et, "-overwrite_original", "-P"]

    if cfg.creator:
        base_cmd.append(f"-Artist={cfg.creator}")
        base_cmd.append(f"-Creator={cfg.creator}")
        base_cmd.append(f"-By-line={cfg.creator}")
    if cfg.copyright:
        base_cmd.append(f"-Copyright={cfg.copyright}")
        base_cmd.append(f"-Rights={cfg.copyright}")
        base_cmd.append(f"-CopyrightNotice={cfg.copyright}")
    if cfg.contact:
        base_cmd.append(f"-XPAuthor={cfg.contact}")
        base_cmd.append(f"-Contact={cfg.contact}")

    if clear_keywords:
        base_cmd.extend(["-Keywords=", "-Subject="])
    elif selected is None and session.keywords:
        joined = ", ".join(session.keywords)
        base_cmd.extend(["-sep", ", ", f"-Keywords={joined}", f"-Subject={joined}"])

    if session.strip_gps:
        base_cmd.extend(["-GPS:all=", "-xmp:geotag="])

    if shift:
        sign = "+" if shift.startswith("+") else "-"
        mag = shift[1:]  # H:MM:SS
        for tag in ("DateTimeOriginal", "CreateDate", "ModifyDate"):
            base_cmd.append(f"-{tag}{sign}={mag}")
    # Import-stage camera-clock correction (uniform offset, may span years).
    base_cmd.extend(offset_shift_args(int(getattr(session, "dt_offset_seconds", 0) or 0)))

    base_cmd.extend(str(p) for p in files)
    proc = subprocess.run(base_cmd, capture_output=True, text=True, check=False)
    logs.append(
        "BASE CMD: "
        + " ".join(base_cmd[:20])
        + f" … ({len(files)} files)\n\n"
        + (proc.stdout or "")
        + "\n"
        + (proc.stderr or "")
        + f"\nexit={proc.returncode}\n"
    )
    if proc.returncode not in (0,):
        if proc.returncode > 1:
            raise RuntimeError(f"exiftool failed: {proc.stderr or proc.stdout}")

    if selected is not None and not clear_keywords:
        keyword_groups: dict[tuple[str, ...], list[Path]] = {}
        for p in files:
            frame_tags = session.frame_keywords.get(frame_stem(p))
            if frame_tags is not None:
                keyword_groups.setdefault(tuple(frame_tags), []).append(p)
        for tags, group in keyword_groups.items():
            kcmd = [et, "-overwrite_original", "-P"]
            if tags:
                joined = ", ".join(tags)
                kcmd.extend(["-sep", ", ", f"-Keywords={joined}", f"-Subject={joined}"])
            else:
                kcmd.extend(["-Keywords=", "-Subject="])
            kcmd.extend(str(p) for p in group)
            kproc = subprocess.run(kcmd, capture_output=True, text=True, check=False)
            logs.append(f"KEYWORDS CMD: {len(group)} selected files\n{kproc.stdout or ''}\n{kproc.stderr or ''}\nexit={kproc.returncode}\n")
            if kproc.returncode > 1:
                raise RuntimeError(f"exiftool failed: {kproc.stderr or kproc.stdout}")

    # GPS pass: per-frame overrides take precedence, then session-level GPS.
    if not session.strip_gps:
        groups: dict[str, list[Path]] = {}
        gps_files = files if gps_stems is None else _gps_targets(session, gps_stems)
        for p in gps_files:
            gps = session.frame_gps.get(frame_stem(p))
            if gps is None and gps_stems is None:
                gps = session.gps
            if gps:
                groups.setdefault(gps, []).append(p)
        for gps, group in groups.items():
            gcmd = [et, "-overwrite_original", "-P"] + gps_args(gps) + [str(p) for p in group]
            gproc = subprocess.run(gcmd, capture_output=True, text=True, check=False)
            logs.append(
                f"GPS CMD: {gps} ({len(group)} files)\n"
                + (gproc.stdout or "")
                + "\n"
                + (gproc.stderr or "")
                + f"\nexit={gproc.returncode}\n"
            )
            if gproc.returncode not in (0,):
                if gproc.returncode > 1:
                    raise RuntimeError(f"exiftool failed: {gproc.stderr or gproc.stdout}")

    log = session.logs_dir() / "meta.log"
    log.write_text("\n".join(logs), encoding="utf-8")

    session.stages.meta_applied = True
    session.counts["meta_tagged"] = len(files)
    save_session(session)
    return session


def _parse_gps(value: str) -> tuple[str, str]:
    parts = value.replace(" ", "").split(",")
    if len(parts) != 2:
        raise ValueError("GPS must be LAT,LON")
    lat, lon = float(parts[0]), float(parts[1])
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError(f"GPS out of range: {value}")
    return parts[0], parts[1]


def offset_shift_args(offset_seconds: int) -> list[str]:
    """Exiftool date-shift args for a uniform second offset.

    Decomposes into whole days + h:m:s so year-scale import corrections
    (e.g. -31546817s = -365d -3:00:17) apply exactly to naive EXIF datetimes.
    Returns [] when offset is 0.
    """
    if not offset_seconds:
        return []
    sign = "+" if offset_seconds > 0 else "-"
    rest = abs(int(offset_seconds))
    days, rest = divmod(rest, 86400)
    h, rest = divmod(rest, 3600)
    m, s = divmod(rest, 60)
    stamp = f"0:0:{days} {h}:{m:02d}:{s:02d}"
    return [
        f"-DateTimeOriginal{sign}={stamp}",
        f"-CreateDate{sign}={stamp}",
        f"-ModifyDate{sign}={stamp}",
    ]


def gps_args(gps: str | None) -> list[str]:
    """Exiftool GPS writer args for 'lat,lon'. Returns [] when None."""
    if not gps:
        return []
    lat_s, lon_s = _parse_gps(gps)
    return [
        f"-GPSLatitude={lat_s}",
        f"-GPSLongitude={lon_s}",
        f"-GPSLatitudeRef={'N' if float(lat_s) >= 0 else 'S'}",
        f"-GPSLongitudeRef={'E' if float(lon_s) >= 0 else 'W'}",
    ]


_COORD_RE = r"(-?\d{1,3}(?:\.\d+)?)\s*,\s*(-?\d{1,3}(?:\.\d+)?)"


def _coords_in_text(text: str) -> tuple[str, str] | None:
    """Find first plausible lat,lon pair (handles /@lat,lon and !3d/!4d)."""
    import re as _re

    m = _re.search(r"/@\s*" + _COORD_RE, text)
    if m:
        return m.group(1), m.group(2)
    m = _re.search(r"!3d" + r"(-?\d+(?:\.\d+)?)" + r"!4d" + r"(-?\d+(?:\.\d+)?)", text)
    if m:
        return m.group(1), m.group(2)
    return None


class _Redirected(Exception):
    def __init__(self, url: str):
        super().__init__(url)
        self.url = url


def _resolve_short_link(url: str, timeout: int = 10) -> str:
    """Follow goo.gl / maps.app.goo.gl redirects to the full maps URL."""
    import urllib.error as _err
    import urllib.request as _req

    class _Capture(_req.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            raise _Redirected(newurl)

    last_error: Exception | None = None
    for method in ("HEAD", "GET"):
        try:
            opener = _req.build_opener(_Capture())
            opener.open(_req.Request(url, method=method), timeout=timeout)
        except _Redirected as r:
            # chase chains (shortener -> consent -> maps) up to a point
            if "google." in r.url and "/maps" in r.url:
                return r.url
            url = r.url
            last_error = None
        except (_err.HTTPError, _err.URLError, OSError) as e:
            last_error = e
    # url may now be the final maps URL after chasing
    if "google." in url and "/maps" in url:
        return url
    raise ValueError(f"could not resolve short link{': ' + str(last_error) if last_error else ''}")


def parse_gps_input(value: str) -> tuple[str, str]:
    """Accept 'LAT,LON' or a Google Maps link; return (lat, lon) strings.

    Handles full URLs (/@lat,lon / !3d/!4d / ?q=lat,lon / ?query= / ll=)
    and short links (goo.gl/maps, maps.app.goo.gl) via redirect resolve.
    A place-name query (q=Eiffel+Tower) cannot be geocoded offline and errors.
    """
    import re as _re
    from urllib.parse import parse_qs, urlparse

    text = (value or "").strip()
    if not text:
        raise ValueError("empty GPS input")
    if "://" not in text and _re.fullmatch(r"\s*" + _COORD_RE + r"\s*", text):
        return _parse_gps(text)

    parsed = urlparse(text if "://" in text else "https://" + text)
    host = (parsed.hostname or "").lower()
    if "goo.gl" in host or "maps.app.goo.gl" in host:
        return parse_gps_input(_resolve_short_link(text))

    coords = _coords_in_text(parsed.path + "?" + (parsed.query or ""))
    if coords:
        try:
            return _parse_gps(f"{coords[0]},{coords[1]}")
        except ValueError:
            pass
    qs = parse_qs(parsed.query)
    for key in ("q", "query", "ll", "destination", "daddr", "saddr"):
        for v in qs.get(key, []):
            v = v.strip()
            if _re.fullmatch(_COORD_RE, v):
                return _parse_gps(v)
            if _coords_in_text(v):
                c = _coords_in_text(v)
                assert c is not None
                return _parse_gps(f"{c[0]},{c[1]}")
            if v:
                raise ValueError(
                    f"query is a place name ({v!r}), not coordinates — "
                    "right-click the map point and copy its coordinates link"
                )
    raise ValueError("no coordinates found in that link (want /@LAT,LON or ?q=LAT,LON)")


def normalize_time_shift(value: str) -> str:
    """Normalize friendly shifts ('+2h', '-90m', '+1:30') to exiftool 'H:MM:SS'.

    Returns e.g. '+2:00:00'. Raises ValueError on garbage.
    """
    import re as _re

    text = (value or "").strip().lower().replace(" ", "")
    m = _re.fullmatch(r"([+-])(\d+)(h|m|s?)", text)
    if m:
        sign, num, unit = m.groups()
        total = int(num) * {"h": 3600, "m": 60, "s": 1, "": 60}[unit or "m"]
        # bare number defaults to minutes (most common: timezone fixes)
    else:
        m = _re.fullmatch(r"([+-])(\d{1,3})(?::(\d{1,2}))?(?::(\d{1,2}))?", text)
        if not m:
            raise ValueError("time shift: want e.g. +2h, -90m, +1:30, -05:00:00")
        sign, h, mi, se = m.groups()
        total = int(h) * 3600 + int(mi or 0) * 60 + int(se or 0)
    h, rem = divmod(total, 3600)
    mi, se = divmod(rem, 60)
    return f"{sign}{h}:{mi:02d}:{se:02d}"


def strip_sensitive(cfg: UserConfig, files: list[Path], log_path: Path | None = None) -> None:
    """Strip serials/GPS from delivery files."""
    if not files:
        return
    et = _exiftool(cfg)
    cmd = [
        et,
        "-overwrite_original",
        "-P",
        "-GPS:all=",
        "-SerialNumber=",
        "-InternalSerialNumber=",
        "-LensSerialNumber=",
        "-BodySerialNumber=",
        "-CameraSerialNumber=",
    ]
    cmd.extend(str(p) for p in files)
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if log_path is not None:
        log_path.write_text(
            (proc.stdout or "") + "\n" + (proc.stderr or "") + f"\nexit={proc.returncode}\n",
            encoding="utf-8",
        )
