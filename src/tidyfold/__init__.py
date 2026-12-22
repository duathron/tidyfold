"""tidyfold: deterministic, stdlib-only tidy-up pipeline."""

# The version is written here and not read from package metadata: `bin/tidyfold` runs from a plain
# clone, which has none, and another installed tidyfold must not answer for this one.
# `pyproject.toml` and the plugin manifests carry the same value; the tests compare them.
__version__ = "0.1.0"
