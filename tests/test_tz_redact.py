"""--tz (one clock for every time) and --redact (hide network identity).

Both came from issue #5 after the Bengaluru MongoDB user group talk.
"""

import contextlib
import io
import json
import os

import pytest

from mdbkit import redact, timefmt
from mdbkit.cli import main

HERE = os.path.dirname(__file__)
REAL = os.path.join(HERE, "fixtures", "real")
NODES = [os.path.join(REAL, "failures", "9.0.2", "node%d.log.gz" % i) for i in range(3)]
FTDC = os.path.join(REAL, "failures", "9.0.2", "ftdc-flow")
HOST = os.path.join(REAL, "host")


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = main(argv)
        except SystemExit as exc:
            rc = exc.code
    return rc, out.getvalue(), err.getvalue()


@pytest.fixture(autouse=True)
def fresh():
    redact.reset()
    timefmt.set_target(None)
    yield
    redact.reset()
    timefmt.set_target(None)


# ------------------------------------------------------------------ --tz --

def test_parse_tz_accepts_the_usual_spellings():
    assert timefmt.parse_tz("utc").utcoffset(None).total_seconds() == 0
    assert timefmt.parse_tz("+05:30").utcoffset(None).total_seconds() == 19800
    assert timefmt.parse_tz("+0530").utcoffset(None).total_seconds() == 19800
    assert timefmt.parse_tz("-4").utcoffset(None).total_seconds() == -14400
    assert timefmt.parse_tz("local") is not None
    for bad in ("+25:00", "Mars/Base", ""):
        with pytest.raises(ValueError):
            timefmt.parse_tz(bad)


def test_triage_default_is_the_logs_own_clock_and_says_so():
    rc, out, _ = run(["triage"] + NODES + ["--window", "0", "--only", "CRIT", "--no-sysprobe"])
    assert "window: 2026-10-03 09:12 -> 09:16 +05:30" in out
    assert "09:12:43  Starting an election" in out


def test_triage_tz_utc_converts_every_time():
    rc, out, _ = run(["triage"] + NODES + ["--window", "0", "--only", "CRIT", "--no-sysprobe", "--tz", "utc"])
    assert "window: 2026-10-03 03:42 -> 03:46 UTC" in out
    assert "03:42:43  Starting an election" in out
    assert "09:12:43" not in out


def test_ftdc_and_log_agree_with_the_same_tz():
    rc, out, _ = run(["ftdc", "summary", FTDC])
    assert "03:43 -> 03:46 UTC" in out                 # default: UTC, labelled
    rc, out, _ = run(["ftdc", "summary", FTDC, "--tz", "+05:30"])
    assert "09:13 -> 09:16 +05:30" in out
    rc, out, _ = run(["ftdc", "timeline", FTDC, "--all", "--metric", "repl.lagMs", "--tz", "+05:30"])
    assert rc == 0 and "+05:30" in out and "09:15" in out


def test_timeline_for_a_derived_metric_alone():
    # repl.lagMs is computed from member optimes; asking for it alone used
    # to decode nothing at all
    rc, out, err = run(["ftdc", "timeline", FTDC, "--all", "--metric", "repl.lagMs"])
    assert "No metrics decoded" not in out and "repl.lagMs" in out
    assert "_repl.memberOptime" not in out


def test_tz_in_json_output_too():
    rc, out, _ = run(["triage"] + NODES + ["--window", "0", "--no-sysprobe", "--json", "--tz", "utc"])
    assert "+05:30" not in out and "+00:00" in out


def test_bad_tz_is_a_clear_usage_error():
    rc, out, err = run(["queries", NODES[0], "--tz", "Mars/Base"])
    assert rc == 2 and ("unknown time zone" in err          # Python 3.9+
                        or "need Python 3.9" in err)        # 3.8: no zoneinfo
    rc, out, err = run(["queries", NODES[0], "--tz", "+25:00"])
    assert rc == 2 and "out of range" in err


# -------------------------------------------------------------- --redact --

def test_redact_text_hides_addresses_and_hosts_consistently():
    redact.enable()
    s = redact.text("from 10.0.0.9:5555, again 10.0.0.9:6000, then 10.0.0.10; "
                    "member db7:29021 on db7; v6 [2001:db8::7]:27017")
    assert "10.0.0" not in s and "db7" not in s and "2001:db8" not in s
    assert s.count("ip-1:") == 2 and "ip-2;" in s and s.count("host-1") == 2


def test_redact_keeps_what_identifies_nothing():
    redact.enable()
    keep = ("127.0.0.1:27017 ::1 0.0.0.0 localhost:27017 at 09:12:43, "
            "MongoDB 9.0.8, hash 0F877C7D, db.getSiblingDB(\"shop\"), mongod.log:12")
    assert redact.text(keep) == keep


def test_redact_is_off_by_default():
    assert redact.text("10.0.0.9:5555") == "10.0.0.9:5555"


def test_host_redacted_everywhere_including_the_header():
    rc, out, _ = run(["host", HOST, "--ram", "8G", "--redact"])
    assert rc == 0 and "db7" not in out
    assert "8 instance(s) on host-1" in out and "host-1:29021" in out


def test_redacted_json_is_still_json():
    rc, out, _ = run(["host", HOST, "--ram", "8G", "--redact", "--json"])
    assert "db7" not in out
    json.loads(out)


def test_redact_report_files(tmp_path):
    rep = tmp_path / "r.md"
    rc, out, _ = run(["host", HOST, "--ram", "8G", "--redact", "--report", str(rep)])
    if rep.exists():
        assert "db7" not in rep.read_text()


def test_without_redact_nothing_changes():
    rc, out, _ = run(["host", HOST, "--ram", "8G"])
    assert "db7" in out
