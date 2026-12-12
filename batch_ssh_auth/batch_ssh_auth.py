#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import argparse
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import ssh_run_script

SCRIPT_PATH = Path(sys.argv[0]).resolve()
BRACKETED_HOST_RE = re.compile(r"^((?P<user>[^@\[]+)@)?\[(?P<host>[^]]+)](:(?P<port>[0-9]+))?$")


def extract_port(raw):
    res = BRACKETED_HOST_RE.match(raw)
    if res:  # 匹配带方括号的 host
        user = res.group("user") or ""
        if user:
            user += "@"
        return user + res.group("host"), res.group("port")

    host, sep, port = raw.rpartition(":")
    if sep and ":" not in host:  # 仅 1 个冒号，拆分端口
        return host, port
    return raw, None


def run_script(host, script, args=()):
    if host is not None:
        host, port = extract_port(host)
        return ssh_run_script.ssh_run_script(host, script, args, port=port)

    res = subprocess.run(
        ["sh", "-c", script, "sh", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=ssh_run_script.SCRIPT_TIMEOUT,
    )
    return res.returncode, res.stdout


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
    return_code, output = run_script(host, SSH_KEYGEN_SH)
    if return_code != 0:
        print(f"error: ssh-keygen failed on {fmt_host(host)}, return code: {return_code}", file=sys.stderr)
        output = remove_blank_lines(output)
        if output:
            print(f"output:\n{output}", file=sys.stderr)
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

    return_code, output = run_script(host, AUTH_SH, list(valid_pubs.values()))
    if return_code != 0:
        print(
            f"error: auth failed from {fmt_hosts(valid_pubs)} to {fmt_host(host)}, return code: {return_code}",
            file=sys.stderr,
        )
        output = remove_blank_lines(output)
        if output:
            print(f"output:\n{output}", file=sys.stderr)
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
    parser.add_argument(
        "hosts",
        nargs="*",
        help="target [user@]host[:port] list, enclose IPv6 addresses in square brackets",
    )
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
    print(f"cmd: {SCRIPT_PATH.name} {' '.join(sys.argv[1:])}")
    print(f"exe: {SCRIPT_PATH}")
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
