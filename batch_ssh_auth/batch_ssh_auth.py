#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import argparse
import base64
import getpass
import os
import pty
import select
import shlex
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

SH_TIMEOUT = 30  # 执行 shell 脚本无响应超时，手输密码后重置
SSH_CONNECT_TIMEOUT = 5
SSH_OPTIONS = ("-o", "StrictHostKeyChecking=accept-new", "-o", f"ConnectTimeout={SSH_CONNECT_TIMEOUT}")
SSH_UNREACHABLE_MARKERS = (
    "Could not resolve hostname",  # DNS / hosts 解析失败
    "ssh: connect to host",  # TCP 连接失败
    "banner exchange",  # 对端非 sshd、响应慢或 banner 格式非法
    "kex_exchange_identification",  # 读取 identification 失败（对端断开、超时等）
    "Unable to negotiate",  # sshd 算法或版本不兼容
)

EXIT_CODE_TIMEOUT = 124  # 等价 GNU timeout 退出码
EXIT_CODE_AUTH_FAIL = 255  # 等价 SSH 认证失败退出码

# AUTO + MANUAL ATTEMPTS < default sshd MaxAuthTries = 6
MAX_AUTO_ATTEMPTS = 2
MAX_MANUAL_ATTEMPTS = 3

script_path = Path(sys.argv[0]).resolve()
auto_candidates = []  # 自动密码候选池
unreachable_hosts = set()  # 不可达主机，短路后续 ssh 动作


def _build_args_posix(args):
    return "set -- " + " ".join(map(shlex.quote, args))


INTERPS = {
    "sh": _build_args_posix,
    "bash": _build_args_posix,
    "dash": _build_args_posix,
    "zsh": _build_args_posix,
    "ksh": _build_args_posix,
}


def build_remote_cmd(host, sh, args=(), interp="sh"):
    # 拼接脚本及入参并编码为 base64 二进制串，通过管道传递给远端 interp 执行，规避远端默认 shell 语法解析失败
    if interp not in INTERPS:
        raise ValueError(f"unsupported interp '{interp}', expected one of: {', '.join(INTERPS)}")
    payload = f"{INTERPS[interp](args)}\n{sh}" if args else sh
    payload_b64 = base64.b64encode(payload.encode()).decode()
    return [host, f"echo {payload_b64} | base64 -d | {interp}"]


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


def run_sh_pty(host, sh, args=()):
    if host is None:
        raise ValueError("pty channel requires a remote host")

    cmd = [
        "ssh",
        *SSH_OPTIONS,
        "-o",
        f"NumberOfPasswordPrompts={len(auto_candidates) + MAX_MANUAL_ATTEMPTS}",
        "-o",
        "PubkeyAuthentication=no",
        *build_remote_cmd(host, sh, args),
    ]

    pid, master_fd = pty.fork()
    if pid == 0:  # 子进程：伪终端中执行命令，找不到 cmd[0] 直接 raise
        os.execvp(cmd[0], cmd)

    # 主进程：操作伪终端
    candidates = list(auto_candidates)  # 自动密码候选池
    manual_attempts = 0  # 手输密码尝试次数
    candidate = None  # 手输成功密码
    exit_code = None  # 伪终端进程退出码
    output = b""  # 全量输出
    buf = b""  # 滑动窗口，检测密码输入提示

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

    deadline = time.time() + SH_TIMEOUT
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

        output += chunk
        buf = (buf + chunk)[-64:]
        if b"assword" not in buf:  # 兼容 P[p]assword
            continue
        if not buf.rstrip().endswith(b":"):
            continue

        if candidates:
            password = candidates.pop(0)
        elif manual_attempts < MAX_MANUAL_ATTEMPTS:
            manual_attempts += 1
            try:
                password = getpass.getpass(f"{host if '@' in host else getpass.getuser() + '@' + host}'s password:")
            except EOFError:
                if not sys.stdin.isatty():  # 非交互环境无输入源，继续等待无意义
                    kill_reap(EXIT_CODE_AUTH_FAIL)
                    break
                password = ""  # Ctrl + D

            deadline = time.time() + SH_TIMEOUT  # 交互输入重置超时
            if password:
                candidate = password
        else:  # 手输机会耗尽
            kill_reap(EXIT_CODE_AUTH_FAIL)
            break

        os.write(master_fd, password.encode() + b"\n")
        buf = b""  # 已响应输入密码提示，清空 buf 残留

    if exit_code != EXIT_CODE_AUTH_FAIL and candidate is not None and candidate not in auto_candidates:
        if len(auto_candidates) >= MAX_AUTO_ATTEMPTS:
            auto_candidates.pop(0)
        auto_candidates.append(candidate)

    os.close(master_fd)
    return exit_code, output.decode("utf-8", errors="replace")


