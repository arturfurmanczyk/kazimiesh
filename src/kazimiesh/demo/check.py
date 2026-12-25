"""Runs the tests of the invented shop in the current folder: check.py [test files].

The image of the service holds no test tool, and the demo has no Docker. The code is our own.
Ends with 0 when all pass, 1 when a test fails and 2 when a file cannot be read.
"""

import runpy
import sys
from pathlib import Path


def main(files: list[str]) -> int:
    sys.path.insert(0, str(Path.cwd()))
    failed = 0
    for file in files or sorted(str(path) for path in Path("tests").glob("test_*.py")):
        try:
            found = runpy.run_path(file)
        except Exception as error:
            print(f"{file}: {type(error).__name__}")
            return 2
        for name, test in found.items():
            if name.startswith("test_") and callable(test):
                try:
                    test()
                except Exception as error:
                    failed += 1
                    print(f"FAILED {file}::{name}: {type(error).__name__}")
    print(f"{failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
