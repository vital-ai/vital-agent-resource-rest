"""Errors shared by every tool in the library."""


class UnsupportedInputError(TypeError):
    """A tool's run() was given an input model it doesn't handle."""
