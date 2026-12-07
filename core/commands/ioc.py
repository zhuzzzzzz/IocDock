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
        from core.ioc import IOC
        IocCommands._batch_exec(
            args.name,
            action=lambda n: IOC.create_template(n, args.type),
            label="模板创建",
        )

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
        pass

    # --- delete/rename/list ---

    @staticmethod
    def delete_project(args):
        pass

    @staticmethod
    def rename_project(args):
        pass

    @staticmethod
    def list(args):
        from core.ioc_state import get_state_manager
        sm = get_state_manager()
        names = sm.list_iocs()
        print(" ".join(names))

    # --- config 组 ---

    @staticmethod
    def project_config_show(args):
        pass

    @staticmethod
    def project_config_update(args):
        pass

    # --- execute 组 ---

    @staticmethod
    def project_add_src(args):
        pass

    @staticmethod
    def project_delete_src(args):
        pass

    # --- apply ---

    @staticmethod
    def project_apply(args):
        pass


COMMANDS = {
    "ioc": {
        "_help": "管理 IOC 资源",
        "create": {
            "_help": "创建 IOC 模板或 IOC 项目",
            "template": {
                "_help": "创建 IOC 项目配置模板",
                "_handler": IocCommands.create_template,
                "_args": [
                    (["name"], dict(nargs="+", help="IOC 名称")),
                    (
                        ["--type", "-t"],
                        dict(
                            help="构建 IOC 的模板类型",
                            default="",
                            choices=["", "modbus", "stream_device"],
                        ),
                    ),
                    (["--force", "-f"], dict(action="store_true", help="强制覆盖创建")),
                ],
            },
            "project": {
                "_help": "创建 IOC 项目",
                "_handler": IocCommands.create_project,
                "_args": [
                    (["name"], dict(nargs="+", help="IOC 名称")),
                    (["--force", "-f"], dict(action="store_true", help="强制覆盖创建")),
                ],
            },
            "copy": {
                "_help": "复制 IOC 项目",
                "_handler": IocCommands.copy_project,
                "_args": [
                    (["src"], dict(help="源 IOC 项目名称")),
                    (["dest"], dict(help="新 IOC 项目名称")),
                    (["--force", "-f"], dict(action="store_true", help="强制覆盖创建")),
                ],
            },
        },
        "delete": {
            "_help": "删除 IOC 项目",
            "_aliases": ["del", "remove"],
            "_handler": IocCommands.delete_project,
            "_args": [
                (["name"], dict(nargs="+", help="IOC 名称")),
            ],
        },
        "rename": {
            "_help": "重命名 IOC 项目",
            "_handler": IocCommands.rename_project,
            "_args": [
                (["src"], dict(help="旧 IOC 项目名称")),
                (["dest"], dict(help="新 IOC 项目名称")),
            ],
        },
        "list": {
            "_help": "列出所有受管理的 IOC 项目",
            "_aliases": ["ls"],
            "_handler": IocCommands.list,
            "_args": [
                (["--status", "-s"], dict(help="按状态过滤", default="")),
            ],
        },
        "config": {
            "_help": "管理 IOC 项目配置",
            "show": {
                "_help": "显示 IOC 项目配置",
                "_handler": IocCommands.project_config_show,
                "_args": [
                    (["name"], dict(nargs="+", help="IOC 名称")),
                ],
            },
            "update": {
                "_help": "更新 IOC 项目配置",
                "_handler": IocCommands.project_config_update,
                "_args": [
                    (["name"], dict(nargs="+", help="IOC 名称")),
                ],
            },
        },
        "execute": {
            "_help": "执行 IOC 项目相关管理操作",
            "_aliases": ["exec"],
            "add-src": {
                "_help": "添加 IOC 项目源文件",
                "_handler": IocCommands.project_add_src,
                "_args": [
                    (["name"], dict(nargs="+", help="IOC 名称")),
                ],
            },
            "delete-src": {
                "_help": "删除 IOC 项目源文件",
                "_handler": IocCommands.project_delete_src,
                "_args": [
                    (["name"], dict(nargs="+", help="IOC 名称")),
                ],
            },
        },
        "apply": {
            "_help": "应用 IOC 项目配置文件生成可部署项目",
            "_handler": IocCommands.project_apply,
            "_args": [
                (["name"], dict(nargs="+", help="IOC 名称")),
            ],
        },
    },
}