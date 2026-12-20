#!/usr/bin/env python3
"""Keep Render services alive by pinging /health every 10 minutes."""
import time, urllib.request, ssl

ctx = ssl.create_default_context()
ctx.check_hostname = False
ctx.verify_mode = ssl.CERT_NONE

URLS = [
    "https://pcczy-decompiler.onrender.com/health",
    "https://pcczy-elf.onrender.com/health",
]

def main():
    print("pingservice started", flush=True)
    while True:
        for url in URLS:
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "pcczy-ping"})
                with urllib.request.urlopen(req, context=ctx, timeout=30) as r:
                    print(f"ping {url} -> HTTP {r.status}", flush=True)
            except Exception as e:
                print(f"ping {url} -> error: {e}", flush=True)
        time.sleep(600)

if __name__ == "__main__":
    main()
