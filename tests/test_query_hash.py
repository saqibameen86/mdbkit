"""Issue #1: trace a query shape back to its full log lines with mongod's
own hashes. On real 7.0.43 (queryHash), 9.0.2 (queryHash, its 8.0 name
planCacheShapeHash, planCacheKey and queryShapeHash) and mongos logs."""

import contextlib
import io
import json
import os

import pytest

from mdbkit.cli import main

REAL = os.path.join(os.path.dirname(__file__), "fixtures", "real")
LOG90 = os.path.join(REAL, "mongod-9.0.2.log")
LOG70 = os.path.join(REAL, "mongod-7.0.43.log")
MONGOS = os.path.join(REAL, "sharded", "9.0.2", "manual", "mongos-mongos.log")


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = main(argv)
        except SystemExit as exc:
            rc = exc.code
    return rc, out.getvalue(), err.getvalue()


def rows(out):
    return [l for l in out.splitlines() if l.startswith("shop.")]


def test_the_table_shows_each_shapes_query_hash():
    rc, out, _ = run(["queries", LOG90])
    assert rc == 0 and "queryHash" in out
    where = [l for l in rows(out) if "{} [$where]" in l][0]
    assert "A1D9218B" in where
    # an EXPRESS lookup by a unique index has no plan cache entry, so no hash
    assert [l for l in rows(out) if "{email:eq}" in l][0].split()[-2] == "-"


def test_before_80_the_field_is_called_queryhash_and_is_read_too():
    rc, out, _ = run(["queries", LOG70])
    hashes = [l.split()[-2] for l in rows(out)]
    assert any(len(h) == 8 and h != "-" for h in hashes)


@pytest.mark.parametrize("ref", ["A1D9218B", "a1d9218b", "FEC5F3B7",
                                 "218065CD9ABD6942"])
def test_shape_detail_by_hash_key_or_shape_hash_prefix(ref):
    rc, out, _ = run(["queries", LOG90, "--shape", ref])
    assert rc == 0
    assert "$where" in out and "mdbkit filter <log> --query-hash A1D9218B" in out


def test_an_all_digit_hash_is_a_hash_not_a_row_number():
    rc, out, err = run(["queries", LOG90, "--shape", "08260234"])
    assert rc == 0 and "sort:{total:-1}" in out, err


def test_a_hash_that_is_not_in_the_log():
    rc, _, err = run(["queries", LOG90, "--shape", "DEADBEEF"])
    assert rc == 2 and "no slow operation" in err


def test_filter_returns_the_full_log_lines_for_a_hash():
    rc, out, _ = run(["filter", LOG90, "--query-hash", "08260234"])
    lines = [json.loads(l) for l in out.splitlines()]
    assert rc == 0 and len(lines) == 6
    assert all(l["attr"]["queryHash"] == "08260234" for l in lines)
    # the find that opened the cursor and the getMores that read it
    assert {"find", "getMore"} == {next(iter(l["attr"]["command"])) for l in lines}


def test_filter_by_plan_cache_key_and_as_explain():
    rc, out, _ = run(["filter", LOG90, "--query-hash", "fec5f3b7", "--last", "1",
                      "--as-explain"])
    assert rc == 0 and out.startswith('db.getSiblingDB("shop")')


def test_filter_with_an_unknown_hash_prints_nothing():
    rc, out, err = run(["filter", LOG90, "--query-hash", "DEADBEEF"])
    assert rc == 0 and out == "" and "matched 0" in err


def test_json_has_every_identifier():
    rc, out, _ = run(["queries", LOG90, "--json"])
    shape = [s for s in json.loads(out) if "A1D9218B" in s["planCacheShapeHashes"]][0]
    assert shape["planCacheKeys"] == {"FEC5F3B7": 1}
    assert len(next(iter(shape["queryShapeHashes"]))) == 64


def test_the_router_table_shows_the_hash_too():
    rc, out, _ = run(["queries", MONGOS])
    assert rc == 0 and "queryHash" in out and "9AD17EBD" in out


# A real 9.0.8 cluster (mdbkit lab --shards 2), December 2026: the mongos
# log, and one shard's.
C908 = os.path.join(REAL, "sharded", "9.0.8")


