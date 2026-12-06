"""Filesystem layout and final-film assembly.

All paths stored in SQLite are relative to ``DATA_DIR`` so the same data
directory can be bind-mounted into a container at a different absolute path.

Film assembly is *verified*, not just copied.  For every frame of the current
round set the assembler:

* requires the verify report recorded for that exact (job, frame, round) to
  still be present and byte-identical to the bytes read when verification
  finished (``attempts.report_sha256``),
* re-parses the report and checks its identity + ``passed`` flag, and
* hashes the exact frame bytes it is about to put into the zip and compares
  that digest with the PNG digest recorded in the passing report.

All problems are collected in one pass.  A frame whose artifacts fail any
check is reported back to the caller (which marks that active round failed);
the temporary zip is deleted and no film is published.  Frame bytes are held
one frame at a time, so working memory is bounded by the largest single frame
(plus small JSON metadata); temporary disk usage is one pending zip.
"""

from __future__ import annotations

import hashlib
import json
import os
import string
import struct
import zipfile
from pathlib import Path
from typing import Any, Iterable, Optional

from .util import now_iso


def job_dir(data_dir: Path, job_id: str) -> Path:
    return data_dir / "jobs" / job_id


def film_dir(data_dir: Path, job_id: str) -> Path:
    return job_dir(data_dir, job_id) / "films"


def attempt_dir(data_dir: Path, job_id: str, number: int, round_: int) -> Path:
    return job_dir(data_dir, job_id) / "frames" / f"frame-{number:03d}" / f"round-{round_}"


def attempt_relpaths(job_id: str, number: int, round_: int) -> dict[str, str]:
    base = f"jobs/{job_id}/frames/frame-{number:03d}/round-{round_}"
    return {
        "frame_relpath": f"{base}/frame.png",
        "report_relpath": f"{base}/verify-report.json",
        "render_log_relpath": f"{base}/render.log",
        "verify_log_relpath": f"{base}/verify.log",
    }


def resolve(data_dir: Path, relpath: str | None) -> Path | None:
    if not relpath:
        return None
    return data_dir / relpath


def signature_for_active(active: Iterable[tuple[int, int]]) -> str:
    """Canonical identity of the frame-round set currently wanted.

    A rework changes one ``(frame number, active round)`` pair, which changes
    the signature; a late verification of an old round therefore cannot
    republish the same film.
    """
    return ",".join(f"{number}:{round_}" for number, round_ in sorted(active))


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def is_sha256_hex(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(ch in string.hexdigits for ch in value)
    )


PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PNG_META_KEYWORD = "RenderFarmMeta"


