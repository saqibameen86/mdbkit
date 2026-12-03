"""Rebuild a runnable mongosh command from a slow-query log line.

`mdbkit explain` needs an explain document, but getting one meant reading a
raw log line and hand-writing the query. This turns the log line back into
the command that produced it, ready to paste into mongosh.

Values in the log are the real values that ran, so treat the output as
sensitive: it is a query, not a redacted shape.
"""

from __future__ import annotations

import json
from typing import Optional, Tuple

from .parser import LogEntry, num
from .quoting import js_number, js_regex, js_str

# BSON/Extended-JSON wrappers we can render as mongosh constructors.
_EJSON = {
    "$oid": lambda v: "ObjectId(%s)" % js_str(v),
    "$date": lambda v: "ISODate(%s)" % js_str(v) if isinstance(v, str)
    else "new Date(%s)" % js_number(v),
    "$numberLong": lambda v: "NumberLong(%s)" % js_str(v),
    "$numberInt": js_number,
    "$numberDouble": js_number,
    "$numberDecimal": lambda v: "NumberDecimal(%s)" % js_str(v),
    "$uuid": lambda v: "UUID(%s)" % js_str(v),
}


def _js(value, depth: int = 0) -> str:
    """Render a JSON value as mongosh-compatible JavaScript."""
    if depth > 30:
        return "{}"
    if isinstance(value, dict):
        if len(value) == 1:
            key = next(iter(value))
            if key in _EJSON:
                inner = value[key]
                if key == "$date" and isinstance(inner, dict):
                    inner = inner.get("$numberLong", 0)
                return _EJSON[key](inner)
            if key == "$binary":
                return '"<binary>"'
            if key == "$regularExpression" and isinstance(value[key], dict):
                return js_regex(value[key].get("pattern", ""),
                                value[key].get("options", ""))
            if key == "$timestamp":
                return "Timestamp(0, 0)"
        parts = ["%s: %s" % (json.dumps(k), _js(v, depth + 1))
                 for k, v in value.items()]
        return "{ " + ", ".join(parts) + " }"
    if isinstance(value, list):
        return "[ " + ", ".join(_js(v, depth + 1) for v in value) + " ]"
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, (int, float)):
        return js_number(value)
    return json.dumps(value)


def to_mongosh(entry: LogEntry, explain: bool = True,
               verbosity: str = "executionStats") -> Optional[str]:
    """Rebuild the mongosh command for a slow-query log entry.

    Returns None if the entry is not a reconstructible operation.
    """
    parts = rebuild_parts(entry, explain, verbosity)
    if parts is None:
        return None
    code, note = parts
    return code + ("   // " + note if note else "")


