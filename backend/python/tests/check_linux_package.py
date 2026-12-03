"""Verify the Linux qualification package against the Ubuntu 24.04 glibc ABI."""

import re
import subprocess
import sys
from pathlib import Path


def version_needs(path: Path) -> set[str]:
    """Read imported glibc versions from an ELF file using readelf."""
    result = subprocess.run(
        ["readelf", "--wide", "--version-info", str(path)], capture_output=True, text=True, check=True,
    )
    needed = result.stdout.partition("Version needs section")[2]
    return set(re.findall(r"Name: GLIBC_(\S+)", needed))


def check_package(root: Path) -> None:
    """Raise if an ELF component needs a newer or private glibc ABI."""
    limit = (2, 39)
    maximum = (0,)
    count = 0
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        with path.open("rb") as binary:
            if binary.read(4) != b"\x7fELF":
                continue
        count += 1
        for requirement in version_needs(path):
            if requirement == "ABI_DT_RELR":
                version = (2, 36)
            elif re.fullmatch(r"\d+(?:\.\d+)+", requirement):
                version = tuple(map(int, requirement.split(".")))
            else:
                raise ValueError(f"{path.relative_to(root)} requires GLIBC_{requirement}")
            if version > limit:
                raise ValueError(f"{path.relative_to(root)} requires GLIBC_{requirement}")
            maximum = max(maximum, version)
    if not count:
        raise ValueError("No ELF files in the qualification package.")
    print(f"Checked {count} ELF files. Highest required glibc ABI: {'.'.join(map(str, maximum))}.")


if __name__ == "__main__":
    check_package(Path(sys.argv[1]))
