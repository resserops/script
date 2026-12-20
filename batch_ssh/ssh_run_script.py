# -*- coding: utf-8 -*-
import base64
import getpass
import os
import pty
import re
import select
import shlex
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Optional

EXIT_CODE_TIMEOUT = 124  # 等价 GNU timeout 退出码
EXIT_CODE_AUTH_FAIL = 255  # 等价 SSH 认证失败退出码（无法区分 script exit 255）

SSH_CONNECT_TIMEOUT = 5
SCRIPT_TIMEOUT = 30  # 执行脚本无响应超时，手输密码重置

# 静态检查：SSH 连接先于脚本超时失败
if SCRIPT_TIMEOUT <= 2 * SSH_CONNECT_TIMEOUT:
    raise ValueError("SCRIPT_TIMEOUT must be greater than 2 * SSH_CONNECT_TIMEOUT")

SSH_OPTIONS = ("-o", "StrictHostKeyChecking=no", "-o", f"ConnectTimeout={SSH_CONNECT_TIMEOUT}")
SSH_UNREACHABLE_MARKERS = (
    "Could not resolve hostname",  # DNS / hosts 解析失败
    "ssh: connect to host",  # TCP 连接失败
    "banner exchange",  # 对端非 sshd、响应慢或 banner 格式非法
    "kex_exchange_identification",  # 读取 identification 失败（对端断开、超时等）
    "Unable to negotiate",  # sshd 算法或版本不兼容
)

MAX_CACHED_PASSWORD = 3
MAX_PROMPTS = 3
unreachable_dests = set()  # 不可达目标，短路后续 ssh 动作


def _build_args_posix(args):
    return "set -- " + " ".join(map(shlex.quote, args))


INTERPS = {
    "sh": _build_args_posix,
    "bash": _build_args_posix,
    "dash": _build_args_posix,
    "zsh": _build_args_posix,
    "ksh": _build_args_posix,
}
DEFAULT_INTERP = "bash"


@dataclass(frozen=True)
class Dest:
    host: str
    user: Optional[str] = None
    port: Optional[str] = None
    password: Optional[str] = None

    @property
    def login(self) -> str:
        return f"{self.user}@{self.host}" if self.user else self.host

    @property
    def key(self) -> tuple:
        return self.host, self.user, self.port

    BRACKETED_DEST_RE = re.compile(r"^((?P<user>[^@\[]+)@)?\[(?P<host>[^]]+)](:(?P<port>[0-9]+))?$")

    @classmethod
    def from_str(cls, s):  # 解析 [user@]host[:port]
        res = cls.BRACKETED_DEST_RE.match(s)
        if res:  # 匹配带方括号的目标
            return cls(host=res.group("host"), user=res.group("user"), port=res.group("port"))

        host, sep, port = s.rpartition(":")
        if sep and ":" not in host:  # 仅 1 个冒号，拆分端口
            user, _, host = host.rpartition("@")
            return cls(host=host, user=user or None, port=port)

        user, _, host = s.rpartition("@")
        return cls(host=host, user=user or None)


@dataclass(frozen=True)
class Payload:
    script: str
    args: tuple = ()
    interp: str = DEFAULT_INTERP

    @property
    def command(self) -> str:
        # 拼接脚本及入参并编码为 base64 二进制串，通过管道传递给远端 interp 执行，规避远端默认 shell 语法解析失败
        if self.interp not in INTERPS:
            raise ValueError(f"unsupported interp '{self.interp}', expected one of: {', '.join(INTERPS)}")
        text = f"{INTERPS[self.interp](self.args)}\n{self.script}" if self.args else self.script
        b64 = base64.b64encode(text.encode()).decode()
        return f"echo {b64} | base64 -d | {self.interp}"


def build_port(port):
    if port is None:
        return ()
    return "-p", str(port)


def fmt_dest_on_port(dest):
    if dest.port is None:
        return dest.login
    return f"{dest.login} on port {dest.port}"


