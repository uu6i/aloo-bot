#!/usr/bin/env python3
"""Deploy pcczy decompiler to GitHub + Render using tokens in the environment."""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time

import requests
import urllib3

urllib3.disable_warnings()

ROOT = pathlib.Path(__file__).resolve().parent
REPO_NAME = os.environ.get("REPO_NAME", "pcczy-decompiler")
SERVICE_NAME = os.environ.get("SERVICE_NAME", "pcczy-decompiler")
WORK_DIR = ROOT / os.environ.get("WORK_DIR", "")
ENTRYPOINT = os.environ.get("ENTRYPOINT", "pcczy_webhook")
BOT_TOKEN = os.environ.get("DEPLOY_BOT_TOKEN", "9103955707:AAE1N9O-YB9lvubZhjFPRqX0b4MpNp_IsK4")
WEBHOOK_SECRET = os.environ.get("DEPLOY_WEBHOOK_SECRET", "pcczy-7f3a9d2e")
BOT_TOKEN_VAR = os.environ.get("BOT_TOKEN_VAR", "BOT_TOKEN")
DEPLOY_TIMEOUT = int(os.environ.get("DEPLOY_TIMEOUT", "900"))


def required(name, value):
    if not value:
        print(f"missing {name}", file=sys.stderr)
        raise SystemExit(2)
    return value


def request(method, url, token=None, payload=None, params=None, timeout=60):
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if payload is not None:
        headers["Content-Type"] = "application/json"
    try:
        r = requests.request(
            method,
            url,
            headers=headers,
            json=payload,
            params=params,
            timeout=timeout,
            verify=False,
        )
    except requests.RequestException as e:
        raise RuntimeError(f"{method} {url}: {e}") from e
    if not r.ok:
        raise RuntimeError(f"{method} {url}: HTTP {r.status_code} {r.text[:400]}")
    return r.json() if r.content else None


def run(cmd, env=None, check=True):
    print(f"$ {' '.join(cmd)}")
    return subprocess.run(cmd, cwd=WORK_DIR, env=env, check=check, text=True, capture_output=True)


def gh_user(gh_token):
    user = request("GET", "https://api.github.com/user", gh_token)
    return user["login"]


def ensure_repo(gh_token, login):
    url = f"https://api.github.com/repos/{login}/{REPO_NAME}"
    try:
        return request("GET", url, gh_token)["html_url"]
    except RuntimeError as e:
        if "HTTP 404" not in str(e):
            raise
    repo = request(
        "POST",
        "https://api.github.com/user/repos",
        gh_token,
        payload={
            "name": REPO_NAME,
            "private": True,
            "description": f"{SERVICE_NAME} Telegram webhook service",
            "auto_init": False,
        },
    )
    print(f"github: created private repo {repo['full_name']}")
    return repo["html_url"]


def sync_local_repo():
    status = run(["git", "status", "--porcelain"]).stdout.strip()
    if status:
        run(["git", "add", "-A"])
        run(["git", "commit", "-m", "deploy sync"])
    run(["git", "branch", "-M", "main"])


def push_repo(login, gh_token):
    sync_local_repo()
    remote = f"https://github.com/{login}/{REPO_NAME}.git"
    remotes = run(["git", "remote"]).stdout.split()
    if "origin" in remotes:
        run(["git", "remote", "set-url", "origin", remote])
    else:
        run(["git", "remote", "add", "origin", remote])
    with tempfile.TemporaryDirectory() as temp:
        env = os.environ.copy()
        env["GH_TOKEN"] = gh_token
        env["GIT_CONFIG_GLOBAL"] = str(pathlib.Path(temp) / "gitconfig")
        run(["gh", "auth", "setup-git"], env=env)
        result = run(["git", "push", "-u", "origin", "main"], env=env)
    print((result.stdout + result.stderr).strip())


def render_owner(render_token):
    explicit = os.environ.get("RENDER_OWNER_ID")
    if explicit:
        return explicit
    owners = request("GET", "https://api.render.com/v1/owners?limit=100", render_token)
    if not owners:
        raise RuntimeError("render: no workspaces available to this API key")
    for item in owners:
        if item["owner"].get("type") == "user":
            return item["owner"]["id"]
    return owners[0]["owner"]["id"]


def find_render_service(render_token, owner_id):
    services = request(
        "GET",
        "https://api.render.com/v1/services",
        render_token,
        params={"limit": 100, "ownerId": owner_id},
    )
    for item in services or []:
        if item["service"]["name"] == SERVICE_NAME:
            return item["service"]
    return None


