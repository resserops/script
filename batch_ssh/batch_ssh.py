#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import argparse
import configparser
import os
import sys
import textwrap
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from ssh_run_script import (
    DEFAULT_INTERP,
    EXIT_CODE_AUTH_FAIL,
    INTERPS,
    ssh_run_script_batch,
    ssh_run_script_manual,
)

# 基础信息
SCRIPT_PATH = Path(sys.argv[0]).resolve()
DEFAULT_CONFIG_PATH = SCRIPT_PATH.parent / "batch_ssh.ini"


@dataclass(frozen=True)
class Dest:
    name: str
    host: str
    user: Optional[str]
    port: Optional[str]
    password: str

    @property
    def user_at_host(self) -> str:
        return f"{self.user}@{self.host}" if self.user else self.host


def load_config(path):
    if not os.path.exists(path):
        print(f"error: config path '{path}' does not exist", file=sys.stderr)
        sys.exit(1)
    if not os.path.isfile(path):
        print(f"error: config path '{path}' is not a file", file=sys.stderr)
        sys.exit(1)

    config = configparser.ConfigParser()
    try:
        config.read(path, encoding="utf-8")
        dests = []
        for section in config.sections():
            dest = Dest(
                name=section,
                host=config.get(section, "host", fallback=section),
                user=config.get(section, "user", fallback=None),
                port=config.get(section, "port", fallback=None),
                password=config.get(section, "password", fallback=None),
            )
            dests.append(dest)
        return dests
    except Exception as e:
        print(f"error: failed to parse config file. exception: {e}", file=sys.stderr)
        sys.exit(1)


def parse_args():
    parser = argparse.ArgumentParser(description="ssh probe tool to execute commands on multiple remote hosts")
    parser.add_argument(
        "command",
        nargs=argparse.REMAINDER,
        help="command to execute on remote hosts, or script path and args with --script",
    )
    parser.add_argument("-s", "--script", action="store_true", help="treat the first argument as a local script file")
    parser.add_argument(
        "-c",
        "--config",
        default=DEFAULT_CONFIG_PATH,
        help="path to the config file (default: batch_ssh.ini in the script directory)",
    )
    parser.add_argument("-j", "--jobs", type=int, default=16, help="number of concurrent jobs (default: %(default)s)")
    # TODO(resserops): 尝试解析脚本 shebang 识别 interp 类型
    parser.add_argument(
        "--interp",
        choices=INTERPS,
        metavar="INTERP",
        default=DEFAULT_INTERP,
        help="remote interpreter to execute the command (default: %(default)s)",
    )
    parser.add_argument("--sort", action="store_true", help="sort hosts by config name")
    return parser.parse_args()


def main():
    print(f"cmd: {SCRIPT_PATH.name} {' '.join(sys.argv[1:])}")
    print(f"exe: {SCRIPT_PATH}")
    print(f"cwd: {os.getcwd()}\n")

    args = parse_args()
    if not args.command:
        print("error: remote command or script path is required", file=sys.stderr)
        sys.exit(1)

    dests = load_config(args.config)
    if not dests:
        print(f"error: config file '{args.config}' has no valid hosts", file=sys.stderr)
        sys.exit(1)

    if args.sort:
        dests.sort(key=lambda dest: dest.name)

    if args.script:
        path = Path(args.command[0])
        if not path.is_file():
            print(f"error: script file '{path}' does not exist", file=sys.stderr)
            sys.exit(1)

        script = path.read_text(encoding="utf-8")
        script_args = args.command[1:]
    else:
        script = " ".join(args.command)
        script_args = ()

    # 拼接每台主机打印前缀，计算前缀长度
    entries = []
    for dest in dests:
        prefix = f"{dest.name} ({dest.host})" if dest.name != dest.host else dest.name
        entries.append([dest, prefix])
    max_prefix_len = max(len(entry[1]) for entry in entries)

    with ThreadPoolExecutor(max_workers=args.jobs) as executor:
        for entry in entries:
            dest = entry[0]
            future = executor.submit(
                ssh_run_script_batch,
                dest.user_at_host,
                script,
                script_args,
                args.interp,
                dest.port,
                password=dest.password,
            )
            entry.append(future)

    def wait(dest, future):
        return_code, output, reachable = future.result()
        if return_code != EXIT_CODE_AUTH_FAIL or not reachable:
            return return_code, output

        return ssh_run_script_manual(dest.user_at_host, script, script_args, args.interp, dest.port)[:2]

    for dest, prefix, future in entries:
        return_code, output = wait(dest, future)

        output = output.strip()
        suffix = return_code

        output_lines = output.splitlines(keepends=True)
        if output_lines:
            output = output_lines[0] + "".join(textwrap.indent("".join(output_lines[1:]), " " * (max_prefix_len + 8)))
        else:
            output = "no output received"

        # 输出格式：[name (host)][return code] command output
        print(f"[{prefix:<{max_prefix_len}}][{suffix:>3}] {output}")


if __name__ == "__main__":
    main()
