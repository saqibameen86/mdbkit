"""Aggregation of parsed log entries into DBA-useful summaries.

Three analyses, mirroring the most-used mtools workflows:

* summarize      -> `mdbkit loginfo`  (like mloginfo)
* QueryAggregator -> `mdbkit queries` (like mloginfo --queries)
* ConnectionAggregator -> `mdbkit connections` (like mloginfo --connections)
"""

from __future__ import annotations

import math
from collections import Counter, OrderedDict, defaultdict
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .parser import (
    ID_AUTH_FAIL,
    ID_AUTH_OK,
    ID_AUTH_OK_ALT,
    ID_BUILD_INFO,
    ID_CLIENT_METADATA,
    ID_CONN_ACCEPTED,
    ID_CONN_ENDED,
    ID_SLOW_IN_PROGRESS,
    ID_STARTUP,
    LogEntry,
    num,
    text,
)


def _d(value) -> dict:
    """A sub-document that might not be a document."""
    return value if isinstance(value, dict) else {}

# ---------------------------------------------------------------------------
# Query shape extraction
# ---------------------------------------------------------------------------

# Operators that keep equality semantics for index purposes.
EQUALITY_OPS = {"$eq", "$in"}
RANGE_OPS = {"$gt", "$gte", "$lt", "$lte"}
LOW_SELECTIVITY_OPS = {"$ne", "$nin", "$exists", "$not"}
SPECIAL_OPS = {"$text", "$where", "$expr", "$geoWithin", "$geoIntersects", "$near", "$nearSphere"}


@dataclass(frozen=True)
class QueryShape:
    """A literal-free signature of a query: what fields, which operators, what sort."""

    ns: str
    operation: str
    filter_fields: Tuple[Tuple[str, Tuple[str, ...]], ...]  # ((path, (ops...)), ...)
    sort_fields: Tuple[Tuple[str, int], ...]  # ((path, direction), ...)
    flags: Tuple[str, ...] = ()  # e.g. ("$or", "$text")

    def pretty(self) -> str:
        parts = []
        for path, ops in self.filter_fields:
            parts.append(f"{path}:{'|'.join(o.lstrip('$') for o in ops)}")
        text = "{" + ", ".join(parts) + "}"
        if self.sort_fields:
            text += " sort:{" + ", ".join(f"{p}:{d}" for p, d in self.sort_fields) + "}"
        if self.flags:
            text += " [" + ",".join(self.flags) + "]"
        return text


def _walk_filter(node, prefix: str, out: Dict[str, set], flags: set, depth: int = 0):
    """Recursively collect (field path -> operator set) from a filter document."""
    if depth > 12 or not isinstance(node, dict):
        return
    for key, value in node.items():
        if key in ("$and",):
            if isinstance(value, list):
                for sub in value:
                    _walk_filter(sub, prefix, out, flags, depth + 1)
        elif key in ("$or", "$nor"):
            flags.add(key)
            if isinstance(value, list):
                for sub in value:
                    _walk_filter(sub, prefix, out, flags, depth + 1)
        elif key in SPECIAL_OPS:
            flags.add(key)
        elif key.startswith("$"):
            # An operator appearing at document level we don't model; note it.
            flags.add(key)
        else:
            path = f"{prefix}.{key}" if prefix else key
            if isinstance(value, dict):
                ops = {op for op in value.keys() if op.startswith("$")}
                if ops:
                    out[path].update(ops)
                    inner = value.get("$elemMatch")
                    if isinstance(inner, dict):
                        _walk_filter(inner, path, out, flags, depth + 1)
                    if "$regex" in ops:
                        flags.add("$regex")
                else:
                    # Sub-document equality match on the whole object.
                    out[path].add("$eq")
            else:
                out[path].add("$eq")


