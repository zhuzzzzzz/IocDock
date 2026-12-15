# IOC 数据库与数据结构设计

> 设计记录：已写回对话中确认的 `ioc`、`issue` 字段及相关管理规则。SQL 和 Python 模型等实现细节仍为提案，尚未修改代码或数据库。

## 1. `ioc` 表的职责

每行表示一个受管理的 IOC，保存项目身份、当前健康摘要，以及最近一次成功构建和导出的版本。

具体自检问题、修复事件和人为操作历史保存在 `issue` 表。配置和源文件保存在项目目录，实际运行状态由其他模块管理。

## 2. 字段定义

| 字段 | SQLite 类型 | 初始值 | 含义 | 确认状态 |
| --- | --- | --- | --- | --- |
| `id` | INTEGER，主键 | 自动生成 | 数据库内部项目 ID，重命名时保持不变 | 已确认 |
| `name` | TEXT，非空且唯一 | 项目名称 | 与目录名称一致，唯一性忽略大小写 | 已确认 |
| `health` | TEXT，非空 | `unknown` | 当前项目健康摘要：`unknown / normal / warning / error` | 已确认 |
| `checked_at` | TEXT，可空 | NULL | 最近一次自检完成时间 | 已确认 |
| `built_commit_id` | TEXT，可空 | NULL | 最近一次成功构建对应的 Git 提交 ID | 已确认 |
| `built_at` | TEXT，可空 | NULL | 最近一次成功构建时间 | 已确认 |
| `exported_commit_id` | TEXT，可空 | NULL | 最近一次成功导出对应的 Git 提交 ID | 已确认 |
| `exported_at` | TEXT，可空 | NULL | 最近一次成功导出时间 | 已确认 |

`ioc` 表的八个字段及时间类型、格式均已确认；SQL 和 Python 模型的具体实现后续确定。

### 项目身份

- 业务接口仍可以按名称定位项目，数据库内部通过 `id` 关联消息。
- 消息通过 `ioc_id` 关联项目。
- 重命名更新名称，保留 ID 和关联消息。
- 数据库登记丢失后重建登记，不推断已经丢失的历史；无法确认的版本字段保持空值。

### 关联、重命名与删除（已确认）

- `issue.ioc_id` 必须关联有效的 `ioc.id`。
- IOC 重命名时更新 `name`，保留 `id`、构建和导出记录、全部消息关联。
- 删除数据库中的 IOC 登记时，级联删除该项目的全部自检、修复和人为操作消息。
- 删除后不保留该项目的操作历史，不影响其他 IOC 的登记和消息。

### 健康摘要（已确认）

`health` 只表示当前项目健康情况，不表示构建、导出阶段。

| 情况 | `health` |
| --- | --- |
| 新登记、尚无自检或构建校验结果 | `unknown` |
| 本轮自检存在 ERROR 消息 | `error` |
| 本轮自检没有 ERROR，但存在 WARNING | `warning` |
| 本轮自检只有 INFO，或没有问题 | `normal` |
| 构建成功，清除自检和修复消息 | `normal` |
| 构建失败 | 保持原值，另行记录失败操作 |

- 自检根据本轮完整结果生成健康摘要，然后执行消息数量限制。
- 修复记录和历史操作消息不参与健康状态计算。
- 自动修复后，由后续自检或成功构建重新确认健康状态。

### 自检时间（已确认）

- `checked_at` 保存最近一次自检完成的时间。
- 初始为 NULL，表示尚未完成自检。
- 每次自检完成后更新，包括没有发现问题的情况。
- 构建、导出和自动修复不更新该字段。
- 可用于区分最近检查正常与长期未检查的情况。

### 统一时间定义（已确认）

- SQLite 时间字段使用 TEXT，保存带时区的 ISO 8601 格式，例如 `2026-12-15T10:30:00+08:00`。
- Python 时间字段使用带时区的 `datetime`，包括项目时间字段和消息的 `time`。
- `checked_at、built_at、exported_at` 没有对应记录时为 SQL NULL，Python 中为 `None`。
- 每条消息的 `time` 必须有值。

### 构建与导出版本（已确认）

- 四个字段初始均为 NULL，成功后更新；失败时保留上一次成功的提交 ID 和时间。
- 构建成功但无文件变更时，提交 ID 不变，构建时间更新，并追加操作记录。
- 导出版本可以落后于最新构建版本，这是正常情况。
- 导出记录引用实际导出的构建版本。
- 当前未提交改动由巡检比较文件内容发现。

## 3. `issue` 表与消息模型（已确认）

| 字段 | SQLite 类型 | 含义 |
| --- | --- | --- |
| `id` | INTEGER，自增主键 | 消息记录的独立 ID |
| `ioc_id` | INTEGER，外键 | 关联 `ioc.id`，替代原 `ioc_name` |
| `source` | TEXT | 消息类别：CHECK、REPAIR、OPERATION |
| `level` | TEXT | INFO、WARNING、ERROR |
| `code` | TEXT | 问题、修复或操作类型 |
| `target` | TEXT | 涉及的文件或配置项，项目整体可为空 |
| `message` | TEXT | 消息说明 |
| `prompt` | TEXT | 处理建议，可为空 |
| `time` | TEXT | 本轮自检时间，或修复、操作发生时间 |

