class IocCommands:
    """所有 IOC 组命令的 handler. 收进类避免模块级函数覆盖内置类型 (如 list)."""

    @staticmethod
    def _batch_report(names, success, failed):
        """共用: 批量操作结束后的总结打印."""
        print(f"\n共 {len(names)} 个 IOC, 成功 {success} 个, 失败 {len(failed)} 个")
        if failed:
            print(f"失败的 IOC: {', '.join(failed)}")

    @staticmethod
    def _batch_exec(args_names, action, label, **kwargs):
        """共用: 对 args.name 里的每个名字执行 action, 收集成功/失败.

        action: callable(name, **kwargs) -> 无异常 = 成功
        label: 打印时的操作名 (如 "模板创建", "项目创建")
        """
        success = 0
        failed = []
        for name in args_names:
            try:
                action(name, **kwargs)
                print(f"IOC {name} {label}成功")
                success += 1
            except Exception as e:
                print(f"IOC {name} {label}失败: {e}")
                failed.append(name)
        IocCommands._batch_report(args_names, success, failed)

    # --- create 组 ---

    @staticmethod
    def create_template(args):
        import os
        from core.ioc_config import IocConfig
        from core.ioc import check_ioc_name

        for n in args.name:
            check_ioc_name(n)
            path = os.path.join(os.getcwd(), f"{n}.yaml")
            try:
                IocConfig.create_template(path, args.type, name=n)
                print(f"生成文件: {path}")
            except FileExistsError:
                if args.force:
                    os.remove(path)
                    IocConfig.create_template(path, args.type, name=n)
                    print(f"覆盖文件: {path}")
                else:
                    print(f"跳过(文件已存在): {path}")

    @staticmethod
    def create_project(args):
        from core.ioc import IOC

        IocCommands._batch_exec(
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
        except Exception as e:
            print(f"复制失败: {e}")
            raise

    @staticmethod
    def delete_project(args):
        from core.ioc import IOC

        IocCommands._batch_exec(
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
        except Exception as e:
            print(f"重命名失败: {e}")
            raise

    @staticmethod
    def list(args):
        from core.ioc import IOC

        names = IOC.list_all_iocs()
        print(" ".join(names))

    @staticmethod
    def project_config_show(args):
        from core.ioc import IOC

        for name in args.name:
            print(f"\n=== {name} ===")
            try:
                IOC(name).config_show()
            except Exception as e:
                print(f"读取失败: {e}")

    @staticmethod
    def project_config_edit(args):
        from core.ioc import IOC

        try:
            IOC(args.name).config_edit()
        except Exception:
            pass  # config_edit 内部已打印校验错误

    @staticmethod
    def project_config_update(args):
        from core.ioc import IOC

        try:
            ioc_name = IOC._resolve_ioc_name_from_config(args.path)
            IOC(ioc_name).config_update(args.path)
        except Exception as e:
            print(f"更新失败: {e}")
            raise

    @staticmethod
    def project_config_apply(args):
        from core.ioc import IOC

        try:
            ioc_name = IOC._resolve_ioc_name_from_config(args.path)
            IOC(ioc_name).config_apply(args.path)
        except Exception as e:
            print(f"应用失败: {e}")
            raise

    @staticmethod
    def project_src_list(args):
        from core.ioc import IOC

        try:
            ioc = IOC(args.name)
        except Exception as e:
            print(f"打开 IOC 失败: {e}")
            raise
        files = ioc.src_list()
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
        except Exception as e:
            print(f"添加失败: {e}")
            raise

    @staticmethod
    def project_src_delete(args):
        from core.ioc import IOC

        try:
            result = IOC(args.name).src_delete(args.file)
            print(f"已从 {args.name} 删除 {len(result['success'])} 个源文件")
            for failure in result["failed"]:
                print(f"删除失败: {failure['file']}: {failure['error']}")
            return not result["failed"]
        except Exception as e:
            print(f"删除失败: {e}")
            raise

    @staticmethod
    def project_src_history(args):
        from core.ioc import IOC

        try:
            IOC(args.name).repository.show_history(limit=args.limit)
        except Exception as e:
            print(f"查看历史失败: {e}")
            raise

    @staticmethod
    def project_src_diff(args):
        import sys
        from core.ioc import IOC

        try:
            ioc = IOC(args.name)
            if args.ref_commit:
                content = ioc.repository.diff(
                    commit=args.obj_commit, ref_commit=args.ref_commit
                )
            else:
                content = ioc.repository.diff(commit=args.obj_commit)
            sys.stdout.write(content)
        except Exception as e:
            print(f"查看差异失败: {e}")
            raise

    @staticmethod
    def project_src_restore(args):
        from core.ioc import IOC

        try:
            IOC(args.name).repository.restore_file(
                args.commit, args.file, force=args.force
            )
            print(f"已从 {args.commit[:8]} 恢复 {len(args.file)} 个文件")
        except Exception as e:
            print(f"恢复失败: {e}")
            raise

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
                    (["--force", "-f"], dict(action="store_true", help="强制覆盖创建")), # fmt: skip
                ],
            },
            "copy": {
                "_help": "复制 IOC 项目",
                "_handler": IocCommands.copy_project,
                "_args": [
                    (["src"], dict(help="源 IOC 项目名称")), # fmt: skip
                    (["dest"], dict(help="新 IOC 项目名称")), # fmt: skip
                    (["--force", "-f"], dict(action="store_true", help="强制覆盖创建")), # fmt: skip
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
            "_help": "列出符合条件的 IOC 项目",
            "_aliases": ["ls"],
            "_handler": IocCommands.list,
            "_args": [
                (["--panel", "-p"], dict(action="store_true", help="以信息面板形式显示 IOC 项目")), # fmt: skip
                (["--description", "-d"], dict(action="store_true", help="仅显示 IOC 项目描述信息")), # fmt: skip
                (["--filter", "-f"], dict(action="append", help="过滤器(key=value, 可多次使用)", default=[])), # fmt: skip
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
                "_help": "应用 IOC 项目配置文件, 生成可部署项目",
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
                    (["--limit", "-l"], dict(help="限制显示的历史版本数量")), # fmt: skip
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
                    (["--file", "-f"], dict(action="append", help="要恢复的源文件名称, 可重复指定多个")), # fmt: skip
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