def extract_shape(entry: LogEntry) -> Optional[QueryShape]:
    """Build a QueryShape from a 'Slow query' log entry, or None if not applicable."""
    attr = entry.attr
    command = attr.get("command") if isinstance(attr.get("command"), dict) else {}
    op_type = attr.get("type", "")

    ns = text(attr.get("ns"))
    if (not ns or ns.endswith(".$cmd") or ns.endswith(".")) and command:
        coll = (command.get("find") or command.get("aggregate")
                or command.get("update") or command.get("delete")
                or command.get("insert") or command.get("findAndModify")
                or command.get("count") or command.get("distinct") or "")
        db = text(command.get("$db"))
        coll = text(coll)
        if db and coll:
            ns = f"{db}.{coll}"

    filter_doc: dict = {}
    sort_doc: dict = {}
    operation = "unknown"

    if "find" in command:
        operation = "find"
        filter_doc = command.get("filter") or {}
        sort_doc = command.get("sort") or {}
    elif "aggregate" in command:
        operation = "aggregate"
        pipeline = command.get("pipeline")
        pipeline = pipeline if isinstance(pipeline, list) else []
        for stage in pipeline:
            if not isinstance(stage, dict):
                continue
            if "$match" in stage and not filter_doc:
                filter_doc = stage["$match"] or {}
            elif "$sort" in stage and not sort_doc:
                sort_doc = stage["$sort"] or {}
            elif filter_doc or sort_doc:
                break  # only leading $match/$sort benefit from an index
    elif "count" in command:
        operation = "count"
        filter_doc = command.get("query") or {}
    elif "distinct" in command:
        operation = "distinct"
        filter_doc = command.get("query") or {}
    elif "getMore" in command:
        # Real logs carry the query that opened the cursor next to the
        # command (attr.originatingCommand), not inside it; older captures
        # and some tools nest it. Without it every getMore is shape "{}".
        origin = attr.get("originatingCommand")
        if not isinstance(origin, dict):
            origin = command.get("originatingCommand")
        if isinstance(origin, dict):
            fake = LogEntry(
                ts=entry.ts, severity=entry.severity, component=entry.component,
                msg_id=entry.msg_id, ctx=entry.ctx, msg=entry.msg,
                attr={"ns": ns, "command": origin},
            )
            shape = extract_shape(fake)
            if shape:
                return QueryShape(shape.ns, "getMore(" + shape.operation + ")",
                                  shape.filter_fields, shape.sort_fields, shape.flags)
        operation = "getMore"
    elif "update" in command and isinstance(command.get("updates"), list):
        operation = "update"
        first = command["updates"][0] if command["updates"] else {}
        if isinstance(first, dict):
            filter_doc = first.get("q") or {}
    elif "delete" in command and isinstance(command.get("deletes"), list):
        operation = "delete"
        first = command["deletes"][0] if command["deletes"] else {}
        if isinstance(first, dict):
            filter_doc = first.get("q") or {}
    elif op_type in ("update", "remove"):
        operation = op_type
        filter_doc = command.get("q") or {}
    elif "findAndModify" in command:
        operation = "findAndModify"
        filter_doc = command.get("query") or {}
        sort_doc = command.get("sort") or {}
    elif "insert" in command or op_type == "insert":
        operation = "insert"
    elif command:
        operation = next(iter(command.keys()), "unknown")

    fields: Dict[str, set] = defaultdict(set)
    flags: set = set()
    _walk_filter(filter_doc, "", fields, flags)

    filter_fields = tuple(sorted((p, tuple(sorted(ops))) for p, ops in fields.items()))
    sort_fields = tuple(
        (k, int(v) if isinstance(v, (int, float)) else 1) for k, v in sort_doc.items()
    ) if isinstance(sort_doc, dict) else ()

    return QueryShape(ns=ns, operation=operation, filter_fields=filter_fields,
                      sort_fields=sort_fields, flags=tuple(sorted(flags)))


# ---------------------------------------------------------------------------
# Slow query aggregation
# ---------------------------------------------------------------------------

