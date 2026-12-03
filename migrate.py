#!/usr/bin/env python3
"""Migration from Jianmen 4.11.1 to Glowlink 4.16.2."""

import argparse
from ipaddress import IPv4Address
import json
from pathlib import Path
import subprocess
import sys

from migration_preflight import LOCALHOST, PreflightError, read_model_map
from migration_output import message, show_preflight, show_preflight_problem
from migration_runtime import (
    DEFAULT_PREVIEW_PORT, DEFAULT_STATE_DIR, error_detail, inspect_migration, read_account_map,
)


def preview_ip(value):
    try:
        address = IPv4Address(value)
    except ValueError:
        raise argparse.ArgumentTypeError("请指定部署服务器上的单个 IPv4 地址") from None
    if address.is_unspecified or address.is_multicast or address.is_reserved:
        raise argparse.ArgumentTypeError("请指定本机回环地址或服务器的局域网 IPv4 地址")
    return str(address)


def legacy_origin(value):
    from urllib.parse import urlsplit
    from migration_compat import origin

    parsed = origin(value)
    if not parsed:
        raise argparse.ArgumentTypeError("请输入包含 http:// 或 https:// 的旧版访问地址")
    parts = urlsplit(value)
    if parts.username or parts.password or parts.path not in ("", "/") or parts.query or parts.fragment:
        raise argparse.ArgumentTypeError("旧版访问地址只填写协议、主机和端口")
    return value


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="迁移前先用新版 run.sh up 启动并激活 4.16.2，保持旧版运行。新版仅做初始化和激活。",
    )
    parser.add_argument("command", choices=["inspect", "migrate", "rollback"],
                        help="只读预检、交互式迁移或一键回滚")
    parser.add_argument("--legacy", type=Path, default=Path("/RAG"))
    parser.add_argument("--target", type=Path, default=Path("/opt/jianmen-deploy"))
    parser.add_argument("--ruoyi-jar", type=Path, help="旧版若依实际启动的 JAR 路径")
    parser.add_argument("--skip-data", action="store_true", help="跳过旧版数据库盘点")
    parser.add_argument("--json", action="store_true", help="inspect 输出原始 JSON，供自动化使用")
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR,
                        help="冷备和迁移状态目录")
    parser.add_argument("--preview-host", type=preview_ip,
                        help="候选验收绑定的本机 IPv4 地址，首次运行默认 127.0.0.1")
    parser.add_argument("--preview-port", type=int, help="隔离验收端口，首次运行默认 18080")
    parser.add_argument("--account-map-file", type=Path, help="按旧用户 ID 指定新账号的 JSON 文件")
    parser.add_argument("--model-map-file", type=Path, help="旧知识库嵌入模型名到新版模型名的 JSON 文件")
    parser.add_argument("--dataset-text-model-map-file", type=Path,
                        help="旧知识库文本理解模型名到新版平台语言模型名的 JSON 文件")
    parser.add_argument("--retain-disabled-embedding", action="append", metavar="模型名",
                        help="保留旧版已停用的同名嵌入模型，可重复指定")
    parser.add_argument("--convert-html-tables", action="store_true",
                        help="在候选中把旧知识库的简单 HTML 表格转换为 Markdown")
    parser.add_argument("--legacy-origin", type=legacy_origin, action="append",
                        help="额外识别的旧版 HTTP(S) 地址，可重复传入")
    parser.add_argument("--model-network", action="append", help="候选与正式部署可接入的模型 Docker 网络，可重复指定")
    args = parser.parse_args()
    if args.legacy_origin and args.command != "migrate":
        parser.error("--legacy-origin 仅用于 migrate 的切换前体检")
    if args.retain_disabled_embedding and args.command != "migrate":
        parser.error("--retain-disabled-embedding 仅用于 migrate")
    if args.convert_html_tables and args.command != "migrate":
        parser.error("--convert-html-tables 仅用于 migrate")
    if args.dataset_text_model_map_file and args.command != "migrate":
        parser.error("--dataset-text-model-map-file 仅用于 migrate")
    if args.preview_port is not None and not 1024 <= args.preview_port <= 65535:
        parser.error("验收端口必须在 1024 至 65535 之间")
    if args.command != "inspect" and args.skip_data:
        parser.error("--skip-data 仅用于 inspect")
    if args.command != "inspect" and args.json:
        parser.error("--json 仅用于 inspect")
    if args.command == "rollback" and args.model_network:
        parser.error("回滚会使用原记录，无需指定 --model-network")
    try:
        legacy, target = args.legacy.resolve(), args.target.resolve()
        model_aliases = read_model_map(args.model_map_file) if args.model_map_file else None
        text_aliases = (read_model_map(args.dataset_text_model_map_file)
                        if args.dataset_text_model_map_file else None)
        work = args.state_dir.resolve()
        if args.command != "inspect":
            from migration_runtime import Migration
            Migration(legacy, target, work, args.preview_port,
                      args.account_map_file, preview_host=args.preview_host,
                      ruoyi_jar=args.ruoyi_jar, model_aliases=model_aliases,
                      legacy_origins=args.legacy_origin,
                      retained_embeddings=args.retain_disabled_embedding,
                      text_model_aliases=text_aliases,
                      model_networks=args.model_network,
                      convert_html_tables=args.convert_html_tables).execute(args.command)
            return 0
        report = inspect_migration(
            legacy, target, work=work, port=args.preview_port or DEFAULT_PREVIEW_PORT,
            host=args.preview_host or LOCALHOST, query_data=not args.skip_data, ruoyi_jar=args.ruoyi_jar,
            account_overrides=read_account_map(args.account_map_file), model_networks=args.model_network)
        if model_aliases is not None:
            report["embedding_model_aliases"] = model_aliases
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            show_preflight(report)
        return 2 if report["needs_review"] else 0
    except (PreflightError, OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
        if args.command == "inspect":
            show_preflight_problem(error_detail(exc), stream=sys.stderr)
        else:
            message(f"{args.command} 失败：{error_detail(exc)}", "错误", stream=sys.stderr)
        if args.command == "migrate":
            print(f"如已停机，使用相同路径参数执行 rollback 或核实后重试 migrate。"
                  f" 状态目录：{args.state_dir}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        message(f"已中断。状态目录：{args.state_dir}。请用相同参数继续原命令。"
                "如需恢复旧服务，可执行 rollback。", "警告", stream=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