def run_sh(host, sh, args=()):
    if host in unreachable_hosts:
        return EXIT_CODE_AUTH_FAIL, f"skip {fmt_host(host)}: unreachable"

    if host is None:  # 本地路径
        cmd = ["sh", "-c", sh, "sh", *args]
    else:  # 远程路径
        cmd = ["ssh", *SSH_OPTIONS, "-o", "BatchMode=yes", *build_remote_cmd(host, sh, args)]
    try:
        res = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=SH_TIMEOUT,
        )
    except subprocess.TimeoutExpired as e:
        return EXIT_CODE_TIMEOUT, (e.stdout or b"").decode("utf-8", errors="replace")

    if host is None:  # 本地路径
        return res.returncode, res.stdout

    if res.returncode != EXIT_CODE_AUTH_FAIL:  # SSH 认证成功
        return res.returncode, res.stdout

    if any(marker in res.stdout for marker in SSH_UNREACHABLE_MARKERS):  # 机器不可达
        unreachable_hosts.add(host)
        return res.returncode, res.stdout

    # 机器可达但 SSH 认证失败，伪终端尝试密码认证
    return run_sh_pty(host, sh, args)


def fmt_host(host):
    return host if host else "localhost"


def fmt_hosts(hosts, limit=3):
    hosts = [fmt_host(host) for host in hosts]
    num_omitted = len(hosts) - limit
    retained = ", ".join(hosts[:limit])
    if num_omitted <= 0:
        return retained
    return f"{retained} and {num_omitted} more hosts"


# 指定服务器生成密钥对，返回公钥内容
SSH_KEYGEN_SH = r"""
mkdir -p ~/.ssh && chmod 700 ~/.ssh

# 检查已存在密钥对
for key in id_ed25519 id_rsa id_ecdsa id_dsa; do
    [ -f ~/.ssh/$key ] || continue
    if ssh-keygen -y -f ~/.ssh/$key >~/.ssh/$key.pub 2>/dev/null; then
        cat ~/.ssh/$key.pub
        exit
    fi
    rm -f ~/.ssh/$key # 删除损坏私钥
done

# 生成 ed25519 密钥对
if ssh-keygen -t ed25519 -N '' -f ~/.ssh/id_ed25519 -q; then
    cat ~/.ssh/id_ed25519.pub
    exit
fi
exit 1
"""


def extract_pub(s):
    prefix = ("ssh-", "ecdsa-", "sk-")
    for line in reversed(s.splitlines()):
        line = line.strip()
        if line.startswith(prefix):
            return line
    return None


def remove_blank_lines(s):
    return "\n".join(line for line in s.splitlines() if line.strip())


def ssh_keygen(host=None):
    return_code, output = run_sh(host, SSH_KEYGEN_SH)
    if return_code != 0:
        print(f"error: ssh-keygen failed on {fmt_host(host)}, return code: {return_code}", file=sys.stderr)
        print(f"output:\n{remove_blank_lines(output)}", file=sys.stderr)
        return None

    pub = extract_pub(output)
    if not pub:
        print(f"error: ssh-keygen failed on {fmt_host(host)}, no valid public key returned", file=sys.stderr)
        return None

    return pub


# 公钥配置到指定服务器
AUTH_SH = r"""
mkdir -p ~/.ssh && chmod 700 ~/.ssh

for pub in "$@"; do
    [ -n "$pub" ] || continue
    grep -qxF "$pub" ~/.ssh/authorized_keys 2>/dev/null ||
        printf '%s\n' "$pub" >>~/.ssh/authorized_keys || exit 1
done
chmod 600 ~/.ssh/authorized_keys
"""


