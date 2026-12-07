"""Command-line access to the same engine as the desktop app."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from dataclasses import asdict
from pathlib import Path

from . import supplement
from .engine import LABELS, Decision, Manager, unified_diff
from .package import MAX_FILE, VaultError


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description="Obsidian 知识库增量更新管理器")
    root.add_argument("--vault", type=Path, help="已有 Vault 路径")
    root.add_argument("--json", action="store_true", help="使用 JSON 输出")
    commands = root.add_subparsers(dest="command")
    commands.add_parser("gui", help="启动桌面界面")
    setup = commands.add_parser("init", help="导入完整发布 ZIP 并比较本地文件")
    setup.add_argument("zip", type=Path)
    setup.add_argument("version")
    setup.add_argument("--prefix", help="完整 ZIP 内的 Vault 目录，空字符串表示 ZIP 根目录")
    setup.add_argument("--published-at", help="发布时间，如 2026-12-07")
    commands.add_parser("baseline", help="查看本地与当前发布快照的差异")
    baseline_diff = commands.add_parser("baseline-diff", help="查看本地与当前发布快照的文本差异")
    baseline_diff.add_argument("path")
    add = commands.add_parser("import", help="验证发布增量或知识补充 ZIP 并生成预览")
    add.add_argument("zip", type=Path)
    preview = commands.add_parser("preview", help="刷新已导入包的预览")
    preview.add_argument("fingerprint")
    diff = commands.add_parser("diff", help="查看本地与增量包的文本差异")
    diff.add_argument("fingerprint")
    diff.add_argument("path")
    update = commands.add_parser("update", help="根据当前预览更新")
    update.add_argument("fingerprint")
    update.add_argument("--keep", metavar="PATH", action="append", default=[], help="保留本地冲突文件")
    update.add_argument("--use-incoming", metavar="PATH", action="append", default=[],
                        help="明确同意用发布内容覆盖该路径")
    update.add_argument("--merge", nargs=2, metavar=("PATH", "MERGED_FILE"), action="append", default=[],
                        help="使用指定的手动合并文件")
    update.add_argument("--allow-jump", action="store_true", help="确认允许经过校验的版本跳跃")
    supplement_view = commands.add_parser("supplement-preview", help="重新匹配已导入的知识点")
    supplement_view.add_argument("fingerprint")
    supplement_apply = commands.add_parser("supplement-apply", help="确认并添加未重复的知识点")
    supplement_apply.add_argument("fingerprint")
    supplement_apply.add_argument("token", help="知识补充预览的校验令牌")
    supplement_apply.add_argument("--include", metavar="ID", type=int, action="append", default=[])
    supplement_apply.add_argument("--skip", metavar="ID", type=int, action="append", default=[])
    supplement_apply.add_argument("--edit", nargs=2, metavar=("ID", "MARKDOWN_FILE"), action="append", default=[])
    rollback = commands.add_parser("rollback", help="回滚最近一次发布更新或知识补充")
    rollback.add_argument("--yes", action="store_true", required=True, help="确认回滚")
    commands.add_parser("recover", help="恢复中断前的文件")
    commands.add_parser("status", help="查看当前版本及管理器数据库路径")
    commands.add_parser("history", help="查看版本、文件哈希及备份记录")
    commands.add_parser("logs", help="查看审计日志")
    return root


def get_decisions(args):
    result = {}
    for action, items in (("keep", [(p, None) for p in args.keep]),
                          ("incoming", [(p, None) for p in args.use_incoming]),
                          ("merge", args.merge)):
        for target, source in items:
            if target in result:
                raise VaultError(f"为同一路径指定了多个冲突处理方式：{target}")
            data = None
            if source is not None:
                with Path(source).open("rb") as stream:
                    data = stream.read(MAX_FILE + 1)
                if len(data) > MAX_FILE:
                    raise VaultError(f"合并文件超出大小限制：{source}")
            result[target] = Decision(action, data)
    return result


def knowledge_decisions(args):
    decisions = {}
    for action, items in (("include", [(point, None) for point in args.include]),
                          ("skip", [(point, None) for point in args.skip]), ("edit", args.edit)):
        for point, source in items:
            try:
                index = int(point)
            except ValueError as exc:
                raise VaultError(f"知识点编号无效：{point}") from exc
            if index in decisions:
                raise VaultError(f"为同一知识点指定了多个处理方式：{index}")
            text = ""
            if source:
                with Path(source).open("rb") as stream:
                    data = stream.read(MAX_FILE + 1)
                if len(data) > MAX_FILE:
                    raise VaultError(f"知识点编辑文件超出大小限制：{source}")
                text = supplement.markdown_text(data, source)
            decisions[index] = supplement.Review(action, text)
    return decisions


def command_result(manager, args):
    match args.command:
        case "init":
            changes = manager.initialize(args.zip, args.version, prefix=args.prefix, published_at=args.published_at)
        case "baseline":
            changes = manager.compare_baseline()
        case "baseline-diff":
            return unified_diff(args.path, *manager.baseline_comparison(args.path))
        case "import" | "preview":
            preview = (manager.import_zip(args.zip) if args.command == "import"
                       else manager.preview(args.fingerprint))
            if isinstance(preview, supplement.SupplementPreview):
                return {"mode": "supplement", **asdict(preview)}
            return {
                "fingerprint": preview.fingerprint,
                "version": preview.package.version,
                "base": preview.package.base,
                "module": preview.package.module,
                "published_at": preview.package.published_at,
                "version_gap": preview.package.version_gap,
                "duplicate": preview.duplicate,
                "changes": [asdict(change) for change in preview.changes],
            }
        case "diff":
            _, local, incoming = manager.comparison(args.fingerprint, args.path)
            return unified_diff(args.path, local, incoming)
        case "update":
            operation = manager.apply(manager.preview(args.fingerprint), get_decisions(args), allow_jump=args.allow_jump)
            return {"operation": operation, "status": "更新完成"}
        case "supplement-preview":
            return {"mode": "supplement", **asdict(manager.supplement_preview(args.fingerprint))}
        case "supplement-apply":
            preview = manager.supplement_preview(args.fingerprint)
            if preview.token != args.token:
                raise VaultError("知识点预览已变化，请重新核对后使用新的校验令牌。")
            operation = manager.apply_supplement(preview, knowledge_decisions(args))
            return {"operation": operation, "status": "知识补充完成"}
        case "rollback":
            return {"operation": manager.rollback(), "status": "回滚完成"}
        case "recover":
            operation = manager.recover()
            return {"operation": operation, "status": "已恢复" if operation else "没有中断的操作"}
        case "status":
            return manager.status()
        case "history":
            return manager.history()
        case "logs":
            return manager.logs()
        case _:
            raise VaultError("未知命令。")
    return {"changes": [asdict(change) for change in changes]}


def print_result(result, *, use_json):
    if use_json or not isinstance(result, (dict, str)):
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif isinstance(result, str):
        print(result)
    elif result.get("mode") == "supplement":
        print(f"知识补充包  {result['source']}")
        print(f"包指纹  {result['fingerprint']}")
        print(f"预览令牌  {result['token']}")
        for row in result["points"]:
            point = row["point"]
            print(f"#{row['id']}  {supplement.LABELS[row['status']]}  {point['path']}\n{point['text']}")
            if match := row["match"]:
                print(f"    匹配 {match['path']}\n    {match['text']}")
        if result["unreadable"]:
            print("未参与匹配的笔记\n" + "\n".join(result["unreadable"]))
    elif "changes" in result:
        if "fingerprint" in result:
            print(f"{result['base']} → {result['version']}")
            print(f"包指纹：{result['fingerprint']}")
            if result["duplicate"]:
                print("此包已导入，显示最新预览。")
            if result["version_gap"]:
                print("检测到版本跳跃，更新需要 --allow-jump。")
        for change in result["changes"]:
            print(f"{LABELS[change['status']]}\t{change['path']}\t{change['detail']}")
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))


def main(argv=None):
    command_line = parser()
    args = command_line.parse_args(argv)
    if args.command in (None, "gui"):
        try:
            from .gui import launch
        except ImportError as exc:
            print(f"无法启动桌面界面，请先安装 PySide6：{exc}", file=sys.stderr)
            return 1
        return launch(args.vault)
    if args.vault is None:
        command_line.error("此命令需要 --vault PATH。")
    try:
        print_result(command_result(Manager(args.vault), args), use_json=args.json)
        return 0
    except (VaultError, OSError, sqlite3.Error) as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        else:
            print(f"操作失败：{exc}", file=sys.stderr)
        return 1