- 三类消息共用一张 `issue` 表，通过 `source` 分开管理，各自执行覆盖、追加、清除和限额规则。
- 不设置去重唯一约束，允许重复记录。
- Python 继续使用现有 `IssueEntry`；`id、ioc_id` 作为数据库管理字段。
- 等级命名已确认：Python 枚举为 `INFO / WARNING / ERROR`，数据库存储值为 `info / warning / error`。
- 消息中的空 `target、prompt` 沿用现有模型的空字符串表示。
- 修复消息记录修复动作及成功、失败结果。修复失败也追加 REPAIR 消息，可以使用 WARNING 或 ERROR；对应自检问题继续保留。
- 修复失败时 WARNING 与 ERROR 的具体判定标准后续确定。

### 消息数量限制（已确认）

每个 IOC 的三类消息分别使用 `MAX_CHECK_ISSUES、MAX_REPAIR_ISSUES、MAX_OPERATION_ISSUES` 控制上限，默认各 100 条。

| 类别 | 超过上限时的保留规则 |
| --- | --- |
| CHECK | 只保留本轮自检结果，优先保留 ERROR，其次 WARNING、INFO |
| REPAIR | 按写入顺序保留最新记录，删除最旧记录 |
| OPERATION | 按写入顺序保留最新记录，删除最旧记录 |

修复和人为操作的写入顺序以消息自增 ID 为依据。健康摘要根据本轮完整自检结果生成，不因截断而改变。

### `IssueCode` 类型（已确认）

| `source` | `code` | 含义 |
| --- | --- | --- |
| CHECK | `DIR_MISSING` | 项目目录缺失 |
| CHECK | `STRUCTURE_INVALID` | 项目内部结构缺失或异常 |
| CHECK | `CONFIG_MISSING` | 配置文件缺失 |
| CHECK | `CONFIG_UNREADABLE` | 配置文件无法读取 |
| CHECK | `CONFIG_INVALID` | 配置校验失败 |
| CHECK | `REPO_MISSING` | Git 仓库缺失 |
| CHECK | `REPO_UNREADABLE` | Git 仓库无法读取 |
| CHECK | `FILE_CHANGED` | 文件相对比较基准发生变化 |
| REPAIR | `RECORD_RESET` | 重建项目数据库登记 |
| REPAIR | `CONFIG_NAME_REPAIR` | 修复配置名称 |
| REPAIR | `STRUCTURE_REPAIR` | 修复项目结构 |
| OPERATION | `CREATE` | 创建项目 |
| OPERATION | `BUILD` | 构建项目 |
| OPERATION | `EXPORT` | 导出项目 |
| OPERATION | `COPY` | 复制项目 |
| OPERATION | `RENAME` | 重命名项目 |
| OPERATION | `DELETE` | 删除项目 |
| OPERATION | `CONFIG_UPDATE` | 更新配置 |
| OPERATION | `SRC_ADD` | 添加源文件 |
| OPERATION | `SRC_DELETE` | 删除源文件 |
| OPERATION | `RESTORE` | 从历史版本恢复 |

- 每个 `code` 固定属于一种 `source`，数据模型校验两者是否匹配。
- 同一修复或操作成功、失败使用相同 `code`，结果通过 `level` 表达。
- 修复代码使用动作名称，例如 `CONFIG_NAME_REPAIR`，可以记录修复成功或失败。
- 具体文件或配置项放在 `target`，详细原因放在 `message`。
- 沿用现有枚举命名方式，例如 `STRUCTURE_INVALID = "structure_invalid"`。

## 4. 数据库接口与更新规则

### 职责边界（已确认）

- `IOC` 决定并执行项目巡检、修复和登记等业务操作。
- `IocStateManager` 提供数据库读取、持久化、消息管理和事务能力，保存 IOC 提交的操作结果。
- 数据库读取接口只查询数据库，不触发巡检、修复或自动登记。

### 读取接口（已确认）

| 接口 | 返回内容 |
| --- | --- |
| `read_ioc(name)` | 项目概要及三类消息 |
| `read_issues(name, source)` | 指定项目、指定类别的消息 |
| `list_iocs()` | 数据库中所有已登记项目的概要 |

### 更新规则

| 事件 | 更新 `ioc` | 更新消息 |
| --- | --- | --- |
| 创建或重新登记 | 写入身份，初始化未知状态和空版本记录 | 记录创建或登记修复结果 |
| 自检完成 | 更新 `health、checked_at` | 覆盖该项目的 CHECK 消息 |
| 自动修复 | 补建缺失登记等必要数据；健康摘要由自检或成功构建确认 | 追加成功或失败的 REPAIR 消息，允许重复；失败可为 WARNING 或 ERROR |
| 构建成功并完成版本记录 | 更新 `built_commit_id、built_at`，将 `health` 设为 `normal` | 清除 CHECK、REPAIR，追加成功 OPERATION |
| 导出成功 | 更新 `exported_commit_id、exported_at` | 追加成功 OPERATION |
| 构建或导出失败 | 保留上一次成功的版本与时间及当前 `health` | 追加失败 OPERATION，保留现有问题 |
| 重命名 | 更新 `name`，保留 `id` | 原消息关联不变 |
| 删除数据库登记 | 删除该 IOC 的记录 | 级联清除该 IOC 的全部消息 |

