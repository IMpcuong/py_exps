#!/usr/local/bin/python3

"""
Generate large Python files for stress-testing exp2 (parse timeout + parallelism).

Each file repeats a block of classes/functions with unique names, containing
docstrings and standalone multiline string comments.

    ./make_big_samples.py            # writes big_samples/{small,medium,large}.py
"""

from pathlib import Path

_OUT_DIR = Path(__file__).with_name("big_samples")
_SIZES = {  # name -> number of repeated blocks
    "small": 5_000,  # ~0.9s
    "medium": 25_000,  # ~3.7s
    "large": 60_000,  # ~8.8s, just under the 10s timeout
}

_HEADER = '''"""
Auto-generated stress-test module ({name}, {blocks} blocks).
Do not edit; regenerate with make_big_samples.py.
"""

import math
'''

_BLOCK = '''

class Shape{i}:
    """
    Base shape #{i}.
    Subclasses must implement area().
    """

    def area(self):
        """Single-line docstring (skipped by default)."""
        raise NotImplementedError


class Circle{i}(Shape{i}):
    """Circle #{i}.

    Args:
        r: radius
    """

    def __init__(self, r):
        self.r = r

    def area(self):
        """
        Return pi * r^2.
        """
        """
        Standalone block comment #{i},
        spanning several lines.
        """
        return math.pi * self.r**2


def helper_{i}(x):
    """
    Helper #{i}: doubles x.
    """
    return x * 2
'''


def main() -> None:
    _OUT_DIR.mkdir(exist_ok=True)
    for name, blocks in _SIZES.items():
        path = _OUT_DIR / f"{name}.py"
        with path.open("w", encoding="utf-8") as f:
            f.write(_HEADER.format(name=name, blocks=blocks))
            for i in range(blocks):
                f.write(_BLOCK.format(i=i))
        size_mb = path.stat().st_size / 1_000_000
        print(f"{path.name:<10} {blocks:>7,} blocks  {size_mb:6.1f} MB")


if __name__ == "__main__":
    main()
