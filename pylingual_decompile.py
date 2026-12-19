#!/usr/bin/env python3
"""Upload a .pyc to PyLingual's public API, poll it, and save the .py source."""
import argparse
import pathlib
import sys
import time

import requests

BASE = "https://api.pylingual.io"
TIMEOUT = 60


def fail(msg):
    print(f"error: {msg}", file=sys.stderr)
    raise SystemExit(1)


def decompile(pyc: pathlib.Path, out: pathlib.Path | None, keep: bool, timeout: int) -> pathlib.Path:
    if not pyc.is_file():
        fail(f"not a file: {pyc}")
    if pyc.stat().st_size > 10 * 1024 * 1024:
        fail("PyLingual web service rejects files over 10 MB")

    name = pyc.name
    with pyc.open("rb") as fh:
        r = requests.post(
            f"{BASE}/upload",
            files={"file": (name, fh, "application/octet-stream")},
            data={"fileName": name},
            timeout=TIMEOUT,
        )
    if not r.ok:
        fail(f"upload HTTP {r.status_code}: {r.text[:300]}")
    j = r.json()
    if not j.get("success") or not j.get("identifier"):
        fail(f"upload rejected: {j}")
    ident = j["identifier"]
    print(f"uploaded: {ident}", flush=True)

    deadline = time.time() + timeout
    last = None
    try:
        while time.time() < deadline:
            q = requests.get(f"{BASE}/get_progress", params={"identifier": ident}, timeout=TIMEOUT)
            if not q.ok:
                fail(f"progress HTTP {q.status_code}: {q.text[:300]}")
            d = q.json()
            stage = d.get("stage")
            if stage != last:
                stages = [s.get("stage_name") for s in (d.get("progress_list") or [])]
                print(f"stage: {stage} | {stages}", flush=True)
                last = stage
            if stage in ("done", "completed", "finished", "error", "failed"):
                if stage in ("error", "failed"):
                    fail(f"decompiler stage {stage}: {d.get('message')}")
                break
            time.sleep(3)
        else:
            fail(f"timed out after {timeout}s")

        v = requests.get(f"{BASE}/view_chimera", params={"identifier": ident}, timeout=TIMEOUT)
        if not v.ok:
            fail(f"view HTTP {v.status_code}: {v.text[:300]}")
        raw = v.json()["editor_content"]["file_raw_python"]
        if not raw.get("decompilation_successful"):
            fail("decompilation reported unsuccessful")
        source = raw["editor_content"]
        version = v.json()["editor_content"].get("python_version", "?")
        print(f"python {version} | {len(source.splitlines())} lines", flush=True)

        dest = out or pyc.with_suffix(".py")
        dest.write_text(source, encoding="utf-8")
        print(f"saved: {dest}", flush=True)
        return dest
    finally:
        if not keep:
            try:
                requests.delete(f"{BASE}/delete", params={"identifier": ident}, timeout=TIMEOUT)
                print("server copy deleted", flush=True)
            except requests.RequestException as e:
                print(f"warning: could not delete server copy: {e}", file=sys.stderr)


def main():
    ap = argparse.ArgumentParser(description="Decompile a .pyc via PyLingual's API")
    ap.add_argument("pyc", type=pathlib.Path)
    ap.add_argument("-o", "--out", type=pathlib.Path)
    ap.add_argument("--keep", action="store_true", help="keep the uploaded copy on PyLingual")
    ap.add_argument("--timeout", type=int, default=1800, help="poll timeout in seconds")
    a = ap.parse_args()
    decompile(a.pyc, a.out, a.keep, a.timeout)


if __name__ == "__main__":
    main()