@dataclass
class ShapeStats:
    shape: QueryShape
    count: int = 0
    durations: List[int] = field(default_factory=list)
    docs_examined: int = 0
    keys_examined: int = 0
    n_returned: int = 0
    collscan: bool = False
    in_memory_sort: bool = False
    plan_summaries: Counter = field(default_factory=Counter)
    app_names: Counter = field(default_factory=Counter)
    first_ts: object = None
    last_ts: object = None
    example: str = ""
    # MongoDB 8.0+: workingMillis excludes time spent waiting for execution
    # tickets, locks and flow control, so durationMillis - workingMillis is
    # the time an operation spent waiting rather than working.
    timed_count: int = 0          # occurrences that carried workingMillis
    timed_total_ms: int = 0       # their durationMillis
    working_ms: int = 0           # their workingMillis
    queued_us: int = 0            # queues.*.totalTimeQueuedMicros
    # MongoDB 8.0+ server-computed identifiers for this shape.
    query_shape_hashes: Counter = field(default_factory=Counter)
    plan_cache_hashes: Counter = field(default_factory=Counter)
    plan_cache_keys: Counter = field(default_factory=Counter)
    query_frameworks: Counter = field(default_factory=Counter)
    # Disk spilling: hasSortStage+usedDisk on older versions, <stage>Spills
    # counters from 8.1.
    spills: int = 0
    spilled_bytes: int = 0
    # MongoDB 8.3+: tracked memory per operation.
    peak_mem_bytes: int = 0
    cpu_nanos: int = 0
    # mongos (router) lines: how many shards each execution went to, time
    # spent waiting on the shards, and routing-table lookups.
    shard_counts: Counter = field(default_factory=Counter)
    remote_wait_ms: int = 0
    routing_ms: int = 0
    # Executions that failed (ok: 0), by MongoDB error name.
    errors: Counter = field(default_factory=Counter)

    def add(self, entry: LogEntry):
        attr = entry.attr
        self.count += 1
        app = attr.get("appName")
        if app:
            self.app_names[text(app)] += 1
        if entry.ts is not None:
            if self.first_ts is None:
                self.first_ts = entry.ts
            self.last_ts = entry.ts
        duration = int(max(0, num(attr.get("durationMillis"))))
        self.durations.append(duration)
        self.docs_examined += int(max(0, num(attr.get("docsExamined"))))
        self.keys_examined += int(max(0, num(attr.get("keysExamined"))))
        n = attr.get("nreturned")
        if n is None:
            n = attr.get("nMatched")
        if n is None:
            n = attr.get("ndeleted", attr.get("nDeleted"))
        self.n_returned += int(max(0, num(n)))
        plan = text(attr.get("planSummary"))
        if plan:
            self.plan_summaries[plan] += 1
            if "COLLSCAN" in plan:
                self.collscan = True
        if attr.get("hasSortStage") is True:
            self.in_memory_sort = True

        if "workingMillis" in attr:
            working = int(max(0, num(attr.get("workingMillis"))))
            self.timed_count += 1
            self.timed_total_ms += duration
            self.working_ms += min(working, duration) if duration else working
        for queue in _d(attr.get("queues")).values():
            self.queued_us += int(max(0, num(_d(queue).get(
                "totalTimeQueuedMicros"))))

        for key, bucket in (("queryShapeHash", self.query_shape_hashes),
                            ("planCacheShapeHash", self.plan_cache_hashes),
                            ("planCacheKey", self.plan_cache_keys),
                            ("queryFramework", self.query_frameworks)):
            value = attr.get(key)
            if key == "planCacheShapeHash" and value is None:
                value = attr.get("queryHash")       # pre-8.0 name
            if value:
                bucket[text(value)] += 1

        if attr.get("usedDisk") is True:
            self.spills += 1
        for key, value in attr.items():
            if key.endswith("Spills"):
                self.spills += int(max(0, num(value)))
            elif key.endswith("SpilledBytes"):
                self.spilled_bytes += int(max(0, num(value)))
        self.peak_mem_bytes = max(self.peak_mem_bytes,
                                  int(max(0, num(attr.get("peakTrackedMemBytes")))))
        self.cpu_nanos += int(max(0, num(attr.get("cpuNanos"))))
        if "nShards" in attr:
            self.shard_counts[int(max(0, num(attr.get("nShards"))))] += 1
        if "remoteOpWaitMillis" in attr:
            wait = int(max(0, num(attr.get("remoteOpWaitMillis"))))
            self.remote_wait_ms += min(wait, duration) if duration else wait
        for key, value in attr.items():
            if key.startswith("catalogCache") and key.endswith("DurationMillis"):
                self.routing_ms += int(max(0, num(value)))
        err = attr.get("errName")
        if err:
            self.errors[text(err)] += 1
        if not self.example:
            self.example = entry.raw[:2000]

    @property
    def waiting_ms(self) -> int:
        """Time spent waiting (tickets, locks, flow control), 8.0+ only."""
        return max(0, self.timed_total_ms - self.working_ms)

    @property
    def waiting_pct(self) -> Optional[float]:
        if not self.timed_total_ms:
            return None
        return 100.0 * self.waiting_ms / self.timed_total_ms

    @property
    def routed(self) -> bool:
        """True for a mongos (router) shape: it records nShards."""
        return bool(self.shard_counts)

    @property
    def max_shards(self) -> int:
        return max(self.shard_counts) if self.shard_counts else 0

    @property
    def query_hash(self) -> str:
        """The queryHash (planCacheShapeHash from 8.0) seen most often for
        this shape, as the table shows it: "-" if the log has none, and
        "+N" when mongod gave the shape more than one."""
        if not self.plan_cache_hashes:
            return "-"
        top = self.plan_cache_hashes.most_common(1)[0][0]
        more = len(self.plan_cache_hashes) - 1
        return top if not more else "%s+%d" % (top, more)

    def has_hash(self, wanted: str) -> bool:
        """Whether any line of this shape carried this queryHash,
        planCacheShapeHash, planCacheKey or queryShapeHash (case ignored; a
        queryShapeHash may be given by its first 8+ characters)."""
        wanted = wanted.strip().upper()
        for bucket in (self.plan_cache_hashes, self.plan_cache_keys):
            if any(h.upper() == wanted for h in bucket):
                return True
        return len(wanted) >= 8 and any(h.upper().startswith(wanted)
                                        for h in self.query_shape_hashes)

    def all_shard_runs(self, total_shards: int) -> int:
        """Executions sent to every shard (scatter-gather)."""
        if total_shards < 2:
            return 0
        return sum(n for k, n in self.shard_counts.items() if k >= total_shards)

    # -- derived metrics ---------------------------------------------------
    @property
    def total_ms(self) -> int:
        return sum(self.durations)

    @property
    def mean_ms(self) -> float:
        return self.total_ms / self.count if self.count else 0.0

    @property
    def max_ms(self) -> int:
        return max(self.durations) if self.durations else 0

    @property
    def p95_ms(self) -> int:
        if not self.durations:
            return 0
        ordered = sorted(self.durations)
        idx = max(0, math.ceil(0.95 * len(ordered)) - 1)
        return ordered[idx]

    @property
    def scan_ratio(self) -> float:
        """docsExamined per document returned — the classic inefficiency signal."""
        return self.docs_examined / self.n_returned if self.n_returned else float(
            self.docs_examined or 0
        )

    def to_dict(self) -> dict:
        return {
            "ns": self.shape.ns,
            "operation": self.shape.operation,
            "shape": self.shape.pretty(),
            "count": self.count,
            "totalMs": self.total_ms,
            "meanMs": round(self.mean_ms, 1),
            "maxMs": self.max_ms,
            "p95Ms": self.p95_ms,
            "docsExamined": self.docs_examined,
            "keysExamined": self.keys_examined,
            "nReturned": self.n_returned,
            "scanRatio": round(self.scan_ratio, 1),
            "collscan": self.collscan,
            "inMemorySort": self.in_memory_sort,
            "planSummaries": dict(self.plan_summaries),
            "appNames": dict(self.app_names.most_common()),
            "firstSeen": self.first_ts.isoformat() if self.first_ts else None,
            "lastSeen": self.last_ts.isoformat() if self.last_ts else None,
            "workingMs": self.working_ms if self.timed_count else None,
            "waitingMs": self.waiting_ms if self.timed_count else None,
            "waitingPct": (round(self.waiting_pct, 1)
                           if self.waiting_pct is not None else None),
            "queuedMicros": self.queued_us or None,
            "queryShapeHashes": dict(self.query_shape_hashes.most_common()),
            "planCacheShapeHashes": dict(self.plan_cache_hashes.most_common()),
            "planCacheKeys": dict(self.plan_cache_keys.most_common()),
            "queryFrameworks": dict(self.query_frameworks),
            "spills": self.spills,
            "spilledBytes": self.spilled_bytes,
            "peakTrackedMemBytes": self.peak_mem_bytes or None,
            "cpuNanos": self.cpu_nanos or None,
            "nShards": ({str(k): v for k, v in sorted(self.shard_counts.items())}
                        if self.shard_counts else None),
            "remoteOpWaitMs": self.remote_wait_ms if self.shard_counts else None,
            "routingLookupMs": self.routing_ms or None,
            "errors": dict(self.errors) or None,
        }


