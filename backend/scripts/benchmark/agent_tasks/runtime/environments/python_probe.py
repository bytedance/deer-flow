"""Standalone Python 3 probe sent to the offline image. Use only its standard library."""

import json
import platform
import sys
from functools import lru_cache
from importlib import import_module


@lru_cache(maxsize=1)
def _distributions():
    # Only generic version pins need the Python 3.10 metadata API.
    from importlib import metadata

    return metadata.packages_distributions()


def check(name, pin):
    if name == "python":
        return sys.version_info.major == 3 and (pin is None or platform.python_version() == pin)

    module_name = name[len("python.") :]
    module = import_module(module_name)
    # Preserve the functional checks and version semantics of existing profiles.
    if module_name == "duckdb":
        return module.sql("select 1").fetchone() == (1,) and (pin is None or module.__version__ == pin)
    if module_name == "openpyxl":
        return module.Workbook().active is not None and (pin is None or module.__version__ == pin)
    if module_name == "sqlite3":
        with module.connect(":memory:") as db:
            return db.execute("select 1").fetchone() == (1,) and (pin is None or module.sqlite_version == pin)
    if pin is None:
        return True
    # An import can be provided by a differently named distribution (PIL / pillow).
    # Do not guess which version to check for a shared namespace or missing metadata.
    from importlib import metadata

    owners = _distributions().get(module_name, [])
    return len(owners) == 1 and metadata.version(owners[0]) == pin


def main():
    payload = json.loads(sys.argv[1])
    for name in payload["capabilities"]:
        print(name, flush=True)
        try:
            ok = check(name, payload["versions"].get(name))
        except SystemExit:
            # An import that exits early did not complete the probe.
            return 1
        if not ok:
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
