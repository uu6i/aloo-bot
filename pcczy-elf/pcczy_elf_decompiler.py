#!/usr/bin/env python3
"""pcczy elf - multi-format binary decompiler bot on Dogbolt + local triage."""
import argparse
import gzip
import hashlib
import html
import io
import json
import math
import os
import pathlib
import re
import struct
import tempfile
import threading
import time
import urllib.parse
import uuid
import zipfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import requests
from elftools.elf.elffile import ELFFile
from flask import Flask, jsonify, request
from pycparser import CParser

BOT_TOKEN = os.environ.get("ELF_BOT_TOKEN", "")
ADMIN_CHAT_ID = int(os.environ.get("ADMIN_CHAT_ID", "8605542364"))
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "pcczy-elf-9c4a2f")
BOT_NAME = "pcczy elf"
API = f"https://api.telegram.org/bot{BOT_TOKEN}"
DOGBOLT = "https://dogbolt.org"
DOGBOLT_MAX = 2_000_000
PYC_MAX = 10 * 1024 * 1024
TMP = pathlib.Path(os.environ.get("TMPDIR") or tempfile.gettempdir()) / "pcczy-elf"
TMP.mkdir(parents=True, exist_ok=True)

SESSION = requests.Session()
SESSION.verify = False
requests.packages.urllib3.disable_warnings()

SETTINGS = {"mode": "bestzip", "ttl": 120, "timeout": 900}
DELETE_AT = {}
JOBS = {}
DELETE_LOCK = threading.Lock()
JOB_LOCK = threading.Lock()
POOL = ThreadPoolExecutor(max_workers=4)
STARTED = time.time()

app = Flask(__name__)

MACHO_MAGICS = {
    b"\xfe\xed\xfa\xce": (32, ">"),
    b"\xce\xfa\xed\xfe": (32, "<"),
    b"\xfe\xed\xfa\xcf": (64, ">"),
    b"\xcf\xfa\xed\xfe": (64, "<"),
}
MACHINE = {
    0x03: "i386", 0x3E: "x86_64", 0xB7: "aarch64", 0x28: "arm",
    0x14: "ppc", 0x15: "ppc64", 0x08: "mips", 0xF3: "riscv",
}
PRELUDE = """
typedef unsigned long size_t;
typedef unsigned int uint;
typedef unsigned char uchar;
typedef unsigned short ushort;
typedef unsigned long long uint64_t;
typedef signed int int32_t;
typedef int bool;
"""


def compact(value):
    return json.dumps(value, separators=(",", ":"))


def api(method, data=None, files=None, timeout=60):
    if not BOT_TOKEN:
        raise RuntimeError("ELF_BOT_TOKEN is not set")
    url = f"{API}/{method}"
    try:
        r = SESSION.post(url, data=data or {}, files=files, timeout=timeout)
    except requests.RequestException as e:
        raise RuntimeError(f"network: {e}") from e
    if not r.ok:
        raise RuntimeError(f"{method}: HTTP {r.status_code} {r.text[:200]}")
    return r.json()


def esc(text):
    return html.escape(str(text), quote=False)


def panel(pairs):
    width = max((len(str(k)) for k, _ in pairs), default=0)
    return "<pre>" + "\n".join(f"{esc(k):<{width}} : {esc(v)}" for k, v in pairs) + "</pre>"


def button(text, data):
    return {"text": text, "callback_data": data}


def is_admin(chat_id):
    return chat_id == ADMIN_CHAT_ID


def schedule_delete(chat_id, message_id, seconds):
    if seconds and seconds > 0:
        with DELETE_LOCK:
            DELETE_AT[(chat_id, message_id)] = time.time() + seconds


def cancel_delete(chat_id, message_id):
    with DELETE_LOCK:
        return DELETE_AT.pop((chat_id, message_id), None) is not None


