import os
import sys
from io import StringIO

from pydantic import ValidationError

from core.ioc_schema import (
    IocConfigSchema,
    IssueCode,
    IssueEntry,
    IssueLevel,
    IssueSource,
    new_config,
)
from core.utils import atomic_write, get_now_str, get_yaml_tool


class IocConfig:

    def __init__(self, path):
        self._yaml = get_yaml_tool()
        self.path = path
        self.data = None
        self.issues = []
        self._expected_name = None
        self._strict_name = False

    def _add_issue(self, code, message, level=IssueLevel.ERROR):
        self.issues.append(
            IssueEntry(
                source=IssueSource.CHECK,
                level=level,
                code=code,
                message=message,
                time=get_now_str(),
            )
        )

    @property
    def is_missing(self) -> bool:
        return any(issue.code == IssueCode.CONFIG_MISSING for issue in self.issues)

    @property
    def has_errors(self) -> bool:
        return any(issue.level == IssueLevel.ERROR for issue in self.issues)

    @property
    def has_warnings(self) -> bool:
        return any(issue.level == IssueLevel.WARNING for issue in self.issues)

    @property
    def is_valid(self) -> bool:
        """最近一次校验的结果。修改内存数据后可调用 validate() 刷新。"""
        return self.data is not None and not self.has_errors

    def file_exists(self):
        return os.path.isfile(self.path)

    @staticmethod
    def create_template(path, type, name):
        if os.path.isfile(path):
            raise FileExistsError(path)
        buf = StringIO()
        get_yaml_tool().dump(new_config(name, type=type).model_dump(), buf)
        atomic_write(path, buf.getvalue())

    def load(self, *, expected_name: str | None = None, strict_name: bool = False):
        """仅在指定项目名时检查名称是否一致。巡检时告警，写入前用 strict_name 拒绝不一致。"""
        self.data = None
        self.issues = []
        self._expected_name = expected_name
        self._strict_name = strict_name
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = self._yaml.load(f)
        except FileNotFoundError:
            self._add_issue(
                IssueCode.CONFIG_MISSING,
                f"config file not found: {self.path}",
                IssueLevel.INFO,
            )
            return
        except Exception as e:
            self._add_issue(IssueCode.CONFIG_UNREADABLE, f"{self.path}: {e}")
            return
        if data is None:
            self._add_issue(IssueCode.CONFIG_UNREADABLE, f"{self.path}: config file is empty")
            return
        self._validate(data, expected_name, strict_name)

    def validate(self, *, expected_name=None, strict_name=None) -> bool:
        """重新校验内存配置，默认沿用 load() 的名称检查规则。失败时保留数据以便修正。"""
        if self.data is None:
            return False
        self.issues = []
        self._validate(
            self.data,
            self._expected_name if expected_name is None else expected_name,
            self._strict_name if strict_name is None else strict_name,
        )
        return self.is_valid

    def _validate(self, data, expected_name, strict_name):
        try:
            self.data = IocConfigSchema.model_validate(data)
        except ValidationError as e:
            for err in e.errors():
                field = ".".join(str(p) for p in err["loc"])
                self._add_issue(
                    IssueCode.CONFIG_INVALID, f"{field or '<root>'}: {err['msg']}"
                )
            return
        name = self.data.basic.name
        if expected_name is not None and name != expected_name:
            self._add_issue(
                IssueCode.CONFIG_INVALID,
                f"basic.name: {name!r} does not match project name {expected_name!r}",
                IssueLevel.ERROR if strict_name else IssueLevel.WARNING,
            )

    def to_string(self):
        if self.data is None:
            raise RuntimeError("config is not loaded")
        buf = StringIO()
        self._yaml.dump(self.data.model_dump(), buf)
        return buf.getvalue()

    def show(self):
        sys.stdout.write(self.to_string())

    def save(self, path=None, *, expected_name=None):
        """保存前完整校验，另存到其他项目时显式传入目标项目名。"""
        if self.data is None:
            raise RuntimeError("config is not loaded")
        if not self.validate(expected_name=expected_name, strict_name=True):
            raise ValueError("\n".join(issue.message for issue in self.issues))
        atomic_write(self.path if path is None else path, self.to_string())
