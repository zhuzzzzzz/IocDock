import re
import sqlite3
import subprocess

from core.exceptions import (
    DatabaseRollbackError,
    IocError,
    IocPartialSuccessError,
    VersionedDirectoryError,
)


# 单项命令只处理预期错误，其他异常交给 dispatch 保留完整调用栈。
_COMMAND_ERRORS = (
    IocError, DatabaseRollbackError, VersionedDirectoryError, OSError, ValueError, sqlite3.Error,
    subprocess.CalledProcessError, re.error,
)


class IocCommands:
    """所有 IOC 组命令的 handler. 收进类避免模块级函数覆盖内置类型 (如 list)."""

    @staticmethod
    def _print_error(label, error):
        """列出已生效的操作, 失败步骤及处理异常时出现的其他问题."""
        if isinstance(error, IocPartialSuccessError):
            label = "部分成功"
        print(f"{label}: {str(error) or type(error).__name__}")
        while error is not None:
            for note in getattr(error, "__notes__", ()):
                print(f"  - {note}")
            error = error.__cause__

    @staticmethod
    def _batch_report(names, success, failed, partial):
        """共用: 批量操作结束后的总结打印."""
        summary = f"共 {len(names)} 个 IOC, 成功 {success} 个, 失败 {len(failed)} 个"
        if partial:
            summary += f", 部分成功 {len(partial)} 个"
        print(f"\n{summary}")
        if failed:
            print(f"失败的 IOC: {', '.join(failed)}")
        for error in partial:
            IocCommands._print_error("部分成功", error)

    @staticmethod
    def _batch_exec(names, action, label, **kwargs):
        """对 names 中的每个 IOC 执行 action，汇总执行结果。

        action: callable(name, **kwargs) -> 无异常 = 成功
        label: 打印时的操作名 (如 "模板创建", "项目创建")
        """
        success = 0
        failed = []
        partial = []
        for name in names:
            try:
                action(name, **kwargs)
                print(f"IOC {name} {label}成功")
                success += 1
            except IocPartialSuccessError as e:
                print(f"IOC {name} {label}部分成功")
                partial.append(e)
            except Exception as e:
                IocCommands._print_error(f"IOC {name} {label}失败", e)
                failed.append(name)
        IocCommands._batch_report(names, success, failed, partial)
        return not failed and not partial

    # --- create 组 ---

    @staticmethod
    def create_template(args):
        import os
        from core.ioc_config import IocConfig
        from core.ioc import check_ioc_name

        success = True
        for name in args.name:
            try:
                check_ioc_name(name)
                path = os.path.join(os.getcwd(), f"{name}.yaml")
                replaced = IocConfig.create_template(path, args.type, name, force=args.force)
            except FileExistsError:
                print(f"跳过(文件已存在): {path}")
            except _COMMAND_ERRORS as e:
                IocCommands._print_error(f"生成 {name} 模板失败", e)
                success = False
            else:
                print(f"{'覆盖' if replaced else '生成'}文件: {path}")
        return success

    @staticmethod
    def create_project(args):
        from core.ioc import IOC

        return IocCommands._batch_exec(
            args.name,
            action=lambda n: IOC.create(n, force=args.force),
            label="项目创建",
        )

    @staticmethod
    def copy_project(args):
        from core.ioc import IOC

        try:
            IOC.copy(args.src, args.dest, force=args.force)
            print(f"IOC {args.src} 已复制为 {args.dest}")
        except _COMMAND_ERRORS as e:
            IocCommands._print_error("复制失败", e)
            return False

    @staticmethod
    def delete_project(args):
        from core.ioc import IOC

        return IocCommands._batch_exec(
            args.name,
            action=lambda n: IOC(n).delete(force=args.force, prune=args.prune),
            label="删除",
        )

    @staticmethod
    def rename_project(args):
        from core.ioc import IOC

        try:
            IOC(args.src).rename(args.dest)
            print(f"IOC {args.src} 已重命名为 {args.dest}")
        except _COMMAND_ERRORS as e:
            IocCommands._print_error("重命名失败", e)
            return False

    @staticmethod
    def list(args):
        from core.ioc import IOC
        from core.ioc_schema import IocStatus

        try:
            if not (args.filter or args.list_from or args.panel or args.description):
                print(" ".join(IOC.list_repository("ioc")))
                return
            projects = IOC.query(
                filters=args.filter, regex=args.regex_match, list_from=args.list_from,
                load_config=args.panel or args.description, load_state=args.panel,
            )
        except _COMMAND_ERRORS as e:
            IocCommands._print_error("查询失败", e)
            return False
        if not (args.panel or args.description):
            print(" ".join(ioc.name for ioc in projects))
            return

        from tabulate import tabulate

        rows = []
        for ioc in projects:
            basic = ioc.config.data.basic if ioc.config.is_valid else None
            description = basic.description if basic else ""
            if args.panel:
                state = ioc.state_data
                rows.append([
                    ioc.name, basic.host if basic else "", description,
                    state.status.value if state else IocStatus.UNKNOWN.value,
                    state.status_message if state else "未登记",
                    state.checked_at if state else None,
                ])
            else:
                rows.append([ioc.name, description])
        headers = ["IOC", "Host", "描述", "状态", "说明", "检查时间"] if args.panel else ["IOC", "描述"]
        print(tabulate(rows, headers=headers))

    @staticmethod
    def project_config_show(args):
        from core.ioc import IOC

        names = args.name
        if args.regex_match:
            try:
                patterns = [re.compile(name) for name in names]
                names = [n for n in IOC.list_repository("ioc") if any(p.search(n) for p in patterns)]
            except _COMMAND_ERRORS as e:
                IocCommands._print_error("筛选项目失败", e)
                return False
        success = True
        for name in names:
            print(f"\n=== {name} ===")
            try:
                if not IOC(name).config_show():
                    success = False
            except Exception as e:
                IocCommands._print_error("读取失败", e)
                success = False
        return success

    @staticmethod
    def project_config_edit(args):
        from core.ioc import IOC

        try:
            project = IOC(args.name)
            project.config_edit()
            print(f"配置已更新: {project.config_path}")
        except _COMMAND_ERRORS as e:
            IocCommands._print_error("编辑失败", e)
            return False

    @staticmethod
    def project_config_update(args):
        from core.ioc import IOC

        try:
            project = IOC.import_config(args.path)
            print(f"配置已更新: {project.config_path}")
        except _COMMAND_ERRORS as e:
            IocCommands._print_error("更新失败", e)
            return False

    @staticmethod
    def project_config_apply(args):
        from core.ioc import IOC

        try:
            project = IOC.import_config(args.path, apply=True)
            print(f"配置已应用: {project.config_path}")
        except _COMMAND_ERRORS as e:
            IocCommands._print_error("应用失败", e)
            return False

    @staticmethod
    def project_src_list(args):
        from core.ioc import IOC

        try:
            files = IOC(args.name).src_list()
        except _COMMAND_ERRORS as e:
            IocCommands._print_error("读取源文件失败", e)
            return False
        shown = False
        for label, items in [
            ("DB 文件", files.db_files),
            ("协议文件", files.protocol_files),
            ("其他文件", files.other_files),
        ]:
            if items:
                shown = True
                print(f"\n{label}:")
                for f in items:
                    print(f"  {f}")
        if not shown:
            print(f"{args.name} 的 src/ 目录为空")

    @staticmethod
    def project_src_add(args):
        from core.ioc import IOC

        try:
            result = IOC(args.name).src_add(args.file)
            print(f"已向 {args.name} 添加 {len(result['success'])} 个源文件")
            for failure in result["failed"]:
                print(f"添加失败: {failure['file']}: {failure['error']}")
            return not result["failed"]
        except _COMMAND_ERRORS as e:
            IocCommands._print_error("添加失败", e)
            return False

    @staticmethod
    def project_src_delete(args):
        from core.ioc import IOC

        try:
            result = IOC(args.name).src_delete(args.file)
            print(f"已从 {args.name} 删除 {len(result['success'])} 个源文件")
            for failure in result["failed"]:
                print(f"删除失败: {failure['file']}: {failure['error']}")
            return not result["failed"]
        except _COMMAND_ERRORS as e:
            IocCommands._print_error("删除失败", e)
            return False

    @staticmethod
    def project_src_history(args):
        from core.ioc import IOC
        from core.versioned_directory import DEFAULT_HISTORY_LIMIT

        try:
            limit = DEFAULT_HISTORY_LIMIT if args.limit is None else args.limit
            if limit < 1:
                raise ValueError("历史版本数量必须大于 0")
            commits = IOC(args.name).src_history(limit=limit + 1)
        except _COMMAND_ERRORS as e:
            IocCommands._print_error("查看历史失败", e)
            return False
        if not commits:
            print("No commits yet.")
            return
        for entry in commits[:limit]:
            print(f"{entry['time']:%Y-%m-%d %H:%M:%S}  {entry['id'][:8]}  {entry['message']}")
        if len(commits) > limit:
            print(f"... older commits not shown (the newest {limit} are listed)")

    @staticmethod
    def project_src_diff(args):
        import sys
        from core.ioc import IOC

        try:
            content = IOC(args.name).src_diff(commit=args.obj_commit, ref_commit=args.ref_commit)
            sys.stdout.write(content)
        except _COMMAND_ERRORS as e:
            IocCommands._print_error("查看差异失败", e)
            return False

    @staticmethod
    def project_src_restore(args):
        from core.ioc import IOC

        try:
            count = IOC(args.name).src_restore(args.commit, args.file, force=args.force)
            print(f"已从 {args.commit[:8]} 恢复 {count} 个文件")
        except _COMMAND_ERRORS as e:
            IocCommands._print_error("恢复失败", e)
            return False

    # --- execute 组占位 (待业务构建模块) --------------------------------------

    @staticmethod
    def project_exec_build(args):
        print(f"build 尚未实现: {', '.join(args.name)}")

    @staticmethod
    def project_exec_export(args):
        print(f"export 尚未实现: {', '.join(args.name)}")

    @staticmethod
    def project_exec_deploy(args):
        print(f"deploy 尚未实现: {', '.join(args.name)}")

    @staticmethod
    def project_exec_backup(args):
        print(f"backup 尚未实现: {', '.join(args.name)}")

    @staticmethod
    def project_exec_restore(args):
        print(f"restore 尚未实现: {', '.join(args.name)}")