def sweeper():
    while True:
        time.sleep(1.0)
        now = time.time()
        with DELETE_LOCK:
            due = [key for key, when in DELETE_AT.items() if when <= now]
            for key in due:
                DELETE_AT.pop(key, None)
        for chat_id, message_id in due:
            try:
                api("deleteMessage", {"chat_id": chat_id, "message_id": message_id})
            except Exception:
                pass
        with JOB_LOCK:
            stale = [key for key, job in JOBS.items() if now - job["created"] > 3600]
            for key in stale:
                JOBS.pop(key, None)


def send_text(chat_id, text, markup=None, ttl=0):
    data = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
    if markup:
        data["reply_markup"] = compact(markup)
    mid = api("sendMessage", data)["result"]["message_id"]
    schedule_delete(chat_id, mid, ttl)
    return mid


def edit_text(chat_id, message_id, text, markup=None):
    data = {"chat_id": chat_id, "message_id": message_id, "text": text, "parse_mode": "HTML"}
    if markup:
        data["reply_markup"] = compact(markup)
    api("editMessageText", data)


def edit_markup(chat_id, message_id, markup):
    api("editMessageReplyMarkup", {
        "chat_id": chat_id,
        "message_id": message_id,
        "reply_markup": compact(markup),
    })


def react(chat_id, message_id, emoji="👀", big=False):
    try:
        api("setMessageReaction", {
            "chat_id": chat_id,
            "message_id": message_id,
            "reaction": compact([{"type": "emoji", "emoji": emoji}]),
            "is_big": big,
        })
    except Exception:
        pass


def answer(callback_id, text=None):
    data = {"callback_query_id": callback_id}
    if text:
        data["text"] = text
    try:
        api("answerCallbackQuery", data)
    except Exception:
        pass


def settings_text(admin=False):
    if not admin:
        return panel([
            ("bot", BOT_NAME),
            ("input", "send binary"),
            ("help", "/start"),
        ])
    return panel([
        ("bot", BOT_NAME),
        ("input", "send binary"),
        ("mode", SETTINGS["mode"]),
        ("ttl", f"{SETTINGS['ttl']}s" if SETTINGS["ttl"] else "off"),
        ("timeout", f"{SETTINGS['timeout']}s"),
        ("engine", "dogbolt"),
    ])


def settings_markup(admin=False):
    if not admin:
        return {"inline_keyboard": [[button("REACT", "react")]]}
    return {"inline_keyboard": [
        [button("BEST+ZIP", "mode:bestzip"), button("BEST", "mode:best"), button("ALL", "mode:all")],
        [button("TTL 30", "ttl:30"), button("TTL 120", "ttl:120"), button("TTL OFF", "ttl:0")],
        [button("STATUS", "status"), button("REACT", "react")],
    ]}


def status_text():
    with DELETE_LOCK:
        pending = len(DELETE_AT)
    with JOB_LOCK:
        jobs = len(JOBS)
    return panel([
        ("bot", BOT_NAME),
        ("mode", SETTINGS["mode"]),
        ("ttl", f"{SETTINGS['ttl']}s" if SETTINGS["ttl"] else "off"),
        ("pending", pending),
        ("jobs", jobs),
        ("uptime", f"{int(time.time() - STARTED)}s"),
    ])


def output_markup(job_id, kept=False, admin=False):
    if not admin:
        return {"inline_keyboard": [
            [button("ALL", f"job:{job_id}:all"), button("DELETE", f"job:{job_id}:del")],
            [button("REACT", "react")],
        ]}
    if kept:
        return {"inline_keyboard": [[button("KEPT", "noop"), button("DELETE", f"job:{job_id}:del")]]}
    return {"inline_keyboard": [
        [button("BEST", f"job:{job_id}:best"), button("ALL", f"job:{job_id}:all"), button("ANALYSIS", f"job:{job_id}:analysis")],
        [button("KEEP", f"job:{job_id}:keep"), button("DELETE", f"job:{job_id}:del"), button("REACT", "react")],
    ]}


