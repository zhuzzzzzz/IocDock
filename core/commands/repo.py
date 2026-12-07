"""版本仓库 (git 历史) 相关的命令."""

def _ioc_dir(name):
    import os
    from core import settings
    return os.path.join(settings.IOC_BASE_DIR, name)

def status(args):
    from core.versioned_directory import VersionedDirectory
    vd = VersionedDirectory(_ioc_dir(args.name))
    report = vd.check()
    print(f"状态: {report['state'].value}")
    if report["error"]:
        print(f"错误: {report['error']}")
    if any(report["changes"].values()):
        vd.show_status()

def history(args):
    from core.versioned_directory import VersionedDirectory
    vd = VersionedDirectory(_ioc_dir(args.name))
    vd.show_history(limit=args.limit)

def commit(args):
    from core.versioned_directory import VersionedDirectory
    vd = VersionedDirectory(_ioc_dir(args.name))
    cid = vd.commit(args.message)
    print(f"已提交: {cid[:8]}")

def restore(args):
    from core.versioned_directory import VersionedDirectory
    vd = VersionedDirectory(_ioc_dir(args.name))
    new_id = vd.restore(args.commit, force=args.force)
    print(f"已恢复, 新提交: {new_id[:8]}")

def repair(args):
    from core.versioned_directory import VersionedDirectory
    vd = VersionedDirectory(_ioc_dir(args.name))
    result = vd.repair()
    if result["restarted"]:
        print(f"仓库已重建, 旧 .git 移到: {result['moved_to']}")
    else:
        print("仓库指针已修复, 历史保留")
    print(f"当前最新提交: {result['commit'][:8]}")

COMMANDS = {
    "repo": {
        "_help": "管理 IOC 的版本仓库",

        "status": {
            "_help": "查看 IOC 的版本状态",
            "_handler": status,
            "_args": [
                (["name"], dict(help="IOC 名称")),
            ],
        },
        "history": {
            "_help": "查看版本提交历史",
            "_handler": history,
            "_args": [
                (["name"],            dict(help="IOC 名称")),
                (["--limit", "-n"],   dict(type=int, default=20, help="显示最近 N 条")),
            ],
        },
        "commit": {
            "_help": "提交当前变更",
            "_handler": commit,
            "_args": [
                (["name"],              dict(help="IOC 名称")),
                (["-m", "--message"],  dict(help="提交信息", required=True)),
            ],
        },
        "restore": {
            "_help": "恢复到某个历史提交",
            "_handler": restore,
            "_args": [
                (["name"],          dict(help="IOC 名称")),
                (["commit"],        dict(help="目标提交 ID")),
                (["--force", "-f"], dict(action="store_true", help="丢弃未提交改动")),
            ],
        },
        "repair": {
            "_help": "尝试修复损坏的仓库",
            "_handler": repair,
            "_args": [
                (["name"], dict(help="IOC 名称")),
            ],
        },
    },
}