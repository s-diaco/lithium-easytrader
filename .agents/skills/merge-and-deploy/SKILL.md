---
name: merge-and-deploy
description: >-
  Use this skill when the user asks to merge a pull request into main and
  pull, build, install, or deploy it on the production server.
---

# Merge PR & Deploy to Production Server

Procedure for merging a `lithium-easytrader` pull request to `main` and deploying it to the production `selfhost_stack` server.

## 1. Inspect & Merge the PR

1. Inspect the target PR (or list open PRs with `gh pr list`) and check whether `pyproject.toml` or `Dockerfile` changed:
   ```bash
   gh pr view <PR_NUMBER> --json number,title,state,headRefName,baseRefName,mergeable
   gh pr diff <PR_NUMBER> --name-only
   ```
2. Merge to `main` and delete the feature branch:
   ```bash
   gh pr merge <PR_NUMBER> --merge --delete-branch
   ```
3. Sync local `main` (if local uncommitted WIP blocks checkout, `git stash push` first rather than discarding it):
   ```bash
   git checkout main && git pull origin main
   ```

## 2. Pull & Install on the Server (`root@193.111.234.251`)

Connect directly via `ssh root@193.111.234.251` (Tailscale is not required).

- **Repo path:** `/root/lithium-easytrader`
- **Compose project:** `/root/selfhost_stack` (includes `/root/lithium-easytrader/deploy/selfhost-overlay.yml`)
- **Image / container:** `selfhost-lithium-easytrader:latest` / `lithium-easytrader`

### Fast Path (when `pyproject.toml` and `Dockerfile` did NOT change)

`Dockerfile` copies `src/` before `playwright install-deps chromium`, so a full `--build` invalidates the apt layer and can time out against `deb.debian.org`. Instead, layer the updated files onto the existing `selfhost-lithium-easytrader:latest` image using `DOCKER_BUILDKIT=0` (keeps local tag resolution offline):

```bash
ssh root@193.111.234.251 'cd /root/lithium-easytrader && git pull origin main && DOCKER_BUILDKIT=0 docker build -t selfhost-lithium-easytrader:latest -f - /root/lithium-easytrader << "EOF"
FROM selfhost-lithium-easytrader:latest
USER root
RUN rm -rf /usr/local/lib/python3.12/site-packages/lithium_easytrader /app/src
COPY src /app/src
COPY README.md pyproject.toml selectors.yaml /app/
RUN cp -r /app/src/lithium_easytrader /usr/local/lib/python3.12/site-packages/lithium_easytrader \
    && python -m compileall -q /usr/local/lib/python3.12/site-packages/lithium_easytrader \
    && chown -R appuser:appuser /app/src /usr/local/lib/python3.12/site-packages/lithium_easytrader
USER appuser
EOF
cd /root/selfhost_stack && docker compose up -d --no-build lithium-easytrader'
```

### Full Rebuild Path (when `pyproject.toml` or `Dockerfile` DID change)

Before a rebuild that hits `apt-get` or the Playwright browser download, probe mirrors from the VPS. Throughput moves: on the 2026-12-16 deploy of 0.6.1, `deb.debian.org` was about 180 B/s (an earlier deploy saw about 13 KB/s), and the official Playwright CDN returned 403/400.

When the default is slow or blocked, prefer these for that build only. Apply them in a temporary Dockerfile (delete it after the image is tagged) or as `--build-arg`. Leave the repo `Dockerfile` unchanged.

- Debian apt, including `debian-security`: `https://mirror.arvancloud.ir` (fastest probe that also served security).
- Playwright: `PLAYWRIGHT_DOWNLOAD_HOST=https://cdn.npmmirror.com/binaries/playwright`. `https://npmmirror.com/mirrors/playwright` also worked and was slower on the confirmation sample. The repo `Dockerfile` already accepts this build arg.

```bash
ssh root@193.111.234.251 "cd /root/lithium-easytrader && git pull origin main && cd /root/selfhost_stack && docker compose up -d --build lithium-easytrader"
```

## 3. Verify Deployment

Run after the container restarts (allow ~3 seconds for Uvicorn startup):

```bash
ssh root@193.111.234.251 "sleep 3 && docker ps --filter name=lithium-easytrader --format 'table {{.Names}}\t{{.Status}}\t{{.Image}}' && docker logs --tail 25 lithium-easytrader && docker exec lithium-easytrader python -c 'import urllib.request; print(urllib.request.urlopen(\"http://127.0.0.1:8000/health\").read().decode())' && docker exec lithium-easytrader lithium-easytrader list-users"
```

Confirm:
- Container status is `Up ... (healthy)`.
- Logs show `Order scheduler started.` and `Uvicorn running on http://0.0.0.0:8000`.
- `/health` returns `{"status":"ok","version":"<package version>"}`.
- `lithium-easytrader list-users` lists the expected users without errors.