def is_unreachable(dest):
    return dest.key in unreachable_dests


def ssh_run_script_pub(dest, payload):
    if is_unreachable(dest):
        return EXIT_CODE_AUTH_FAIL, f"skip {fmt_dest_on_port(dest)}: unreachable", True

    cmd = [
        "ssh",
        *build_port(dest.port),
        *SSH_OPTIONS,
        "-o",
        "BatchMode=yes",
        dest.login,
        payload.command,
    ]
    try:
        res = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=SCRIPT_TIMEOUT,
        )
    except subprocess.TimeoutExpired as e:
        return EXIT_CODE_TIMEOUT, (e.stdout or b"").decode("utf-8", errors="replace"), False

    if res.returncode != EXIT_CODE_AUTH_FAIL:  # SSH 认证成功
        return res.returncode, res.stdout, False

    unreachable = any(marker in res.stdout for marker in SSH_UNREACHABLE_MARKERS)
    if unreachable:  # 机器不可达
        unreachable_dests.add(dest.key)

    return res.returncode, res.stdout, unreachable


# python >= 3.9 使用标准库实现，否则使用等价自定义实现
try:
    from os import waitstatus_to_exitcode
except ImportError:

    def waitstatus_to_exitcode(status):
        if os.WIFEXITED(status):
            return os.WEXITSTATUS(status)
        if os.WIFSIGNALED(status):
            return -os.WTERMSIG(status)
        if os.WIFSTOPPED(status):
            signum = os.WSTOPSIG(status)
            raise ValueError(f"process stopped by delivery of signal {signum}")
        raise ValueError(f"invalid wait status: {status}")


def ssh_run_script_pty(dest, payload, next_password, prompts):
    if is_unreachable(dest):
        return EXIT_CODE_AUTH_FAIL, f"skip {fmt_dest_on_port(dest)}: unreachable", True

    cmd = [
        "ssh",
        *build_port(dest.port),
        *SSH_OPTIONS,
        "-o",
        f"NumberOfPasswordPrompts={prompts}",
        "-o",
        "PubkeyAuthentication=no",
        dest.login,
        payload.command,
    ]

    pid, master_fd = pty.fork()
    if pid == 0:  # 子进程：伪终端中执行命令，找不到 cmd[0] 直接 raise
        os.execvp(cmd[0], cmd)

    # 主进程：操作伪终端
    exit_code = None  # 伪终端进程退出码
    buf = b""  # 滑动窗口，检测密码输入提示
    output = b""  # 全量输出

    def try_reap():
        done, status = os.waitpid(pid, os.WNOHANG)
        if done:
            nonlocal exit_code
            exit_code = waitstatus_to_exitcode(status)

    def kill_reap(code):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:  # 子进程已自行退出
            pass
        os.waitpid(pid, 0)
        nonlocal exit_code
        exit_code = code

    deadline = time.time() + SCRIPT_TIMEOUT
    while exit_code is None:
        if time.time() >= deadline:  # 超时
            kill_reap(EXIT_CODE_TIMEOUT)
            break

        r, _, _ = select.select([master_fd], [], [], 1)
        if not r:  # 无新输出
            try_reap()
            continue

        try:
            chunk = os.read(master_fd, 4096)
        except OSError:  # 子进程已退出
            chunk = b""

        if not chunk:  # EOF
            try_reap()
            continue

        buf = (buf + chunk)[-64:]
        output += chunk
        if b"assword" not in buf:  # 兼容 P[p]assword
            continue
        if not buf.rstrip().endswith(b":"):
            continue

        res = next_password()
        if res is None:
            kill_reap(EXIT_CODE_AUTH_FAIL)
            break
        password, reset_deadline = res
        if reset_deadline:  # 交互输入重置超时
            deadline = time.time() + SCRIPT_TIMEOUT

        os.write(master_fd, password.encode() + b"\n")
        buf = b""  # 已提交密码，清空 buf 残留
        output = b""

    os.close(master_fd)

    output = output.decode("utf-8", errors="replace")
    if exit_code != EXIT_CODE_AUTH_FAIL:  # SSH 认证成功
        return exit_code, output, False

    unreachable = any(marker in output for marker in SSH_UNREACHABLE_MARKERS)
    if unreachable:  # 机器不可达
        unreachable_dests.add(dest.key)

    return exit_code, output, unreachable