def send_document(chat_id, filename, content, caption, markup=None):
    data = {
        "chat_id": chat_id,
        "caption": caption,
        "parse_mode": "HTML",
    }
    if markup:
        data["reply_markup"] = compact(markup)
    if isinstance(content, str):
        content = content.encode("utf-8")
    files = {"document": (filename, io.BytesIO(content), "application/octet-stream")}
    mid = api("sendDocument", data, files=files, timeout=120)["result"]["message_id"]
    schedule_delete(chat_id, mid, SETTINGS["ttl"])
    return mid


def entropy(data):
    counts = Counter(data)
    total = len(data) or 1
    return -sum((n / total) * math.log2(n / total) for n in counts.values())


def safe_name(name, fallback="out"):
    value = re.sub(r"[^A-Za-z0-9_.-]", "_", str(name)).strip("._") or fallback
    return value[:100]


def analyze(data, filename):
    info = {
        "file": safe_name(filename),
        "size": f"{len(data):,} bytes",
        "sha256": hashlib.sha256(data).hexdigest()[:16],
        "format": "unknown",
        "arch": "?",
        "bits": "?",
        "endian": "?",
        "type": "?",
        "stripped": "?",
        "symbols": "?",
        "sections": "?",
        "strings": "0",
        "entropy": f"{entropy(data):.2f}",
        "packer": "none",
    }
    text_blob = b" ".join(re.findall(rb"[\x20-\x7e]{5,}", data[:400000])).lower()
    strings = re.findall(rb"[\x20-\x7e]{5,}", data[:400000])
    info["strings"] = str(len(strings))
    packed = [s for s in (b"upx", b"themedia", b"vmprotect", b"aspack", b"nspack", b"pyinstaller") if s in text_blob]
    if packed:
        info["packer"] = ",".join(s.decode() for s in packed)

    if data[:4] == b"\x7fELF":
        info["format"] = "elf"
        info["bits"] = str(64 if data[4] == 2 else 32)
        info["endian"] = "little" if data[5] == 1 else "big"
        try:
            with io.BytesIO(data) as fh:
                elf = ELFFile(fh)
                info["arch"] = str(elf.header.get("e_machine", "?"))
                info["type"] = str(elf.header.get("e_type", "?"))
                sections = list(elf.iter_sections())
                info["sections"] = str(len(sections))
                info["stripped"] = "yes" if not any(s.name == ".symtab" for s in sections) else "no"
                symbols = 0
                for section in sections:
                    if section["sh_type"] in ("SHT_SYMTAB", "SHT_DYNSYM"):
                        symbols += section.num_symbols()
                info["symbols"] = str(symbols)
                for section in sections:
                    if section.name == ".interp":
                        interp = section.data().rstrip(b"\x00").decode("utf-8", "replace")
                        info["type"] = f"{info['type']} ({interp})"
                        break
        except Exception:
            pass
        return info

    if data[:2] == b"MZ":
        info["format"] = "pe"
        try:
            pe = struct.unpack_from("<I", data, 0x3C)[0]
            if data[pe:pe + 4] == b"PE\x00\x00":
                machine = struct.unpack_from("<H", data, pe + 4)[0]
                sections = struct.unpack_from("<H", data, pe + 6)[0]
                symbols = struct.unpack_from("<I", data, pe + 12)[0]
                magic = struct.unpack_from("<H", data, pe + 24)[0]
                info.update({
                    "arch": MACHINE.get(machine, hex(machine)),
                    "bits": "64" if magic == 0x20B else "32",
                    "endian": "little",
                    "type": "exe/dll",
                    "sections": str(sections),
                    "symbols": str(symbols),
                    "stripped": "yes" if symbols == 0 else "no",
                })
        except Exception:
            pass
        return info

    for magic, (bits, endian) in MACHO_MAGICS.items():
        if data[:4] == magic:
            info.update({"format": "macho", "bits": str(bits), "endian": "little" if endian == "<" else "big"})
            try:
                cputype = struct.unpack_from(endian + "I", data, 4)[0]
                filetype = struct.unpack_from(endian + "I", data, 12)[0]
                ncmds = struct.unpack_from(endian + "I", data, 16)[0]
                info.update({
                    "arch": MACHINE.get(cputype & 0xFFFFFFFF, hex(cputype)),
                    "type": {1: "object", 2: "executable", 6: "dylib"}.get(filetype, str(filetype)),
                    "sections": str(ncmds),
                    "stripped": "?",
                })
            except Exception:
                pass
            return info

    return info


