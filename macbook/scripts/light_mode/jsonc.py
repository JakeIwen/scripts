"""Validated JSONC with source spans for surgical top-level edits."""
from dataclasses import dataclass
import json
import re


_SPACE = " \t\r\n"
_STRING = r'"(?:[^"\\]|\\[\s\S])*"'
_COMMENTS = re.compile(rf"{_STRING}|//[^\r\n]*|/\*[\s\S]*?\*/")
_TRAILING = re.compile(_STRING + r"|,(?=[ \t\r\n]*[}\]])")


def _unique(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("Duplicate editor settings key")
    return values


def _invalid_constant(_value):
    raise ValueError("Invalid editor settings number")


_DECODER = json.JSONDecoder(object_pairs_hook=_unique, parse_constant=_invalid_constant)


def _erase_trailing(match: re.Match[str]) -> str:
    if match[0] != ",":
        return match[0]
    previous = match.start() - 1
    while previous >= 0 and match.string[previous] in _SPACE:
        previous -= 1
    # Don't sanitize empty or doubled separators into otherwise valid JSON.
    if previous >= 0 and match.string[previous] not in "[{,:":
        return " "
    return ","


@dataclass(frozen=True)
class Member:
    value: object
    key_start: int
    key_end: int
    colon: int
    value_start: int
    value_end: int
    before_comma: int | None
    after_comma: int | None


def _skip(text: str, offset: int) -> int:
    while offset < len(text) and text[offset] in _SPACE:
        offset += 1
    return offset


def _members(source: str, strict: str, opening: int) -> dict[str, Member]:
    members = {}
    before_comma = None
    offset = _skip(source, opening + 1)
    while source[offset] != "}":
        key, key_end = _DECODER.raw_decode(strict, offset)
        colon = _skip(source, key_end)
        value_start = _skip(source, colon + 1)
        value, value_end = _DECODER.raw_decode(strict, value_start)
        following = _skip(source, value_end)
        comma = following if source[following] == "," else None
        members[key] = Member(value, offset, key_end, colon, value_start, value_end,
                              before_comma, comma)
        if comma is None:
            break
        before_comma, offset = comma, _skip(source, comma + 1)
    return members


@dataclass(frozen=True)
class JsoncObject:
    text: str
    opening: int
    members: dict[str, Member]

    @classmethod
    def parse(cls, raw: bytes) -> "JsoncObject":
        try:
            text = raw.decode("utf-8")
            source = _COMMENTS.sub(lambda m: " " * len(m[0]) if m[0][0] == "/" else m[0], text)
            strict = _TRAILING.sub(_erase_trailing, source)
            opening = _skip(strict, int(text.startswith("﻿")))
            if not isinstance(_DECODER.decode(strict[opening:]), dict):
                raise ValueError("Expected an object")
            return cls(text, opening, _members(source, strict, opening))
        except (ValueError, RecursionError):
            raise ValueError("Invalid or ambiguous editor settings JSON") from None

    def token(self, key: str) -> str | None:
        member = self.members.get(key)
        return self.text[member.value_start:member.value_end] if member else None

    def with_value(self, key: str, token: str) -> str:
        member = self.members.get(key)
        if member:
            return self.text[:member.value_start] + token + self.text[member.value_end:]
        # A fixed prefix at the opening brace is removable byte-for-byte, including
        # in empty objects and objects with comments or a trailing comma.
        after = self.opening + 1
        inserted = self._prefix(key, token)
        if self.members:
            inserted += ","
        return self.text[:after] + inserted + self.text[after:]

    def without_key(self, key: str, expected_token: str) -> str:
        member = self.members[key]
        prefix = self._prefix(key, expected_token)
        after = self.opening + 1
        if member.after_comma is not None:
            prefix += ","
        ends_at = member.after_comma + 1 if member.after_comma is not None else member.value_end
        if member.before_comma is None and self.text[after:ends_at] == prefix:
            return self.text[:after] + self.text[ends_at:]
        # After a user reformats or moves the setting, retain every comment and
        # all whitespace instead of guessing which trivia belonged to this key.
        spans = [(member.key_start, member.key_end), (member.colon, member.colon + 1),
                 (member.value_start, member.value_end)]
        comma = member.after_comma if member.after_comma is not None else member.before_comma
        if comma is not None:
            spans.append((comma, comma + 1))
        text = self.text
        for start, end in sorted(spans, reverse=True):
            text = text[:start] + text[end:]
        return text

    def _prefix(self, key: str, token: str) -> str:
        newline = "\r\n" if "\r\n" in self.text else "\n"
        return f"{newline}  {json.dumps(key)}: {token}"
