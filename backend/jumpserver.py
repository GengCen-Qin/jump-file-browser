#!/usr/bin/env python3
"""JumpServer 会话核心：登录堡垒机 -> 选资产 -> 2FA -> 持久 pty shell -> 执行命令。

通过 pty 会话模拟终端交互，实现 JumpServer 堡垒机的文件浏览和下载。

会话生命周期：connect(asset) 一次登录，之后 exec() 多次执行命令，
close() 或空闲超时后释放。支持 TOTP 双因素认证（可配置取码命令）。
"""
import fcntl
import os
import pty
import re
import select
import struct
import subprocess
import sys
import termios
import time

DRIVER = os.path.expanduser("~/.local/bin/tp-jump-driver.py")
MAIN_MENU = re.compile(r"Opt>")
SEARCH_PROMPT = re.compile(r"搜索[：:]")
MFA_PROMPT = re.compile(
    r"(动态口令|验证码|双因子|二次认证|MFA|OTP|Two[- ]?Factor|Verification\s*code|Google\s*Auth)",
    re.I,
)
CONNECTING = re.compile(r"(开始连接到|复用SSH连接)")
SHELL_PROMPT = re.compile(r"\[[^\]\r\n]+@[^\]\r\n]+\][^\r\n]*[$#][ \t\r]*$", re.M)
ANSI_CSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
ANSI_OSC = re.compile(r"\x1b\][^\x07]*\x07")

IDLE_HANDOVER = 1.5
MAX_AUTOMATION = 60.0
SESSION_IDLE_TIMEOUT = 300.0  # 空闲多久后判定会话可能已断

# TOTP 取码命令配置（可通过环境变量 JFB_TOTP_CMD 覆盖）
# 默认尝试 get_totp_code，用户可自定义
import os
TOTP_CMD = os.environ.get("JFB_TOTP_CMD", "get_totp_code").split()
TOTP_PERIOD = 30
TOTP_MIN_REMAINING = 6


class MfaRequiredError(RuntimeError):
    """需要用户手动提供 2FA 验证码。"""


def strip_ansi(text):
    return ANSI_OSC.sub("", ANSI_CSI.sub("", text))


