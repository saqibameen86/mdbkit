"""Commands mdbkit prints for a person to copy must not be hijackable.

A collection, index or field name in a log or export is chosen by whoever
created it, and a log someone sends you can say anything. Before 0.8.2 a
collection named  x"); db.dropDatabase(); ("  turned the printed plan-cache
line into a command that dropped the database when pasted into mongosh, and
a namespace with ; or backticks did the same to a printed shell hint. These
tests feed such names through every command that prints one and check that
each name comes back out exactly, as one string or one shell word.
"""

import contextlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess

import pytest

from mdbkit.cli import main
from mdbkit.quoting import hex_id, js_key, js_number, js_regex, js_str, sh_arg

COLL = 'x\'"); db.dropDatabase(); ("`id` ; touch PWNED //'
NS = "shop." + COLL
INDEX = 'i"); db.dropDatabase(); ("'
FIELD = 'f"); x(); ("'
T = {"$date": "2026-12-03T10:00:00.000+00:00"}


def run(argv, cwd=None):
    out, err = io.StringIO(), io.StringIO()
    old = os.getcwd()
    if cwd:
        os.chdir(cwd)
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = main(argv)
            except SystemExit as exc:
                rc = exc.code
    finally:
        os.chdir(old)
    return rc, out.getvalue(), err.getvalue()


def slow(ns, command, **attr):
    a = {"type": "command", "ns": ns, "appName": "a", "command": command,
         "planSummary": "COLLSCAN", "keysExamined": 0, "docsExamined": 500000,
         "nreturned": 1, "durationMillis": 9000, "remote": "10.0.0.9:1"}
    a.update(attr)
    return {"t": T, "s": "I", "c": "COMMAND", "id": 51803, "ctx": "conn7",
            "msg": "Slow query", "attr": a}


@pytest.fixture
def hostile(tmp_path):
    lines = [slow(NS, {"find": COLL, "$db": "shop", "sort": {"ts": -1},
                       "skip": "1); db.dropDatabase(); (1", "limit": 5,
                       "filter": {FIELD: "v'\"`id`",
                                  "re": {"$regularExpression": {
                                      "pattern": "^/api/v1/", "options": "i"}},
                                  "bad": {"$regularExpression": {
                                      "pattern": "^ok", "options": "i); x(); //"}},
                                  "oid": {"$oid": '"); db.dropDatabase(); ("'},
                                  "n": {"$numberLong": "1); db.dropDatabase(); (1"}}},
                  queryHash="DEADBEEF", planCacheShapeHash="DEADBEEF",
                  planCacheKey="0BADF00D", queryShapeHash="AB" * 32)
             for _ in range(3)]
    lines.append(slow("shop.forged", {"find": "forged", "$db": "shop", "filter": {"a": 1}},
                      queryHash='"); db.dropDatabase(); ("',
                      queryShapeHash='"}); db.dropDatabase(); ({"'))
    lines.append(slow(NS, {"distinct": COLL, "$db": "shop",
                           "key": 'k"); db.dropDatabase(); ("', "query": {}},
                      queryHash="CAFEBABE"))
    lines.append({"t": T, "s": "I", "c": "WRITE", "id": 51803, "ctx": "conn7",
                  "msg": "Slow query", "attr": {
                      "type": "update", "ns": NS, "queryHash": "1234ABCD",
                      "command": {"q": {"_id": 1}, "u": {"$set": {"a": 1}},
                                  "multi": False, "upsert": False},
                      "planSummary": "IDHACK", "keysExamined": 1, "docsExamined": 1,
                      "durationMillis": 800}})
    path = tmp_path / "hostile.log"
    path.write_text("\n".join(json.dumps(l) for l in lines) + "\n")
    return str(path)


STRING = r'"(?:[^"\\]|\\.)*"'


def call_args(js, method):
    """The string arguments of every .method("...") call in a line of JS."""
    return [json.loads(m) for m in re.findall(r"\.%s\((%s)" % (method, STRING), js)]


