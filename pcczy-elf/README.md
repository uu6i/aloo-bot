# pcczy elf

Telegram webhook bot for native binary decompilation through Dogbolt, with local file triage and .pyc routing through PyChaos.

Deployed on Render from a private GitHub repo. Environment variables:

- `ELF_BOT_TOKEN`: Telegram bot token.
- `ADMIN_CHAT_ID`: only this chat can change settings and use admin controls.
- `WEBHOOK_SECRET`: webhook path secret.

Users send ELF, PE, Mach-O, `.so`, `.dll`, `.dylib`, `.exe`, unknown native binaries (2 MB cap), or `.pyc` (10 MB cap).

Files are uploaded to Dogbolt or PyChaos. Only send files you are allowed to share.
