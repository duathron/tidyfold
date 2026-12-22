"""May this entry go into this folder under its own name (A13): the only collision decision.

Pure: it reads a row and two sets of names and touches no file. Names are equal by `names.key`,
so a difference in case or Unicode form alone counts as the same name. The first hit wins:

already_there (the entry is in that folder), into_itself (the destination is the entry or lies in
it), exists (the folder holds that name), same_target (another planned entry takes that name).
"""

from collections.abc import Collection
from typing import TYPE_CHECKING

from tidyfold import names

if TYPE_CHECKING:
    from tidyfold.plan import Row


def _parts(path: str) -> list[str]:
    return [names.key(part) for part in path.split("/")]


def resolve(row: "Row", dst_names: Collection[str], planned: Collection[str]) -> str:
    """ "ok" or why not. `dst_names`: the names now in the destination folder. `planned`: the
    `names.key` of the other rows that go to the same folder.

    A row without a destination is the caller's error and is refused.
    """
    if row.dst is None:
        raise ValueError("a row without destination cannot be checked")
    source, destination = _parts(row.src), _parts(row.dst)
    name = source[-1]
    if source[:-1] == destination:
        return "already_there"
    if destination[: len(source)] == source:
        return "into_itself"
    if any(names.key(other) == name for other in dst_names):
        return "exists"
    if name in planned:
        return "same_target"
    return "ok"
