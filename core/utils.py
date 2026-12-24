import os
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime
from io import StringIO


def get_dir_name(path):
    return os.path.basename(os.path.dirname(os.path.abspath(path)))


def get_now_str():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def get_yaml_tool(*, round_trip=False):
    from ruamel.yaml import YAML

    yaml = YAML(typ="rt" if round_trip else "safe")
    if round_trip:
        yaml.preserve_quotes = True
    yaml.default_flow_style = False
    yaml.representer.sort_base_mapping_type_on_output = False
    yaml.width = 4096
    yaml.indent(mapping=2, sequence=4, offset=2)
    return yaml


def yaml_to_string(data) -> str:
    buf = StringIO()
    get_yaml_tool().dump(data, buf)
    return buf.getvalue()


@contextmanager
def preserve_error(error, action):
    """处理原异常期间，清理或记录失败时保留原异常并附上失败详情。"""
    try:
        yield
    except Exception as secondary:
        message = f"{action}失败: {type(secondary).__name__}: {secondary}"
        if hasattr(error, "add_note"):
            error.add_note(message)
        else:
            print(message, file=sys.stderr)


def atomic_write(path: str, text: str) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp_path = tempfile.mkstemp(dir=directory, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if os.path.exists(path):
            os.chmod(tmp_path, os.stat(path).st_mode & 0o777)
        else:
            os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    except BaseException as error:
        with preserve_error(error, f"清理临时文件 {tmp_path}"):
            os.remove(tmp_path)
        raise
