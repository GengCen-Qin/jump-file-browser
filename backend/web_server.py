#!/usr/bin/env python3
"""JumpServer 文件浏览器 - HTTP 服务。

API:
  GET  /api/assets                    列出有权限的资产
  POST /api/connect {asset}           连接资产（登录堡垒机 + 进 shell）
  POST /api/exec {asset, command}     在资产上执行命令
  GET  /api/browse?asset=&path=       浏览目录（返回文件列表）
  GET  /api/download?asset=&path=     下载文件（base64 传输 + md5 校验）
  POST /api/disconnect {asset}        断开会话
  GET  /                              前端页面
"""
import base64
import hashlib
import json
import os
import re
import shlex
import sys
import time
from http.server import HTTPServer, SimpleHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, unquote

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from jumpserver import SessionPool, MfaRequiredError

PORT = int(os.environ.get("JFB_PORT", "8765"))
FRONTEND_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "frontend")

pool = SessionPool()

# 资产列表缓存（堡垒机菜单里的资产表不常变，缓存 10 分钟）
_assets_cache = None
_assets_cache_time = 0
ASSETS_CACHE_TTL = 600


def list_assets():
    """通过堡垒机菜单列出资产。起一个临时会话，进菜单后回车列表，解析后退出。"""
    global _assets_cache, _assets_cache_time
    now = time.time()
    if _assets_cache and now - _assets_cache_time < ASSETS_CACHE_TTL:
        return _assets_cache

    from jumpserver import JumpSession, MAIN_MENU
    ASSET_LIST_RE = re.compile(r"ID\s*\|\s*名称")
    sess = JumpSession()
    try:
        sess._spawn()
        start = time.time()
        listed = False
        assets = []
        while time.time() - start < 25:
            sess.drain()
            text = sess.text
            if not listed and MAIN_MENU.search(text):
                sess.send("\r")
                listed = True
                sess.buf = b""
                continue
            if listed and ASSET_LIST_RE.search(text):
                time.sleep(1.0)
                sess.drain()
                text = sess.text
                # 解析资产表：ID | 名称 | 地址 | 平台 | 组织 | 备注
                for line in text.split("\n"):
                    line = line.strip()
                    m = re.match(r"^\s*(\d+)\s*\|\s*([^\|]+?)\s*\|\s*([^\|]+?)\s*\|", line)
                    if m:
                        assets.append({
                            "id": m.group(1),
                            "name": m.group(2).strip(),
                            "address": m.group(3).strip(),
                        })
                break
        sess.send("q\r")
        time.sleep(0.3)
        _assets_cache = assets
        _assets_cache_time = now
        return assets
    finally:
        sess.close()


