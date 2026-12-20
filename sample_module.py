"""
Sample module used as input for exp2.
It contains docstrings and standalone multiline string "comments".
"""

import math

"""
A standalone module-level block comment.
Python has no real multiline comment syntax, so people use bare strings like this.
"""

# A regular single-line comment (NOT visible to `ast`; it's dropped by the tokenizer).


class Shape:
    """
    Base class for shapes.
    Subclasses must implement area().
    """

    def area(self):
        """Single-line docstring -> skipped by default (not multiline)."""
        raise NotImplementedError


class Circle(Shape):
    """A circle.

    Args:
        r: radius
    """

    def __init__(self, r):
        self.r = r

    def area(self):
        """
        Return pi * r^2.
        """
        # fmt: off
        '''
        Inline block comment inside a function,
        written with single-quote triple strings.
        '''
        # fmt: on
        return math.pi * self.r**2


async def fetch_all():
    """
    Async functions are handled too.
    """

    def inner():
        """
        Nested function docstring.
        """
        return 1

    return inner()


_LABEL = """this is a multiline string
ASSIGNED to a variable -> it's data, not a comment, so it is ignored."""
