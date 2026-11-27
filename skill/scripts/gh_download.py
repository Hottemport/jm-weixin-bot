#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""云端接力下载：让 GitHub Actions 跑 jmcomic，本地只负责取回 PDF。

本机网络连不上禁漫时用这个：触发 fork 里的 download_dispatch 工作流，
轮询运行结果，下载 artifact，解压出 PDF。

需要的环境变量：
  GH_TOKEN   带 actions:write 权限的 GitHub token（fine-grained，仅限自己的 fork）
  GH_REPO    owner/repo，默认按 token 自动查（不推荐，建议显式给）
  GH_REF     分支，默认 master
"""

from __future__ import annotations

import io
import json
import os
import tarfile
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

API = "https://api.github.com"
WORKFLOW = "download_dispatch.yml"


def _load_env_file() -> None:
    """从 ~/.jm-weixin/gh.env 补齐环境变量（插件直接 spawn 时也能读到）。"""
    if os.environ.get("GH_TOKEN") and os.environ.get("GH_REPO"):
        return
    path = Path(os.environ.get("JM_GH_ENV") or (Path.home() / ".jm-weixin" / "gh.env"))
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip())
    except OSError:
        pass


def _token() -> str:
    _load_env_file()
    return os.environ.get("GH_TOKEN", "").strip()


def _repo() -> str:
    _load_env_file()
    return os.environ.get("GH_REPO", "").strip()


def _ref() -> str:
    return os.environ.get("GH_REF", "master").strip() or "master"


def _req(url: str, method: str = "GET", payload: dict | None = None,
         timeout: float = 60.0, raw: bool = False):
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": "Bearer " + _token(),
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "jm-weixin-bot",
    }
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read()
        if raw:
            return body
        return json.loads(body or b"{}")


def available() -> bool:
    return bool(_token() and _repo())


def dispatch(jm_id: str) -> float:
    """触发一次工作流，返回触发时刻（用于筛运行记录）。"""
    repo = _repo()
    url = "%s/repos/%s/actions/workflows/%s/dispatches" % (API, repo, WORKFLOW)
    started = time.time()
    _req(url, "POST", {
        "ref": _ref(),
        "inputs": {
            "JM_ALBUM_IDS": str(jm_id),
            "PDF_OPTION": "是 | 本子维度合并pdf",
            "UPLOAD_NAME": "JM_%s" % jm_id,
            "ZIP_NAME": "JM_%s.tar.gz" % jm_id,
            "IMAGE_QUALITY": "88",
        },
    })
    return started


def wait_run(started: float, timeout: float = 900.0, progress=None) -> int:
    """用 gh CLI 轮询这次触发的运行，返回 run id。"""
    import subprocess

    repo = _repo()
    deadline = time.time() + timeout
    last_state = None
    while time.time() < deadline:
        try:
            out = subprocess.run(
                ["gh", "run", "list", "-R", repo, "--workflow", WORKFLOW,
                 "--limit", "10", "--json", "databaseId,status,conclusion,createdAt,event"],
                check=True, capture_output=True, text=True, timeout=60,
                env={**os.environ, "GH_TOKEN": _token()},
            ).stdout
            runs = json.loads(out or "[]")
        except Exception:
            time.sleep(5)
            continue
        runs = [r for r in runs if r.get("event") == "workflow_dispatch"]
        runs = [r for r in runs if _parse_ts(r.get("createdAt") or "") >= started - 30]
        if not runs:
            time.sleep(5)
            continue
        run = max(runs, key=lambda r: _parse_ts(r.get("createdAt") or ""))
        state = (run.get("status"), run.get("conclusion"))
        if state != last_state and progress:
            progress("☁️ 云端任务：%s" % (state[1] if state[0] == "completed" else "运行中"))
            last_state = state
        if run.get("status") == "completed":
            if run.get("conclusion") != "success":
                raise RuntimeError("云端下载失败：%s" % (run.get("conclusion") or "unknown"))
            return int(run["databaseId"])
        time.sleep(8)
    raise RuntimeError("云端下载超时（%d 秒）" % int(timeout))


def _parse_ts(text: str) -> float:
    try:
        import calendar
        return float(calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ")))
    except Exception:
        return 0.0


def fetch_artifact(run_id: int, jm_id: str, dest_dir: Path) -> Path:
    """用 gh CLI 下载 artifact（它自己处理跳转和鉴权），再解出 PDF。"""
    import subprocess

    repo = _repo()
    dest_dir.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="jm-cloud-"))
    try:
        subprocess.run(
            ["gh", "run", "download", str(run_id), "-R", repo, "-D", str(work)],
            check=True, capture_output=True, timeout=900,
            env={**os.environ, "GH_TOKEN": _token()},
        )
        pdf = None
        for path in work.rglob("*.pdf"):
            out = dest_dir / ("JM_%s.pdf" % jm_id)
            out.write_bytes(path.read_bytes())
            pdf = out
            break
        if pdf is None:
            for tgz in list(work.rglob("*.tar.gz")) + list(work.rglob("*.tgz")):
                with tarfile.open(tgz, "r:gz") as tf:
                    for member in tf.getmembers():
                        if member.isfile() and member.name.lower().endswith(".pdf"):
                            out = dest_dir / ("JM_%s.pdf" % jm_id)
                            with tf.extractfile(member) as src, open(out, "wb") as dst:
                                dst.write(src.read())
                            pdf = out
                            break
                if pdf:
                    break
        if pdf is None:
            raise RuntimeError("artifact 里没有 PDF")
        return pdf
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)


def download_via_cloud(jm_id: str, share_dir: Path, progress=None) -> Path:
    if not available():
        raise RuntimeError("没配置 GH_TOKEN / GH_REPO")
    started = dispatch(jm_id)
    if progress:
        progress("☁️ 已交给 GitHub 下载 JM %s，通常 2-5 分钟" % jm_id)
    run_id = wait_run(started, progress=progress)
    pdf = fetch_artifact(run_id, jm_id, share_dir)
    if progress:
        progress("☁️ 云端完成：%s" % pdf.name)
    return pdf


if __name__ == "__main__":
    import sys
    target = Path(os.environ.get("JM_SHARE_DIR", str(Path.home() / "JM_Downloads")))
    print(download_via_cloud(sys.argv[1], target, progress=print))