def test_a_router_hash_finds_the_same_query_on_the_shard():
    rc, out, _ = run(["queries", os.path.join(C908, "mongos-stopped.log.gz")])
    assert "F52B10EB" in [l for l in rows(out) if "sort:{createdAt:-1}" in l][0]
    rc, out, _ = run(["queries", os.path.join(C908, "shard2.log.gz"), "--shape", "F52B10EB"])
    assert rc == 0 and "{createdAt:gt, status:eq} sort:{createdAt:-1}" in out
    assert "COLLSCAN" in out                    # the plan lives on the shard


def test_members_that_were_stopped_are_not_a_crash():
    """The cluster was stopped; the mongos, stopped last, lost every member
    with InterruptedAtShutdown first. 0.8.0 called that CRIT."""
    from mdbkit.triage import run_triage
    f, _, _ = run_triage(os.path.join(C908, "mongos-stopped.log.gz"), window_min=0,
                         no_sysprobe=True)
    m = {x.title: x for x in f}["Members unreachable"]
    assert m.severity == "WARN"
    assert "All of them were shutting down when first lost" in m.detail


# A real update line from 9.0.8, logged by the WRITE component. --as-explain
# printed nothing for every such line (7.0 to 9.0) before 0.8.1.
UPDATE_908 = '{"t":{"$date":"2026-12-01T18:38:03.935+05:30"},"s":"I",  "c":"WRITE",    "id":51803,   "ctx":"conn28","msg":"Slow query","attr":{"type":"update","isFromUserConnection":true,"isFromPriorityPortConnection":false,"ns":"shop.orders","collectionType":"normal","appName":"mongosh 2.14.3","queryShapeHash":"2D9B6F8B4677B5EF30DCFC80734249C5AE92CD6815A1B68664F0DA7A0D8020DD","command":{"q":{"customerId":"cust-14"},"u":{"$set":{"touched":{"$date":"2026-12-01T13:08:03.920Z"}}},"multi":true,"upsert":false},"opid":58503,"planSummary":"COLLSCAN","planningTimeMicros":115,"totalOplogSlotDurationMicros":1139,"keysExamined":0,"docsExamined":20000,"nMatched":4,"nModified":4,"nUpserted":0,"keysInserted":0,"keysDeleted":0,"numYields":1,"planCacheShapeHash":"7A3FB8B1","queryHash":"7A3FB8B1","planCacheKey":"C6388548","planRanker":"none","locks":{"Global":{"acquireCount":{"w":2}},"Database":{"acquireCount":{"w":2}},"Collection":{"acquireCount":{"w":2}}},"flowControl":{"acquireCount":2},"storage":{"timeWaitingMicros":{"storageEngineMicros":45}},"cpuNanos":9201784,"remote":"127.0.0.1:55486","queues":{"ingress":{"admissions":1,"totalTimeQueuedMicros":0},"ingress_request":{},"execution":{"admissions":3,"totalTimeQueuedMicros":0},"writeThrottle":{}},"workingMillis":13,"durationMillis":13}}'


def test_as_explain_rebuilds_a_real_write_level_update(tmp_path):
    p = tmp_path / "u.log"
    p.write_text(UPDATE_908 + "\n")
    rc, out, _ = run(["filter", str(p), "--as-explain"])
    assert rc == 0
    assert out.startswith('db.getSiblingDB("shop").getCollection("orders").find({ "customerId": "cust-14" })')
    assert '.updateMany({ "customerId": "cust-14" }, { "$set": { "touched": ISODate(' in out


def test_as_explain_rebuilds_a_write_level_delete(tmp_path):
    d = json.loads(UPDATE_908)
    d["attr"]["type"] = "remove"
    d["attr"]["command"] = {"q": {"customerId": "cust-1"}, "limit": 1}
    p = tmp_path / "d.log"
    p.write_text(json.dumps(d) + "\n")
    rc, out, _ = run(["filter", str(p), "--as-explain"])
    assert '.find({ "customerId": "cust-1" })' in out and '.deleteOne({ "customerId": "cust-1" })' in out