def decompilers_expected():
    names = set()
    page = f"{DOGBOLT}/api/decompilers/"
    try:
        while page:
            r = SESSION.get(page, params={"limit": 100}, timeout=30)
            if not r.ok:
                break
            data = r.json()
            for item in data.get("results", []):
                dec = item.get("decompiler") or item
                if dec.get("name"):
                    names.add(dec["name"])
            page = data.get("next")
    except requests.RequestException:
        pass
    return max(len(names), 13)


def absolute(url):
    return urllib.parse.urljoin(DOGBOLT, url)


def dogbolt_upload(data, filename, report):
    for attempt in range(4):
        r = SESSION.post(
            f"{DOGBOLT}/api/binaries/",
            files={"file": (safe_name(filename, "binary"), data, "application/octet-stream")},
            timeout=120,
        )
        if r.status_code == 429:
            delay = int(r.headers.get("Retry-After", "10") or 10)
            report(f"throttled: {delay}s")
            time.sleep(min(delay, 60))
            continue
        if not r.ok:
            raise RuntimeError(f"dogbolt upload: HTTP {r.status_code} {r.text[:180]}")
        payload = r.json()
        ident = payload.get("id")
        if not ident:
            raise RuntimeError("dogbolt: no id")
        url = payload.get("decompilations_url") or f"/api/binaries/{ident}/decompilations/"
        return ident, absolute(url)
    raise RuntimeError("dogbolt upload: throttled too long")


def poll_dogbolt(binary_id, url, expected, report, timeout):
    seen = {}
    reruns = {}
    deadline = time.time() + timeout
    last_report = ""
    while time.time() < deadline:
        results = []
        page = url
        try:
            while page:
                r = SESSION.get(page, params={"completed": "true", "limit": 100}, timeout=60)
                if r.status_code == 429:
                    time.sleep(int(r.headers.get("Retry-After", "10") or 10))
                    break
                if not r.ok:
                    raise RuntimeError(f"dogbolt results: HTTP {r.status_code}")
                payload = r.json()
                results.extend(payload.get("results", []))
                page = payload.get("next")
        except requests.RequestException:
            time.sleep(5)
            continue
        for item in results:
            dec = item.get("decompiler") or {}
            name = dec.get("name") or "unknown"
            version = dec.get("version") or ""
            key = f"{name}|{version}"
            if key in seen:
                continue
            error = item.get("error")
            if error:
                if "exceeded time" in str(error).lower() and reruns.get(key, 0) < 2 and item.get("id"):
                    reruns[key] = reruns.get(key, 0) + 1
                    try:
                        SESSION.post(
                            f"{DOGBOLT}/api/binaries/{binary_id}/decompilations/{item['id']}/rerun/",
                            timeout=30,
                        )
                        continue
                    except requests.RequestException:
                        pass
                seen[key] = {"name": name, "version": version, "error": str(error)[:120]}
                continue
            if item.get("download_url"):
                seen[key] = {
                    "name": name,
                    "version": version,
                    "download_url": item["download_url"],
                    "analysis_time": item.get("analysis_time"),
                }
        status = f"decompilers: {len(seen)}/{expected}"
        if status != last_report:
            report(status)
            last_report = status
        if len(seen) >= expected:
            break
        time.sleep(5)
    return seen