同一次事件对项目概要和消息的数据库修改在一个事务中完成。

### 业务事件更新接口（已确认）

| 接口职责 | 组合更新内容 |
| --- | --- |
| 更新自检结果 | 覆盖 CHECK 消息，同时更新 `health、checked_at`，执行自检消息数量限制 |
| 追加修复或操作消息 | 写入 REPAIR 或 OPERATION 消息，并执行对应类别的数量限制 |
| 记录构建成功 | 更新构建版本和时间、清除 CHECK/REPAIR、将健康状态设为 `normal`、记录成功操作并执行数量限制 |
| 记录导出成功 | 更新导出版本和时间、记录成功操作并执行数量限制 |

- 数据库更新按业务事件封装，不由调用方分别修改字段和消息。
- 每组更新使用一个事务，全部成功或全部回滚，避免项目字段与消息不同步。
- 具体方法名、参数和返回类型在接口细化时确定。

## 5. SQLite 定义提案

字符串和时间直接存储为 TEXT，空值使用 SQL NULL；数据模型负责类型校验。时间格式采用已确认的带时区 ISO 8601 定义。

```sql
PRAGMA foreign_keys = ON;

CREATE TABLE ioc (
    id                  INTEGER PRIMARY KEY,
    name                TEXT NOT NULL COLLATE NOCASE UNIQUE,
    health              TEXT NOT NULL DEFAULT 'unknown'
                        CHECK (health IN ('unknown', 'normal', 'warning', 'error')),
    checked_at          TEXT,
    built_commit_id     TEXT,
    built_at            TEXT,
    exported_commit_id  TEXT,
    exported_at         TEXT,
    CHECK ((built_commit_id IS NULL) = (built_at IS NULL)),
    CHECK ((exported_commit_id IS NULL) = (exported_at IS NULL))
);

CREATE TABLE issue (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ioc_id    INTEGER NOT NULL REFERENCES ioc(id) ON DELETE CASCADE,
    source    TEXT NOT NULL CHECK (source IN ('check', 'repair', 'operation')),
    level     TEXT NOT NULL CHECK (level IN ('info', 'warning', 'error')),
    code      TEXT NOT NULL,
    target    TEXT NOT NULL DEFAULT '',
    message   TEXT NOT NULL,
    prompt    TEXT NOT NULL DEFAULT '',
    time      TEXT NOT NULL
);

CREATE INDEX issue_by_ioc_source ON issue(ioc_id, source, id);
```

外键关联和删除级联已确认，每个数据库连接均需启用 `PRAGMA foreign_keys = ON`。`(ioc_id, source, id)` 索引仍为实现提案，支持分类查询和数量限制。

## 6. Python 数据结构提案

```python
class IocHealth(str, Enum):
    UNKNOWN = "unknown"
    NORMAL = "normal"
    WARNING = "warning"
    ERROR = "error"


class IocRecord(BaseModel):
    id: int
    name: str
    health: IocHealth
    checked_at: datetime | None
    built_commit_id: str | None
    built_at: datetime | None
    exported_commit_id: str | None
    exported_at: datetime | None


class IocStateSchema(IocRecord):
    issues: list[IssueEntry] = Field(default_factory=list)
```

- `IocRecord` 对应 `ioc` 表的一行；`IocStateSchema` 是读取项目概要和消息后的组合结果。
- `IssueEntry` 沿用已有的 `source、level、code、target、message、prompt、time`。
- `IssueEntry.time` 的类型调整为带时区的 `datetime`，数据库读写时转换为已确认的时间格式。
- 三类消息通过 `source` 分别管理；修复和人为操作消息不去重。
- 自检消息中的时间表示本轮检查时间，修复和人为操作消息中的时间表示事件发生时间。
- 三类消息上限分别使用 `MAX_CHECK_ISSUES、MAX_REPAIR_ISSUES、MAX_OPERATION_ISSUES`，默认各 100 条，每个项目分别计算。
- 插入、更新时校验名称、健康枚举、时间和版本字段；内部 ID 不通过普通更新接口修改。

## 7. 与现有实现的差异

- 用稳定 ID 关联项目与消息，名称作为唯一业务标识。
- 原 `state` 改为含义明确的 `health`；原 `snapshot` 由构建、导出两个版本字段替代。
- 增加自检、成功构建和成功导出的时间。
- 数据库概要字段由原来的 JSON 编码 TEXT 改为直接存储值。
- 数据库升级与旧数据迁移在实现阶段单独处理；本轮只确定设计。