class BatchDedup:
    """Recognise the second log line of one slow write.

    MongoDB logs a slow update or delete twice: a WRITE entry for the
    statement (with docsExamined and the plan) and then a COMMAND entry for
    the whole batch (ns "<db>.$cmd", command {update: <coll>, updates: [...]})
    on the same connection. Counting both doubles every write's count and
    time. The WRITE line is kept; the batch line that follows it is the
    duplicate.

    Lines are paired by connection and collection, not opid: 9.0 logs an
    opid on both lines, 8.0 and earlier on neither. A connection runs its
    operations one at a time, so the batch line always follows its WRITE
    lines.
    """

    BATCH_COMMANDS = ("update", "delete")

    def __init__(self, remember: int = 20000):
        self.remember = remember
        self._pending: "OrderedDict[str, str]" = OrderedDict()   # ctx -> ns

    def is_duplicate(self, entry: LogEntry) -> bool:
        ctx = entry.ctx or ""
        if entry.component == "WRITE":
            ns = text(entry.attr.get("ns"))
            if ctx and ns:
                self._pending[ctx] = ns
                self._pending.move_to_end(ctx)
                if len(self._pending) > self.remember:
                    self._pending.popitem(last=False)
            return False
        pending = self._pending.pop(ctx, None)
        if pending is None or entry.component != "COMMAND":
            return False
        cmd = entry.attr.get("command")
        if not isinstance(cmd, dict):
            return False
        for name in self.BATCH_COMMANDS:
            coll = cmd.get(name)
            if isinstance(coll, str) and name + "s" in cmd:
                db = text(cmd.get("$db")) or text(entry.attr.get("ns")).split(".", 1)[0]
                return pending == "%s.%s" % (db, coll)
        return False


