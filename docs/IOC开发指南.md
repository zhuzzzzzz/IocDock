# IocDock

## IOC 项目的开发与部署

### 设计原则

1. **IOC 项目目录由 IocDock 统一管理。** `IOC(name)` 在初始化时校验名称并绑定路径，允许项目目录尚未创建。实例的 `name` 只读，改名通过 `rename()` 同步更新目录、登记和路径。项目写入和巡检修复都通过 IOC 接口执行。外部编辑器只修改独立副本，由 IocDock 校验后写回。
2. **项目锁负责多进程、多线程的写入互斥。** 进程运行期间仓库路径固定。多进程任务先启动工作进程，再由各进程独立加锁，避免在持锁期间 `fork` 导致子进程继承持锁记录。`IOC._project_lock()` 先用 `check_ioc_name()` 校验所有名称，再按小写名称加锁。每个线程只记录已持锁的小写项目名。复制和重命名一次传入源、目标名称，按统一顺序取锁。嵌套调用复用锁，持锁到提交或回滚及清理结束。实例写操作取得锁后核对名称，避免在等待期间改名后误用旧锁。业务方法在持锁后检查项目路径和登记状态，只读操作在读取项目文件前校验路径。
3. **`presence` 反映同名项目目录和数据库登记是否存在。** 创建、复制和配置写入在取得项目锁后、暂存前读取一次 `presence`，用于判断是否允许写入和处理登记。创建和复制默认要求目标为 `absent`。安装项目时，`_apply_staged_changes()` 拒绝符号链接和非目录条目，覆盖已有目录前先将其移到备份路径。外部程序在暂存期间绕过项目锁创建的同名目录也会被替换。
4. **不为外部绕过项目锁的修改增加额外防御逻辑。** IocDock 不保证此类操作的并发一致性，无需为此重复查询 `presence` 或维护额外的目录变更标记。
5. **保留路径安全检查、异常回滚和资源清理机制。** 强制覆盖也要校验项目名称、路径、符号链接和大小写冲突。`tempfile.TemporaryDirectory` 在数据库写事务外提供并清理暂存目录。暂存目录名为 `.ioc-<随机串>`，项目目录和配置文件的备份统一存放在仓库根目录下的 `.backup/` 中，按 `.<IOC名称>.YYYYMMDD-HHMMSS` 命名。时间取本地时间，重名时依次追加 `-2`、`-3` 等序号。安装失败时尝试撤销已执行的变更，恢复成功后重新抛出安装异常。
6. **外部修改造成的不一致由后续巡检发现和处理。** 巡检检查目录、登记、配置和 Git 状态，记录问题并按修复规则处理。目录存在但登记丢失时可补登记，普通删除后仅剩 `.git` 的目录应跳过。巡检无法保证恢复被外部操作覆盖或删除的文件。
7. **每个方法只承担自身职责，不主动执行调用方未要求的检查、修复、状态刷新或输出操作。** 创建、复制和重命名负责检查目标名称冲突。单项与批量巡检只为符合 `ioc` 分类的项目补登记，重命名要求原项目已登记。记录操作后，首次读取 `state_data` 时再加载最新状态和消息。业务方法返回数据，由 CLI 展示结果。

### 项目事务与数据库事务

`create()`、`copy()` 和 `_replace_config()` 持有项目锁，按以下顺序执行。

1. **安装目录或配置。** `_apply_staged_changes()` 对项目目录和配置文件使用相同的流程。若目标已存在，先用 `target.rename(backup_path)` 将旧内容移到备份路径，再用 `staged_path.rename(target)` 安装新内容。首次安装只执行后一次移动。成功时返回备份路径，没有备份时返回 `None`。
2. **写入数据库。** 业务方法开启独立的数据库写事务，一起提交所需的项目登记和操作记录。配置已安装时，实例的 `config` 同步指向新配置。
3. **清理备份。** 数据库提交成功后，业务方法调用 `_cleanup_backup()`，只删除本次操作产生的备份。

覆盖时，两次重命名之间的正式路径会短暂缺失。未持有项目锁的读取操作此时可能找不到项目目录或配置文件。

`_apply_staged_changes()` 在每次重命名前用 `ExitStack.callback()` 注册对应的撤销操作。安装成功后直接返回，保留已有备份。只有在备份或安装过程中发生异常（包括按下 Ctrl+C）时，才调用 `rollback.close()` 逆序执行撤销操作，此时不启动数据库写事务。

- 若新内容已就位，先将其移回暂存路径。若旧内容已移到备份路径，再将其恢复到正式路径。
- 回滚成功时，给原异常附加“项目回滚成功”备注并重新抛出，命令仍以失败退出。
- 回滚操作出错时，`IocRollbackError` 同时报告安装错误和回滚错误。若回滚期间再次按下 Ctrl+C，中断继续向上传递。此时应先核对正式路径和 `.backup/` 中的旧内容。