def download_outputs(seen):
    outputs = []
    errors = []
    for item in seen.values():
        if not item.get("download_url"):
            errors.append(f"{item.get('name')}: {item.get('error', 'no output')}")
            continue
        try:
            r = SESSION.get(item["download_url"], timeout=60)
            if not r.ok:
                errors.append(f"{item['name']}: HTTP {r.status_code}")
                continue
            content = r.content
            if content[:2] == b"\x1f\x8b":
                content = gzip.decompress(content)
            text = content.decode("utf-8", "replace")
            outputs.append((safe_name(item["name"]), text))
        except Exception as e:
            errors.append(f"{item.get('name')}: {e}")
    return outputs, errors


def strip_preprocessor(text):
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def score_source(text):
    lines = text.splitlines()
    count = len(lines)
    if count < 8:
        return -100.0
    body = strip_preprocessor(text)
    brace_balance = abs(body.count("{") - body.count("}"))
    functions = len(re.findall(r"(?m)^[A-Za-z_][\w\s\*]*\b[A-Za-z_]\w*\s*\([^;{}]*\)\s*\{", body))
    controls = len(re.findall(r"\b(if|for|while|switch|case|return)\b", body))
    placeholders = len(re.findall(r"\b(FUN_|SUB_|DAT_|LAB_|undefined|UNDEFINED|TODO|\?\?\?)\b", body))
    comments = sum(1 for line in lines if line.lstrip().startswith(("//", "/*", "*")))
    score = min(count, 4000) / 40.0
    score += min(functions, 200) * 2.0
    score += min(controls, 1000) / 10.0
    score -= brace_balance * 3.0
    score -= min(placeholders, 500) * 0.5
    score -= max(0, comments - count * 0.4) * 0.5
    clean = strip_preprocessor(text)
    try:
        CParser().parse(clean, filename="<dec>")
        score += 60
    except Exception:
        try:
            CParser().parse(PRELUDE + clean, filename="<dec>")
            score += 35
        except Exception:
            score -= 20
    return round(score, 1)


def pick_best(outputs):
    scored = [(score_source(text), name, text) for name, text in outputs]
    scored.sort(reverse=True, key=lambda row: row[0])
    return scored[0] if scored else (0.0, "empty.c", "")


def analysis_panel(info, best_name, best_score, outputs, errors, binary_id):
    return panel([
        ("file", info["file"]),
        ("format", info["format"]),
        ("arch", info["arch"]),
        ("bits", info["bits"]),
        ("endian", info["endian"]),
        ("type", info["type"]),
        ("sections", info["sections"]),
        ("symbols", info["symbols"]),
        ("strings", info["strings"]),
        ("entropy", info["entropy"]),
        ("packer", info["packer"]),
        ("outputs", len(outputs)),
        ("best", best_name),
        ("score", best_score),
        ("errors", len(errors)),
        ("id", binary_id or "-"),
    ])


def make_zip(job):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("best.c", job["best_text"])
        for name, text in job["outputs"]:
            zf.writestr(f"{name}.c", text)
        zf.writestr("analysis.txt", job["analysis_html"])
    return buf.getvalue()


def decompile_pychaos(path):
    session = requests.Session()
    session.headers["User-Agent"] = "Mozilla/5.0"
    session.verify = False
    with path.open("rb") as fh:
        r = session.post(
            "https://pychaos.io/upload",
            files={"pyc_file": (path.name, fh, "application/octet-stream")},
            allow_redirects=False,
            timeout=120,
        )
    loc = r.headers.get("Location")
    if r.status_code not in (302, 303) or not loc:
        raise RuntimeError(f"pychaos: HTTP {r.status_code}")
    url = urllib.parse.urljoin("https://pychaos.io", loc)
    deadline = time.time() + 600
    while time.time() < deadline:
        try:
            page = session.get(url, timeout=60)
        except requests.Timeout:
            time.sleep(2)
            continue
        if not page.ok:
            raise RuntimeError(f"pychaos result: HTTP {page.status_code}")
        match = re.search(r"<pre[^>]*>\s*<code>(.*?)</code>\s*</pre>", page.text, re.S | re.I)
        if match:
            return html.unescape(match.group(1)).lstrip("\n")
        time.sleep(2)
    raise RuntimeError("pychaos: timeout")