# Cluster administration a mongos logs as slow operations. Their time belongs
# to migrations and DDL, which triage reports on its own.
SHARDING_ADMIN_OPS = frozenset({
    "moveRange", "moveChunk", "split", "splitChunk", "shardCollection",
    "enableSharding", "addShard", "removeShard", "reshardCollection",
    "refineCollectionShardKey", "balancerStart", "balancerStop",
    "balancerStatus", "mergeChunks", "mergeAllChunksOnShard",
    "configureCollectionBalancing", "unshardCollection", "moveCollection",
    "cleanupOrphaned", "_flushRoutingTableCacheUpdates", "flushRouterConfig",
    "transitionToDedicatedConfigServer", "transitionFromDedicatedConfigServer",
    "addShardToZone", "removeShardFromZone", "updateZoneKeyRange",
})


class QueryAggregator:
    NOISE_OPS = frozenset({
        "hello", "isMaster", "ismaster", "ping", "endSessions", "saslStart",
        "saslContinue", "buildInfo", "getParameter", "serverStatus", "getLog",
        "replSetGetStatus", "connPoolStats", "getCmdLineOpts", "whatsmyuri",
        "logout", "killCursors", "listCollections", "listIndexes",
        "listDatabases", "getFreeMonitoringStatus", "dbStats", "collStats",
        "top", "currentOp", "profile", "hostInfo", "createIndexes",
        # DDL and internal replication coordination — not workload queries
        "create", "drop", "dropDatabase", "createUser", "renameCollection",
        "voteCommitIndexBuild", "voteAbortIndexBuild", "replSetInitiate",
        "replSetUpdatePosition", "replSetHeartbeat", "_flushRoutingTableCacheUpdates",
        "appendOplogNote", "setFeatureCompatibilityVersion",
    })

    # MongoDB-internal databases: their traffic is server housekeeping, not
    # the user workload a DBA is triaging.
    SYSTEM_DBS = frozenset({"local", "config", "admin"})

    def __init__(self, min_ms: int = 0, include_system: bool = False):
        self.min_ms = min_ms
        self.include_system = include_system
        self.shapes: Dict[QueryShape, ShapeStats] = {}
        self.skipped_system = 0
        self.dedup = BatchDedup()

    @classmethod
    def is_system_ns(cls, ns: str) -> bool:
        if not ns:
            return False
        db = ns.split(".", 1)[0]
        return db in cls.SYSTEM_DBS or ".system." in ns

    def consume(self, entry: LogEntry):
        if not entry.is_slow_query:
            return
        if self.dedup.is_duplicate(entry):
            return
        if num(entry.attr.get("durationMillis")) < self.min_ms:
            return
        shape = extract_shape(entry)
        if shape is None:
            return
        # Slow inserts stay in: no index can fix them, but a 3 s insert is
        # still a latency problem (lock waits, write concern, disk), and on
        # 8.0+ the executing/waiting split says which.
        if not shape.ns:
            # Commands not run against any collection (e.g. a driver
            # handshake probing for an unknown command). Not a query shape.
            return
        if shape.operation in SHARDING_ADMIN_OPS or shape.operation.startswith("_shardsvr") \
                or shape.operation.startswith("_configsvr"):
            return
        if shape.operation in self.NOISE_OPS and not shape.filter_fields:
            return
        if not self.include_system and self.is_system_ns(shape.ns):
            self.skipped_system += 1
            return
        # Batched update/delete at COMMAND level often omits the per-op q;
        # the paired WRITE entry carries the real shape and metrics.
        if (shape.operation in ("update", "delete") and not shape.filter_fields
                and entry.component == "COMMAND"):
            return
        stats = self.shapes.get(shape)
        if stats is None:
            stats = self.shapes[shape] = ShapeStats(shape=shape)
        stats.add(entry)

    def results(self, sort_by: str = "totalMs", limit: int = 0) -> List[ShapeStats]:
        keymap = {
            "duration": lambda s: s.total_ms,
            "totalMs": lambda s: s.total_ms,
            "count": lambda s: s.count,
            "mean": lambda s: s.mean_ms,
            "max": lambda s: s.max_ms,
            "docsExamined": lambda s: s.docs_examined,
            "scanRatio": lambda s: s.scan_ratio,
        }
        key = keymap.get(sort_by, keymap["totalMs"])
        ordered = sorted(self.shapes.values(), key=key, reverse=True)
        return ordered[:limit] if limit else ordered


