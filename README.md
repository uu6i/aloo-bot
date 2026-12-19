# pcczy decompiler

Telegram-controlled `.pyc` decompiler. Runs as a Flask webhook service on Render free tier.

## Deploy

1. Push this folder to a GitHub repo.
2. In Render, create **Web Service** and connect that repo. `render.yaml` is detected automatically.
3. Wait for `/health` to return `{"ok":true,...}`.
4. Set the Telegram webhook from any shell with Python + requests:

```sh
python3 pcczy_webhook.py --set-webhook https://pcczy-decompiler.onrender.com/webhook/pcczy-7f3a9d2e
```

5. Send `/start` to `@Pcczyresetbot`.

## Files

- `pcczy_webhook.py` - Telegram webhook bot
- `pcczy_decompiler.py` - original long-polling version, kept for local runs
- `requirements.txt` - Python dependencies
- `Procfile` - gunicorn command
- `render.yaml` - Render service config

## Controls

- `/start`, `/help`, `/status`, `/cleanup`
- `/engine pychaos|pylingual|both`
- `/ttl 0|30|120|900|3600`
- `/deobf on|off`

Inline buttons: engine, TTL, deobfuscation, keep, delete, react.