def create_render_service(render_token, owner_id, repo_url):
    payload = {
        "type": "web_service",
        "name": SERVICE_NAME,
        "ownerId": owner_id,
        "repo": repo_url,
        "branch": "main",
        "autoDeployTrigger": "commit",
        "envVars": [
            {"key": BOT_TOKEN_VAR, "value": BOT_TOKEN},
            {"key": "ADMIN_CHAT_ID", "value": "8605542364"},
            {"key": "WEBHOOK_SECRET", "value": WEBHOOK_SECRET},
            {"key": "PYTHON_VERSION", "value": "3.14.0"},
        ],
        "serviceDetails": {
            "runtime": "python",
            "plan": "free",
            "region": "oregon",
            "envSpecificDetails": {
                "buildCommand": "pip install -r requirements.txt",
                "startCommand": f"gunicorn {ENTRYPOINT}:app --bind 0.0.0.0:$PORT --workers 1 --threads 8 --timeout 120",
            },
            "healthCheckPath": "/health",
        },
    }
    data = request("POST", "https://api.render.com/v1/services", render_token, payload=payload, timeout=120)
    print(f"render: created service {data['service']['id']}")
    return data["service"], data.get("deployId")


def trigger_deploy(render_token, service_id):
    data = request(
        "POST",
        f"https://api.render.com/v1/services/{service_id}/deploys",
        render_token,
        payload={"clearCache": "do_not_clear"},
    )
    deploy = (data or {}).get("deploy") or data or {}
    deploy_id = deploy.get("id")
    if not deploy_id:
        deploys = request(
            "GET",
            f"https://api.render.com/v1/services/{service_id}/deploys",
            render_token,
            params={"limit": 1},
        )
        if deploys:
            deploy_id = deploys[0]["deploy"]["id"]
    print(f"deploy: triggered {deploy_id}")
    return deploy_id


def wait_deploy(render_token, service_id, deploy_id):
    if not deploy_id:
        return
    deadline = time.time() + DEPLOY_TIMEOUT
    last = None
    while time.time() < deadline:
        data = request(
            "GET",
            f"https://api.render.com/v1/services/{service_id}/deploys/{deploy_id}",
            render_token,
        )
        status = data.get("status")
        if status != last:
            print(f"deploy: {status}")
            last = status
        if status == "live":
            return
        if status in {"failed", "canceled", "cancelled"}:
            raise RuntimeError(f"deploy: {status}")
        time.sleep(10)
    raise RuntimeError(f"deploy: timeout after {DEPLOY_TIMEOUT}s")


def service_url(service):
    url = (service.get("serviceDetails") or {}).get("url")
    if not url:
        url = f"https://{SERVICE_NAME}.onrender.com"
    return url.rstrip("/")


def set_webhook(url):
    webhook = f"{url}/webhook/{WEBHOOK_SECRET}"
    data = request(
        "POST",
        f"https://api.telegram.org/bot{BOT_TOKEN}/setWebhook",
        payload={
            "url": webhook,
            "allowed_updates": ["message", "callback_query"],
            "drop_pending_updates": True,
        },
    )
    if not data.get("ok"):
        raise RuntimeError(f"telegram setWebhook: {data}")
    info = request("GET", f"https://api.telegram.org/bot{BOT_TOKEN}/getWebhookInfo")["result"]
    print(f"webhook: {webhook}")
    print(f"webhook pending: {info.get('pending_update_count', 0)}")
    return webhook


def wait_health(url):
    deadline = time.time() + 180
    while time.time() < deadline:
        try:
            r = requests.get(f"{url}/health", timeout=30, verify=False)
            if r.ok and r.json().get("ok"):
                print(f"health: {r.text.strip()}")
                return
        except requests.RequestException:
            pass
        time.sleep(10)
    raise RuntimeError("health: service did not become healthy")


def main():
    gh_token = required("GH_TOKEN or GITHUB_TOKEN", os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN"))
    render_token = required("RENDER_API_KEY", os.environ.get("RENDER_API_KEY"))

    print("github: authenticating")
    login = gh_user(gh_token)
    print(f"github: {login}")
    repo_url = ensure_repo(gh_token, login)
    push_repo(login, gh_token)
    print(f"github: {repo_url}")

    print("render: authenticating")
    owner_id = render_owner(render_token)
    service = find_render_service(render_token, owner_id)
    deploy_id = None
    if service:
        print(f"render: using existing service {service['id']}")
        deploy_id = trigger_deploy(render_token, service["id"])
    else:
        service, deploy_id = create_render_service(render_token, owner_id, repo_url)
    url = service_url(service)
    wait_deploy(render_token, service["id"], deploy_id)
    wait_health(url)
    set_webhook(url)

    print("---")
    print(f"repo    : {repo_url}")
    print(f"service : {url}")
    print(f"status  : live")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"error: {e}", file=sys.stderr)
        hint = str(e)
        if "HTTP 401" in hint:
            print("hint: token is invalid or expired", file=sys.stderr)
        elif "HTTP 403" in hint and "api.github.com" in hint:
            print("hint: GitHub token needs repo write access, or SSO must be authorized", file=sys.stderr)
        elif "repo" in hint.lower() and "render" in hint.lower():
            print("hint: connect GitHub to Render once in Render Dashboard > Account Settings > Connected Accounts", file=sys.stderr)
        raise SystemExit(1)
