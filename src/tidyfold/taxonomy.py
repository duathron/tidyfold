"""Category lists: the one owner of what a valid list and a valid target folder are (A4a).

One rule set (`parse`) serves the base list in `data/categories.json` and every list of
subcategories. A list is refused as a whole on the first broken rule; nothing is repaired. The
catch-all folders are derived (`catch_all`), never listed, so their names are refused in lists.
`valid_target` walks the lists and returns their spelling, so no caller's path text reaches the
file system.
"""

import argparse
import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import ClassVar

from tidyfold import cli, config, datafs, names, paths, strictjson, view

_REL = PurePosixPath("data/categories.json")
_EXAMPLES = Path(__file__).resolve().parent  # categories_<lang>.json
_TOP_CATCH_ALL = "_Unklar"
_SUB_CATCH_ALL = "Sonstiges"
_RESERVED = frozenset(names.key(n) for n in (_TOP_CATCH_ALL, _SUB_CATCH_ALL))


class TaxonomyError(view.UserError):
    private_text: ClassVar[str] = "the category list is not valid"


class MissingList(TaxonomyError):
    private_text: ClassVar[str] = "no category list; run `tidyfold categories --init de` (or en)"


@dataclass(frozen=True)
class Category:
    name: str
    description: str
    extensions: tuple[str, ...]


def _extension_ok(ext: str) -> bool:
    return (
        len(ext) > 1
        and ext.startswith(".")
        and not any(c in ". /" for c in ext[1:])
        and ext == ext.lower()
        and names.safe_text(ext)
    )


def _category(item: object, effective: config.Effective) -> Category:
    """One entry on its own; the raised text is the broken rule without the position."""
    if not isinstance(item, dict):
        raise TaxonomyError("must be an object")
    if not item.keys() <= {"name", "description", "extensions"}:
        raise TaxonomyError("unknown key")
    name, description = item.get("name"), item.get("description")
    extensions = item.get("extensions", [])
    if not isinstance(name, str):
        raise TaxonomyError("name must be a string")
    if not names.safe_dir(name):
        raise TaxonomyError("name is not a safe folder name")
    if names.key(name) in _RESERVED:
        raise TaxonomyError("name is reserved for a catch-all folder")
    if not isinstance(description, str):
        raise TaxonomyError("description must be a string")
    if not names.safe_text(description):
        raise TaxonomyError("description has characters that are not allowed")
    words = effective.values["min_description_words"]
    if len(description.split()) < words:
        raise TaxonomyError(f"description needs at least {words} words")
    if not isinstance(extensions, list) or not all(isinstance(e, str) for e in extensions):
        raise TaxonomyError("extensions must be a list of strings")
    if not all(_extension_ok(e) for e in extensions):
        raise TaxonomyError("bad extension")
    return Category(name, description, tuple(extensions))


def parse(obj: object, effective: config.Effective) -> tuple[Category, ...]:
    """Validate a decoded JSON list of {name, description, extensions?}."""
    if not isinstance(obj, list) or not obj:
        raise TaxonomyError("the category list must be a non-empty JSON list")
    limit = effective.values["max_options"]
    if len(obj) >= limit:
        raise TaxonomyError(
            f"{len(obj)} categories, but max_options {limit} allows at most {limit - 1}"
        )
    out: list[Category] = []
    seen_names: set[str] = set()
    seen_extensions: set[str] = set()
    for position, item in enumerate(obj, 1):
        try:
            cat = _category(item, effective)
            if names.key(cat.name) in seen_names:
                raise TaxonomyError("name is used twice")
            seen_names.add(names.key(cat.name))
            for ext in cat.extensions:
                if names.key(ext) in seen_extensions:
                    raise TaxonomyError("extension is used twice")
                seen_extensions.add(names.key(ext))
        except TaxonomyError as e:
            raise TaxonomyError(f"category {position}: {e}") from None
        out.append(cat)
    if len(out) < 2:
        raise TaxonomyError("a category list needs at least 2 categories")
    return tuple(out)


def load(root: Path, effective: config.Effective) -> tuple[Category, ...]:
    """The base list of the data directory `root`."""
    try:
        got = datafs.read(root, _REL)
    except (OSError, ValueError) as e:
        raise TaxonomyError("cannot read categories.json") from e
    if got is None:
        raise MissingList("no category list; run `tidyfold categories --init de` (or en)")
    try:
        obj = strictjson.loads(got[0])
    except ValueError as e:
        raise TaxonomyError("categories.json is not valid JSON") from e
    return parse(obj, effective)


def base_hash(cats: Sequence[Category]) -> str:
    """Changes with every field and with the order (the order decides the model labels)."""
    data = json.dumps([asdict(c) for c in cats], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("ascii")).hexdigest()


def options(cats: Sequence[Category]) -> dict[str, Category]:
    """Model label -> category, in list order."""
    labels = names.labels([c.name for c in cats])
    return {labels[c.name]: c for c in cats}


def catch_all(folder: str) -> str:
    """The folder for unsure entries of `folder` ("" = the target folder)."""
    return f"{folder}/{_SUB_CATCH_ALL}" if folder else _TOP_CATCH_ALL


def valid_target(
    rel: str, base: Sequence[Category], subs: Mapping[str, Sequence[Category]]
) -> str | None:
    """The list spelling of `rel`, or None if no list and no catch-all rule names it.

    `subs` maps a parent folder (POSIX, relative) to its approved subcategories.
    """
    by_parent = {names.key(parent): cats for parent, cats in subs.items()}
    parts = rel.split("/")
    folder = ""
    level = base
    for i, part in enumerate(parts, 1):
        found = next((c for c in level if names.key(c.name) == names.key(part)), None)
        if found is None:
            last = catch_all(folder)
            is_catch_all = i == len(parts) and names.key(part) == names.key(last.split("/")[-1])
            return last if is_catch_all else None
        folder = f"{folder}/{found.name}" if folder else found.name
        level = by_parent.get(names.key(folder), ())
    return folder


def _init(root: Path, lang: str) -> None:
    """Copy the shipped example list; an existing file of any kind stays as it is."""
    data = (_EXAMPLES / f"categories_{lang}.json").read_bytes()
    try:
        datafs.create_new(root, _REL, data)
    except FileExistsError:
        raise TaxonomyError("categories.json already exists; it is not overwritten") from None


def _run(args: argparse.Namespace) -> int:
    try:
        root = cli.data_dir()
    except paths.UnsafeDataRoot as e:
        raise TaxonomyError("data directory unusable") from e
    effective = config.load(root, {})
    if args.init:
        _init(root, args.init)
    try:
        cats = load(root, effective)
    except MissingList:
        raise
    except TaxonomyError as e:
        raise TaxonomyError(f"{e} (in {root / _REL})") from e  # for the user to correct
    cli.emit(
        {
            "categories": [asdict(c) for c in cats],
            "count": len(cats),
            "base_hash": base_hash(cats),
            "file": str(root / _REL),  # to open and edit
        }
    )
    return 0


def register(reg) -> None:
    p = reg.add(
        "categories",
        mutating=False,
        help="show and check the category list",
        sample=lambda d: [["categories", "--init", "de"], ["categories"]],
        shows_names=False,
    )
    p.add_argument("--init", choices=("de", "en"), help="write the example list once")
    p.set_defaults(func=_run)