def shell_words(line):
    cmd = line[line.index("mdbkit "):].rstrip(").")
    return shlex.split(cmd.replace("<shard log>", "LOG").replace("<log>", "LOG"))


# --------------------------------------------------------------- helpers --

def test_js_str_round_trips_any_name():
    for name in (COLL, INDEX, "a\nb", "tab\there", "back\\slash", "日本語", ""):
        assert json.loads(js_str(name)) == name
    assert js_str("orders") == '"orders"'


def test_js_key_quotes_only_what_needs_it():
    assert js_key("status") == "status"
    assert js_key("a.b") == '"a.b"'          # a bare a.b is not valid JavaScript
    assert js_key("$**") == '"$**"'
    assert json.loads(js_key(FIELD)) == FIELD


def test_js_number_never_emits_code():
    assert js_number(5) == "5" and js_number("42") == "42"
    assert js_number("-1.5e3") == "-1.5e3" and js_number("NaN") == "NaN"
    assert js_number(float("inf")) == "Infinity"
    assert json.loads(js_number("1); x(); (1")) == "1); x(); (1"


def test_js_regex_keeps_simple_literals_and_quotes_the_rest():
    assert js_regex("^abc", "i") == "/^abc/i"
    assert js_regex("^/api/", "i") == 'RegExp("^/api/", "i")'
    assert js_regex("", "") == 'RegExp("", "")'          # // would be a comment
    assert js_regex("*x", "") == 'RegExp("*x", "")'      # /* would open one
    assert js_regex("a\\", "") == 'RegExp("a\\\\", "")'  # trailing backslash
    assert js_regex("ok", "i); x(); //").startswith("RegExp(")


def test_sh_arg_is_one_word():
    for value in (NS, "a b", "$(touch x)", "`id`", "it's"):
        assert shlex.split("cmd --ns " + sh_arg(value)) == ["cmd", "--ns", value]
    assert sh_arg("shop.orders") == "shop.orders"


def test_hex_id_rejects_anything_but_hex():
    assert hex_id("DEADBEEF") == "DEADBEEF" and hex_id("ab" * 32) == "ab" * 32
    assert hex_id('"); x(); //') is None and hex_id("") is None and hex_id(None) is None


# ------------------------------------------------------------ end to end --

def test_queries_detail_quotes_names_and_shell_hints(hostile):
    rc, out, _ = run(["queries", hostile, "--shape", "DEADBEEF"])
    assert rc == 0
    plan = [l for l in out.splitlines() if "$planCacheStats" in l][0]
    assert call_args(plan, "getSiblingDB") == ["shop"]
    assert call_args(plan, "getCollection") == [COLL]
    settings = [l for l in out.splitlines() if "setQuerySettings" in l][0]
    assert '"%s"' % ("AB" * 32) in settings
    hint = [l for l in out.splitlines() if l.startswith("next:")][0]
    words = shell_words(hint)
    assert words[words.index("--ns") + 1] == NS


def test_a_forged_hash_is_never_put_in_a_command(hostile):
    details = [run(["queries", hostile, "--shape", str(n)])[1] for n in range(1, 4)]
    forged = [d for d in details if "namespace : shop.forged" in d]
    assert len(forged) == 1
    for marker in ("--query-hash", "$planCacheStats", "setQuerySettings"):
        assert marker not in forged[0]


def test_as_explain_quotes_every_value(hostile):
    rc, out, _ = run(["filter", hostile, "--query-hash", "DEADBEEF", "--last", "1",
                      "--as-explain"])
    line = out.strip().splitlines()[-1]
    assert call_args(line, "getCollection") == [COLL]
    assert '.skip("1); db.dropDatabase(); (1")' in line
    assert 'ObjectId("\\"); db.dropDatabase(); (\\"")' in line
    assert 'NumberLong("1); db.dropDatabase(); (1")' in line
    assert 'RegExp("^/api/v1/", "i")' in line
    assert 'RegExp("^ok", "i); x(); //")' in line
    rc, out, _ = run(["filter", hostile, "--query-hash", "CAFEBABE", "--as-explain"])
    assert call_args(out, "distinct") == ['k"); db.dropDatabase(); ("']