新目录或配置生效后，若数据库事务抛出 `Exception`，业务方法保留旧备份，抛出 `IocPartialSuccessError`，并通过 `__cause__` 保留原异常。若数据库回滚也失败，`__cause__` 为 `DatabaseRollbackError`。CLI 报告部分成功，显示数据库错误和已有备份的路径。

首次创建后缺少登记，可通过巡检补登记。强制覆盖后可能出现新目录和旧登记并存，即使 `presence` 为 `intact`，也应核对登记及备份，避免直接重试强制覆盖。

### 回滚失败与部分成功

| 异常 | 触发条件 | 定位信息 |
| --- | --- | --- |
| `IocRollbackError` | 恢复项目目录、配置文件或撤销重命名失败 | `action` 描述项目操作，`backup_path` 指向本次备份，无备份时为 `None`。 |
| `DatabaseRollbackError` | SQLite 事务或保存点回滚失败 | `db_path` 指向数据库，`savepoint` 为保存点名称，整笔事务回滚时为 `None`。 |

两类异常都保留 `original_error` 和 `rollback_error`。CLI 直接收到这两类异常时计为失败。只有 `IocRollbackError` 继承 `IocError`。重命名使用独立流程，数据库回滚失败后仍会尝试撤销目录改名。若撤销改名也失败，外层抛出 `IocRollbackError`，其 `original_error` 为 `DatabaseRollbackError`。

重试前先核对数据库登记、当前文件和备份。SQLite 回滚出错后，状态管理器会关闭原连接，继续使用该实例前需调用 `connect()`。

数据库已提交、仅清理旧备份失败时，抛出 `IocPartialSuccessError`。主操作已生效，应检查遗留备份，避免重复执行主操作。

### 应用项目配置

`ioc config apply` 校验输入配置和项目名，不触发巡检或自动修复。

| 项目目录与登记 | 应用配置时的行为 |
| --- | --- |
| 均不存在 | 创建并登记新项目，初始化 `src/` 和 Git 仓库，写入配置。 |
| 均存在 | 只写入配置。即便 `src/` 或 `.git/` 缺失，也保留现状。 |
| 仅有目录或仅有登记 | 报错并保留原状，不补登记、不重建目录。 |

`ioc config update` 只允许更新目录和登记均存在的项目。

CLI 通过 `IOC.import_config(path, apply=...)` 从输入文件的 `basic.name` 选择项目。名称和写入原文来自同一次读取与校验。已持有项目实例时可直接调用 `config_update()` 或 `config_apply()`，输入配置的名称必须匹配该实例。

`ioc create template` 默认跳过已有文件。指定 `--force` 时，先将新模板写入同一目录的临时文件，成功后再原子替换旧文件。

### 列出本地仓库条目

`IOC.list_repository()` 默认列出本地仓库的全部顶层条目，按名称排序返回 `{名称: (ScanFlag, 中文说明)}`。仓库目录不存在时返回空字典，不创建目录。调用方用标识符筛选，说明文本用于展示。

| 标识符 | 判断依据 |
| --- | --- |
| `ScanFlag.IOC`（`ioc`） | 名称合法，同时含有 `src/` 和 `.git/` 的目录视为结构正常。缺少其中一项或两项，但仍有 `src/`、`.git/` 或普通文件 `ioc-config.yaml` 的，也归入此类，说明中列出缺失项。仅剩 `.git/` 的情况单独归类。 |
| `ScanFlag.DELETED`（`deleted`） | 名称合法，目录中仅剩 `.git/`，符合普通删除后的目录结构。 |
| `ScanFlag.OTHER`（`other`） | 空目录、无项目结构的目录、名称非法的目录、内部目录、普通文件、符号链接、特殊文件和无法访问的条目。说明中给出具体原因。 |

分类不跟随符号链接，不读取配置内容，不执行 Git 命令，也不查询数据库。结构正常只表示两个必要目录都存在。项目登记与目录的对应关系由 `presence` 表示，配置和 Git 状态由巡检检查。

```python
from core.ioc import IOC, ScanFlag

entries = IOC.list_repository()                          # 全部仓库条目
names = list(IOC.list_repository("ioc"))                 # 仅取 IOC 项目名
projects = IOC.list_repository(ScanFlag.IOC, "deleted")  # 多个标识取并集
others = IOC.list_repository("other")                    # 查看其他条目及原因
remaining = IOC.list_repository(exclude="deleted")       # 排除已删除的项目

for name, (flag, message) in entries.items():
    print(name, flag.value, message)
```

每个条目只属于一类，不同分类的交集为空。`exclude` 可传单个标识或多个标识，排除条件最后生效。

