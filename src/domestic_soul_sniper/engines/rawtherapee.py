"""RawTherapee CLI wrapper."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Callable


class RawTherapeeError(RuntimeError):
    pass


def find_cli(configured: str | None = None) -> str:
    path = configured or shutil.which("rawtherapee-cli")
    if not path:
        raise RawTherapeeError("rawtherapee-cli not found on PATH")
    return path


def process(
    *,
    inputs: list[Path],
    output_dir: Path,
    pp3_files: list[Path],
    cli: str | None = None,
    jpeg_quality: int = 92,
    fast: bool = False,
    log_path: Path | None = None,
    chunk_size: int = 10,
    progress: Callable[[int, int], None] | None = None,
) -> list[Path]:
    """Batch-process inputs to JPEG in output_dir, chunked sequentially.

    Chunking keeps peak RSS bounded on 16 GB boxes (RT holds one
    demosaiced frame at a time, but a single huge argv batch gives no
    progress and no isolation on failure). Returns output paths.
    """
    if not inputs:
        return []
    rt = find_cli(cli)
    output_dir.mkdir(parents=True, exist_ok=True)

    for pp3 in pp3_files:
        if not pp3.is_file():
            raise RawTherapeeError(f"PP3 not found: {pp3}")
    q = max(1, min(100, jpeg_quality))

    logs: list[str] = []
    chunk_size = max(1, chunk_size)
    for i in range(0, len(inputs), chunk_size):
        chunk = inputs[i : i + chunk_size]
        cmd: list[str] = [rt, "-Y", "-o", str(output_dir)]
        if fast:
            cmd.append("-f")
        for pp3 in pp3_files:
            cmd.extend(["-p", str(pp3)])
        cmd.append(f"-j{q}")
        cmd.append("-js3")  # best chroma quality (irrelevant for B&W but fine)
        cmd.append("-c")
        cmd.extend(str(p) for p in chunk)
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        logs.append(
            f"CHUNK {i // chunk_size + 1} n={len(chunk)} exit={proc.returncode}\n"
            f"STDOUT:\n{proc.stdout or ''}\nSTDERR:\n{proc.stderr or ''}\n"
        )
        if proc.returncode != 0:
            if log_path is not None:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                log_path.write_text(
                    "CMD: " + " ".join(cmd) + "\n\n" + "\n".join(logs), encoding="utf-8"
                )
            raise RawTherapeeError(
                f"rawtherapee-cli failed ({proc.returncode}): {(proc.stderr or proc.stdout or '')[:500]}"
            )
        if progress is not None:
            progress(min(i + len(chunk), len(inputs)), len(inputs))
    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("\n".join(logs) + "\n", encoding="utf-8")

    outs: list[Path] = []
    for src in inputs:
        # RT writes basename.jpg next to -o dir
        candidate = output_dir / f"{src.stem}.jpg"
        if not candidate.is_file():
            # sometimes .JPG
            alt = output_dir / f"{src.stem}.JPG"
            if alt.is_file():
                candidate = alt
            else:
                continue
        outs.append(candidate)
    return outs