COMMANDS = {
    "ioc": {
        "_help": "管理 IOC 资源",
        "create": {
            "_help": "创建 IOC 模板或 IOC 项目",
            "template": {
                "_help": "创建 IOC 项目配置模板, 将在当前路径生成一份 IOC 项目的 YAML 配置文件",
                "_handler": IocCommands.create_template,
                "_args": [
                    (["name"], dict(nargs="+", help="IOC 项目名称")), # fmt: skip
                    (["--type", "-t"], dict(help="构建 IOC 的模板类型", default="", choices=["ramper", "modbus", "stream"])), # fmt: skip
                    (["--force", "-f"], dict(action="store_true", help="强制覆盖创建")), # fmt: skip
                ],
            },
            "project": {
                "_help": "创建 IOC 项目",
                "_handler": IocCommands.create_project,
                "_args": [
                    (["name"], dict(nargs="+", help="IOC 项目名称")), # fmt: skip
                    (["--force", "-f"], dict(action="store_true", help="覆盖同名目录及其 Git 历史并重新登记项目, 包括未登记的目录")), # fmt: skip
                ],
            },
            "copy": {
                "_help": "复制 IOC 项目",
                "_handler": IocCommands.copy_project,
                "_args": [
                    (["src"], dict(help="源 IOC 项目名称")), # fmt: skip
                    (["dest"], dict(help="新 IOC 项目名称")), # fmt: skip
                    (["--force", "-f"], dict(action="store_true", help="覆盖目标项目及其 Git 历史")), # fmt: skip
                ],
            },
        },
        "delete": {
            "_help": "删除 IOC 项目",
            "_aliases": ["del", "remove", "rm"],
            "_handler": IocCommands.delete_project,
            "_args": [
                (["name"], dict(nargs="+", help="IOC 项目名称")), # fmt: skip
                (["--force", "-f"], dict(action="store_true", help="强制删除")), # fmt: skip
                (["--prune", "-p"], dict(action="store_true", help="彻底删除")), # fmt: skip
            ],
        },
        "rename": {
            "_help": "重命名 IOC 项目",
            "_handler": IocCommands.rename_project,
            "_args": [
                (["src"], dict(help="旧 IOC 项目名称")), # fmt: skip
                (["dest"], dict(help="新 IOC 项目名称")), # fmt: skip
            ],
        },
        "list": {
            "_help": "列出本地仓库中符合条件的 IOC 项目",
            "_aliases": ["ls"],
            "_handler": IocCommands.list,
            "_args": [
                (["--panel", "-p"], dict(action="store_true", help="以信息面板形式显示 IOC 项目")), # fmt: skip
                (["--description", "-d"], dict(action="store_true", help="仅显示 IOC 项目描述信息")), # fmt: skip
                (["--filter", "-f"], dict(action="append", help="过滤器(key=value, 如 host=swarm、status=normal、build.modules=autosave)，多次指定取交集", default=[])), # fmt: skip
                (["--regex-match", "-r"], dict(action="store_true", help="基于正则表达式匹配过滤器")), # fmt: skip
                (["--list-from"], dict(nargs="+", help="从给定源列表中筛选 IOC 项目")), # fmt: skip
            ],
        },
        "config": {
            "_help": "管理 IOC 项目配置",
            "show": {
                "_help": "显示 IOC 项目配置",
                "_handler": IocCommands.project_config_show,
                "_args": [
                    (["name"], dict(nargs="+", help="IOC 项目名称")), # fmt: skip
                    (["--regex-match", "-r"], dict(action="store_true", help="基于正则表达式匹配 IOC 项目名称")), # fmt: skip
                ],
            },
            "edit": {
                "_help": "编辑 IOC 项目配置文件",
                "_handler": IocCommands.project_config_edit,
                "_args": [
                    (["name"], dict(help="IOC 项目名称")), # fmt: skip
                ],
            },
            "update": {
                "_help": "更新 IOC 项目配置文件",
                "_handler": IocCommands.project_config_update,
                "_args": [
                    (["path"], dict(help="IOC 项目配置文件路径")), # fmt: skip
                ],
            },
            "apply": {
                "_help": "应用配置，项目不存在时新建，已有项目仅更新配置文件",
                "_handler": IocCommands.project_config_apply,
                "_args": [
                    (["path"], dict(help="要应用的 IOC 项目配置文件路径")), # fmt: skip
                ],
            },
        },
        "source": {
            "_help": "管理 IOC 项目源文件",
            "_aliases": ["src"],
            "list": {
                "_help": "列出 IOC 项目源文件",
                "_aliases": ["ls"],
                "_handler": IocCommands.project_src_list,
                "_args": [
                    (["name"], dict(help="IOC 项目名称")), # fmt: skip
                ],
            },
            "add": {
                "_help": "为指定 IOC 项目添加源文件",
                "_handler": IocCommands.project_src_add,
                "_args": [
                    (["name"], dict(help="目标 IOC 项目名称")), # fmt: skip
                    (["--file", "-f"], dict(required=True, action="append", help="本地源文件路径, 可重复指定多个")), # fmt: skip
                ],
            },
            "delete": {
                "_help": "删除 IOC 项目源文件",
                "_aliases": ["del", "remove", "rm"],
                "_handler": IocCommands.project_src_delete,
                "_args": [
                    (["name"], dict(help="目标 IOC 项目名称")), # fmt: skip
                    (["--file", "-f"], dict(required=True, action="append", help="要删除的源文件名称, 可重复指定多个")), # fmt: skip
                ],
            },
            "history": {
                "_help": "查看经由 Git 管理的 IOC 项目源文件历史版本",
                "_handler": IocCommands.project_src_history,
                "_args": [
                    (["name"], dict(help="目标 IOC 项目名称")), # fmt: skip
                    (["--limit", "-l"], dict(type=int, help="限制显示的历史版本数量")), # fmt: skip
                ],
            },
            "diff": {
                "_help": "查看指定历史版本之间的源文件差异",
                "_handler": IocCommands.project_src_diff,
                "_args": [
                    (["name"], dict(help="目标 IOC 项目名称")), # fmt: skip
                    (["--obj-commit", "-o"], dict(help="目标提交版本 (默认为 HEAD)")), # fmt: skip
                    (["--ref-commit", "-r"], dict(help="参考提交版本 (不填则 obj 对比工作区)")), # fmt: skip
                ],
            },
            "restore": {
                "_help": "由 Git 管理的历史版本恢复 IOC 项目源文件",
                "_handler": IocCommands.project_src_restore,
                "_args": [
                    (["name"], dict(help="目标 IOC 项目名称")), # fmt: skip
                    (["--file", "-f"], dict(action="append", help="要恢复的源文件名，可重复指定。默认恢复该版本全部源文件，保留新增文件")), # fmt: skip
                    (["--commit", "-c"], dict(required=True, help="要恢复的版本")), # fmt: skip
                    (["--force", "-F"], dict(action="store_true", help="丢弃未提交改动强制恢复")), # fmt: skip
                ],
            },
        },
        "execute": {
            "_help": "执行 IOC 项目相关管理操作",
            "_aliases": ["exec"],
            "build": {
                "_help": "构建 IOC 项目运行文件",
                "_handler": IocCommands.project_exec_build,
                "_args": [
                    (["name"], dict(nargs="+", help="IOC 项目名称")), # fmt: skip
                ],
            },
            "export": {
                "_help": "导出 IOC 项目运行文件",
                "_handler": IocCommands.project_exec_export,
                "_args": [
                    (["name"], dict(nargs="+", help="IOC 项目名称")), # fmt: skip
                ],
            },
            "deploy": {
                "_help": "部署 IOC 项目, 等价于先后执行 build, export 子命令",
                "_handler": IocCommands.project_exec_deploy,
                "_args": [
                    (["name"], dict(nargs="+", help="IOC 项目名称")), # fmt: skip
                ],
            },
            "backup": {
                "_help": "备份 IOC 项目运行文件",
                "_handler": IocCommands.project_exec_backup,
                "_args": [
                    (["name"], dict(nargs="+", help="IOC 项目名称")), # fmt: skip
                ],
            },
            "restore": {
                "_help": "恢复 IOC 项目运行文件",
                "_handler": IocCommands.project_exec_restore,
                "_args": [
                    (["name"], dict(nargs="+", help="IOC 项目名称")), # fmt: skip
                ],
            },
        },
    },
}
