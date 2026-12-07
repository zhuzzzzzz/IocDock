import sys
import argparse
import traceback

def build_parser(command_table: dict) -> argparse.ArgumentParser:
    """根据递归命令表构建 argparse 解析器.

    命令表结构 (支持任意深度嵌套) :
        {
            "ioc": {
                "_help": "管理 IOC 实例",
                "create": {
                    "_help": "创建 IOC",
                    "template": {
                        "_help": "创建模板",
                        "_handler": handler_fn,
                        "_args": [ ... ],
                    },
                    "project": {
                        "_help": "创建项目",
                        "_handler": handler_fn,
                        "_args": [ ... ],
                    },
                },
                "list": {
                    "_help": "列出 IOC",
                    "_handler": handler_fn,
                    "_args": [ ... ],
                },
            },
            ...
        }

    约定:
        - 有子命令的节点 -> 不要设 _handler, 否则 argparse 的位置参数 (尤其是 nargs='+'/'*') 会贪婪吞掉子命令名, 导致子命令无法匹配
        - 节点只有子命令没有 _handler -> 纯分组节点
        - 节点只有 _handler 没有子命令 -> 叶子节点 (命令终点)

    _args 的每一项直接就是 argparse.add_argument 的 (flags, kwargs).
    flags 的类型由列表第一个元素决定 (argparse 规则):
        - 第一个元素不以 '-' 开头 -> 位置参数
        - 第一个元素以 '-' 开头   -> 可选参数

    常用写法示例:
        (["name"],                 dict(help="IOC 名称")),
        (["files"],                dict(nargs="+", help="一个或多个文件")),
        (["--force", "-f"],        dict(action="store_true", help="强制覆盖")),
        (["--type", "-t"],         dict(help="模板类型", default="")),
    """
    parser = argparse.ArgumentParser(
        prog="iocdock",
        description="IocDock 命令行工具",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _build_subparsers(command_table, parser, depth=0)
    return parser


def _build_subparsers(nodes: dict, parent: argparse.ArgumentParser, depth: int) -> None:
    """递归地给 parent 添加子命令解析器. depth 是当前嵌套深度."""
    sub = parent.add_subparsers(dest=f"_cmd_{depth}")
    for name, node in nodes.items():
        if name.startswith("_"):
            continue
        p = sub.add_parser(
            name,
            help=node.get("_help", ""),
            aliases=node.get("_aliases", []),
        )
        # 如果有 handler, 添加参数
        if "_handler" in node:
            for flags, kwargs in node.get("_args", []):
                p.add_argument(*flags, **kwargs)
        # 如果有子命令, 递归构建
        children = {k: v for k, v in node.items() if not k.startswith("_")}
        if children:
            _build_subparsers(children, p, depth + 1)


def dispatch(command_table: dict, argv: list[str] | None = None) -> int:
    """解析命令并执行. 返回退出码."""
    parser = build_parser(command_table)
    args = parser.parse_args(argv)

    # 收集用户实际输入的命令路径
    path = _extract_path(args)

    if not path:
        parser.print_help()
        return 0

    # 沿路径下走, 同时记录每个节点对应的 subparser (用于打印 help)
    node = command_table
    target_parser = parser
    for step in path:
        # 先按主名查
        if step in node:
            actual_key = step
        else:
            # 反向查别名: 当前层所有节点的 _aliases 里谁包含 step
            actual_key = None
            for k, v in node.items():
                if not k.startswith("_") and step in v.get("_aliases", []):
                    actual_key = k
                    break
            if actual_key is None:
                target_parser.print_help()
                return 0
        node = node[actual_key]
        target_parser = _find_subparser(target_parser, actual_key)
        if target_parser is None:
            target_parser = parser
            break

    # 走到的节点没有 handler -> 打印该节点 help
    if "_handler" not in node:
        target_parser.print_help()
        return 0

    handler = node["_handler"]
    if not callable(handler):
        print(f"命令的 _handler 不是 callable", file=sys.stderr)
        return 1

    try:
        result = handler(args)
        if isinstance(result, bool):
            return 0 if result else 1
        if isinstance(result, int):
            return result
        return 0
    except Exception:
        traceback.print_exc(file=sys.stderr)
        return 1


def _extract_path(args: argparse.Namespace) -> list[str]:
    """从解析结果中提取用户输入的命令路径."""
    path = []
    for key in sorted(vars(args)):
        if key.startswith("_cmd_"):
            val = getattr(args, key)
            if val:
                path.append(val)
    return path


def _find_subparser(
    parser: argparse.ArgumentParser, name: str
) -> argparse.ArgumentParser | None:
    """在 parser 的子命令中找到名为 name 的 subparser (兼容别名)."""
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            # 先按主名查
            if name in action.choices:
                return action.choices[name]
            # 再按别名查 (argparse 3.2+ 支持 _aliases)
            for main_name, sp in action.choices.items():
                aliases = getattr(sp, '_aliases', [])
                if name in aliases:
                    return sp
    return None