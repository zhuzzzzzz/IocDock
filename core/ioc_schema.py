from enum import Enum
from typing import Annotated

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from core import settings


IocName = Annotated[
    str, Field(pattern=settings.IOC_NAME_PATTERN, max_length=settings.MAX_NAME_LENGTH)
]


class _ConfigModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class _Basic(_ConfigModel):
    name: IocName
    host: str | None
    image: str | None
    bin: str | None
    description: str | None


class _Settings(_ConfigModel):
    report_info: bool
    caputlog_json: bool


class _DbLoadItem(_ConfigModel):
    file: str
    macros: dict[str, str]


class _RawCmd(_ConfigModel):
    cmd_before_dbload: str | None
    cmd_at_dbload: str | None
    cmd_after_iocinit: str | None


class _FileCopyItem(_ConfigModel):
    src: str
    dest: str
    mode: str


class _Build(_ConfigModel):
    modules: list[str] | None
    settings: _Settings
    epics_env: dict[str, str] | None
    db_load: list[_DbLoadItem]
    raw_cmd: _RawCmd
    file_copy: list[_FileCopyItem] | None


class _ResourceValues(_ConfigModel):
    cpus: str
    memory: str


class _Resources(_ConfigModel):
    limits: _ResourceValues
    reservations: _ResourceValues


class _Placement(_ConfigModel):
    constraints: list[str]


class _Deploy(_ConfigModel):
    labels: dict[str, str] | None
    resources: _Resources | None
    placement: _Placement | None


class IocConfigSchema(_ConfigModel):
    basic: _Basic
    build: _Build
    deploy: _Deploy


class _Src(BaseModel):
    db_files: list[str]
    protocol_files: list[str]
    other_files: list[str]


