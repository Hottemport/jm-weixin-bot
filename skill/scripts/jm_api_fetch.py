#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""禁漫 API 兜底下载：走加密的 /setting、/album、/chapter 接口，只依赖 API 域名。

2026-11 起禁漫把网页域名全换成跳转链并加密了接口，jmcomic 的 api 客户端解析不到图片、
html 客户端又连不上网页域名。这个模块用 API 域名把图片取回来，补上这一环。

用法：
    python3 jm_api_fetch.py --id 235692 --root /root/JM_Downloads [--threads 16]
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from Crypto.Cipher import AES
from curl_cffi import requests

APP_TOKEN_SECRET = "18comicAPP"
APP_TOKEN_SECRET_2 = "18comicAPPContent"
APP_DATA_SECRET = "185Hcomic3PAPP7R"
APP_VERSION = "2.0.13"

DOMAINS = ["www.cdnbtd.cc", "www.cdnutc.cc", "www.cdngwc.net", "www.cdngwc.club"]
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36")
IMAGE_SUFFIX = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}


def md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def decrypt(ts: int, data: str) -> str:
    key = md5(f"{ts}{APP_DATA_SECRET}").encode("utf-8")
    plain = AES.new(key, AES.MODE_ECB).decrypt(base64.b64decode(data))
    pad = plain[-1]
    return plain[:-pad].decode("utf-8")


class Api:
    def __init__(self, domain: str = ""):
        self.domain = domain or DOMAINS[0]
        self.session = requests.Session(impersonate="chrome")

    def _headers(self, ts: int, secret: str) -> dict:
        return {
            "token": md5(f"{ts}{secret}"),
            "tokenparam": f"{ts},{APP_VERSION}",
            "user-agent": UA,
        }

    def get(self, path: str, params: dict, secret: str = APP_TOKEN_SECRET, raw: bool = False):
        last = None
        for attempt in range(3):
            for domain in [self.domain] + [d for d in DOMAINS if d != self.domain]:
                ts = int(time.time())
                try:
                    resp = self.session.get(f"https://{domain}{path}", params=params,
                                            headers=self._headers(ts, secret), timeout=25)
                    if resp.status_code >= 500:
                        raise RuntimeError(f"HTTP {resp.status_code}")
                    resp.raise_for_status()
                    self.domain = domain
                    if raw:
                        return resp.text
                    payload = resp.json()
                    if isinstance(payload.get("data"), str):
                        return json.loads(decrypt(ts, payload["data"]))
                    return payload
                except Exception as err:  # noqa: BLE001 - 换域名重试
                    last = err
                    continue
            time.sleep(1)
        raise RuntimeError(f"{path} 请求失败: {last}")

    def setting(self) -> dict:
        return self.get("/setting", {})

    def album(self, album_id: str) -> dict:
        return self.get("/album", {"id": album_id})

    def chapter(self, chapter_id: str) -> dict:
        return self.get("/chapter", {"id": chapter_id})

    def scramble_id(self, chapter_id: str) -> int:
        try:
            html = self.get(
                "/chapter_view_template",
                {"id": chapter_id, "v": int(time.time()), "mode": "vertical",
                 "page": 0, "app_img_shunt": 1, "express": "off"},
                secret=APP_TOKEN_SECRET_2,
                raw=True,
            )
            part = html.split("var scramble_id = ")[1].split(";")[0]
            return int(part)
        except Exception:
            return 220980


def pick_api(ids: list[str] | None = None) -> Api:
    """按顺序试 API 域名，返回第一个 /setting 能通的。"""
    for domain in DOMAINS:
        api = Api(domain)
        try:
            api.setting()
            return api
        except Exception:
            continue
    raise RuntimeError("所有 API 域名都不可用")


