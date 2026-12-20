#!/usr/bin/env python3
"""pcczy decompiler - Telegram webhook service."""
import argparse
import html
import io
import json
import os
import pathlib
import re
import tempfile
import threading
import time
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from flask import Flask, jsonify, request

TOKEN = os.environ.get("BOT_TOKEN", "9103955707:AAE1N9O-YB9lvubZhjFPRqX0b4MpNp_IsK4")
ADMIN_CHAT_ID = int(os.environ.get("ADMIN_CHAT_ID", "8605542364"))
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "pcczy-7f3a9d2e")
BOT_NAME = "pcczy decompiler"
API = f"https://api.telegram.org/bot{TOKEN}"
TMP = pathlib.Path(os.environ.get("TMPDIR") or tempfile.gettempdir()) / "pcczy"
TMP.mkdir(parents=True, exist_ok=True)

SESSION = requests.Session()
SESSION.verify = False
requests.packages.urllib3.disable_warnings()

ENGINES = ("pychaos", "pylingual")
SETTINGS = {"engine": "pychaos", "ttl": 120, "deobf": False}
DELETE_AT = {}
DELETE_LOCK = threading.Lock()
POOL = ThreadPoolExecutor(max_workers=4)
STARTED = time.time()

app = Flask(__name__)


def compact(value):
    return json.dumps(value, separators=(",", ":"))


def api(method, data=None, files=None, timeout=60):
    url = f"{API}/{method}"
    try:
        if files:
            r = SESSION.post(url, data=data or {}, files=files, timeout=timeout)
        else:
            r = SESSION.post(url, data=data or {}, timeout=timeout)
    except requests.RequestException as e:
        raise RuntimeError(f"network: {e}") from e
    if not r.ok:
        raise RuntimeError(f"{method}: HTTP {r.status_code} {r.text[:200]}")
    return r.json()


def escape(text):
    return html.escape(str(text), quote=False)


def panel(pairs):
    width = max((len(str(k)) for k, _ in pairs), default=0)
    return "<pre>" + "\n".join(f"{escape(k):<{width}} : {escape(v)}" for k, v in pairs) + "</pre>"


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
            ("input", "send .pyc"),
            ("help", "/start"),
        ])
    return panel([
        ("bot", BOT_NAME),
        ("engine", SETTINGS["engine"]),
        ("ttl", f"{SETTINGS['ttl']}s" if SETTINGS["ttl"] else "off"),
        ("deobf", "on" if SETTINGS["deobf"] else "off"),
        ("input", "send .pyc"),
    ])


def settings_markup(admin=False):
    if not admin:
        return {"inline_keyboard": [[button("REACT", "react")]]}
    return {"inline_keyboard": [
        [button("PYCHAOS", "eng:pychaos"), button("PYLINGUAL", "eng:pylingual"), button("BOTH", "eng:both")],
        [button("TTL 30", "ttl:30"), button("TTL 120", "ttl:120"), button("TTL 900", "ttl:900"), button("TTL OFF", "ttl:0")],
        [button("DEOBF ON", "deobf:1"), button("DEOBF OFF", "deobf:0")],
        [button("STATUS", "status"), button("REACT", "react")],
    ]}


def status_text():
    with DELETE_LOCK:
        pending = len(DELETE_AT)
    return panel([
        ("bot", BOT_NAME),
        ("engine", SETTINGS["engine"]),
        ("ttl", f"{SETTINGS['ttl']}s" if SETTINGS["ttl"] else "off"),
        ("deobf", "on" if SETTINGS["deobf"] else "off"),
        ("pending", pending),
        ("uptime", f"{int(time.time() - STARTED)}s"),
    ])


def output_markup(admin=False):
    if admin:
        return {"inline_keyboard": [[button("KEEP", "keep"), button("DELETE", "del"), button("REACT", "react")]]}
    return {"inline_keyboard": [[button("DELETE", "del"), button("REACT", "react")]]}


def extract_pychaos(page):
    m = re.search(r"<pre[^>]*>\s*<code>(.*?)</code>\s*</pre>", page, re.S | re.I)
    if not m:
        return None, ""
    version = ""
    v = re.search(r"<title>[^|]*\|\s*Python\s*([\d.]+)</title>", page, re.I)
    if v:
        version = v.group(1)
    return html.unescape(m.group(1)).lstrip("\n"), version


