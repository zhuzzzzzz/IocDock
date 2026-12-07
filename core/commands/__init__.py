"""收集所有资源类别的命令表.

加新资源时:
  1. 新建 commands/xxx.py, 里面写 handler + 一个叫 COMMANDS 的 dict
  2. 本文件加两行: from core.commands import xxx  +  COMMANDS.update(xxx.COMMANDS)
"""

from core.commands import ioc as _ioc
from core.commands import repo as _repo
# from core.commands import config as _config   # 加新资源在这里 import

COMMANDS: dict = {}
COMMANDS.update(_ioc.COMMANDS)
COMMANDS.update(_repo.COMMANDS)
# COMMANDS.update(_config.COMMANDS)            # 加新资源在这里 update