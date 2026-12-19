#!/usr/bin/env python3
"""Deploy pcczy elf from its own subdirectory via the shared deploy helper."""
import os
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent


def main():
    env = os.environ.copy()
    env.update({
        "REPO_NAME": "pcczy-elf",
        "SERVICE_NAME": "pcczy-elf",
        "WORK_DIR": "pcczy-elf",
        "ENTRYPOINT": "pcczy_elf_decompiler",
        "BOT_TOKEN_VAR": "ELF_BOT_TOKEN",
        "DEPLOY_BOT_TOKEN": env.get("ELF_BOT_TOKEN", ""),
        "DEPLOY_WEBHOOK_SECRET": env.get("ELF_WEBHOOK_SECRET", "pcczy-elf-9c4a2f"),
    })
    if not env["DEPLOY_BOT_TOKEN"]:
        raise SystemExit("missing ELF_BOT_TOKEN")
    result = subprocess.run([sys.executable, str(ROOT / "deploy_cloud.py")], cwd=ROOT, env=env)
    raise SystemExit(result.returncode)


if __name__ == "__main__":
    main()