def download_telegram_file(file_id):
    file_path = api("getFile", {"file_id": file_id})["result"]["file_path"]
    r = SESSION.get(f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}", timeout=120)
    if not r.ok:
        raise RuntimeError(f"download: HTTP {r.status_code}")
    return r.content


def process_job(chat_id, file_id, filename, status_id, admin):
    local = None
    try:
        content = download_telegram_file(file_id)
        name = safe_name(filename)
        stem = pathlib.Path(name).stem or "binary"
        is_pyc = name.lower().endswith(".pyc")
        limit = PYC_MAX if is_pyc else DOGBOLT_MAX
        if len(content) > limit:
            raise RuntimeError(f"too large: {len(content):,} > {limit:,}")
        info = analyze(content, name)
        edit_text(chat_id, status_id, panel([
            ("file", name),
            ("format", info["format"]),
            ("size", info["size"]),
            ("state", "analyzing"),
        ]))
        job_id = uuid.uuid4().hex[:24]
        binary_id = None
        if is_pyc:
            local = TMP / f"{uuid.uuid4().hex}.pyc"
            local.write_bytes(content)
            source = decompile_pychaos(local)
            best_name = f"{stem}_pychaos.py"
            outputs = [("pychaos", source)]
            best_text = source
            best_score = float(len(source.splitlines()))
            errors = []
            analysis_html = analysis_panel(info, best_name, best_score, outputs, errors, binary_id)
            with JOB_LOCK:
                JOBS[job_id] = {
                    "created": time.time(),
                    "best_name": best_name,
                    "best_text": best_text,
                    "outputs": outputs,
                    "analysis_html": analysis_html,
                    "zip_name": f"{stem}_all.zip",
                    "zip_data": make_zip({
                        "best_text": best_text,
                        "outputs": outputs,
                        "analysis_html": analysis_html,
                    }),
                }
            caption = panel([
                ("file", name),
                ("engine", "pychaos"),
                ("lines", len(source.splitlines())),
                ("ttl", f"{SETTINGS['ttl']}s" if SETTINGS["ttl"] else "off"),
            ])
            mid = send_document(chat_id, best_name, best_text, caption, output_markup(job_id, admin=admin))
            react(chat_id, mid, "✅")
        else:
            def report(text):
                try:
                    edit_text(chat_id, status_id, panel([("file", name), ("format", info["format"]), ("state", text)]))
                except Exception:
                    pass

            expected = decompilers_expected()
            binary_id, decomp_url = dogbolt_upload(content, name, report)
            seen = poll_dogbolt(binary_id, decomp_url, expected, report, SETTINGS["timeout"])
            outputs, errors = download_outputs(seen)
            if not outputs:
                raise RuntimeError(f"no decompiler output: {errors[:2]}")
            best_score, best_key, best_text = pick_best(outputs)
            best_name = f"{best_key}.c"
            analysis_html = analysis_panel(info, best_key, best_score, outputs, errors, binary_id)
            with JOB_LOCK:
                JOBS[job_id] = {
                    "created": time.time(),
                    "best_name": best_name,
                    "best_text": best_text,
                    "outputs": outputs,
                    "analysis_html": analysis_html,
                    "zip_name": f"{stem}_all.zip",
                    "zip_data": make_zip({
                        "best_text": best_text,
                        "outputs": outputs,
                        "analysis_html": analysis_html,
                    }),
                }
            best_caption = panel([
                ("file", name),
                ("best", best_key),
                ("score", best_score),
                ("outputs", len(outputs)),
                ("id", binary_id),
            ])
            best_mid = send_document(chat_id, best_name, best_text, best_caption, output_markup(job_id, admin=admin))
            react(chat_id, best_mid, "✅")
            if SETTINGS["mode"] in ("bestzip", "all"):
                zip_caption = panel([
                    ("file", name),
                    ("bundle", "all decompilers"),
                    ("count", len(outputs)),
                    ("best", best_key),
                ])
                send_document(chat_id, f"{stem}_all.zip", JOBS[job_id]["zip_data"], zip_caption, output_markup(job_id, admin=admin))
        edit_text(chat_id, status_id, panel([
            ("file", name),
            ("state", "done"),
            ("outputs", len(outputs)),
            ("best", best_name),
        ]))
        schedule_delete(chat_id, status_id, 10)
    except Exception as e:
        try:
            edit_text(chat_id, status_id, panel([("state", "error"), ("detail", str(e)[:180])]))
        except Exception:
            pass
        schedule_delete(chat_id, status_id, 30)
    finally:
        if local:
            try:
                local.unlink()
            except Exception:
                pass


