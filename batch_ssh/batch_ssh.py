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

import ssh_run_script

# 基础信息
SCRIPT_PATH = Path(sys.argv[0]).resolve()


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
                password=config.get(section, "password", fallback=""),
            )
            dests.append(dest)
        return dests
    except Exception as e:
        print(f"error: failed to parse config file. exception: {e}", file=sys.stderr)
        sys.exit(1)


def elide(arg: str) -> str:
    return "..." if "\n" in arg else arg


def main():
    print(f"cmd: {SCRIPT_PATH.name} {' '.join(elide(arg) for arg in sys.argv[1:])}")
    print(f"exe: {SCRIPT_PATH}")
    print(f"cwd: {os.getcwd()}\n")

    default_config_path = SCRIPT_PATH.parent / "batch_ssh.ini"
    parser = argparse.ArgumentParser(description="ssh probe tool to execute commands on multiple remote hosts")
    parser.add_argument("command", nargs="+", help="command to be executed on remote hosts")
    parser.add_argument(
        "-c",
        "--config",
        default=default_config_path,
        help="path to the config file (default: script_dir/batch_ssh.ini)",
    )
    parser.add_argument("-j", "--jobs", type=int, default=16, help="number of concurrent jobs (default: 16)")
    parser.add_argument(
        "--interp",
        choices=ssh_run_script.INTERPS,
        metavar="INTERP",
        default=ssh_run_script.DEFAULT_INTERP,
        help="remote interpreter to execute the command",
    )
    parser.add_argument("--sort", action="store_true", help="sort hosts by config name")
    args = parser.parse_args()

    dests = load_config(args.config)
    if args.sort:
        dests.sort(key=lambda dest: dest.name)
    if not dests:
        print(f"error: no valid hosts found in config file '{args.config}'", file=sys.stderr)
        sys.exit(1)

    command = " ".join(args.command)
    with ThreadPoolExecutor(max_workers=args.jobs) as executor:
        res = []
        for dest in dests:
            future = executor.submit(
                ssh_run_script.ssh_run_script_pub,
                dest.user_at_host,
                command,
                interp=args.interp,
                port=dest.port,
            )
            res.append([dest, future])

        # 拼接每台主机打印前缀，对齐格式
        max_prefix_len = 0
        for entry in res:
            dest = entry[0]
            prefix = f"{dest.name} ({dest.host})" if dest.name != dest.host else dest.name
            max_prefix_len = max(max_prefix_len, len(prefix))
            entry.append(prefix)

        for dest, future, prefix in res:
            returncode, output = future.result()
            if returncode == ssh_run_script.EXIT_CODE_AUTH_FAIL:
                if not ssh_run_script.is_unreachable(dest.user_at_host, dest.port):
                    # 密码提示在主线程串行处理
                    returncode, output = ssh_run_script.ssh_run_script_password(
                        dest.user_at_host, command, interp=args.interp, port=dest.port
                    )

            output = output.strip()
            suffix = returncode

            output_lines = output.splitlines(keepends=True)
            if output_lines:
                output = output_lines[0] + "".join(
                    textwrap.indent("".join(output_lines[1:]), " " * (max_prefix_len + 8))
                )
            else:
                output = "no output"

            # 输出格式：[name (host)][return code] command output
            print(f"[{prefix:<{max_prefix_len}}][{suffix:>3}] {output}")


if __name__ == "__main__":
    main()
