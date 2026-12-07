def create_template(args):
    from core.ioc import IOC

    success = 0
    failed = []
    for name in args.name:
        try:
            IOC.create_template(name, args.type)
            print(f"IOC {name} 模板创建成功")
            success += 1
        except Exception as e:
            print(f"IOC {name} 模板创建失败: {e}")
            failed.append(name)

    print(f"\n共 {len(args.name)} 个 IOC, 成功 {success} 个, 失败 {len(failed)} 个")
    if failed:
        print(f"失败的 IOC: {', '.join(failed)}")


def create_project(args):
    from core.ioc import IOC

    success = 0
    failed = []
    for name in args.name:
        try:
            IOC.create(name, force=args.force)
            print(f"IOC {name} 项目创建成功")
            success += 1
        except Exception as e:
            print(f"IOC {name} 项目创建失败: {e}")
            failed.append(name)

    print(f"\n共 {len(args.name)} 个 IOC, 成功 {success} 个, 失败 {len(failed)} 个")
    if failed:
        print(f"失败的 IOC: {', '.join(failed)}")


def list(args):
    from core.ioc_state import get_state_manager

    sm = get_state_manager()
    names = sm.list_iocs()
    if not names:
        print("(空)")
    else:
        for name in names:
            print(name)


COMMANDS = {
    "ioc": {
        "_help": "管理 IOC 实例",
        "create": {
            "_help": "创建 IOC 模板或新的 IOC 实例",
            "template": {
                "_help": "从模板创建 IOC",
                "_handler": create_template,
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
                "_help": "从现有项目创建 IOC",
                "_handler": create_project,
                "_args": [
                    (["name"], dict(nargs="+", help="IOC 名称")),
                    (["--force", "-f"], dict(action="store_true", help="强制覆盖创建")),
                ],
            },
        },
        "list": {
            "_help": "列出所有已登记的 IOC",
            "_handler": list,
            "_args": [
                (["--status", "-s"], dict(help="按状态过滤", default="")),
            ],
        },
    },
}