def handle_command(message):
    chat_id = message["chat"]["id"]
    mid = message["message_id"]
    admin = is_admin(chat_id)
    parts = message.get("text", "").strip().split()
    cmd = parts[0].lower().split("@")[0]
    arg = parts[1].lower() if len(parts) > 1 else ""

    if cmd in ("/start", "/help"):
        send_text(chat_id, settings_text(admin), settings_markup(admin))
        react(chat_id, mid, "⚡")
        return
    if not admin:
        return
    if cmd == "/mode":
        if arg in ("bestzip", "best", "all"):
            SETTINGS["mode"] = arg
        value = SETTINGS["mode"] if arg in ("bestzip", "best", "all") else "bestzip|best|all"
        send_text(chat_id, panel([("mode", value)]), ttl=10)
    elif cmd == "/ttl":
        try:
            value = int(arg)
            if value not in (0, 30, 120, 900):
                raise ValueError
            SETTINGS["ttl"] = value
            send_text(chat_id, panel([("ttl", f"{value}s" if value else "off")]), ttl=10)
        except ValueError:
            send_text(chat_id, panel([("ttl", "0|30|120|900")]), ttl=10)
    elif cmd == "/timeout":
        try:
            value = int(arg)
            if not 120 <= value <= 3600:
                raise ValueError
            SETTINGS["timeout"] = value
            send_text(chat_id, panel([("timeout", f"{value}s")]), ttl=10)
        except ValueError:
            send_text(chat_id, panel([("timeout", "120-3600")]), ttl=10)
    elif cmd == "/status":
        send_text(chat_id, status_text(), ttl=20)
    elif cmd == "/cleanup":
        with DELETE_LOCK:
            keys = list(DELETE_AT)
            DELETE_AT.clear()
        for target_chat, target_mid in keys:
            try:
                api("deleteMessage", {"chat_id": target_chat, "message_id": target_mid})
            except Exception:
                pass
        send_text(chat_id, panel([("cleanup", len(keys))]), ttl=10)


def handle_document(message):
    chat_id = message["chat"]["id"]
    mid = message["message_id"]
    doc = message.get("document", {})
    filename = doc.get("file_name", "binary")
    react(chat_id, mid, "👀")
    status_id = send_text(chat_id, panel([("file", safe_name(filename)), ("state", "queued")]))
    POOL.submit(process_job, chat_id, doc["file_id"], filename, status_id, is_admin(chat_id))


def resend_job(chat_id, job_id, action, source_mid, admin):
    with JOB_LOCK:
        job = JOBS.get(job_id)
    if not job:
        answer(source_mid, "job expired")
        return
    if action == "best":
        if not admin:
            answer(source_mid, "admin only")
            return
        mid = send_document(chat_id, job["best_name"], job["best_text"], panel([("file", job["best_name"]), ("state", "resent")]), output_markup(job_id, admin=admin))
        react(chat_id, mid, "✅")
    elif action == "all":
        mid = send_document(chat_id, job["zip_name"], job["zip_data"], panel([("file", job["zip_name"]), ("state", "resent")]), output_markup(job_id, admin=admin))
        react(chat_id, mid, "📦")
    elif action == "analysis":
        if not admin:
            answer(source_mid, "admin only")
            return
        send_text(chat_id, job["analysis_html"], output_markup(job_id, admin=admin), ttl=60)