class IssueLevel(str, Enum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class IssueSource(str, Enum):
    CHECK = "check"
    REPAIR = "repair"
    OPERATION = "operation"


class IssueCode(str, Enum):
    """问题或动作类型; 成功, 失败通过 IssueLevel 表达."""

    # source CHECK
    DIR_MISSING = "dir_missing"  # the record is there, the directory is gone
    STRUCTURE_INVALID = "structure_invalid"
    CONFIG_MISSING = "config_missing"
    CONFIG_UNREADABLE = "config_unreadable"
    CONFIG_INVALID = "config_invalid"
    REPO_MISSING = "repo_missing"
    REPO_UNREADABLE = "repo_unreadable"
    FILE_CHANGED = "file_changed"
    # source REPAIR
    RECORD_RESET = "record_reset"  # the directory was there, the record was lost
    CONFIG_NAME_REPAIR = "config_name_repair"
    STRUCTURE_REPAIR = "structure_repair"
    # source OPERATION
    CREATE = "create"
    BUILD = "build"
    EXPORT = "export"
    COPY = "copy"
    RENAME = "rename"
    DELETE = "delete"
    CONFIG_UPDATE = "config_update"
    SRC_ADD = "src_add"
    SRC_DELETE = "src_delete"
    RESTORE = "restore"


# the codes of the other two sources; every code that is not one of them is a CHECK code
REPAIR_CODES = (
    IssueCode.RECORD_RESET,
    IssueCode.CONFIG_NAME_REPAIR,
    IssueCode.STRUCTURE_REPAIR,
)
OPERATION_CODES = (
    IssueCode.CREATE,
    IssueCode.BUILD,
    IssueCode.EXPORT,
    IssueCode.COPY,
    IssueCode.RENAME,
    IssueCode.DELETE,
    IssueCode.CONFIG_UPDATE,
    IssueCode.SRC_ADD,
    IssueCode.SRC_DELETE,
    IssueCode.RESTORE,
)


class IssueEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: IssueSource
    level: IssueLevel
    code: IssueCode
    message: str
    prompt: str = ""
    time: AwareDatetime

    @model_validator(mode="after")
    def _code_belongs_to_source(self):
        if self.code in OPERATION_CODES:
            expected = IssueSource.OPERATION
        elif self.code in REPAIR_CODES:
            expected = IssueSource.REPAIR
        else:
            expected = IssueSource.CHECK
        if self.source is not expected:
            raise ValueError(
                f"code {self.code.value!r} does not belong to source {self.source.value!r}"
            )
        return self


_LEVEL_RANK = {IssueLevel.ERROR: 0, IssueLevel.WARNING: 1, IssueLevel.INFO: 2}


def sort_by_priority(issues):
    """A new list of the issues, the ones that matter most first: by level (error,
    warning, info), and of one level the newest first. Issues that are still equal
    stay in the order they were in."""
    newest_first = sorted(issues, key=lambda i: i.time, reverse=True)
    return sorted(newest_first, key=lambda i: _LEVEL_RANK[i.level])


class IocStatus(str, Enum):
    UNKNOWN = "unknown"
    NORMAL = "normal"
    WARNING = "warning"
    ERROR = "error"


class IocStateSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int = Field(gt=0)
    name: IocName
    created_at: AwareDatetime | None = None
    status: IocStatus = IocStatus.UNKNOWN
    status_message: str = "尚未检查"
    checked_at: AwareDatetime | None = None
    built_commit_id: str | None = None
    built_at: AwareDatetime | None = None
    exported_commit_id: str | None = None
    exported_at: AwareDatetime | None = None
    issues: list[IssueEntry] = Field(default_factory=list)

    @model_validator(mode="after")
    def _version_and_time_are_paired(self):
        for prefix in ("built", "exported"):
            commit = getattr(self, f"{prefix}_commit_id")
            time = getattr(self, f"{prefix}_at")
            if (commit is None) != (time is None):
                raise ValueError(f"{prefix}_commit_id and {prefix}_at must be paired")
            if commit is not None and not commit.strip():
                raise ValueError(f"{prefix}_commit_id cannot be empty")
        return self


def _construct_basic(name, description=""):
    return _Basic(
        name=name,
        host="swarm",
        image="registry.iasf/ioc-exec:1.1.0",
        bin="ST-IOC",
        description=description,
    )


def _construct_build(name, template_type):
    template_type = template_type.strip().lower()
    if template_type == "ramper":
        return _Build(
            modules=["autosave", "caputlog", "status-ioc", "status-os"],
            db_load=[_DbLoadItem(file="ramper.db", macros={"name": name})],
            raw_cmd=_RawCmd(
                cmd_before_dbload="",
                cmd_at_dbload="",
                cmd_after_iocinit="",
            ),
            file_copy=[],
            epics_env={},
            settings=_Settings(
                report_info=True,
                caputlog_json=False,
            ),
        )
    elif template_type == "stream":
        return _Build(
            modules=[],
            db_load=[],
            raw_cmd=_RawCmd(
                cmd_before_dbload="",
                cmd_at_dbload="",
                cmd_after_iocinit="",
            ),
            file_copy=[],
            epics_env={},
            settings=_Settings(
                report_info=True,
                caputlog_json=False,
            ),
        )
    elif template_type == "modbus":
        return _Build(
            modules=[],
            db_load=[],
            raw_cmd=_RawCmd(
                cmd_before_dbload="",
                cmd_at_dbload="",
                cmd_after_iocinit="",
            ),
            file_copy=[],
            epics_env={},
            settings=_Settings(
                report_info=True,
                caputlog_json=False,
            ),
        )
    else:
        return _Build(
            modules=[],
            db_load=[],
            raw_cmd=_RawCmd(
                cmd_before_dbload="",
                cmd_at_dbload="",
                cmd_after_iocinit="",
            ),
            file_copy=[],
            epics_env={},
            settings=_Settings(
                report_info=True,
                caputlog_json=False,
            ),
        )


def _construct_deploy(labels={}):
    return _Deploy(
        labels=labels,
        resources=_Resources(
            limits=_ResourceValues(cpus="1", memory="1G"),
            reservations=_ResourceValues(cpus="", memory=""),
        ),
        placement=_Placement(constraints=["node.role==worker"]),
    )


def new_config(name, template_type=None):
    if not isinstance(template_type, str):
        template_type = ""
    else:
        template_type = template_type.strip().lower()
    if template_type == "ramper":
        return IocConfigSchema(
            basic=_construct_basic(name=name, description="An example IOC that implements a ramp generator."), # fmt: skip
            build=_construct_build(name=name, template_type="ramper"),
            deploy=_construct_deploy(),
        )
    if template_type == "modbus":
        return IocConfigSchema(
            basic=_construct_basic(name=name, description="An example IOC for modbus device."),
            build=_construct_build(name=name, template_type="modbus"),
            deploy=_construct_deploy(),
        )
    elif template_type == "stream":
        return IocConfigSchema(
            basic=_construct_basic(name=name, description="An example IOC for stream device."),
            build=_construct_build(name=name, template_type="stream"),
            deploy=_construct_deploy(),
        )
    else:
        return IocConfigSchema(
            basic=_construct_basic(name=name),
            build=_construct_build(name=name, template_type=template_type),
            deploy=_construct_deploy(),
        )


def new_state(name, ioc_id, created_at=None):
    return IocStateSchema(id=ioc_id, name=name, created_at=created_at)
