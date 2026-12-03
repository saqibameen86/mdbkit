# Security Policy

## Design posture

Every **analysis** command — `loginfo`, `queries`, `connections`, `filter`,
`advise`, `explain`, `triage`, `host`, `audit`, `ftdc`, `indexes`, `oslog`,
`serverstatus`, `compare`, `demo`, `export-script` — is safe to run on a production database
host:

* **No network code.** The tool never opens a socket, phones home, checks for
  updates, or sends telemetry. Verify it yourself:
  `grep -rn --include='*.py' "socket\|urllib\|http" mdbkit/` matches only
  `lab.py`, which checks that a local port is free before starting a test
  cluster (see below).
* **No database connection.** Analysis commands read files and write to your
  terminal. They never connect to MongoDB.
* **No code execution.** Log lines, explain files, and schema/index exports
  are parsed with `json.loads`. Where a file is mongosh's printed output
  rather than JSON (`Long('42')`, `ISODate(...)`, unquoted keys), a small
  tokenizer in `shelljson.py` converts it to JSON text first. Constructors
  are unwrapped textually, never evaluated.
* **Terminal-safe output.** Log content is attacker-influenced: a client can
  put almost anything in its appName or a query. Before anything reaches
  your terminal, control characters (ANSI escape sequences, OSC, C1 codes,
  carriage returns) are rewritten as visible `\uXXXX` text, so a crafted log
  line cannot rewrite your screen, retitle the window or hide other output.
* **Printed commands are quoted.** mdbkit prints commands for you to paste
  (`--as-explain`, the plan cache lookup, `hideIndex`, `--ns` hints), and the
  names in them come from the log or export: whoever created a collection or
  index chose its name, an application can put a user's search text into a
  regex, and a log someone sends you can say anything. Every such value is a
  quoted string in a printed mongosh command and a single quoted word in a
  printed shell command, and a hash is only put in a command when it is hex.
  So a collection named `x"); db.dropDatabase(); ("` stays a name. Before
  0.8.2 it did not: see [Security fixes](#security-fixes).
* **Bounded on hostile input.** Compressed FTDC chunks are decompressed with a
  hard size cap, malformed chunk headers are rejected, and very long syslog
  lines are matched only on their first 4 KB, so a crafted file costs
  seconds at most, not minutes or gigabytes.
* **Untrusted input by default.** Malformed, truncated, adversarial, or
  binary input is counted and skipped, never echoed into exceptions.
* **Read-only.** Analysis commands never mutate a deployment. Where an action
  would help, mdbkit prints the command for a human to review and run.
* **Zero runtime dependencies.** Nothing in the supply chain but the Python
  standard library.

### The one exception: `mdbkit lab`

`mdbkit lab` exists to create a **disposable local MongoDB for testing**, so
it necessarily starts external processes. It is the only part of mdbkit that
does, and it is bounded:

* It runs only `mongod`, `mongos` and `mongosh` (or the legacy `mongo`
  shell when there is no `mongosh`) from your `PATH`, plus `ps` on macOS to
  check a pid before signalling it. Nothing else, ever.
* It binds to `127.0.0.1` only, on a base port of **28110** — deliberately
  far from 27017–27019 so a lab can never be mistaken for a real deployment.
* It refuses to use or delete a directory it did not create. Every lab
  directory carries a `.mdbkit-lab.json` marker, and `lab destroy` aborts
  without one.
* It never connects to, reads, or modifies any MongoDB it did not start.
* Before signalling a pid it confirms the process is still one of its own
  `mongod`s or its `mongos` (the command line names the lab's data
  directory or log file, read from `/proc` or `ps`). A stale pid that now
  belongs to something else is never signalled.
* `lab destroy` refuses to delete a directory while any lab node in it is
  still running.
* Its only network-stack use is a connection attempt and a bind attempt on
  `127.0.0.1:<port>`, to report a busy port clearly before anything starts.
* `lab seed` writes sample data only into the lab it created.

If you want the guarantee that mdbkit never starts a process on a given
machine, simply do not run `lab` there — no other command can reach that
code path. `mdbkit demo` covers the same "let me try this" need with no
MongoDB and no subprocesses at all.

## Security fixes

**0.8.2 (December 2026): printed commands could carry injected code.**
In every earlier version, names and values from a log or `indexes` export
were printed inside copy-paste commands without quoting:

* `filter --as-explain`, `queries --shape` (plan cache line) and
  `indexes` (`hideIndex`) printed collection, index and field names and
  regular expressions as-is. A crafted collection name, or a search-box
  regex such as `a/+(db.dropDatabase())+/b` (also a valid regex for the
  server), turned the printed line into one that ran other mongosh commands
  with your privileges when you pasted it.
* The `next: mdbkit advise <log> --ns ...` hints printed the namespace
  unquoted, so a name containing `;` or backticks ran a shell command when
  the hint was pasted.

Nothing ran unless a person pasted the printed command; mdbkit itself never
executes them. Who could plant such a value: anyone able to create a
collection or index, any user of an application that builds a regex from
their input (when the query was slow enough to be logged), or anyone who
sends you a log or export. Upgrade to 0.8.2. The fix and its tests are in
`mdbkit/quoting.py` and `tests/test_printed_commands.py`.

## What every release is checked for

mdbkit's only runtime dependency is the Python standard library, so a
vulnerability in a third-party package cannot reach you through it. What is
checked instead, every release:

1. **Hostile input**, in CI on Python 3.8 to 3.14: crafted names in every
   printed command (`tests/test_printed_commands.py`), escape sequences in
   terminal output, and size limits on compressed FTDC data.
2. **Python security releases** for the standard-library modules mdbkit
   parses with (`json`, `gzip`/`zlib`, `struct`). These are fixed by your
   Python, not by mdbkit: keep it patched. Python 3.8 and 3.9 no longer get
   security fixes from python.org, so prefer 3.10 or newer where you can.
3. **The build and CI chain**: GitHub Actions are pinned to commits with
   read-only permissions and kept current by Dependabot, and the PyPI
   account that uploads releases uses two-factor authentication.
4. **New MongoDB server releases**, so that a change to the log or metric
   format cannot make mdbkit misreport.

Widely reported vulnerabilities in other software (a JVM, a web server, a
MongoDB server bug) do not affect mdbkit, which runs none of them. They are
listed in the release notes when they matter to the people who use mdbkit.

## Reporting a vulnerability

Please report suspected vulnerabilities privately via GitHub's
**Security → Report a vulnerability** on this repository (preferred), or open
an issue asking for a private contact channel if you cannot use it.
Reports will be acknowledged within a few days. Please do not open public
issues containing exploit details before a fix is released.

## Supported versions

The latest released minor version receives security fixes.