`ioc list` 只列出 `ioc` 类别，包括未登记和结构不完整的项目。状态筛选和面板只按本地项目名读取登记信息。批量巡检还会检查数据库中目录已丢失的项目，只为符合 `ioc` 分类的本地项目补登记。检查大小写冲突时，所有本地条目和登记记录都占用名称。

### 详细工作流程参考

当需要创建 IOC 项目并希望其正确运行在容器中时, 按如下顺序进行操作:

1. 新建 IOC 项目, 将所需的所有源文件添加至新建项目的 "src/" 目录.
2. 编辑 IOC 项目的配置文件设置参数. 如确定 IOC 项目将运行在哪个主机, 将使用的镜像及镜像内的可执行 IOC; 设置 DB 部分 load
   字段,
   确定 IOC 项目的 db 文件加载项; 确定 IOC 项目的其他配置等等.
3. 如要使用 ASYN, STREAM 或其他 EPICS 硬件通信模块来开发 IOC 时, 首先确保已选择容器镜像中的可执行 IOC 支持相关模块,
   然后在配置文件中添加 "RAW" 部分进行相关模块的 st.cmd 启动加载项配置
   *(需要添加并编辑 "RAW" 模板. ASYN, STREAM可直接添加已有的基于 "ASYN" 或 "STREAM" 配置的 "RAW" 模板)*
4. 配置完成 IOC 项目后, 执行管理工具提供的命令生成 IOC 项目启动文件.
5. 生成项目启动文件后, 需要执行导出命令, 将 IOC 项目的启动文件导出至 mount 目录.
6. 导出后, 需在 mount 目录为其生成容器部署文件
7. 生成容器部署文件后, IOC 的状态将更新为 Available, 即表示其已经可由系统管理执行部署

### IOC配置文件说明

可选配置将在下方用```*```号标注, 未标注则均为必须设置项, 需要进行配置才能使IOC项目正常运行.

部分配置项支持多行设置, 即每行可看作一个单独的设置项设置多个同类项.
可在使用```IocManager create```或```IocManager set``` 命令指定属性时使用分号```;```间隔来代表多行设置,
使用编辑器修改配置副本时，可通过换行及缩进的方式进行多行配置。

#### 通用配置

下方列出了每个IOC项目显示的属性项, 参考其中各项说明说明进行配置.

<pre>

-----------------------------------------------------------------------------------------------------------------------

# 此部分由单独文件存储, 独立于IOC配置文件, 无需配置, 由系统维护

[STATE]       -------------------------- 用以存储IOC的状态信息的部分
state: normal       -------------------- IOC项目状态
state_info:       ---------------------- IOC项目状态的详细信息
status: exported       ----------------- 仓库中IOC项目的阶段性状态
snapshot: tracked       ---------------- IOC项目的快照状态
is_exported: true       ---------------- IOC项目是否已导出至运行目录

-----------------------------------------------------------------------------------------------------------------------

# IOC配置文件内容, 部分项由系统维护, 按需配置

[IOC]       ---------------------------- IOC通用配置信息
name:       ---------------------------- IOC项目名称(无需配置, 请使用rename子命令进行IOC项目更名)
host:       ---------------------------- IOC项目的编排模式. 当前仅支持设置为swarm
image:       --------------------------- IOC项目将使用哪个镜像运行
bin:       ----------------------------- IOC将使用镜像中的哪个可执行IOC运行
module*:       ------------------------- IOC将自动安装的模块. 目前支持四个模块: autosave, caputlog, status-ioc, status-os
description*:       -------------------- IOC的描述信息

[SRC]       ---------------------------- IOC项目源文件信息(无需设置, 此部分所有属性由系统维护自动更新)
db_file:       ------------------------- 当前存在的db文件列表. 使用"--add-src-file"命令后将自动更新此列表
protocol_file:       ------------------- 当前存在的协议文件列表.  
others_file:       --------------------- 当前存在的其他以.im为后缀文件的列表.  

[DB]       ----------------------------- IOC加载项信息
load:       ---------------------------- 设置带宏替换的db文件加载项. 格式: "*.db, A=abc, B=def"
            ---------------------------- 设置不使用宏替换的db文件加载项. 格式: "*.db"
            ---------------------------- 分行设置多个db文件加载项.

[SETTING]       ------------------------ IOC附加配置信息
report_info:       --------------------- 设置IOC启动时是否报告当前IOC的PV信息等. "true" 或 "false"
caputlog_json:       ------------------- 设置caPutLog是否使用JSON格式. "true"(使用json格式) 或 "false"(使用文本格式)
epics_env*:       ---------------------- 设置EPICS环境变量. 格式: "xxx"="xxx"
                  ---------------------- 分行设置多个EPICS环境变量.