def handle_callback(callback):
    chat_id = callback["message"]["chat"]["id"]
    mid = callback["message"]["message_id"]
    data = callback.get("data", "")
    admin = is_admin(chat_id)
    if data.startswith(("mode:", "ttl:", "job:")) and not admin:
        if not (data.startswith("job:") and data.endswith((":all", ":del"))):
            answer(callback["id"], "admin only")
            return
    answer(callback["id"])
    if not admin:
        parts = data.split(":")
        if data == "react":
            react(chat_id, mid, "⚡", big=True)
        elif data == "del" or (len(parts) == 3 and parts[2] == "del"):
            try:
                api("deleteMessage", {"chat_id": chat_id, "message_id": mid})
            except Exception:
                pass
        elif len(parts) == 3 and parts[2] == "all":
            resend_job(chat_id, parts[1], "all", callback["id"], False)
        return
    if data.startswith("mode:"):
        SETTINGS["mode"] = data.split(":", 1)[1]
        edit_text(chat_id, mid, settings_text(True), settings_markup(True))
    elif data.startswith("ttl:"):
        SETTINGS["ttl"] = int(data.split(":", 1)[1])
        edit_text(chat_id, mid, settings_text(True), settings_markup(True))
    elif data == "status":
        edit_text(chat_id, mid, status_text(), settings_markup(True))
    elif data == "react":
        react(chat_id, mid, "⚡", big=True)
    elif data.startswith("job:"):
        parts = data.split(":")
        if len(parts) == 3:
            job_id, action = parts[1], parts[2]
            if action == "keep":
                cancel_delete(chat_id, mid)
                edit_markup(chat_id, mid, output_markup(job_id, kept=True, admin=True))
                react(chat_id, mid, "🔒")
            elif action == "del":
                try:
                    api("deleteMessage", {"chat_id": chat_id, "message_id": mid})
                except Exception:
                    pass
            else:
                resend_job(chat_id, job_id, action, callback["id"], True)
    elif data == "noop":
        pass


def process_update(update):
    if "callback_query" in update:
        cq = update["callback_query"]
        if cq.get("message", {}).get("chat", {}).get("id") is not None:
            handle_callback(cq)
        return
    message = update.get("message") or update.get("edited_message")
    if not message or message.get("chat", {}).get("id") is None:
        return
    if message.get("text", "").startswith("/"):
        handle_command(message)
    elif message.get("document"):
        handle_document(message)


@app.get("/health")
def health():
    return jsonify(ok=True, bot=BOT_NAME, mode=SETTINGS["mode"])


@app.post(f"/webhook/{WEBHOOK_SECRET}")
def webhook():
    update = request.get_json(silent=True) or {}
    try:
        process_update(update)
    except Exception as exc:
        app.logger.exception("update failed: %s", exc)
    return jsonify(ok=True)


threading.Thread(target=sweeper, daemon=True).start()


def main():
    parser = argparse.ArgumentParser(description=BOT_NAME)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--set-webhook")
    parser.add_argument("--delete-webhook", action="store_true")
    args = parser.parse_args()

    if args.set_webhook:
        api("setWebhook", {
            "url": args.set_webhook,
            "allowed_updates": compact(["message", "callback_query"]),
            "drop_pending_updates": True,
        })
        print(f"webhook: {args.set_webhook}")
        return
    if args.delete_webhook:
        api("deleteWebhook", {"drop_pending_updates": True})
        print("webhook deleted")
        return

    me = api("getMe")["result"]
    print(f"bot: @{me.get('username', '?')}")
    if args.check:
        return
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))


if __name__ == "__main__":
    main()
