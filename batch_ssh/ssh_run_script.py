# -*- coding: utf-8 -*-
import base64
import getpass
import os
import pty
import select
import shlex
import signal
import subprocess
import sys
import threading
import time

EXIT_CODE_TIMEOUT = 124  # 等价 GNU timeout 退出码
EXIT_CODE_AUTH_FAIL = 255  # 等价 SSH 认证失败退出码（无法区分 script exit 255）

SSH_CONNECT_TIMEOUT = 5
SCRIPT_TIMEOUT = 30  # 执行脚本无响应超时，手输密码重置
if SCRIPT_TIMEOUT < SSH_CONNECT_TIMEOUT:  # SSH 连接先于脚本超时失败
    raise ValueError("SCRIPT_TIMEOUT must be less than SSH_CONNECT_TIMEOUT")

SSH_OPTIONS = ("-o", "StrictHostKeyChecking=no", "-o", f"ConnectTimeout={SSH_CONNECT_TIMEOUT}")
SSH_UNREACHABLE_MARKERS = (
    "Could not resolve hostname",  # DNS / hosts 解析失败
    "ssh: connect to host",  # TCP 连接失败
    "banner exchange",  # 对端非 sshd、响应慢或 banner 格式非法
    "kex_exchange_identification",  # 读取 identification 失败（对端断开、超时等）
    "Unable to negotiate",  # sshd 算法或版本不兼容
)

# AUTO + MANUAL ATTEMPTS < default sshd MaxAuthTries = 6
# TODO(resserops): MAX_AUTO_ATTEMPTS重试直到数据用尽，起新进程手输，确保手输机会
MAX_AUTO_ATTEMPTS = 2
MAX_MANUAL_ATTEMPTS = 3

auto_candidates = []  # 自动密码候选池
auto_candidates_lock = threading.Lock()
unreachable_dests = set()  # 不可达目标，短路后续 ssh 动作


def auto_candidates_add(candidate):
    if candidate is None:
        return
    with auto_candidates_lock:
        if candidate not in auto_candidates:
            if len(auto_candidates) >= MAX_AUTO_ATTEMPTS:
                auto_candidates.pop(0)
            auto_candidates.append(candidate)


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


def build_remote_cmd(dest, script, args=(), interp=DEFAULT_INTERP):
    # 拼接脚本及入参并编码为 base64 二进制串，通过管道传递给远端 interp 执行，规避远端默认 shell 语法解析失败
    if interp not in INTERPS:
        raise ValueError(f"unsupported interp '{interp}', expected one of: {', '.join(INTERPS)}")
    payload = f"{INTERPS[interp](args)}\n{script}" if args else script
    payload_b64 = base64.b64encode(payload.encode()).decode()
    return [dest, f"echo {payload_b64} | base64 -d | {interp}"]


def build_port(port):
    if port is None:
        return ()
    return "-p", str(port)


def fmt_dest_on_port(dest, port):
    if port is None:
        return dest
    return f"{dest} on port {port}"


def is_unreachable(dest, port):
    return (dest, port) in unreachable_dests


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