# ---------------------------------------------------------------------------
# Connections
# ---------------------------------------------------------------------------

def _ip_of(remote) -> str:
    remote = text(remote)
    return remote.rsplit(":", 1)[0] if remote else "unknown"


@dataclass
class UserActivity:
    """What the log knows about one authenticated principal."""
    user: str
    auth_db: str = ""
    successes: int = 0
    failures: int = 0
    first_seen: Optional[object] = None
    last_seen: Optional[object] = None
    ips: Counter = field(default_factory=Counter)
    apps: Counter = field(default_factory=Counter)
    last_error: str = ""

    def to_dict(self) -> dict:
        return {
            "user": self.user, "authDb": self.auth_db,
            "successes": self.successes, "failures": self.failures,
            "firstSeen": self.first_seen.isoformat() if self.first_seen else None,
            "lastSeen": self.last_seen.isoformat() if self.last_seen else None,
            "sourceIps": dict(self.ips.most_common()),
            "appNames": dict(self.apps.most_common()),
            "lastError": self.last_error,
        }


@dataclass
class ConnectionReport:
    accepted: Counter = field(default_factory=Counter)
    ended: Counter = field(default_factory=Counter)
    app_names: Counter = field(default_factory=Counter)
    drivers: Counter = field(default_factory=Counter)
    peak_count: int = 0
    last_seen: Dict[str, object] = field(default_factory=dict)   # ip -> ts
    first_seen: Dict[str, object] = field(default_factory=dict)
    ip_apps: defaultdict = field(default_factory=lambda: defaultdict(Counter))
    users: Dict[str, UserActivity] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "totalAccepted": sum(self.accepted.values()),
            "totalEnded": sum(self.ended.values()),
            "peakConnectionCount": self.peak_count,
            "byIp": [
                {"ip": ip, "accepted": n, "ended": self.ended.get(ip, 0),
                 "appNames": dict(self.ip_apps.get(ip, Counter()).most_common(3)),
                 "firstSeen": (self.first_seen[ip].isoformat()
                               if self.first_seen.get(ip) else None),
                 "lastSeen": (self.last_seen[ip].isoformat()
                              if self.last_seen.get(ip) else None)}
                for ip, n in self.accepted.most_common()
            ],
            "byUser": [u.to_dict() for u in sorted(
                self.users.values(),
                key=lambda x: (x.successes + x.failures), reverse=True)],
            "appNames": dict(self.app_names.most_common()),
            "drivers": dict(self.drivers.most_common()),
        }


