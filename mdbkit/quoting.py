"""Quoting for the commands mdbkit prints for a person to copy and run.

A namespace, an index name, a field name or a hash inside a printed command
comes from a log or an export, and both are attacker-influenced: anyone who
can create a collection or an index chooses its name, an application can put
an end user's search text into a query, and a log someone sends you can say
anything. Pasted into mongosh or a shell unescaped, a quote, slash, semicolon
or backtick in such a value would end the string it sits in and run whatever
follows. So every value that came from a file goes through one of these
before it is printed inside a command. Plain values print exactly as before.
"""

import json
import math
import re
import shlex

_IDENT = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*\Z")
_HEX = re.compile(r"[0-9A-Fa-f]+\Z")
_NUMBER = re.compile(r"-?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?\Z")
_JS_SPECIAL = ("NaN", "Infinity", "-Infinity")


def js_str(value) -> str:
    """A JavaScript string literal that holds exactly `value`."""
    return json.dumps(str(value), ensure_ascii=False)


def js_key(name) -> str:
    """An object key: bare when it is a plain identifier, quoted otherwise.

    A dotted path such as customer.id has to be quoted to be valid
    JavaScript anyway, so this also fixes those."""
    name = str(name)
    return name if _IDENT.match(name) else js_str(name)


def js_number(value) -> str:
    """A number as JavaScript; anything that is not a number is quoted."""
    if isinstance(value, bool):
        return js_str(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "Infinity" if value > 0 else "-Infinity"
        return repr(value)
    text = str(value)
    if _NUMBER.match(text) or text in _JS_SPECIAL:
        return text
    return js_str(text)


def js_regex(pattern, options) -> str:
    """A regular expression as JavaScript.

    The /pattern/flags literal is kept when it cannot end early: no slash or
    line break in the pattern, no trailing backslash, no leading * (which
    would open a comment) and letters-only flags. Anything else is written as
    RegExp("pattern", "flags"), which matches the same strings."""
    pattern = "" if pattern is None else str(pattern)
    options = "" if options is None else str(options)
    trailing = len(pattern) - len(pattern.rstrip("\\"))
    literal_ok = (pattern and not pattern.startswith("*")
                  and not any(c in pattern for c in "/\n\r  ")
                  and trailing % 2 == 0
                  and re.match(r"[a-z]*\Z", options))
    if literal_ok:
        return "/%s/%s" % (pattern, options)
    return "RegExp(%s, %s)" % (js_str(pattern), js_str(options))


def sh_arg(value) -> str:
    """One word for a POSIX shell (sh, bash, zsh). Plain words are unchanged."""
    return shlex.quote(str(value))


def hex_id(value):
    """`value` as text if it is a hex identifier (queryHash, planCacheKey,
    queryShapeHash), otherwise None, so no command is printed for it."""
    if value is None:
        return None
    text = str(value)
    return text if _HEX.match(text) else None