def ssh_run_script_pty(dest, script, args, interp, port, max_prompts, supply_password):
    if is_unreachable(dest, port):
        return EXIT_CODE_AUTH_FAIL, f"skip {fmt_dest_on_port(dest, port)}: unreachable", False

    cmd = [
        "ssh",
        *build_port(port),
        *SSH_OPTIONS,
        "-o",
        f"NumberOfPasswordPrompts={max_prompts}",
        "-o",
        "PubkeyAuthentication=no",
        *build_remote_cmd(dest, script, args, interp),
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

        supplied = supply_password()
        if supplied is None:
            kill_reap(EXIT_CODE_AUTH_FAIL)
            break
        password, reset_deadline = supplied
        if reset_deadline:  # 交互输入重置超时
            deadline = time.time() + SCRIPT_TIMEOUT

        os.write(master_fd, password.encode() + b"\n")
        buf = b""  # 已提交密码，清空 buf 残留
        output = b""

    os.close(master_fd)

    output = output.decode("utf-8", errors="replace")
    if exit_code != EXIT_CODE_AUTH_FAIL:  # SSH 认证成功
        return exit_code, output, True

    reachable = not any(marker in output for marker in SSH_UNREACHABLE_MARKERS)
    if not reachable:  # 机器不可达
        unreachable_dests.add((dest, port))

    return exit_code, output, reachable


def ssh_run_script_pub(dest, script, args, interp, port):
    if is_unreachable(dest, port):
        return EXIT_CODE_AUTH_FAIL, f"skip {fmt_dest_on_port(dest, port)}: unreachable", False

    cmd = ["ssh", *build_port(port), *SSH_OPTIONS, "-o", "BatchMode=yes", *build_remote_cmd(dest, script, args, interp)]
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
        return EXIT_CODE_TIMEOUT, (e.stdout or b"").decode("utf-8", errors="replace"), True

    if res.returncode != EXIT_CODE_AUTH_FAIL:  # SSH 认证成功
        return res.returncode, res.stdout, True

    reachable = not any(marker in res.stdout for marker in SSH_UNREACHABLE_MARKERS)
    if not reachable:  # 机器不可达
        unreachable_dests.add((dest, port))

    return res.returncode, res.stdout, reachable


def ssh_run_script_passwd(dest, password, script, args=(), interp=DEFAULT_INTERP, port=None):
    attempts = iter(((password, False),))

    def supply_password():
        return next(attempts, None)

    return_code, output, reachable = ssh_run_script_pty(dest, script, args, interp, port, 1, supply_password)
    if return_code != EXIT_CODE_AUTH_FAIL:
        auto_candidates_add(password)

    return return_code, output, reachable


def ssh_run_script_batch(dest, script, args=(), interp=DEFAULT_INTERP, port=None, password=None):
    return_code, output, reachable = ssh_run_script_pub(dest, script, args, interp, port)
    if return_code != EXIT_CODE_AUTH_FAIL or not reachable or not password:
        return return_code, output, reachable

    return ssh_run_script_passwd(dest, password, script, args, interp, port)


def ssh_run_script_manual(dest, script, args=(), interp=DEFAULT_INTERP, port=None):
    candidates = list(auto_candidates)  # 自动密码候选池
    manual_attempts = 0  # 手输密码尝试次数
    manual_candidate = None  # 手输成功密码

    def supply_password():
        nonlocal manual_attempts, manual_candidate
        if candidates:
            return candidates.pop(0), False
        if manual_attempts >= MAX_MANUAL_ATTEMPTS:
            return None

        if manual_attempts > 0:
            print("permission denied, please try again", file=sys.stderr)
        manual_attempts += 1
        try:
            user_at_host = dest if "@" in dest else f"{getpass.getuser()}@{dest}"
            password = getpass.getpass(f"{user_at_host}'s password:")
        except EOFError:
            if not sys.stdin.isatty():  # 非交互环境无输入源，继续等待无意义
                return None
            password = ""  # Ctrl + D
        if password:
            manual_candidate = password
        return password, True

    max_prompts = len(candidates) + MAX_MANUAL_ATTEMPTS
    return_code, output, reachable = ssh_run_script_pty(dest, script, args, interp, port, max_prompts, supply_password)
    if return_code != EXIT_CODE_AUTH_FAIL:
        auto_candidates_add(manual_candidate)

    return return_code, output, reachable


def ssh_run_script(dest, script, args=(), interp=DEFAULT_INTERP, port=None):
    return_code, output, reachable = ssh_run_script_batch(dest, script, args, interp, port)
    if return_code != EXIT_CODE_AUTH_FAIL or not reachable:
        return return_code, output, reachable

    # 机器可达但 SSH 认证失败，伪终端尝试密码认证
    return ssh_run_script_manual(dest, script, args, interp, port)
