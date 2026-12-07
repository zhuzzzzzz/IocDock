SYSTEM_HOME = "/opt/IocDockHome"

USER_HOME = "/home/zhu/IocDockHome"

REPOSITORY_DIR = USER_HOME + "/repository"

IOC_REPOSITORY_HOME = REPOSITORY_DIR + "/ioc"

IOCDOCK_HOME = "/opt/IocDockHome/IocDock"

# the name of the config file in the directory of an IOC
CONFIG_FILE_NAME = "ioc-config.yaml"

# the SQLite database with the state of the IOCs, see core/ioc_state.py
STATE_DB_FILE_NAME = "ioc-state.db"
DEFAULT_DB_PATH = USER_HOME + "/" + STATE_DB_FILE_NAME

# the suffixes that tell the kinds of source files apart (in the src/ of an IOC); a
# file with any other suffix is one of the other files
DB_FILE_SUFFIXES = (".db",)
PROTOCOL_FILE_SUFFIXES = (".proto",)

# how many issues an IOC keeps, of each of the three sources (see IssueSource):
# - what the system repaired by itself, and the results of the operations the user
#   did (build, export, ...): when there are more the oldest are dropped
# - the problems the self-check found: when there are more, those of the lowest
#   level are dropped first, and of one level the oldest ones
MAX_REPAIR_RECORDS = 50
MAX_OPERATION_RECORDS = 50
MAX_CHECK_ISSUES = 100