[DEPLOY]       ------------------------- IOC容器部署配置信息
labels*:       ------------------------- 为IOC容器服务打上标签. 格式: "key=value"
               ------------------------- 分行设置多个标签
cpu-limit*:       ---------------------- 设置IOC的CPU占用上限. 示例: 0.8(代表0.8个CPU核心)
memory-limit*:       ------------------- 设置IOC的内存占用上限. 示例: 1G
cpu-reserve*:       -------------------- 设置IOC的CPU占用下限
memory-reserve*:       ----------------- 设置IOC的内存占用下限
constraints*:       -------------------- 设置IOC的部署约束条件. 尚未开发.

-----------------------------------------------------------------------------------------------------------------------

</pre>

```name[IOC]```: IOC名称, 决定IOC被分配的运行容器名称.
可以使用小写或下划线、数字(参考下方host字段). 应尽量避免与host字段相同. *要符合docker命名规范.*

```image[IOC]```: 镜像名称, 指当前将使用的镜像, 不同的镜像版本可能支持不同的EPICS插件, 需要从镜像仓库中选择一个适合的镜像版本.

```bin[IOC]```: 镜像中可执行的IOC名称, 镜像中可能安装有不同IOC, 不同的IOC可能安装有不同的插件, 因此需要从镜像中正确选择一个可执行IOC.

#### RAW模板配置

以下配置均为模板, 实际使用中根据需求调整设置. 对部分可以有重复多项的设置可以按前述, 用分号或换行缩进的方式进行设置.

##### 开放的 RAW 配置模板, 主要执行两点操作

1. IOC启动文件原始命令设置接口, 支持st.cmd文件命令的自定义设置
2. 系统文件的复制操作接口, 用于执行生成启动文件时的复制操作

*在执行IOC项目运行文件的生成时, 会将此处设置的原始命令直接添加至st.cmd脚本, 将文件从本地计算机的某位置复制到IOC项目的运行文件夹中.
例如在使用ASYN时会将"asynRecord.db"从工具的模板仓库复制至IOC项目目录; 使用STREAM时会将协议文件复制至IOC项目目录等.
使用其他未提供配置模板的EPICS插件时, 若需要添加相关IOC启动命令或进行文件复制处理时, 设置此字段.*

<pre>
[RAW]
cmd_before_dbload:       # 在加载db文件前的操作
cmd_at_dbload:       # 在加载db文件时的操作
cmd_after_iocinit:       # 在ioc初始化之后的操作
file_copy:       # 文件复制操作, 将某个文件复制到某个目录. 格式: "src_dir/file:dest_dir/file[:rwx]".
                 # 仅支持从仓库templates/或项目src/目录复制到项目project/目录下的文件复制操作.
</pre>

##### 基于 ASYN 的 RAW 配置模板, 设置项将作为文本直接添加至IOC启动脚本文件中

<pre>
[RAW]
cmd_before_dbload:
        drvAsynIPPortConfigure("L0", "192.168.0.23:4001", 0, 0, 0)
        drvAsynSerialPortConfigure("L0", "/dev/tty.PL2303-000013FA", 0, 0, 0)
        asynSetOption("L0", -1, "baud", "9600")
        asynSetOption("L0", -1, "bits", "8")
        asynSetOption("L0", -1, "parity", "none")
        asynSetOption("L0", -1, "stop", "1")
        asynSetOption("L0", -1, "clocal", "Y")
        asynSetOption("L0", -1, "crtscts", "Y")
cmd_at_dbload: dbLoadRecords("db/asynRecord.db", "P=xxx, R=:asyn, PORT=xxx, ADDR=xxx, IMAX=xxx, OMAX=xxx")
cmd_after_iocinit:
file_copy: templates/db/asynRecord.db:src/asynRecord.db:wr
</pre>

##### 基于 StreamDevice 的 RAW 配置模板, 设置项将作为文本直接添加至IOC启动脚本文件中. 多个协议文件以逗号分隔

<pre>
[RAW]
cmd_before_dbload:
        epicsEnvSet("STREAM_PROTOCOL_PATH", /opt/EPICS/RUN/b/startup)
        drvAsynIPPortConfigure("L0", "192.168.0.23:4001", 0, 0, 0)
        drvAsynSerialPortConfigure("L0", "/dev/tty.PL2303-000013FA", 0, 0, 0)
        asynSetOption("L0", -1, "baud", "9600")
        asynSetOption("L0", -1, "bits", "8")
        asynSetOption("L0", -1, "parity", "none")
        asynSetOption("L0", -1, "stop", "1")
        asynSetOption("L0", -1, "clocal", "Y")
        asynSetOption("L0", -1, "crtscts", "Y")
cmd_at_dbload:
cmd_after_iocinit:
file_copy: src/protocol_file.proto:startup/protocol_file.proto:r
</pre>
