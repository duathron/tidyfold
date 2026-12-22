"""Extension rules (A4a): the only decision that needs no model.

Files only, the last extension only, compared by `names.key`. A name that is nothing but an
extension (".jpg") has none.
"""

import os
from collections.abc import Sequence

from tidyfold import names
from tidyfold.taxonomy import Category


def match(name: str, is_dir: bool, cats: Sequence[Category]) -> Category | None:
    if is_dir:
        return None
    ext = names.key(os.path.splitext(name)[1])
    return next((c for c in cats if any(names.key(e) == ext for e in c.extensions)), None)