def shell_quote(s):
    return shlex.quote(s)


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=FRONTEND_DIR, **kwargs)

    def log_message(self, fmt, *args):
        sys.stderr.write(f"[{time.strftime('%H:%M:%S')}] {fmt % args}\n")

    def _json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self):
        length = int(self.headers.get("Content-Length", 0))
        if length == 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self):
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)

        if parsed.path == "/api/assets":
            try:
                self._json({"assets": list_assets()})
            except Exception as e:
                self._json({"error": str(e)}, 500)

        elif parsed.path == "/api/browse":
            asset = qs.get("asset", [""])[0]
            path = unquote(qs.get("path", ["~"])[0])
            try:
                self._json(self._browse(asset, path))
            except MfaRequiredError:
                self._json({"mfa_required": True}, 401)
            except Exception as e:
                self._json({"error": str(e)}, 500)

        elif parsed.path == "/api/download":
            asset = qs.get("asset", [""])[0]
            path = unquote(qs.get("path", [""])[0])
            try:
                self._download(asset, path)
            except MfaRequiredError:
                self._json({"mfa_required": True}, 401)
            except Exception as e:
                self._json({"error": str(e)}, 500)

        elif parsed.path == "/api/session":
            asset = qs.get("asset", [""])[0]
            sess = pool._sessions.get(asset)
            self._json({"connected": bool(sess and sess.alive())})

        else:
            super().do_GET()

    def do_POST(self):
        parsed = urlparse(self.path)
        body = self._read_body()

        if parsed.path == "/api/connect":
            asset = body.get("asset", "")
            code = (body.get("code") or "").strip() or None
            try:
                sess = pool.get(asset, manual_code=code)
                self._json({"ok": True, "asset": asset, "prompt": sess.text[-200:]})
            except MfaRequiredError:
                self._json({"mfa_required": True}, 401)
            except Exception as e:
                self._json({"error": str(e)}, 500)

        elif parsed.path == "/api/exec":
            asset = body.get("asset", "")
            command = body.get("command", "")
            try:
                sess = pool.get(asset)
                out = sess.exec(command, timeout=body.get("timeout", 120))
                self._json({"ok": True, "output": out})
            except MfaRequiredError:
                self._json({"mfa_required": True}, 401)
            except Exception as e:
                self._json({"error": str(e)}, 500)

        elif parsed.path == "/api/disconnect":
            asset = body.get("asset", "")
            pool.close(asset)
            self._json({"ok": True})

        else:
            self._json({"error": "not found"}, 404)

    # ---------- 业务逻辑 ----------

    def _browse(self, asset, path):
        """ls -la 解析为文件列表。"""
        sess = pool.get(asset)
        # 展开 ~ 为 $HOME（shell_quote 会转义，所以用双引号让 shell 展开变量）
        if path.startswith("~"):
            path = '"$HOME"' + path[1:]
        else:
            path = shell_quote(path)
        # 类型|大小|修改时间|名称；用 $'\t' 保证 sort 拿到真 tab
        cmd = (
            f"cd {path} 2>/dev/null && "
            f"find . -maxdepth 1 -printf '%y\\t%s\\t%TY-%Tm-%Td %TH:%TM\\t%f\\n' 2>/dev/null "
            f"| sort -t $'\\t' -k4"
        )
        out = sess.exec(cmd, timeout=30)
        entries = []
        for line in out.strip().split("\n"):
            if not line.strip():
                continue
            parts = line.split("\t")
            if len(parts) != 4:
                continue
            typ, size, mtime, name = parts
            if name == ".":
                continue
            entries.append({
                "name": name,
                "type": "dir" if typ == "d" else "file",
                "size": int(size) if size.isdigit() else 0,
                "mtime": mtime,
            })
        return {"path": path, "entries": entries}

    def _download(self, asset, path):
        """base64 分块传输 + md5 校验。"""
        sess = pool.get(asset)
        # 展开 ~ 为 $HOME
        if path.startswith("~"):
            path = '"$HOME"' + path[1:]
            remote_path = path
        else:
            remote_path = shell_quote(path)
        # 先取远端 md5 和大小
        meta_out = sess.exec(f"md5sum {remote_path}; stat -c%s {remote_path}", timeout=30)
        lines = meta_out.strip().split("\n")
        remote_md5 = lines[0].split()[0] if lines else ""
        remote_size = int(lines[1]) if len(lines) > 1 and lines[1].strip().isdigit() else 0

        # base64 编码下载（一次性，适合 <10M 文件）
        if remote_size > 10 * 1024 * 1024:
            raise RuntimeError(f"文件过大（{remote_size} bytes），当前版本仅支持 10M 以内")

        b64_out = sess.exec(f"base64 {remote_path}", timeout=300)
        # 清洗：只保留合法 base64 字符
        b64_data = re.sub(r"[^A-Za-z0-9+/=]", "", b64_out)
        raw = base64.b64decode(b64_data)
        local_md5 = hashlib.md5(raw).hexdigest()

        if local_md5 != remote_md5:
            raise RuntimeError(f"md5 校验失败: 远端 {remote_md5} != 本地 {local_md5}")

        # 返回文件流
        filename = os.path.basename(path)
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("X-MD5", local_md5)
        self.end_headers()
        self.wfile.write(raw)


def main():
    os.chdir(FRONTEND_DIR)
    server = HTTPServer(("127.0.0.1", PORT), Handler)
    print(f"JumpServer 文件浏览器已启动: http://127.0.0.1:{PORT}")
    print("Ctrl+C 停止")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pool.close_all()
        print("\n已停止")


if __name__ == "__main__":
    main()