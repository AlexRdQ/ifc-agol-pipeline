"""File-name conventions: IFC file name -> tokens -> publication group.

Every project names its models differently, so the convention is data, not code
(see the ``naming`` section of the settings):

* ``pattern``: a regular expression with named groups (``(?P<discipline>...)``), or
* ``separator`` + ``fields``: split the stem and pick tokens by position.

``compound_disciplines`` merges a discipline with a known sub-discipline
(``STR`` + ``BRG`` -> ``STR_BRG``) and ``group_template`` builds the group id from
any token plus ``{stem}`` (file name without extension) and ``{parent}`` (folder).
The defaults reproduce the convention this pipeline was built for::

    PRJ_<designer>_<phase>_<type>_<discipline>_<sub>_<number>_<description>.ifc
    PRJ_AC_03_3DM_STR_BRG_010202_PTBridge.ifc  ->  group STR_BRG_AC
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import PurePath
from typing import Dict, List, Optional


@dataclass
class NamingConfig:
    pattern: Optional[str] = None
    separator: str = "_"
    fields: Dict[str, int] = field(default_factory=lambda: {"designer": 1, "discipline": 4, "sub_discipline": 5})
    sub_discipline_values: List[str] = field(default_factory=lambda: ["EXC", "TUN", "BRG"])
    compound_disciplines: Dict[str, List[str]] = field(default_factory=lambda: {"GEO": ["EXC"], "STR": ["TUN", "BRG"]})
    group_template: str = "{discipline}_{designer}"
    unknown: str = "UNK"
    # Valid values per token, e.g. {discipline: [ARC, GEO, STR], designer: [AB, CD]}. A file name with a missing
    # designer/discipline, or a value not listed here, breaks the convention and is reported in the run e-mail.
    allowed: Dict[str, List[str]] = field(default_factory=dict)
    # true: leave such IFCs out (their groups empty out and are retired); false: process them anyway.
    skip_invalid: bool = False

    def __post_init__(self) -> None:
        self._regex = re.compile(self.pattern) if self.pattern else None

    @classmethod
    def from_dict(cls, raw: Optional[dict]) -> "NamingConfig":
        raw = dict(raw or {})
        allowed = set(cls.__dataclass_fields__)  # type: ignore[attr-defined]
        unknown_keys = set(raw) - allowed
        if unknown_keys:
            raise ValueError(f"Unknown naming option(s): {', '.join(sorted(unknown_keys))}")
        if "fields" in raw:
            raw["fields"] = {str(k): int(v) for k, v in (raw["fields"] or {}).items()}
        if "allowed" in raw:  # YAML 1.1 reads NO / YES as booleans
            raw["allowed"] = {str(k): ["YES" if v is True else "NO" if v is False else str(v) for v in values or []]
                              for k, values in (raw["allowed"] or {}).items()}
        return cls(**raw)


DEFAULT_NAMING = NamingConfig()


@dataclass
class IFCTokens:
    designer: str
    discipline: str
    sub_discipline: Optional[str] = None
    values: Dict[str, str] = field(default_factory=dict)
    problem: Optional[str] = None  # why the name breaks the convention, None when it follows it


def _extract(stem: str, naming: NamingConfig) -> Dict[str, str]:
    if naming._regex is not None:
        match = naming._regex.search(stem)
        return {k: v for k, v in (match.groupdict() if match else {}).items() if v}
    parts = stem.split(naming.separator) if naming.separator else [stem]
    return {name: parts[index] for name, index in naming.fields.items() if 0 <= index < len(parts) and parts[index]}


def parse_ifc_name(name: str, naming: Optional[NamingConfig] = None) -> IFCTokens:
    naming = naming or DEFAULT_NAMING
    stem = PurePath(name).stem if name.lower().endswith(".ifc") else name
    values = _extract(stem, naming)
    problems = [f"no {token}" for token in ("designer", "discipline") if not values.get(token)]
    problems += [f"{token} {values[token]!r} not in {sorted(ok)}" for token, ok in naming.allowed.items()
                 if values.get(token) and values[token] not in ok]

    sub = values.get("sub_discipline")
    if sub and naming.sub_discipline_values and sub not in naming.sub_discipline_values:
        sub = None
    discipline = values.get("discipline") or naming.unknown
    if sub and sub in (naming.compound_disciplines.get(discipline) or []):
        discipline = f"{discipline}_{sub}"
    designer = values.get("designer") or naming.unknown

    values.update({"designer": designer, "discipline": discipline})
    if sub:
        values["sub_discipline"] = sub
    else:
        values.pop("sub_discipline", None)
    return IFCTokens(designer=designer, discipline=discipline, sub_discipline=sub, values=values,
                     problem="; ".join(problems) or None)


class _Defaulting(dict):
    def __init__(self, data: Dict[str, str], unknown: str) -> None:
        super().__init__(data)
        self._unknown = unknown

    def __missing__(self, key: str) -> str:
        return self._unknown


def group_identifier(
    name: str,
    tokens: Optional[IFCTokens] = None,
    naming: Optional[NamingConfig] = None,
    *,
    parent: str = "",
) -> str:
    naming = naming or DEFAULT_NAMING
    tokens = tokens or parse_ifc_name(name, naming)
    context = dict(tokens.values)
    context.setdefault("stem", PurePath(name).stem)
    context.setdefault("parent", parent or naming.unknown)
    group = naming.group_template.format_map(_Defaulting(context, naming.unknown))
    # Group ids end up in file names and AGOL titles.
    return re.sub(r"[^\w\-]+", "_", group).strip("_") or naming.unknown