password_cache = []  # 自动密码候选池
password_cache_lock = threading.Lock()


def cache(password):
    if password is None:
        return
    with password_cache_lock:
        if password in password_cache:
            password_cache.remove(password)
        elif len(password_cache) >= MAX_CACHED_PASSWORD:
            password_cache.pop(0)
        password_cache.append(password)


def ssh_run_script_explicit(dest, payload):
    if not dest.password:  # 无显式密码
        return EXIT_CODE_AUTH_FAIL, f"skip {fmt_dest_on_port(dest)}: empty password", False

    tried = False

    def next_password():
        nonlocal tried
        if not tried:
            tried = True
            return dest.password, False
        return None

    return_code, output, unreachable = ssh_run_script_pty(dest, payload, next_password, 1)
    if return_code != EXIT_CODE_AUTH_FAIL:
        cache(dest.password)

    return return_code, output, unreachable


def ssh_run_script_cached(dest, payload):
    passwords = list(password_cache)  # 候选池快照，跨重启续接
    candidate = None  # 尝试缓存的密码

    def next_password():
        nonlocal candidate
        if not passwords:
            return None
        candidate = passwords.pop()  # 最近优先
        return candidate, False

    return_code, output, unreachable = EXIT_CODE_AUTH_FAIL, f"skip {fmt_dest_on_port(dest)}: empty cache", False
    while return_code == EXIT_CODE_AUTH_FAIL and not unreachable and passwords:
        return_code, output, unreachable = ssh_run_script_pty(dest, payload, next_password, len(passwords))

    if return_code != EXIT_CODE_AUTH_FAIL:  # 命中刷新
        cache(candidate)

    return return_code, output, unreachable


def ssh_run_script_interactive(dest, payload):
    prompts = 0  # 手输密码计数
    candidate = None  # 尝试缓存的密码

    def next_password():
        nonlocal prompts, candidate
        if prompts >= MAX_PROMPTS:
            return None

        if prompts > 0:
            print("permission denied, please try again", file=sys.stderr)
        prompts += 1
        try:
            user_at_host = f"{dest.user or getpass.getuser()}@{dest.host}"
            password = getpass.getpass(f"{user_at_host}'s password:")
        except EOFError:
            if not sys.stdin.isatty():  # 非交互环境无输入源，继续等待无意义
                return None
            password = ""  # Ctrl + D
        if password:
            candidate = password
        return password, True

    return_code, output, unreachable = ssh_run_script_pty(dest, payload, next_password, MAX_PROMPTS)
    if return_code != EXIT_CODE_AUTH_FAIL:
        cache(candidate)

    return return_code, output, unreachable


# 流程编排
def ssh_run_script_batch(dest, payload):
    return_code, output, unreachable = ssh_run_script_pub(dest, payload)
    if return_code != EXIT_CODE_AUTH_FAIL or unreachable or not dest.password:
        return return_code, output, unreachable

    return ssh_run_script_explicit(dest, payload)


def ssh_run_script_serial(dest, payload):
    return_code, output, unreachable = ssh_run_script_cached(dest, payload)
    if return_code != EXIT_CODE_AUTH_FAIL or unreachable:
        return return_code, output, unreachable

    return ssh_run_script_interactive(dest, payload)


def ssh_run_script(dest, payload):
    return_code, output, unreachable = ssh_run_script_batch(dest, payload)
    if return_code != EXIT_CODE_AUTH_FAIL or unreachable:
        return return_code, output, unreachable

    return ssh_run_script_serial(dest, payload)
