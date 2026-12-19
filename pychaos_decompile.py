#!/usr/bin/env python3
"""Upload a .pyc to PyChaos, poll its result page, and save the .py source."""
import argparse
import html
import pathlib
import re
import sys
import time
import urllib.parse

import requests

BASE = "https://pychaos.io"
UA = "Mozilla/5.0"


def fail(msg):
    print(f"error: {msg}", file=sys.stderr)
    raise SystemExit(1)


def extract_source(page: str) -> str | None:
    m = re.search(r"<pre[^>]*>\s*<code>(.*?)</code>\s*</pre>", page, re.S | re.I)
    return html.unescape(m.group(1)).lstrip("\n") if m else None


def decompile(pyc: pathlib.Path, out: pathlib.Path | None, deobf: bool, timeout: int) -> pathlib.Path:
    if not pyc.is_file():
        fail(f"not a file: {pyc}")

    session = requests.Session()
    session.headers["User-Agent"] = UA
    session.verify = False
    requests.packages.urllib3.disable_warnings()

    data = {"deobf_name": "yes"} if deobf else None
    with pyc.open("rb") as fh:
        r = session.post(
            f"{BASE}/upload",
            files={"pyc_file": (pyc.name, fh, "application/octet-stream")},
            data=data,
            allow_redirects=False,
            timeout=120,
        )
    loc = r.headers.get("Location")
    if r.status_code not in (302, 303) or not loc:
        fail(f"unexpected upload response HTTP {r.status_code}: {r.text[:300]}")
    result_url = urllib.parse.urljoin(BASE, loc)
    print(f"job: {result_url}", flush=True)

    deadline = time.time() + timeout
    last_len = -1
    while time.time() < deadline:
        try:
            g = session.get(result_url, timeout=60)
        except requests.Timeout:
            print("still waiting ...", flush=True)
            time.sleep(2)
            continue
        if not g.ok:
            fail(f"result HTTP {g.status_code}: {g.text[:300]}")
        source = extract_source(g.text)
        if source is not None:
            print(f"got {len(source.splitlines())} lines", flush=True)
            if "failed" in g.text.lower() and not source.strip():
                fail("PyChaos reported failure")
            dest = out or pyc.with_suffix(".py")
            dest.write_text(source, encoding="utf-8")
            print(f"saved: {dest}", flush=True)
            return dest
        if len(g.content) != last_len:
            print(f"waiting ... ({len(g.content)} bytes)", flush=True)
            last_len = len(g.content)
        time.sleep(2)
    fail(f"timed out after {timeout}s")


def main():
    ap = argparse.ArgumentParser(description="Decompile a .pyc via PyChaos's web API")
    ap.add_argument("pyc", type=pathlib.Path)
    ap.add_argument("-o", "--out", type=pathlib.Path)
    ap.add_argument("--deobf", action="store_true", help="enable experimental name deobfuscation")
    ap.add_argument("--timeout", type=int, default=900, help="poll timeout in seconds")
    a = ap.parse_args()
    decompile(a.pyc, a.out, a.deobf, a.timeout)


if __name__ == "__main__":
    main()