def download_images(api: Api, chapter: dict, target: Path, scramble_id: int,
                    threads: int = 6, img_host: str | None = None) -> int:
    from jmcomic.jm_toolkit import JmImageTool

    chapter_id = str(chapter["id"])
    names = chapter.get("images") or []
    if not names:
        return 0
    target.mkdir(parents=True, exist_ok=True)
    aid = str(chapter.get("id") or chapter_id)
    state = {"host": (img_host or "").rstrip("/")}

    def one(name: str) -> bool:
        out = target / (Path(name).stem + ".jpg")
        if out.is_file() and out.stat().st_size > 1024:
            return True
        url = f"{state['host']}/media/photos/{chapter_id}/{name}"
        for attempt in range(2):
            try:
                resp = api.session.get(url, timeout=12,
                                       headers={"user-agent": UA, "referer": f"https://{api.domain}/"})
                if resp.status_code != 200 or not resp.content:
                    raise RuntimeError(f"HTTP {resp.status_code}")
                num = JmImageTool.get_num(scramble_id, aid=aid, filename=Path(name).stem)
                img = JmImageTool.open_image(resp.content)
                JmImageTool.decode_and_save(num, img, str(out))
                return True
            except Exception:
                if attempt == 1:
                    return False
                time.sleep(1)
        return False

    def run_pass(items):
        with ThreadPoolExecutor(max_workers=threads) as pool:
            return list(pool.map(one, items))

    results = run_pass(names)
    missing = [n for n, ok in zip(names, results) if not ok]

    # 失败图片换图床重试：最多 4 轮、总时长 180 秒，避免卡在死域名上
    deadline = time.time() + 180
    candidates: list[str] = []
    for _ in range(4):
        if not missing or time.time() >= deadline:
            break
        try:
            fresh = (api.setting().get("img_host") or "").rstrip("/")
            if fresh and fresh != state["host"]:
                candidates.insert(0, fresh)
        except Exception:
            pass
        try:
            from jmcomic import JmModuleConfig
            for d in JmModuleConfig.DOMAIN_IMAGE_LIST:
                cand = "https://" + d
                if cand != state["host"] and cand not in candidates:
                    candidates.append(cand)
        except Exception:
            pass
        if not candidates:
            break
        state["host"] = candidates.pop(0)
        retried = run_pass(missing)
        missing = [n for n, ok in zip(missing, retried) if not ok]
        results += retried

    return sum(1 for r in results if r)


def search(keyword: str, page: int = 1, sort: str = "tf", limit: int = 5) -> list[tuple[str, str]]:
    """按名字搜索，返回 [(id, 标题)]；只走 API 域名。"""
    api = pick_api()
    payload = api.get("/search", {"main_tag": 0, "search_query": keyword, "page": page, "o": sort})
    if "content" in payload:
        rows = [(str(item.get("id")), str(item.get("name") or "")) for item in payload["content"]]
    elif payload.get("redirect_aid"):
        aid = str(payload["redirect_aid"])
        album = api.album(aid)
        rows = [(aid, str(album.get("name") or ""))]
    else:
        rows = []
    return rows[:limit]


def fetch(album_id: str, root: Path, threads: int = 16) -> dict:
    api = pick_api()
    setting = api.setting()
    img_host = setting.get("img_host") or setting.get("img_host_2") or ""
    album = api.album(album_id)
    album_dir = root / album_id
    if not album or not album.get("name"):
        return {"album": "", "author": "", "images": 0, "dir": str(album_dir), "not_found": True}
    total = 0
    chapters = album.get("series") or [{"id": int(album_id)}]
    for chapter in chapters:
        cid = str(chapter.get("id") or album_id)
        detail = api.chapter(cid)
        if not (detail.get("images") or []):
            time.sleep(2)  # 接口偶发返回空列表，重取一次
            detail = api.chapter(cid)
        detail.setdefault("id", cid)
        if not (detail.get("images") or []):
            continue
        sid = api.scramble_id(cid)
        got = download_images(api, detail, album_dir, sid, threads, img_host)
        total += got
    on_disk = len([f for f in album_dir.glob("*.jpg") if f.stat().st_size > 1024]) if album_dir.is_dir() else 0
    return {"album": album.get("name"), "author": album.get("author") or "",
            "images": max(total, on_disk), "dir": str(album_dir)}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="禁漫 API 兜底下载")
    parser.add_argument("--id", help="本子 id")
    parser.add_argument("--root", default=str(Path.home() / "JM_Downloads"))
    parser.add_argument("--threads", type=int, default=6)
    parser.add_argument("--check", action="store_true", help="只检查 API 是否可用")
    parser.add_argument("--search", help="按名字搜索")
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--meta", help="只取元信息（标题/作者）")
    args = parser.parse_args(argv)

    if args.search:
        rows = search(args.search, limit=args.limit)
        print(json.dumps({"ok": bool(rows), "results": rows}, ensure_ascii=False))
        return 0 if rows else 1

    if args.meta:
        api = pick_api()
        al = api.album(args.meta)
        print(json.dumps({"ok": True, "id": str(al.get("id")), "name": al.get("name"),
                          "author": al.get("author") or ""}, ensure_ascii=False))
        return 0

    if args.check:
        api = pick_api()
        s = api.setting()
        print(json.dumps({"domain": api.domain, "img_host": s.get("img_host")}, ensure_ascii=False))
        return 0

    if not args.id:
        parser.error("需要 --id 或 --search")

    result = fetch(args.id, Path(args.root), args.threads)
    print(json.dumps({"ok": result["images"] > 0, **result}, ensure_ascii=False))
    return 0 if result["images"] > 0 else 1


if __name__ == "__main__":
    sys.exit(main())
