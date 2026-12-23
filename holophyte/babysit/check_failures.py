import re
from dataclasses import dataclass

LISTED_MAX = 40
_STAMP = re.compile(r"^\ufeff?\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ?")
_FAILURE = re.compile(
    r"(?:FAIL|ERROR): \S+ \(\S+\)"
    r"|(?:FAILED|ERROR) \S*::"
    r"|\d+\) \[[^\]]+\] › "
    r"|--- FAIL: \S+"
    r"|FAIL\s+\S+ \[build failed\]"
    r"|panic: "
    r"|[\w.]*(?:Error|Exception):")
_UNITTEST = re.compile(r"(?:FAIL|ERROR): (\w+) \((\S+)\.(\w+\.\1)\)")
_GO_HEADER = re.compile(
    r"^\s*(?:--- FAIL:\s+\S+|FAIL\s+\S+\s+\[build failed\])")
_DURATION = re.compile(
    r"\(\s*(?:\d+(?:\.\d+)?\s*(?:ms|s|m|h|sec|seconds?|min)\s*)+\)", re.I)
_RETRY = re.compile(r"\(?\bretry #\d+\)?", re.I)
_HEX = re.compile(r"[0-9a-fA-F]{7,}")
_CHARS = re.compile(r"\[\d+ chars\]")


def failure_lines(log):
    """A job log's test failure headers and error lines, first seen first."""
    found = (_STAMP.sub("", line).strip() for line in (log or "").splitlines())
    return list(dict.fromkeys(line for line in found if _FAILURE.match(line)))


def unittest_ids(log):
    found = (_UNITTEST.match(_STAMP.sub("", line).strip())
             for line in (log or "").splitlines())
    return list(dict.fromkeys(
        match.groups()[1:] for match in found
        if match and not f"{match[2]}.".startswith("unittest.")))


def _scrub(text):
    text = _CHARS.sub("[N chars]", _RETRY.sub("", _DURATION.sub("", text)))
    return _HEX.sub("HEX", text)


def normalized(line):
    match = _GO_HEADER.match(line)
    text = match[0] + _scrub(line[match.end():]) if match else _scrub(line)
    return " ".join(text.split())


@dataclass(frozen=True)
class Failure:
    """What a red read hands a check fix round: check names are kept apart
    from the signature because shard names change from run to run."""
    lines: tuple
    signature: frozenset
    names: frozenset

    @classmethod
    def read(cls, names, logs):
        lines = tuple(dict.fromkeys(
            line for log in logs for line in failure_lines(log)))
        return cls(lines, frozenset(map(normalized, lines)), frozenset(names))

    def repeated_round(self, handed):
        """The first earlier round (1-based) this failure repeats, or None."""
        for number, earlier in enumerate(handed, 1):
            if (self.signature <= earlier.signature if self.signature
                    else self.names <= earlier.names):
                return number
        return None