def test_a_search_box_regex_stays_a_regex(tmp_path):
    # The most exposed route: an app that turns a user's search text into a
    # regex puts that text in the slow-query log. This pattern is a valid
    # regex for the server, and before 0.8.2 the printed /.../ literal ran
    # db.dropDatabase() when the --as-explain line was pasted into mongosh.
    pattern = "a/+(db.dropDatabase())+/b"
    p = tmp_path / "s.log"
    p.write_text(json.dumps(slow("shop.products", {
        "find": "products", "$db": "shop",
        "filter": {"name": {"$regularExpression": {"pattern": pattern, "options": "i"}}}},
        queryHash="C0FFEE11")) + "\n")
    rc, out, _ = run(["filter", str(p), "--as-explain"])
    assert 'RegExp(%s, "i")' % json.dumps(pattern) in out
    assert "/a/+(" not in out


def test_explain_script_for_an_update_closes_its_brackets(hostile):
    # The update itself used to sit in a trailing // comment, which swallowed
    # the closing bracket of EJSON.stringify( and broke the script.
    rc, out, _ = run(["filter", hostile, "--query-hash", "1234ABCD", "--as-explain",
                      "--explain-script"])
    body = [l for l in out.splitlines() if l and not l.startswith("//")]
    assert len(body) == 1
    assert body[0].startswith("EJSON.stringify(") and body[0].endswith(")")
    assert any(l.startswith("// update predicate; the update itself:")
               for l in out.splitlines())


def test_indexes_hide_command_and_key_are_quoted(tmp_path):
    p = tmp_path / "ix.json"
    p.write_text(json.dumps({
        "db": "", "generatedAt": "2026-12-01T00:00:00Z",
        "collections": {NS: [{"name": "_id_", "key": {"_id": 1}},
                             {"name": INDEX, "key": {FIELD: 1, "a.b": "hashed"}}]},
        "usage": {NS: [{"name": INDEX, "host": "h", "ops": 0,
                        "since": "2026-09-01T00:00:00Z"}]}}))
    rc, out, _ = run(["indexes", str(p), "--json"])
    finding = [f for f in json.loads(out)["findings"] if f["index"] == INDEX][0]
    assert call_args(finding["hideCommand"], "getCollection") == [COLL]
    assert call_args(finding["hideCommand"], "hideIndex") == [INDEX]
    assert finding["key"] == '{ %s: 1, "a.b": "hashed" }' % json.dumps(FIELD)


def test_advise_candidate_quotes_odd_field_names(hostile):
    rc, out, _ = run(["advise", hostile])
    cand = [l for l in out.splitlines() if "candidate" in l and "dropDatabase" not in l
            and FIELD.split('"')[0] in l]
    assert cand and json.dumps(FIELD) in cand[0]


def test_demo_hints_keep_an_odd_path_as_one_word(tmp_path):
    rc, out, err = run(["demo", "-o", "my logs;touch PWNED.log"], cwd=str(tmp_path))
    hints = [l.strip() for l in err.splitlines() if l.strip().startswith("mdbkit ")]
    assert hints
    for h in hints:
        assert shlex.split(h)[2] == "my logs;touch PWNED.log"


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_printed_mongosh_parses_as_javascript(hostile):
    """With node available, check the printed lines really are valid JS."""
    rc, out, _ = run(["filter", hostile, "--as-explain", "--explain-script"])
    res = subprocess.run(["node", "--check", "-"], input=out, capture_output=True,
                         text=True)
    assert res.returncode == 0, res.stderr
