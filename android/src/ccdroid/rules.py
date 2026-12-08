"""Target rules: which scanner sightings should stop a run.

One rule per line (or comma/semicolon separated). A rule is optional qualifiers followed
by a name pattern; every qualifier must hold:

    shiny Latias          a shiny Latias
    hundo Mewtwo          a 100% IV Mewtwo
    any Galarian Zapdos   any Zapdos whose name says Galarian ("any" adds nothing)
    shiny *               any shiny
    xxl Wailord           an XXL Wailord
    iv90 Dratini          a Dratini with IV >= 90%
    Latios                a bare name: any Latios at all

Qualifiers: any, shiny, hundo, nundo, legendary, xxl, xxs, ivNN. Names match by words, so
"zapdos" also matches "Galarian Zapdos"; a name with `*` or `?` is a glob over the whole
name. Text after " #" is a comment. Ported from PGO-Automation pgo/patrol.py TargetList.
"""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Iterable
from dataclasses import dataclass

from ccdroid.models import Sighting

TRAIT_QUALIFIERS = ("shiny", "hundo", "nundo", "legendary", "xxl", "xxs")
IV_QUALIFIER = re.compile(r"^iv(\d{1,3})$")
COMMENT = re.compile(r"(^|\s)#.*$")
SEPARATORS = re.compile(r"[\n,;]")
WORD = re.compile(r"[a-z0-9]+")


def normalise_name(name: str) -> str:
    """Lower-case words only: "Mr. Mime" -> "mr mime", "Farfetch'd" -> "farfetch d"."""
    return " ".join(WORD.findall(name.lower()))


@dataclass(frozen=True)
class TargetRule:
    text: str  # the normalised rule as written, e.g. "shiny latias"
    traits: frozenset[str]
    min_iv: int | None
    name_pattern: str | None  # None matches every species

    def matches(self, sighting: Sighting) -> bool:
        if any(not getattr(sighting, trait) for trait in self.traits):
            return False
        if self.min_iv is not None and sighting.iv < self.min_iv:
            return False
        if self.name_pattern is None:
            return True
        name = normalise_name(sighting.name)
        if any(wildcard in self.name_pattern for wildcard in "*?"):
            return fnmatch.fnmatchcase(name, self.name_pattern)
        wanted = self.name_pattern.split()
        words = name.split()
        # Every rule word must appear, in order, as whole words of the name.
        return any(
            words[i : i + len(wanted)] == wanted for i in range(len(words) - len(wanted) + 1)
        )

    def __str__(self) -> str:
        return self.text


def parse_rule(line: str) -> TargetRule:
    tokens = line.lower().split()
    if not tokens:
        raise ValueError("empty target rule")
    traits: set[str] = set()
    min_iv: int | None = None
    index = 0
    # Qualifiers come first; the rest is the name. A lone qualifier ("shiny") means "shiny *".
    while index < len(tokens):
        token = tokens[index]
        iv_match = IV_QUALIFIER.match(token)
        if token in TRAIT_QUALIFIERS:
            traits.add(token)
        elif iv_match:
            min_iv = int(iv_match.group(1))
        elif token != "any":
            break
        index += 1
    name_tokens = tokens[index:]
    if any(wildcard in token for token in name_tokens for wildcard in "*?"):
        name_pattern: str | None = " ".join(name_tokens)
        if name_pattern == "*":
            name_pattern = None
    else:
        name_pattern = normalise_name(" ".join(name_tokens)) or None
    if name_pattern is None and not traits and min_iv is None and "any" not in tokens:
        raise ValueError(f"target rule {line!r} matches nothing specific")
    return TargetRule(" ".join(tokens), frozenset(traits), min_iv, name_pattern)


def split_rule_lines(source: str | Iterable[str]) -> list[str]:
    """Rule lines from text or a list of lines, without comments, blanks or duplicates."""
    chunks = [source] if isinstance(source, str) else list(source)
    lines: list[str] = []
    for chunk in chunks:
        for line in str(chunk).splitlines() or [""]:
            line = COMMENT.sub("", line)
            lines.extend(part.strip() for part in SEPARATORS.split(line) if part.strip())
    return list(dict.fromkeys(" ".join(line.lower().split()) for line in lines))


class TargetList:
    """An ordered list of alternatives: a sighting matches if any one rule matches."""

    def __init__(self, rules: Iterable[TargetRule]) -> None:
        self.rules = list(rules)

    @classmethod
    def parse(cls, source: str | Iterable[str] | None) -> TargetList:
        return cls(parse_rule(line) for line in split_rule_lines(source or []))

    def match(self, sighting: Sighting) -> TargetRule | None:
        return next((rule for rule in self.rules if rule.matches(sighting)), None)

    def lines(self) -> list[str]:
        return [rule.text for rule in self.rules]

    def __len__(self) -> int:
        return len(self.rules)
