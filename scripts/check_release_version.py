"""Check the built package version matches the GitHub release being published."""

import os
from pathlib import Path

from packaging.utils import parse_wheel_filename
from packaging.version import Version

tag = Version(os.environ["TAG"])
built = parse_wheel_filename(next(Path("dist").glob("*.whl")).name)[1]
if built != tag:
    raise SystemExit(f"Built version {built} does not match tag {tag}")
print(f"Releasing {built}")