class ConnectionAggregator:
    """Connection churn, plus who authenticated and when.

    'Did that user ever connect, and when last?' is one of the first
    questions during an access incident, and the answer is in the log.
    """

    AUTH_OK_TEXT = ("authentication succeeded", "successfully authenticated")
    AUTH_FAIL_TEXT = ("authentication failed",)

    def __init__(self):
        self.report = ConnectionReport()
        self._conn_ip: Dict[str, str] = {}   # ctx -> ip, to attribute apps

    def _touch_ip(self, ip: str, ts):
        if ts is None or not ip:
            return
        r = self.report
        if ip not in r.first_seen:
            r.first_seen[ip] = ts
        r.last_seen[ip] = ts

    def _user(self, name: str) -> UserActivity:
        u = self.report.users.get(name)
        if u is None:
            u = self.report.users[name] = UserActivity(user=name)
        return u

    def consume(self, entry: LogEntry):
        attr = entry.attr
        msg_l = entry.msg.lower()

        if entry.msg_id == ID_CONN_ACCEPTED:
            ip = _ip_of(attr.get("remote", ""))
            self.report.accepted[ip] += 1
            self._touch_ip(ip, entry.ts)
            if entry.attr.get("connectionId") is not None:
                self._conn_ip["conn%s" % attr.get("connectionId")] = ip
            self.report.peak_count = max(
                self.report.peak_count, int(num(attr.get("connectionCount"))))
        elif entry.msg_id == ID_CONN_ENDED:
            ip = _ip_of(attr.get("remote", ""))
            self.report.ended[ip] += 1
            self._touch_ip(ip, entry.ts)
            self.report.peak_count = max(
                self.report.peak_count, int(num(attr.get("connectionCount"))))
        elif entry.msg_id == ID_CLIENT_METADATA:
            doc = _d(attr.get("doc"))
            app = _d(doc.get("application")).get("name")
            app = text(app) if app else app
            remote = attr.get("remote")
            if remote:
                ip = _ip_of(remote)
            else:
                # _ip_of("") returns "unknown" (truthy), so it cannot be used
                # as the "no remote" test: fall back to the IP recorded when
                # this connection was accepted.
                ip = self._conn_ip.get(entry.ctx) or "unknown"
            if app:
                self.report.app_names[app] += 1
                if ip:
                    self.report.ip_apps[ip][app] += 1
            driver = _d(doc.get("driver")).get("name")
            driver = text(driver) if driver else driver
            if driver:
                self.report.drivers[driver] += 1
            self._touch_ip(ip, entry.ts)
        elif (entry.msg_id in (ID_AUTH_OK, ID_AUTH_OK_ALT)
              or any(t in msg_l for t in self.AUTH_OK_TEXT)):
            self._auth(entry, ok=True)
        elif entry.msg_id == ID_AUTH_FAIL or any(
                t in msg_l for t in self.AUTH_FAIL_TEXT):
            self._auth(entry, ok=False)

    def _auth(self, entry: LogEntry, ok: bool):
        attr = entry.attr
        name = (attr.get("principalName") or attr.get("user")
                or attr.get("principal") or "")
        if not name:
            return
        u = self._user(str(name))
        u.auth_db = str(attr.get("authenticationDatabase")
                        or attr.get("db") or u.auth_db)
        ip = _ip_of(str(attr.get("remote") or attr.get("client") or ""))
        if ip:
            u.ips[ip] += 1
            app = self.report.ip_apps.get(ip)
            if app:
                for a_name, n in app.items():
                    u.apps[a_name] += 0 if u.apps.get(a_name) else n
        if entry.ts is not None:
            if u.first_seen is None:
                u.first_seen = entry.ts
            u.last_seen = entry.ts
        if ok:
            u.successes += 1
        else:
            u.failures += 1
            err = attr.get("error")
            if isinstance(err, dict):
                u.last_error = str(err.get("codeName") or err.get("errmsg") or "")
            elif err:
                u.last_error = str(err)[:80]


