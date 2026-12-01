"""Row-level denylist: SQL conditions that remove IFC elements per discipline and designer.

``denylist_rules.yaml``::

    rules:
      - discipline: STR          # omitted = every discipline
        designers: [NO, PI]      # omitted / empty = every designer
        conditions: ["GEN_B01_Elementnavn_Element_name = 'Forskaling [Formworks]'"]

A rule applies to exactly the discipline and designers it lists. Conditions on fields a
feature class does not have are skipped for that class (see ``optimizer.apply_denylist``).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Set

import yaml

from config.config import get_settings
from utils.logger import get_logger

logger = get_logger("etl.ifc_to_slpk.denylist")

EXAMPLE_RULES_PATH = Path(__file__).resolve().parents[2] / "config" / "denylist_rules.example.yaml"

_STRING = re.compile(r"'(?:[^']|'')*'")
_FIELD = re.compile(r"([A-Za-z_][\w\-]*)\s*\)?\s*(?:NOT\s+LIKE|LIKE|IS|NOT\s+IN|IN|<>|!=|>=|<=|=|>|<)", re.IGNORECASE)
_KEYWORDS = {"NOT", "AND", "OR", "UPPER", "LOWER", "NULL", "IS", "IN", "LIKE", "ESCAPE"}


def _designer(value) -> str:
    """YAML 1.1 reads NO/YES as booleans; designer codes are strings."""
    return "YES" if value is True else "NO" if value is False else str(value).strip().upper()


@dataclass
class DenylistRule:
    discipline: Optional[str]
    designers: List[str]
    conditions: List[str]

    def matches(self, discipline: str, designer: str) -> bool:
        return self.discipline in (None, discipline) and (not self.designers or designer in self.designers)


class Denylist:
    def __init__(self, rules: List[DenylistRule]):
        self.rules = rules

    @classmethod
    def from_file(cls, path: Path) -> "Denylist":
        if not path.exists():
            raise FileNotFoundError(f"Denylist rules file not found: {path}")
        data = yaml.safe_load(path.read_text(encoding="utf-8-sig")) or {}
        if not isinstance(data, dict) or not isinstance(data.get("rules", []), list):
            raise ValueError(f"{path}: expected a mapping with a 'rules' list")
        rules = []
        for index, entry in enumerate(data.get("rules") or [], 1):
            unknown = set(entry) - {"discipline", "designers", "conditions"} if isinstance(entry, dict) else {"<not a mapping>"}
            if unknown:
                raise ValueError(f"{path}: rule #{index} has unknown key(s) {sorted(unknown)}")
            if entry.get("conditions"):
                rules.append(DenylistRule(entry.get("discipline"), [_designer(d) for d in entry.get("designers") or []],
                                          list(entry["conditions"])))
        return cls(rules)

    def conditions_for(self, discipline: str, designer: str) -> List[str]:
        """Every condition of the matching rules, in file order, without duplicates."""
        return list(dict.fromkeys(c for rule in self.rules if rule.matches(discipline, designer) for c in rule.conditions))

    @staticmethod
    def fields_in(condition: str) -> Set[str]:
        """Field names a SQL condition references (string literals ignored)."""
        return {m for m in _FIELD.findall(_STRING.sub("''", condition)) if m.upper() not in _KEYWORDS}

    def referenced_fields(self) -> Set[str]:
        return {f for rule in self.rules for c in rule.conditions for f in self.fields_in(c)}


_denylist: Optional[Denylist] = None


def get_denylist() -> Denylist:
    """The configured denylist (cached). A configured but missing file is an error: running
    without it once produced unfiltered caches for a whole 19-hour run."""
    global _denylist
    if _denylist is None:
        configured = get_settings().filters.denylist_rules_file
        if not configured:
            logger.info("No denylist configured (filters.denylist_rules_file is empty)")
            _denylist = Denylist([])
        elif not configured.exists():
            raise FileNotFoundError(f"filters.denylist_rules_file points to {configured}, which does not exist. Create it "
                                    f"(see {EXAMPLE_RULES_PATH.name}) or set the option to null to run without a denylist.")
        else:
            _denylist = Denylist.from_file(configured)
    return _denylist


def refresh() -> None:
    global _denylist
    _denylist = None