def decompile_pychaos(path, deobf=False):
    s = requests.Session()
    s.headers["User-Agent"] = "Mozilla/5.0"
    s.verify = False
    data = {"deobf_name": "yes"} if deobf else None
    with path.open("rb") as fh:
        r = s.post(
            "https://pychaos.io/upload",
            files={"pyc_file": (path.name, fh, "application/octet-stream")},
            data=data,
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
            g = s.get(url, timeout=60)
        except requests.Timeout:
            time.sleep(2)
            continue
        if not g.ok:
            raise RuntimeError(f"pychaos result: HTTP {g.status_code}")
        source, version = extract_pychaos(g.text)
        if source is not None:
            if "failed" in g.text.lower() and not source.strip():
                raise RuntimeError("pychaos: reported failure")
            return source, version
        time.sleep(2)
    raise RuntimeError("pychaos: timeout")


def decompile_pylingual(path, deobf=False):
    s = requests.Session()
    s.verify = False
    base = "https://api.pylingual.io"
    with path.open("rb") as fh:
        r = s.post(
            f"{base}/upload",
            files={"file": (path.name, fh, "application/octet-stream")},
            data={"fileName": path.name},
            timeout=120,
        )
    if not r.ok:
        raise RuntimeError(f"pylingual upload: HTTP {r.status_code} {r.text[:120]}")
    j = r.json()
    if not j.get("success") or not j.get("identifier"):
        raise RuntimeError(f"pylingual upload rejected: {str(j)[:120]}")
    ident = j["identifier"]
    try:
        deadline = time.time() + 900
        while time.time() < deadline:
            q = s.get(f"{base}/get_progress", params={"identifier": ident}, timeout=60)
            if not q.ok:
                raise RuntimeError(f"pylingual progress: HTTP {q.status_code}")
            stage = q.json().get("stage")
            if stage in ("error", "failed"):
                raise RuntimeError(f"pylingual: stage {stage}")
            if stage in ("done", "completed", "finished"):
                break
            time.sleep(3)
        else:
            raise RuntimeError("pylingual: timeout")
        v = s.get(f"{base}/view_chimera", params={"identifier": ident}, timeout=60)
        if not v.ok:
            raise RuntimeError(f"pylingual view: HTTP {v.status_code}")
        payload = v.json()["editor_content"]
        raw = payload["file_raw_python"]
        if not raw.get("decompilation_successful"):
            raise RuntimeError("pylingual: decompilation unsuccessful")
        return raw["editor_content"], payload.get("python_version", "")
    finally:
        try:
            s.delete(f"{base}/delete", params={"identifier": ident}, timeout=30)
        except requests.RequestException:
            pass


def download_telegram_file(file_id):
    file_path = api("getFile", {"file_id": file_id})["result"]["file_path"]
    r = SESSION.get(f"https://api.telegram.org/file/bot{TOKEN}/{file_path}", timeout=120)
    if not r.ok:
        raise RuntimeError(f"download: HTTP {r.status_code}")
    return r.content


def process_job(chat_id, file_id, filename, status_id, admin):
    local = None
    try:
        content = download_telegram_file(file_id)
        name = re.sub(r"[^A-Za-z0-9_.-]", "_", pathlib.Path(filename).name) or "input.pyc"
        if len(content) > 10 * 1024 * 1024:
            raise RuntimeError("too large: 10 MB max")
        local = TMP / f"{uuid.uuid4().hex}.pyc"
        local.write_bytes(content)
        engines = ENGINES if SETTINGS["engine"] == "both" else (SETTINGS["engine"],)
        results = []
        failed = []
        with ThreadPoolExecutor(max_workers=len(engines)) as pool:
            futures = {}
            for engine in engines:
                if engine == "pychaos":
                    futures[pool.submit(decompile_pychaos, local, SETTINGS["deobf"])] = engine
                else:
                    futures[pool.submit(decompile_pylingual, local, SETTINGS["deobf"])] = engine
            for future in as_completed(futures):
                engine = futures[future]
                try:
                    source, version = future.result()
                    results.append((engine, source, version))
                    try:
                        edit_text(chat_id, status_id, panel([("file", name), ("state", f"decompiling with {engine}...")]))
                    except Exception:
                        pass
                except Exception as exc:
                    failed.append(f"{engine}: {str(exc)[:80]}")
        if not results:
            raise RuntimeError("; ".join(failed) or "no output")
        stem = pathlib.Path(name).stem or "source"
        markup = output_markup(admin)
        for engine, source, version in results:
            out_name = f"{stem}_{engine}.py"
            caption = panel([
                ("file", name),
                ("engine", engine),
                ("version", version or "?"),
                ("lines", len(source.splitlines())),
                ("ttl", f"{SETTINGS['ttl']}s" if SETTINGS["ttl"] else "off"),
            ])
            res = api(
                "sendDocument",
                {"chat_id": chat_id, "caption": caption, "parse_mode": "HTML",
                 "reply_markup": compact(markup)},
                files={"document": (out_name, io.BytesIO(source.encode("utf-8")), "text/x-python")},
                timeout=120,
            )
            mid = res["result"]["message_id"]
            schedule_delete(chat_id, mid, SETTINGS["ttl"])
            react(chat_id, mid, "✅")
        edit_text(chat_id, status_id, panel([("file", name), ("state", "done"), ("outputs", len(results))]))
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
    if cmd == "/engine":
        if arg in ENGINES or arg == "both":
            SETTINGS["engine"] = arg
        value = SETTINGS["engine"] if arg in ENGINES or arg == "both" else "pychaos|pylingual|both"
        send_text(chat_id, panel([("engine", value)]), ttl=10)
    elif cmd == "/ttl":
        try:
            value = int(arg)
            if value not in (0, 30, 120, 900, 3600):
                raise ValueError
            SETTINGS["ttl"] = value
            send_text(chat_id, panel([("ttl", f"{value}s" if value else "off")]), ttl=10)
        except ValueError:
            send_text(chat_id, panel([("ttl", "0|30|120|900|3600")]), ttl=10)
    elif cmd == "/deobf":
        if arg in ("on", "1"):
            SETTINGS["deobf"] = True
        elif arg in ("off", "0"):
            SETTINGS["deobf"] = False
        send_text(chat_id, panel([("deobf", "on" if SETTINGS["deobf"] else "off")]), ttl=10)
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
    filename = doc.get("file_name", "input.pyc")
    if not filename.lower().endswith(".pyc"):
        send_text(chat_id, panel([("error", "only .pyc")]), ttl=10)
        react(chat_id, mid, "⚠️")
        return
    react(chat_id, mid, "👀")
    status_id = send_text(chat_id, panel([("file", filename), ("state", "queued")]))
    POOL.submit(process_job, chat_id, doc["file_id"], filename, status_id, is_admin(chat_id))


def handle_callback(callback):
    chat_id = callback["message"]["chat"]["id"]
    mid = callback["message"]["message_id"]
    data = callback.get("data", "")
    admin = is_admin(chat_id)
    if not admin and data.startswith(("eng:", "ttl:", "deobf:", "status", "keep")):
        answer(callback["id"], "admin only")
        return
    answer(callback["id"])
    if not admin:
        if data == "react":
            react(chat_id, mid, "⚡", big=True)
        elif data == "del":
            try:
                api("deleteMessage", {"chat_id": chat_id, "message_id": mid})
            except Exception:
                pass
        return
    if data.startswith("eng:"):
        SETTINGS["engine"] = data.split(":", 1)[1]
        edit_text(chat_id, mid, settings_text(True), settings_markup(True))
    elif data.startswith("ttl:"):
        SETTINGS["ttl"] = int(data.split(":", 1)[1])
        edit_text(chat_id, mid, settings_text(True), settings_markup(True))
    elif data.startswith("deobf:"):
        SETTINGS["deobf"] = data.endswith("1")
        edit_text(chat_id, mid, settings_text(True), settings_markup(True))
    elif data == "status":
        edit_text(chat_id, mid, status_text(), settings_markup(True))
    elif data == "react":
        react(chat_id, mid, "⚡", big=True)
    elif data == "keep":
        cancel_delete(chat_id, mid)
        edit_markup(chat_id, mid, {"inline_keyboard": [[button("KEPT", "noop")]]})
        react(chat_id, mid, "🔒")
    elif data == "del":
        try:
            api("deleteMessage", {"chat_id": chat_id, "message_id": mid})
        except Exception:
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
    return jsonify(ok=True, bot=BOT_NAME, engine=SETTINGS["engine"])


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
    parser.add_argument("--set-webhook")
    parser.add_argument("--delete-webhook", action="store_true")
    args = parser.parse_args()

    if args.set_webhook:
        api("setWebhook", {"url": args.set_webhook, "allowed_updates": compact(["message", "callback_query"]), "drop_pending_updates": True})
        print(f"webhook: {args.set_webhook}")
    elif args.delete_webhook:
        api("deleteWebhook", {"drop_pending_updates": True})
        print("webhook deleted")
    else:
        app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))


if __name__ == "__main__":
    main()