# ---------------------------------------------------------------------------
# Whole-log summary (loginfo)
# ---------------------------------------------------------------------------

@dataclass
class LogSummary:
    versions: List[str] = field(default_factory=list)
    startups: int = 0
    host_info: List[str] = field(default_factory=list)
    severity_counts: Counter = field(default_factory=Counter)
    component_counts: Counter = field(default_factory=Counter)
    slow_queries: int = 0
    user_slow_queries: int = 0
    slowest_ms: int = 0          # on user namespaces only
    slow_in_progress: int = 0
    connections_accepted: int = 0
    warnings: int = 0
    errors: int = 0
    role: Optional[str] = None           # mongos, shard, config, replica, standalone
    repl_set: Optional[str] = None
    config_set: Optional[str] = None
    migrations: Optional[dict] = None

    def to_dict(self) -> dict:
        return {
            "role": self.role,
            "replicaSet": self.repl_set,
            "configServers": self.config_set,
            "migrations": self.migrations,
            "startups": self.startups,
            "versions": self.versions,
            "hosts": self.host_info,
            "slowQueries": self.slow_queries,
            "userSlowQueries": self.user_slow_queries,
            "slowInProgress": self.slow_in_progress,
            "slowestMs": self.slowest_ms,
            "connectionsAccepted": self.connections_accepted,
            "warnings": self.warnings,
            "errors": self.errors,
            "bySeverity": dict(self.severity_counts),
            "byComponent": dict(self.component_counts.most_common()),
        }


class SummaryAggregator:
    def __init__(self):
        from .sharding import ShardingState
        self.summary = LogSummary()
        self._sharding = ShardingState()

    def finish(self) -> LogSummary:
        sh, s = self._sharding, self.summary
        s.role, s.repl_set, s.config_set = sh.role, sh.repl_set, sh.config_set
        m = sh.migration_summary()
        if m["started"] or m["moved"] or m["failed"] or m["receiveFailed"]:
            s.migrations = m
        return s

    def consume(self, entry: LogEntry):
        self._sharding.consume(entry)
        s = self.summary
        s.severity_counts[entry.severity] += 1
        s.component_counts[entry.component] += 1
        if entry.severity == "W":
            s.warnings += 1
        elif entry.severity in ("E", "F"):
            s.errors += 1
        if entry.msg_id == ID_STARTUP:
            s.startups += 1
            host = entry.attr.get("host")
            port = entry.attr.get("port")
            if host:
                s.host_info.append(f"{host}:{port}" if port else str(host))
        elif entry.msg_id == ID_BUILD_INFO:
            version = _d(entry.attr.get("buildInfo")).get("version")
            version = text(version) if version else version
            if version and version not in s.versions:
                s.versions.append(version)
        elif entry.msg_id == ID_CONN_ACCEPTED:
            s.connections_accepted += 1
        if entry.is_slow_query:
            s.slow_queries += 1
            ns = text(entry.attr.get("ns"))
            # Internal operations (replication getMores on the oplog,
            # awaitable hello) wait by design; counting them as "slowest"
            # reports a 10 s long-poll as the worst query.
            if ns and not QueryAggregator.is_system_ns(ns):
                s.user_slow_queries += 1
                s.slowest_ms = max(s.slowest_ms,
                                   int(num(entry.attr.get("durationMillis"))))
        elif entry.msg_id == ID_SLOW_IN_PROGRESS:
            s.slow_in_progress += 1