def totp_code():
    try:
        proc = subprocess.run(TOTP_CMD, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    code = proc.stdout.strip()
    return code if re.fullmatch(r"\d{4,8}", code) else None


def _wait_for_mfa(session, manual_code=None):
    """处理 2FA 提示：优先用传入的 code，否则尝试自动取码。"""
    end = time.time() + 20.0
    while time.time() < end:
        session.drain()
        text = session.text
        if MFA_PROMPT.search(text):
            code = manual_code or totp_code()
            if not code:
                return False
            remaining = TOTP_PERIOD - (time.time() % TOTP_PERIOD)
            if not manual_code and remaining < TOTP_MIN_REMAINING:
                time.sleep(remaining + 0.5)
                code = totp_code() or code
            session.send(code + "\r")
            time.sleep(0.5)
            session.buf = b""
            return True
        if SHELL_PROMPT.search(text) or CONNECTING.search(text):
            return True
        time.sleep(0.2)
    return True


class JumpSession:
    """一个到目标资产的持久 pty 会话。"""

    def __init__(self):
        self.pid = None
        self.fd = None
        self.buf = b""
        self.asset = None
        self.last_active = time.time()
        self.connected = False

    # ---------- 底层 pty ----------

    def _spawn(self):
        # 堡垒机菜单需要真实 pty；ssh 登录用 pem 密钥，MFA 只在连资产时弹
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            os.execvp("ssh", [
                "ssh", "-tt",
                "-o", "StrictHostKeyChecking=accept-new",
                "jump",
            ])
        size = (50, 200, 0, 0)
        try:
            fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", *size))
        except OSError:
            pass

    def drain(self):
        out = b""
        while True:
            r, _, _ = select.select([self.fd], [], [], 0)
            if not r:
                break
            try:
                data = os.read(self.fd, 65536)
            except OSError:
                self.connected = False
                break
            if not data:
                self.connected = False
                break
            out += data
        self.buf += out
        self.last_active = time.time()
        return out

    @property
    def text(self):
        return strip_ansi(self.buf.decode("utf-8", "replace"))

    def send(self, payload):
        os.write(self.fd, payload.encode() if isinstance(payload, str) else payload)
        self.last_active = time.time()

    def alive(self):
        if not self.connected:
            return False
        pid, _ = os.waitpid(self.pid, os.WNOHANG)
        return pid == 0

    def _alive_or_dying(self):
        """登录阶段用：只要还没收到 EOF/退出码就算活着（容忍 ssh 握手空窗）。"""
        if self.fd is None:
            return False
        pid, status = os.waitpid(self.pid, os.WNOHANG)
        return pid == 0

    def close(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
        if self.pid is not None:
            try:
                os.waitpid(self.pid, 0)
            except (ChildProcessError, OSError):
                pass
            self.pid = None
        self.connected = False

    # ---------- 登录流程 ----------

    def connect(self, asset, manual_code=None):
        """登录堡垒机并进入目标资产。asset 为资产 ID 或主机名。

        manual_code: 手动输入的 2FA 码；不传则尝试 JFB_TOTP_CMD 自动取码。
        """
        self._spawn()
        self.asset = asset
        start = time.time()
        sent = False
        while time.time() - start < MAX_AUTOMATION:
            self.drain()
            if not self._alive_or_dying():
                raise RuntimeError("ssh 会话提前结束（堡垒机拒绝或网络问题）")
            text = self.text

            if MFA_PROMPT.search(text):
                if not _wait_for_mfa(self, manual_code):
                    raise MfaRequiredError("需要 2FA 验证码")
                continue

            if MAIN_MENU.search(text) and not sent:
                self.send("\r" if str(asset).isdigit() else f"{asset}\r")
                sent = True
                self.buf = b""
                continue

            if SEARCH_PROMPT.search(text) and sent:
                self.send(f"{asset}\r")
                self.buf = b""
                continue

            if SHELL_PROMPT.search(text):
                self.connected = True
                return

            if CONNECTING.search(text) and time.time() - start > 5:
                time.sleep(IDLE_HANDOVER)
                self.drain()
                if SHELL_PROMPT.search(self.text):
                    self.connected = True
                    return
        raise RuntimeError("超时未进入远端 shell")

    # ---------- 命令执行 ----------

    def exec(self, command, timeout=120.0, begin="___JFB_B___", end="___JFB_E___"):
        """在远端 shell 执行命令，用标记包裹输出，返回标记之间的文本。"""
        if not self.alive():
            raise RuntimeError("会话已断开，请重新连接")
        self.drain()  # 清掉残留输出
        wrapped = f"echo {begin}; {command}; echo {end}"
        self.send(wrapped + "\n")

        out = b""
        idle = None
        deadline = time.time() + timeout
        while time.time() < deadline:
            data = self.drain()
            if data:
                out += data
                idle = time.time()
            elif idle and time.time() - idle > 4.0:
                break
            else:
                time.sleep(0.05)

        text = strip_ansi(out.decode("utf-8", "replace")).replace("\r", "")
        # 命令回显里也含标记，必须跳过回显行（第一行），从真正的输出里找
        first_nl = text.find("\n")
        search_from = first_nl + 1 if first_nl >= 0 else 0
        b = text.find(begin, search_from)
        e = text.find(end, b + len(begin) if b >= 0 else 0)
        if b < 0 or e < 0:
            raise RuntimeError(f"未找到输出标记，会话状态异常。尾部输出: {text[-300:]}")
        body = text[b + len(begin):e]
        lines = [l for l in body.split("\n") if begin not in l and end not in l]
        return "\n".join(lines)


class SessionPool:
    """按资产维护会话，空闲超时自动释放。"""

    def __init__(self):
        self._sessions = {}

    def get(self, asset, timeout=SESSION_IDLE_TIMEOUT, manual_code=None):
        sess = self._sessions.get(asset)
        if sess and sess.alive() and (time.time() - sess.last_active) < timeout:
            return sess
        if sess:
            sess.close()
        sess = JumpSession()
        sess.connect(asset, manual_code=manual_code)
        self._sessions[asset] = sess
        return sess

    def close_all(self):
        for sess in self._sessions.values():
            sess.close()
        self._sessions.clear()

    def close(self, asset):
        sess = self._sessions.pop(asset, None)
        if sess:
            sess.close()