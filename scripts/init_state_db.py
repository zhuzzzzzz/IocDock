"""Create the IOC state database. Run it once when the system is installed:

    python3 scripts/init_state_db.py [db_path]

Without db_path it creates settings.DEFAULT_DB_PATH. Run it as the user
that runs IocDock, so the database belongs to that user. An existing database is
left untouched, so running it again is harmless.

Exit code: 0 the database was created or already exists and passed validation,
1 it could not be created or validated, 2 wrong arguments.

core.ioc opens the database when it is imported and fails if it is missing, so
this script imports only core.ioc_state_manager."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import settings
from core.ioc_state_manager import IocStateManager


def main(argv):
    if len(argv) > 2:
        print(f"usage: {argv[0]} [db_path]", file=sys.stderr)
        return 2
    path = os.path.abspath(argv[1] if len(argv) == 2 else settings.DEFAULT_DB_PATH)
    needs_create = not os.path.exists(path)
    if not needs_create and not os.path.isfile(path):
        print(
            f"invalid state database path {path}: path is not a file",
            file=sys.stderr,
        )
        return 1
    if needs_create:
        try:
            IocStateManager.initialize(path)
        except Exception as e:
            print(
                f"failed to initialize the state database {path}: {e}",
                file=sys.stderr,
            )
            return 1
    manager = None
    try:
        manager = IocStateManager(path)
        manager.connect()
    except Exception as e:
        action = "validate" if not needs_create else "connect to"
        print(
            f"failed to {action} the state database {path}: {e}",
            file=sys.stderr,
        )
        return 1
    finally:
        if manager is not None:
            manager.close()
    status = "created" if needs_create else "already exists, left unchanged"
    print(f"state database {status}: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