def rebuild_parts(entry: LogEntry, explain: bool = True,
                  verbosity: str = "executionStats"
                  ) -> Optional[Tuple[str, Optional[str]]]:
    """The rebuilt command and an optional note for a comment, kept apart so
    a wrapper such as EJSON.stringify(...) never closes inside the comment.

    Every name and value from the log is quoted (see quoting.py): a
    collection called x"); db.dropDatabase(); // must stay a string.
    """
    attr = entry.attr or {}
    command = attr.get("command")
    if not isinstance(command, dict):
        return None

    ns = str(attr.get("ns") or "")
    db = command.get("$db")
    if not isinstance(db, str) or not db:
        db = ns.split(".", 1)[0] if "." in ns else ""
    coll = None
    for key in ("find", "aggregate", "count", "distinct", "findAndModify",
                "update", "delete"):
        if isinstance(command.get(key), str):
            coll = command[key]
            break
    if coll is None and "." in ns:
        coll = ns.split(".", 1)[1]
    if not coll or not db:
        return None

    base = "db.getSiblingDB(%s).getCollection(%s)" % (js_str(db), js_str(coll))
    suffix = ".explain(%s)" % js_str(verbosity) if explain else ""

    # A single update or delete logged by the WRITE component (every real
    # update line from 7.0 to 9.0): the command is the statement itself,
    # {q, u, multi, upsert} or {q, limit}, and attr.type says which.
    wtype = str(attr.get("type") or "")
    if wtype in ("update", "remove", "delete") and "q" in command \
            and "update" not in command and "delete" not in command:
        q = command.get("q")
        if not isinstance(q, dict):
            return None
        if wtype == "update":
            u = command.get("u")
            if not isinstance(u, (dict, list)):
                return None
            method = "updateMany" if command.get("multi") is True else "updateOne"
            stmt = "%s.%s(%s, %s)" % (base, method, _js(q), _js(u))
            what = "update"
        else:
            method = "deleteOne" if num(command.get("limit"), 0) == 1 else "deleteMany"
            stmt = "%s.%s(%s)" % (base, method, _js(q))
            what = "delete"
        if explain:
            return ("%s.find(%s)%s" % (base, _js(q), suffix),
                    "%s predicate; the %s itself: %s" % (what, what, stmt))
        return stmt, None

    if "find" in command:
        filt = command.get("filter")
        parts = [_js(filt if isinstance(filt, dict) else {})]
        projection = command.get("projection")
        if isinstance(projection, dict) and projection:
            parts.append(_js(projection))
        call = "%s.find(%s)" % (base, ", ".join(parts))
        if isinstance(command.get("sort"), dict) and command["sort"]:
            call += ".sort(%s)" % _js(command["sort"])
        if command.get("skip"):
            call += ".skip(%s)" % js_number(command["skip"])
        if command.get("limit"):
            call += ".limit(%s)" % js_number(command["limit"])
        if command.get("hint"):
            call += ".hint(%s)" % _js(command["hint"])
        # skip/limit are numbers in the log; render only if they are
        return call + suffix, None

    if "aggregate" in command:
        pipeline = command.get("pipeline")
        if not isinstance(pipeline, list):
            pipeline = []
        opts = {}
        if command.get("allowDiskUse") is not None:
            opts["allowDiskUse"] = command["allowDiskUse"]
        args = _js(pipeline)
        if opts:
            args += ", " + _js(opts)
        return "%s.aggregate(%s)%s" % (base, args, suffix), None

    if "count" in command:
        qq = command.get("query")
        return "%s.count(%s)%s" % (base, _js(qq if isinstance(qq, dict) else {}),
                                   suffix), None

    if "distinct" in command:
        return "%s.distinct(%s, %s)%s" % (
            base, js_str(command.get("key", "")),
            _js(command.get("query") or {}), suffix), None

    if "findAndModify" in command:
        spec = {k: command[k] for k in ("query", "sort", "update", "remove",
                                        "new", "upsert") if k in command}
        return "%s.findAndModify(%s)%s" % (base, _js(spec), suffix), None

    if "update" in command:
        # Real logs sometimes carry a count here rather than the array, so
        # never assume 'updates' is a list of documents.
        updates = command.get("updates")
        first = updates[0] if (isinstance(updates, list) and updates
                               and isinstance(updates[0], dict)) else {}
        if "q" not in first and "q" not in command:
            # Batched write logged at COMMAND level: the per-op predicate
            # lives in the paired WRITE entry, so there is nothing to rebuild.
            return None
        q = first.get("q", command.get("q") or {})
        u = first.get("u", command.get("u") or {})
        if not isinstance(q, dict):
            return None
        if explain:
            # explain() on a cursor is the reliable way to see the plan for
            # the update's query predicate.
            return ("%s.find(%s)%s" % (base, _js(q), suffix),
                    "update predicate; the update itself: %s.updateMany(%s, %s)"
                    % (base, _js(q), _js(u)))
        return "%s.updateMany(%s, %s)" % (base, _js(q), _js(u)), None

    if "delete" in command:
        deletes = command.get("deletes")
        first = deletes[0] if (isinstance(deletes, list) and deletes
                               and isinstance(deletes[0], dict)) else {}
        if "q" not in first and "q" not in command:
            return None
        q = first.get("q", command.get("q") or {})
        if not isinstance(q, dict):
            return None
        if explain:
            return "%s.find(%s)%s" % (base, _js(q), suffix), "delete predicate"
        return "%s.deleteMany(%s)" % (base, _js(q)), None

    return None


HEADER = """// Rebuilt by mdbkit from a slow-query log line.
// Run in mongosh and redirect to a file, then analyze:
//   mongosh --quiet --host HOST --username USER --password PASS \\
//           --authenticationDatabase admin --eval "$(cat this_file.js)" > explain.json
//   mdbkit explain explain.json
// NOTE: contains the real query values from your log — treat as sensitive.
"""


def wrap_for_export(command: str, note: Optional[str] = None) -> str:
    """Wrap a rebuilt command so its output is valid JSON for `mdbkit explain`.

    The note goes on its own comment line above: on the same line it would
    swallow the closing bracket of EJSON.stringify(...)."""
    lead = "// %s\n" % note if note else ""
    return "%s%sEJSON.stringify(%s)\n" % (HEADER, lead, command)
