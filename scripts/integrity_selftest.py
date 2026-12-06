"""Integrity-focused self-test for the film assembly flow.

Run against a live server (default ``http://127.0.0.1:8000``) whose
``DATA_DIR`` this script may freely mutate; the disk faults below are
injected by editing files under that data directory directly.

Faults are injected at the moment ``build_film`` starts for a job, so a single
assembly attempt is guaranteed to see coherent on-disk state and must report
*all* bad frames in one pass:

  E. healthy assembly: every packaged PNG's SHA-256 equals the digest in the
     current round's passing verify report, and the packaged report is
     byte-identical to the report on disk (which itself is anchored to the
     bytes read when verification finished).
  F. a rework whose active round has a corrupted PNG, a missing verify
     report, and a report whose bytes were mutated after verification: one
     assembly marks exactly those current rounds ``artifact_failed`` with
     reasons, keeps the other frames verified, publishes nothing, removes the
     invalid package, and leaves the previously published film downloadable.
  G. reworking only the broken frames re-publishes without touching the good
     ones.

Requires the standard library only (``python3 scripts/integrity_selftest.py``).
Set ``DATA_DIR`` to the same directory the server uses.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
DATA_DIR = Path(os.environ["DATA_DIR"]) if os.environ.get("DATA_DIR") else None

checks: list[tuple[str, bool, str]] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    checks.append((name, bool(cond), detail))
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"  :: {detail}" if detail else ""), flush=True)


def section(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78, flush=True)


def http_request(method: str, path: str, body: dict | None = None, timeout: float = 30.0):
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, {k: v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, {k: v for k, v in (exc.headers or {}).items()}, exc.read()


def get_json(path: str, expect: int = 200) -> tuple[int, Any]:
    status, _h, raw = http_request("GET", path)
    payload = json.loads(raw.decode()) if raw else None
    return status, payload


def wait_until(description: str, predicate: Callable[[], tuple[bool, Any]], timeout=60.0, interval=0.2):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            ok, info = predicate()
        except Exception as exc:  # noqa: BLE001
            ok, info = False, f"{type(exc).__name__}: {exc}"
        if ok:
            return info
        last = info
        time.sleep(interval)
    raise AssertionError(f"timed out waiting for {description}; last={last!r}")


def get_job(job_id: str) -> dict:
    return get_json(f"/api/v1/jobs/{job_id}")[1]


def find_frame(job: dict, number: int) -> dict:
    return next(f for f in job["frames"] if f["number"] == number)


def job_dir(job_id: str) -> Path:
    assert DATA_DIR is not None, "DATA_DIR is required"
    return DATA_DIR / "jobs" / job_id


def round_paths(job_id: str, number: int, round_: int) -> tuple[Path, Path]:
    base = job_dir(job_id) / "frames" / f"frame-{number:03d}" / f"round-{round_}"
    return base / "frame.png", base / "verify-report.json"


def submit(body: dict) -> dict:
    status, _h, raw = http_request("POST", "/api/v1/jobs", body)
    assert status == 201, f"POST /jobs -> {status}: {raw[:300]!r}"
    return json.loads(raw.decode())


def rework(job_id: str, number: int, body: dict) -> dict:
    status, _h, raw = http_request("POST", f"/api/v1/jobs/{job_id}/frames/{number}/rework", body)
    assert status == 201, f"rework -> {status}: {raw[:300]!r}"
    return json.loads(raw.decode())


def wait_verified(job_id: str, number: int, round_: int, timeout=40.0) -> dict:
    def pred():
        job = get_job(job_id)
        att = next(
            (a for a in find_frame(job, number)["attempts"] if a["round"] == round_), None
        )
        return (att is not None and att["status"] == "verified", att)

    return wait_until(f"frame {number} r{round_} verified", pred, timeout=timeout)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def install_assembly_injector(job_id: str, faults: dict[int, str]) -> dict[str, Any]:
    """Corrupt the *current* round of the given frames and trigger assembly.

    Returns a dict updated by ``wait_and_cleanup`` with ``failed`` details.
    """
    job = get_job(job_id)
    state: dict[str, Any] = {"fired": False, "trigger_attempt": None}
    for number, fault in faults.items():
        frame = find_frame(job, number)
        round_ = frame["active_round"]
        png, report = round_paths(job_id, number, round_)
        if fault == "png":
            original = png.read_bytes()
            png.write_bytes(original[:-1] + bytes([original[-1] ^ 0xFF]))
            state[f"f{number}_original"] = sha256_bytes(original)
        elif fault == "report":
            report.unlink()
            state[f"f{number}_report_sha"] = frame["active_attempt"]["report_sha256"]
        elif fault == "report_bytes":
            original = report.read_bytes()
            report.write_text(original.decode() + " ", encoding="utf-8")
            state[f"f{number}_original_report"] = sha256_bytes(original)
        else:  # pragma: no cover
            raise AssertionError(f"unknown fault {fault}")
    return state


def poll_until_assembly(job_id: str, state: dict[str, Any], previous_signature: str | None, timeout=25.0):
    """Wait until the job leaves the verified-in-progress state after a fault.

    Since a failing assembly never bumps ``published_round``, we detect the
    attempt by watching for ``artifact_failed`` / ``film_assembly_failed``
    events.
    """
    def pred():
        job = get_job(job_id)
        done = "film_assembly_failed" in {e["kind"] for e in job.get("events", [])}
        return (done, job)

    return wait_until("single assembly pass after injected faults", pred, timeout=timeout)


def manifest_of(raw: bytes) -> tuple[dict[str, Any], dict[str, bytes]]:
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        manifest = json.loads(zf.read("manifest.json").decode())
        blobs = {name: zf.read(name) for name in zf.namelist()}
    return manifest, blobs


def verify_report_matches_manifest(manifest: dict, blobs: dict[str, bytes], report_bytes: bytes) -> bool:
    for entry in manifest["frames"]:
        png = blobs[entry["frame_archive"]]
        if sha256_bytes(png) != entry["frame_sha256"]:
            return False
        if blob_report := blobs.get(entry["report_archive"], b""):
            rec = json.loads(blob_report.decode())
            if rec.get("frame_png_sha256") != entry["frame_sha256"]:
                return False
    return True


def scenario_e() -> str:
    section("E. 正常装配：入包 PNG 摘要 = 当前轮通过报告摘要；包内报告逐字节一致")
    job = submit({"name": "integrity-E", "frame_count": 3,
                  "injection": {"render_delay": 0.05, "verify_delay": 0.05}})
    job_id = job["id"]
    final = wait_until("E film r1 published", lambda: (get_job(job_id)["published_round"] == 1, get_job(job_id)))
    check("E job published with all frames verified",
          final["status"] == "published" and all(f["status"] == "verified" for f in final["frames"]),
          f"status={final['status']}")
    status, h, raw = http_request("GET", f"/api/v1/jobs/{job_id}/film/download")
    check("E current download 200", status == 200, f"status={status}")
    manifest, blobs = manifest_of(raw)
    ok = True
    detail = []
    for entry in manifest["frames"]:
        fnum = entry["number"]
        png_sha = sha256_bytes(blobs[entry["frame_archive"]])
        report_disk, _ = round_paths(job_id, fnum, entry["attempt_round"])
        report_path = round_paths(job_id, fnum, entry["attempt_round"])[1]
        disk_report = report_path.read_bytes()
        report_json = json.loads(disk_report.decode())
        cond = (
            png_sha == entry["frame_sha256"]
            and report_json.get("frame_png_sha256") == png_sha
            and blobs[entry["report_archive"]] == disk_report
            and report_json.get("passed") is True
        )
        ok = ok and cond
        detail.append(f"f{fnum}:png={png_sha[:8]} report={report_json.get('frame_png_sha256', '')[:8]} bytes_eq={blobs[entry['report_archive']] == disk_report}")
    check("E every packaged PNG sha256 == current-round passing report digest", ok, "; ".join(detail))
    # Each verified attempt anchors the report bytes it read.
    for frame in final["frames"]:
        att = frame["active_attempt"]
        disk = round_paths(job_id, frame["number"], att["round"])[1].read_bytes()
        rep = json.loads(disk.decode())
        cond = (
            att["report_sha256"] == sha256_bytes(disk)
            and att["frame_png_sha256"] == rep["frame_png_sha256"]
            and att["status"] == "verified"
        )
        check(f"E frame {frame['number']} attempt anchors report+png digest", cond,
              f"report_sha={att['report_sha256']}")
    # Healthy baseline zip hash is captured for later comparisons.
    return job_id


def scenario_f() -> tuple[str, bytes, list[int]]:
    section("F. 一次装配同时找出：坏 PNG + 缺报告 + 报告被改写；其余已验结果保留")
    job = submit({"name": "integrity-F", "frame_count": 5,
                  "injection": {"render_delay": 0.05, "verify_delay": 0.05}})
    job_id = job["id"]
    wait_until("F baseline film r1 published", lambda: (get_job(job_id)["published_round"] == 1, get_job(job_id)))
    _st, h, raw_r1 = http_request("GET", f"/api/v1/jobs/{job_id}/film/download")
    hash_r1 = sha256_bytes(raw_r1)
    check("F baseline r1 cached", h.get("x-film-round") == "1", f"header={h.get('x-film-round')}")

    # Rework frame 5 first with a *slow render*: it stays unverified while the
    # other reworks finish, so assembly cannot run until the very end.
    rework(job_id, 5, {"note": "slow sentinel rework",
                       "injection": {"render_delay": 2.0, "verify_delay": 0.05}})
    for number in (2, 3, 4):
        rework(job_id, number, {"note": f"corrupt target {number}",
                                "injection": {"render_delay": 0.05, "verify_delay": 0.05}})
    for number in (2, 3, 4):
        wait_verified(job_id, number, 2)
    sentinel_round = find_frame(get_job(job_id), 5)["active_round"]
    check("F pre-fault: sentinel frame 5 still unverified, published_round stays 1",
          find_frame(get_job(job_id), 5)["status"] != "verified"
          and get_job(job_id)["published_round"] == 1,
          f"f5={find_frame(get_job(job_id), 5)['status']} round={get_job(job_id)['published_round']} sentinel_r={sentinel_round}")

    # Inject all three fault kinds into already-verified current rounds while
    # the sentinel is still rendering.  Then the sentinel's verification is
    # the only thing that can start assembly, and it must catch all three.
    faults = {2: "png", 3: "report", 4: "report_bytes"}
    state = install_assembly_injector(job_id, faults)
    round_ids = {
        n: find_frame(get_job(job_id), n)["active_attempt"]["id"] for n in (2, 3, 4)
    }
    wait_until("F sentinel frame 5 verified", lambda: (find_frame(get_job(job_id), 5)["status"] == "verified", True))
    wait_until("F assembly ran", lambda: ("film_assembly_failed" in {e["kind"] for e in get_job(job_id)["events"]}, True))

    final = get_job(job_id)
    failed = {f["number"]: f for f in final["frames"] if f["status"] == "artifact_failed"}
    check("F all three bad frames marked artifact_failed in ONE assembly pass",
          sorted(failed) == [2, 3, 4],
          f"failed={sorted(failed)} frames={[(f['number'], f['status']) for f in final['frames']]}")
    check("F exactly one film_assembly_failed event (one assembly attempt)",
          len([e for e in final["events"] if e["kind"] == "film_assembly_failed"]) == 1)
    check("F untouched verified frames keep status verified",
          find_frame(final, 1)["status"] == "verified" and find_frame(final, 5)["status"] == "verified",
          f"f1={find_frame(final, 1)['status']} f5={find_frame(final, 5)['status']}")
    check("F reasons distinguish bad-png / missing-report / changed-report",
          "摘要" in failed[2]["active_attempt"]["error"]
          and "缺失" in failed[3]["active_attempt"]["error"]
          and "变化" in failed[4]["active_attempt"]["error"],
          " | ".join(f"f{n}:{failed[n]['active_attempt']['error'][:60]}" for n in sorted(failed)))
    check("F failed rounds are 'current' in the API view",
          all(failed[n]["active_attempt"]["current"] for n in failed))
    check("F job status failed, published_round unchanged (no new film)",
          final["status"] == "failed" and final["published_round"] == 1,
          f"status={final['status']} round={final['published_round']}")
    check("F no film row created for the aborted round",
          len(final["films"]) == 1, f"films={[x['round'] for x in final['films']]}")
    films_dir = job_dir(job_id) / "films"
    leftovers = sorted(p.name for p in films_dir.iterdir())
    check("F invalid package cleaned: only committed film-r1 artifacts remain",
          leftovers == ["film-r1.manifest.json", "film-r1.zip"], str(leftovers))
    _st, h2, raw_now = http_request("GET", f"/api/v1/jobs/{job_id}/film/download")
    check("F previously published film still downloadable byte-identically",
          h2.get("x-film-round") == "1" and sha256_bytes(raw_now) == hash_r1)
    st_rep, _hh, _rr = http_request("GET", f"/api/v1/attempts/{round_ids[4]}/report")
    check("F reading the mutated verified report -> 409", st_rep == 409, f"status={st_rep}")
    st_rep3, _hh3, _rr3 = http_request("GET", f"/api/v1/attempts/{round_ids[3]}/report")
    check("F reading the deleted report -> 404", st_rep3 == 404, f"status={st_rep3}")
    check("F corrupted-PNG attempt still reports its verified PNG digest in API",
          failed[2]["active_attempt"]["frame_png_sha256"] == state["f2_original"],
          f"anchor={failed[2]['active_attempt']['frame_png_sha256']}")
    return job_id, hash_r1, [2, 3, 4]


def scenario_report_endpoint() -> None:
    section("H. 报告端点：失败轮可读、已验轮被改写则 409")
    job = submit({"name": "integrity-H", "frame_count": 2,
                  "injection": {"render_delay": 0.05, "verify_delay": 0.05,
                                "verify_fail_frames": [2]}})
    job_id = job["id"]
    final = wait_until(
        "H frame 1 verified and frame 2 verify_failed",
        lambda: (
            (lambda j: (all(f["status"] in ("verified", "verify_failed") for f in j["frames"]), j))(
                get_job(job_id)
            )
        ),
    )
    failed_att = find_frame(final, 2)["active_attempt"]
    st, _h, raw = http_request("GET", f"/api/v1/attempts/{failed_att['id']}/report")
    check("H failed attempt's report is still readable (200, passed=false)",
          st == 200 and json.loads(raw.decode()).get("passed") is False, f"status={st}")
    ok_att = find_frame(final, 1)["active_attempt"]
    report_path = round_paths(job_id, 1, ok_att["round"])[1]
    original = report_path.read_bytes()
    report_path.write_bytes(original + b" ")
    st_mut, _h, _r = http_request("GET", f"/api/v1/attempts/{ok_att['id']}/report")
    check("H verified report mutated after verification -> 409", st_mut == 409, f"status={st_mut}")
    report_path.write_bytes(original)
    st_back, hdr, _r = http_request("GET", f"/api/v1/attempts/{ok_att['id']}/report")
    check("H restored verified report -> 200 with X-Report-Sha256",
          st_back == 200 and hdr.get("x-report-sha256") == ok_att["report_sha256"],
          f"status={st_back} header={hdr.get('x-report-sha256')}")


def scenario_g(job_id: str, hash_r1: str, bad: list[int]) -> None:
    section("G. 只返工问题帧即可恢复发布（其余已验结果保留）")
    # Recover frame 3 by reworking only the three bad frames; frames 1/5 stay
    # at their already-verified rounds (1 / 2).
    for number in bad:
        rework(job_id, number, {"note": "targeted repair",
                                "injection": {"render_delay": 0.05, "verify_delay": 0.05}})
    repaired_round = find_frame(get_job(job_id), bad[0])["active_round"]
    for number in bad:
        wait_verified(job_id, number, repaired_round)
    final = wait_until("G film r2 published after targeted rework",
                       lambda: (get_job(job_id)["published_round"] == 2, get_job(job_id)))
    check("G published again after reworking only problem frames", final["status"] == "published")
    untouched = {n: find_frame(final, n)["active_round"] for n in (1, 5)}
    check("G non-fault frames were not reworked (rounds unchanged 1 and 2)",
          untouched == {1: 1, 5: 2}, str(untouched))
    status, h, raw_r2 = http_request("GET", f"/api/v1/jobs/{job_id}/film/download")
    manifest, blobs = manifest_of(raw_r2)
    by = {f["number"]: f for f in manifest["frames"]}
    check("G new film r2 packs repaired frames at r3 and untouched frames at r1/r2",
          h.get("x-film-round") == "2" and by[1]["attempt_round"] == 1 and by[5]["attempt_round"] == 2
          and all(by[n]["attempt_round"] == repaired_round for n in bad),
          json.dumps({n: by[n]["attempt_round"] for n in by}))
    good = True
    for entry in manifest["frames"]:
        report_bytes = blobs[entry["report_archive"]]
        report = json.loads(report_bytes.decode())
        png_sha = sha256_bytes(blobs[entry["frame_archive"]])
        good = good and png_sha == entry["frame_sha256"] == report["frame_png_sha256"]
    check("G repaired assembly re-validated every PNG against its report", good)
    status, _h, raw_r1_again = http_request("GET", f"/api/v1/jobs/{job_id}/films/1/download")
    check("G old film r1 still available unchanged",
          status == 200 and sha256_bytes(raw_r1_again) == hash_r1)


def main() -> int:
    print(f"Integrity self-test against {BASE} (DATA_DIR={DATA_DIR})")
    wait_until("server up", lambda: (http_request("GET", "/healthz")[0] == 200, True), timeout=40)
    scenario_e()
    job_id, hash_r1, bad = scenario_f()
    scenario_g(job_id, hash_r1, bad)
    scenario_report_endpoint()

    section("SUMMARY")
    passed = sum(1 for _n, ok, _d in checks if ok)
    failed = sum(1 for _n, ok, _d in checks if not ok)
    print(f"TOTAL={len(checks)} PASSED={passed} FAILED={failed}")
    if failed:
        for name, ok, detail in checks:
            if not ok:
                print(f"  - {name} :: {detail}")
    report_path = os.environ.get("INTEGRITY_REPORT")
    if report_path:
        Path(report_path).write_text(
            json.dumps({"base_url": BASE, "total": len(checks), "passed": passed,
                        "failed": failed,
                        "checks": [{"name": n, "passed": ok, "detail": d} for n, ok, d in checks]},
                       ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