def auth(pubs, host=None, skip_self=False):
    failed = False
    valid_pubs = {}
    for keygen_host, pub in pubs.items():
        if skip_self and keygen_host == host:
            continue
        if pub:
            valid_pubs[keygen_host] = pub
        else:
            print(
                f"error: auth failed from {fmt_host(keygen_host)} to {fmt_host(host)}: public key not found",
                file=sys.stderr,
            )
            failed = True

    if not valid_pubs:
        return not failed

    return_code, output = run_sh(host, AUTH_SH, list(valid_pubs.values()))
    if return_code != 0:
        print(
            f"error: auth failed from {fmt_hosts(valid_pubs)} to {fmt_host(host)}, return code: {return_code}",
            file=sys.stderr,
        )
        print(f"output:\n{remove_blank_lines(output)}", file=sys.stderr)
        return False

    return not failed


class LineBreakHelpFormatter(argparse.HelpFormatter):
    def _split_lines(self, text, width):
        if "\n" not in text:
            return super()._split_lines(text, width)
        lines = []
        for line in text.split("\n"):
            lines.extend(textwrap.wrap(line, width) or [""])
        return lines


def parse_args():
    parser = argparse.ArgumentParser(
        description="batch configure passwordless SSH authentication across hosts",
        formatter_class=LineBreakHelpFormatter,
    )
    parser.add_argument("hosts", nargs="*", metavar="host", help="target hostname or IP list")
    parser.add_argument(
        "-t",
        "--topology",
        choices=("forward", "reverse", "two-way", "mesh"),
        metavar="TOPOLOGY",
        default="mesh",
        help="direction of configured links (default: mesh)\n"
        "- forward: from this host to each target\n"
        "- reverse: from each target to this host\n"
        "- two-way: forward and reverse combined\n"
        "- mesh:    every host reaches every other host and this host",
    )
    parser.add_argument(
        "-s",
        "--self",
        choices=("none", "local", "remote", "all"),
        metavar="SELF_TYPE",
        default="none",
        help="which hosts get self-authorization configured (default: none)\n"
        "- local:   this host only\n"
        "- remote:  each target host\n"
        "- all:     local and remote\n"
        "- none:    no self-authorization",
    )
    return parser.parse_args()


def main():
    print(f"cmd: {script_path.name} {' '.join(sys.argv[1:])}")
    print(f"exe: {script_path}")
    print(f"cwd: {os.getcwd()}\n")

    args = parse_args()
    forward = args.topology != "reverse"
    reverse = args.topology != "forward"
    local_self = args.self in ("local", "all")
    remote_self = args.self in ("remote", "all")

    hosts = list(dict.fromkeys(args.hosts))  # 保序去重
    if not hosts and not local_self:
        print("no hosts to configure, exit")
        sys.exit(0)

    failed = False
    remote_pubs = {}

    # 生成本机密钥
    local_pub = None
    if forward or local_self:
        local_pub = ssh_keygen()
        if local_pub is None:
            failed = True

    # 本机自免密
    if local_self:
        if not auth({None: local_pub}):
            failed = True

    # 遍历远程主机列表，配置远程主机
    for host in hosts:
        # 正向免密
        if forward:
            if not auth({None: local_pub}, host):
                failed = True

        # 生成远端密钥
        remote_pub = None
        if reverse or remote_self:
            remote_pub = ssh_keygen(host)
            if remote_pub is None:
                failed = True
            if args.topology == "mesh":
                remote_pubs[host] = remote_pub

        # 反向免密
        if reverse:
            if not auth({host: remote_pub}):
                failed = True

        # 远程自免密
        if remote_self:
            if not auth({host: remote_pub}, host):
                failed = True

    # 全连接免密，分发首轮遍历收到的公钥
    if args.topology == "mesh":
        for host in hosts:
            if not auth(remote_pubs, host, True):
                failed = True

    if failed:
        sys.exit(1)
    print("ssh auth configured successfully")


if __name__ == "__main__":
    main()