def _read_png_text_metadata(png_bytes: bytes) -> Optional[dict[str, Any]]:
    """Best-effort read of the frame's own tEXt identity metadata.

    Returns ``None`` when the file is not a PNG or carries no parseable
    metadata; the caller then relies on the digest check alone.
    """
    if png_bytes[:8] != PNG_SIGNATURE:
        return None
    pos = 8
    while pos + 12 <= len(png_bytes):
        length = struct.unpack(">I", png_bytes[pos : pos + 4])[0]
        kind = png_bytes[pos + 4 : pos + 8]
        body = png_bytes[pos + 8 : pos + 8 + length]
        if kind == b"tEXt" and b"\x00" in body:
            key, value = body.split(b"\x00", 1)
            if key.decode("latin-1") == PNG_META_KEYWORD:
                try:
                    meta = json.loads(value.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    return None
                return meta if isinstance(meta, dict) else None
        if kind == b"IEND":
            break
        pos += 12 + length
    return None


def report_identity_issue(
    report: Any, *, job_id: str, number: int, round_: int
) -> Optional[str]:
    """Return a human-readable issue if the report is not for this attempt.

    A report is only usable if it names the same job, the same frame number
    and the same current round, and carries a PNG digest.  ``passed`` is
    checked separately by the caller because a non-passing report is a normal
    verification failure with its own recorded reason.
    """
    if not isinstance(report, dict):
        return "verify report is not a JSON object"
    if report.get("job_id") != job_id:
        return f"verify report job_id={report.get('job_id')!r} != {job_id!r}"
    if report.get("frame_number") != number:
        return (
            f"verify report frame_number={report.get('frame_number')!r} != {number}"
        )
    if report.get("round") != round_:
        return f"verify report round={report.get('round')!r} != {round_}"
    if not is_sha256_hex(report.get("frame_png_sha256")):
        return "verify report does not record a valid frame_png_sha256"
    return None


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    os.replace(tmp, path)


def film_artifact_paths(
    data_dir: Path, job_id: str, film_round: int
) -> tuple[Path, Path, str, str]:
    fdir = film_dir(data_dir, job_id)
    zip_name = f"film-r{film_round}.zip"
    manifest_name = f"film-r{film_round}.manifest.json"
    return (
        fdir / zip_name,
        fdir / manifest_name,
        f"jobs/{job_id}/films/{zip_name}",
        f"jobs/{job_id}/films/{manifest_name}",
    )


def remove_film_artifacts(data_dir: Path, job_id: str, film_round: int) -> None:
    """Delete a film round's files (used to clean up an uncommitted package)."""
    zip_final, manifest_final, _zip_rel, _manifest_rel = film_artifact_paths(
        data_dir, job_id, film_round
    )
    for path in (zip_final, manifest_final):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    fdir = film_dir(data_dir, job_id)
    for pattern in (
        f"film-r{film_round}.zip.tmp-*",
        f"film-r{film_round}.manifest.json.tmp*",
    ):
        for stale in fdir.glob(pattern):
            try:
                stale.unlink(missing_ok=True)
            except OSError:
                pass


def build_film(
    *,
    data_dir: Path,
    job_id: str,
    film_round: int,
    entries: list[dict[str, Any]],
    signature: str,
) -> dict[str, Any]:
    """Assemble and verify the current verified frame set into a film zip.

    Each entry must provide ``number``, ``round``, ``frame_path``,
    ``report_path``, ``attempt_id`` and ``expected_report_sha256`` (the hash
    recorded when verification read the report; ``None`` for legacy rows).

    Every artifact is validated *before* its bytes go into the temporary zip.
    If any frame fails, all failures are returned together, the temporary zip
    is removed and no final zip is produced.  On success the zip + manifest
    are moved into place atomically.

    Returns ``{"ok": bool, "issues": [...], ...}``.  ``issues`` entries carry
    the ``attempt_id`` of the failing *active* round so the caller can mark it
    failed with the displayed reason.
    """
    zip_final, manifest_final, zip_rel, manifest_rel = film_artifact_paths(
        data_dir, job_id, film_round
    )
    fdir = film_dir(data_dir, job_id)
    fdir.mkdir(parents=True, exist_ok=True)

    # A new film round must not reuse an old package.  Any final file at this
    # round is an orphan left by a crash between rename and DB commit (the DB
    # round allocator never reuses a committed round), so clean it together
    # with stale temp files before assembling.
    remove_film_artifacts(data_dir, job_id, film_round)

    zip_tmp = fdir / f"{zip_final.name}.tmp-{os.getpid()}"
    manifest_frames: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    success = False

    try:
        with zipfile.ZipFile(
            zip_tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6
        ) as zf:
            for entry in sorted(entries, key=lambda e: e["number"]):
                number = entry["number"]
                round_ = entry["round"]
                attempt_id = entry["attempt_id"]
                frame_path: Path | None = entry.get("frame_path")
                report_path: Path | None = entry.get("report_path")
                frame_arc = f"frames/frame_{number:03d}_r{round_}.png"
                report_arc = f"reports/frame_{number:03d}_r{round_}.verify.json"
                reasons: list[str] = []
                kinds: list[str] = []

                # -- verify report ---------------------------------------
                report_bytes: Optional[bytes] = None
                report: Any = None
                if report_path is None or not report_path.is_file():
                    kinds.append("report_missing")
                    reasons.append(f"verify report missing: {report_path}")
                else:
                    try:
                        report_bytes = report_path.read_bytes()
                    except OSError as exc:
                        kinds.append("report_unreadable")
                        reasons.append(f"verify report unreadable: {exc}")
                    else:
                        expected_report_sha = entry.get("expected_report_sha256")
                        actual_report_sha = sha256_bytes(report_bytes)
                        if (
                            expected_report_sha
                            and actual_report_sha != expected_report_sha
                        ):
                            kinds.append("report_changed")
                            reasons.append(
                                "verify report bytes changed since verification "
                                f"(sha256 {actual_report_sha} != recorded {expected_report_sha})"
                            )
                        try:
                            report = json.loads(report_bytes.decode("utf-8"))
                        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                            kinds.append("report_invalid")
                            reasons.append(f"verify report is not valid JSON: {exc}")
                        if isinstance(report, dict):
                            if report.get("passed") is not True:
                                kinds.append("report_not_passed")
                                reasons.append(
                                    "verify report does not record a passing verification"
                                )
                            identity_issue = report_identity_issue(
                                report, job_id=job_id, number=number, round_=round_
                            )
                            if identity_issue:
                                kinds.append("report_invalid")
                                reasons.append(identity_issue)

                digest: Optional[str] = None
                if isinstance(report, dict) and is_sha256_hex(
                    report.get("frame_png_sha256")
                ):
                    digest = str(report["frame_png_sha256"]).lower()

                # -- verifying frame bytes (read once, hash exactly what gets packed)
                frame_bytes: Optional[bytes] = None
                if frame_path is None or not frame_path.is_file():
                    kinds.append("frame_missing")
                    reasons.append(f"frame file missing: {frame_path}")
                else:
                    try:
                        frame_bytes = frame_path.read_bytes()
                    except OSError as exc:
                        kinds.append("frame_unreadable")
                        reasons.append(f"frame file unreadable: {exc}")

                if frame_bytes is not None:
                    actual_frame_sha = sha256_bytes(frame_bytes)
                    if digest is None:
                        kinds.append("frame_sha_unverified")
                        reasons.append(
                            "cannot verify packaged PNG: report carries no usable "
                            "frame_png_sha256"
                        )
                    elif actual_frame_sha != digest:
                        kinds.append("frame_sha_mismatch")
                        reasons.append(
                            "packaged PNG sha256 "
                            f"{actual_frame_sha} != verified report digest {digest}"
                        )
                    expected_size = report.get("png_bytes") if isinstance(report, dict) else None
                    if isinstance(expected_size, int) and expected_size != len(frame_bytes):
                        kinds.append("frame_size_mismatch")
                        reasons.append(
                            f"packaged PNG size {len(frame_bytes)} != verified report "
                            f"size {expected_size}"
                        )

                # The frame must also still name this job/frame/round.
                if frame_bytes is not None and frame_bytes[:8] == PNG_SIGNATURE:
                    meta = _read_png_text_metadata(frame_bytes)
                    if meta is not None:
                        if (
                            meta.get("job") != job_id
                            or meta.get("frame") != number
                            or meta.get("round") != round_
                        ):
                            kinds.append("frame_identity_mismatch")
                            reasons.append(
                                "packaged PNG metadata job/frame/round "
                                f"{meta.get('job')!r}/{meta.get('frame')!r}/"
                                f"{meta.get('round')!r} != "
                                f"{job_id!r}/{number}/{round_}"
                            )

                if reasons:
                    issues.append(
                        {
                            "attempt_id": attempt_id,
                            "number": number,
                            "round": round_,
                            "kind": kinds[0] if kinds else "invalid",
                            "kinds": kinds,
                            "reason": " | ".join(reasons),
                        }
                    )
                    # Do not pack an unverified frame/report pair.  Keeping the
                    # loop going lets a single assembly report every bad frame.
                    continue

                assert frame_bytes is not None and report_bytes is not None
                assert digest is not None
                zf.writestr(frame_arc, frame_bytes)
                report_sha = sha256_bytes(report_bytes)
                zf.writestr(report_arc, report_bytes)
                manifest_frames.append(
                    {
                        "number": number,
                        "attempt_round": round_,
                        "attempt_id": attempt_id,
                        "frame_archive": frame_arc,
                        "frame_sha256": digest,
                        "frame_bytes": len(frame_bytes),
                        "frame_png_sha256": digest,
                        "report_archive": report_arc,
                        "report_sha256": report_sha,
                        "report_bytes": len(report_bytes),
                        "verify_passed": True,
                    }
                )
                # Release the frame buffer before reading the next one.
                frame_bytes = None

            if issues:
                # Leave the zip context cleanly; the temp file is deleted in
                # the finally block.  No manifest / final package is created.
                pass
            else:
                manifest = {
                    "format": "render-farm-frame-sequence-zip/v1",
                    "job_id": job_id,
                    "film_round": film_round,
                    "signature": signature,
                    "frame_count": len(manifest_frames),
                    "published_at": now_iso(),
                    "frames": manifest_frames,
                }
                zf.writestr(
                    "manifest.json",
                    json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True),
                )

        if issues:
            return {
                "ok": False,
                "issues": issues,
                "film_round": film_round,
                "manifest": None,
            }

        os.replace(zip_tmp, zip_final)
        _atomic_write_json(manifest_final, manifest)
        success = True
        return {
            "ok": True,
            "issues": [],
            "zip_relpath": zip_rel,
            "manifest_relpath": manifest_rel,
            "sha256": sha256_file(zip_final),
            "size_bytes": zip_final.stat().st_size,
            "manifest": manifest,
        }
    finally:
        if not success:
            try:
                zip_tmp.unlink(missing_ok=True)
            except OSError:
                pass
