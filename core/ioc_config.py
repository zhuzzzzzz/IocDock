import os
from io import StringIO
from pathlib import Path

from pydantic import ValidationError
from ruamel.yaml.error import YAMLError

from core.exceptions import IocConfigError
from core.ioc_schema import (
    IocConfigSchema,
    IssueCode,
    IssueEntry,
    IssueLevel,
    IssueSource,
    new_config,
)
from core.utils import atomic_write, get_now_str, get_yaml_tool, yaml_to_string


class IocConfig:
    """管理单个 IOC YAML 文件, 支持加载, 校验和局部更新."""

    def __init__(self, path):
        self.path = path
        self._data = None
        self.issues = []

    @property
    def data(self) -> IocConfigSchema | None:
        """返回已加载的配置, 调用方应将其视为只读.

        冻结模型仍允许原地修改内部列表和字典, 这会绕过校验且不会写回文件.
        需要修改时, 先用 model_dump() 取出独立数据, 再通过 update_fields() 写回.
        """
        return self._data

    def _add_issue(self, code, message, *, source: IssueSource):
        self.issues.append(
            IssueEntry(
                source=source,
                level=IssueLevel.ERROR,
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
        """配置已加载且没有检查错误. 操作失败不影响配置本身的有效性."""
        return self.data is not None and not any(
            issue.source == IssueSource.CHECK and issue.level == IssueLevel.ERROR
            for issue in self.issues
        )

    @staticmethod
    def create_template(path, template_type, name, *, force=False):
        """原子写入 YAML 模板，返回是否覆盖了原文件。默认拒绝覆盖。"""
        exists = os.path.lexists(path)
        if exists and not force:
            raise FileExistsError(path)
        config = new_config(name, template_type=template_type)
        atomic_write(path, yaml_to_string(config.model_dump()))
        return exists

    def load(self, *, raise_on_error=False):
        """加载并校验配置，成功返回原文。巡检只记录问题，严格模式同时抛出异常。"""
        self._data = None
        self.issues = []
        try:
            original, data = self._read_document(get_yaml_tool())
            self._data = self._validate(data, source=IssueSource.CHECK)
        except (OSError, IocConfigError):
            if raise_on_error:
                raise
            return None
        return original.decode("utf-8")

    def _read_document(self, yaml):
        try:
            original = Path(self.path).read_bytes()
        except OSError as exc:
            code = (
                IssueCode.CONFIG_MISSING
                if isinstance(exc, FileNotFoundError)
                else IssueCode.CONFIG_UNREADABLE
            )
            self._add_issue(code, str(exc), source=IssueSource.CHECK)
            raise

        try:
            data = yaml.load(original.decode("utf-8"))
        except (YAMLError, ValueError) as exc:
            error = IocConfigError(self.path, str(exc))
            self._add_issue(IssueCode.CONFIG_UNREADABLE, str(error), source=IssueSource.CHECK)
            raise error from exc
        if data is None:
            error = IocConfigError(self.path, "配置为空")
            self._add_issue(IssueCode.CONFIG_UNREADABLE, str(error), source=IssueSource.CHECK)
            raise error
        return original, data

    def _validate(self, data, *, source: IssueSource) -> IocConfigSchema:
        try:
            return IocConfigSchema.model_validate(data)
        except ValidationError as exc:
            code = (
                IssueCode.CONFIG_UPDATE
                if source == IssueSource.OPERATION
                else IssueCode.CONFIG_INVALID
            )
            messages = []
            for err in exc.errors(include_input=False, include_url=False):
                field = ".".join(str(p) for p in err["loc"])
                message = f"{field or '<root>'}: {err['msg']}"
                self._add_issue(code, message, source=source)
                messages.append(message)
            raise IocConfigError(self.path, "\n".join(messages)) from exc

    def to_string(self) -> str:
        """将已加载的配置输出为标准 YAML 文本, 不保留源文件的注释和排版."""
        if self.data is None:
            raise RuntimeError("config is not loaded")
        return yaml_to_string(self.data.model_dump())

    def update_fields(self, changes: dict[str, object], *, raise_on_error=False) -> bool | None:
        """按点分隔的路径更新磁盘配置中已有的字段, 列表需整体替换.

        已写入返回 True, 配置无变化返回 False. 两种情况都会清空 issues.
        每次重读原文件时刷新 CHECK 记录, 校验通过后同步内存数据.
        更新失败时记录问题，默认返回 None，raise_on_error=True 时抛出异常。

        浅拷贝 db_load 等列表仍会保留 Pydantic 对象, YAML 无法直接序列化.
        可先导出为普通字典列表, 修改后再整体写回.

            items = self.data.build.model_dump()["db_load"]
            items.append({"file": "extra.db", "macros": {}})
            self.update_fields({"build.db_load": items})
        """
        try:
            path = Path(self.path)
            if path.is_symlink():
                raise ValueError(f"不支持改写符号链接指向的配置: {path}")
            yaml = get_yaml_tool(round_trip=True)
            self.issues = [
                issue for issue in self.issues if issue.source != IssueSource.CHECK
            ]
            original, document = self._read_document(yaml)
            current = self._validate(document, source=IssueSource.CHECK)
            if self.data != current:
                self._data = current

            for field, value in changes.items():
                self._set_field(document, field, value)

            candidate = self._validate(document, source=IssueSource.OPERATION)
            changed = candidate != current
            if changed:
                buf = StringIO()
                yaml.dump(document, buf)
                # 用与 load() 相同的方式检查待写入文本, 允许 YAML 锚点联动.
                text = buf.getvalue()
                candidate = self._validate(
                    get_yaml_tool().load(text),
                    source=IssueSource.OPERATION,
                )
                if path.read_bytes() != original:
                    raise ValueError(f"配置文件在更新期间已发生变化: {path}")
                atomic_write(path, text)
        except IocConfigError:
            # 读取或校验时已经记录了具体原因。
            if raise_on_error:
                raise
            return None
        except (OSError, ValueError, YAMLError) as exc:
            self._add_issue(
                IssueCode.CONFIG_UPDATE,
                f"更新配置失败: {self.path}: {str(exc)}",
                source=IssueSource.OPERATION,
            )
            if raise_on_error:
                if isinstance(exc, YAMLError):
                    raise IocConfigError(self.path, str(exc)) from exc
                raise
            return None

        self._data = candidate
        self.issues = []
        return changed

    @staticmethod
    def _set_field(data, field, value):
        if not isinstance(field, str):
            raise ValueError(f"配置字段路径必须是字符串: {field!r}")
        keys = field.split(".")
        for index, key in enumerate(keys, start=1):
            if not isinstance(data, dict) or key not in data:
                raise ValueError(f"配置字段不存在: {field}")
            if index == len(keys):
                data[key] = value
                return
            data = data[key]
