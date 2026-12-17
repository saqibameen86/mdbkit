"""--redact: hide network identity before output is shared.

Replaces IP addresses and host names with stable placeholders (ip-1,
host-2): the same address always becomes the same placeholder within one
run, so "one client opened 300 connections" still reads correctly. Ports,
loopback (127.0.0.1, ::1, localhost) and 0.0.0.0 are kept: they identify
nothing and are often the point of a finding.

It hides where the traffic came from, not what it did: namespaces,
usernames and the raw log lines that `filter` prints are left as they are.
"""

import ipaddress
import re

_enabled = False
_ips = {}
_hosts = {}

_V4 = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{1,3}){3})(?!\.?\d)")
_V6 = re.compile(r"(?<![\w:.])([0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4}){2,7})(?![\w:])")
_ENDPOINT = re.compile(r"(?<![\w.\-/@\\])([A-Za-z][A-Za-z0-9\-]*(?:\.[A-Za-z][A-Za-z0-9\-]*)*):(\d{2,5})(?!\d)")
_KEEP_HOSTS = {"localhost"}
# Bare host names are replaced only once seen as host:port, and never when
# they are an everyday word that would also match unrelated text.
_STOP = {"db", "mongo", "mongod", "mongos", "shard", "config", "primary",
         "secondary", "admin", "local", "test", "host", "server", "node",
         "conn", "data", "logs", "log", "time", "port", "http", "https", "mongodb"}


def enable() -> None:
    global _enabled
    _enabled = True


def reset() -> None:
    """Off, with no placeholders handed out (each run starts fresh)."""
    global _enabled
    _enabled = False
    _ips.clear()
    _hosts.clear()


def enabled() -> bool:
    return _enabled


def _ip(text: str) -> str:
    try:
        a = ipaddress.ip_address(text)
    except ValueError:
        return text
    if a.is_loopback or a.is_unspecified:
        return text
    key = a.compressed
    if key not in _ips:
        _ips[key] = "ip-%d" % (len(_ips) + 1)
    return _ips[key]


_FILE_EXT = {"log", "gz", "json", "txt", "js", "py", "md", "html", "csv", "conf", "yaml", "yml"}
_TOKEN = re.compile(r"(ip|host)-\d+\Z")


def _host(name: str) -> str:
    low = name.lower()
    if low in _KEEP_HOSTS or _TOKEN.match(low) or low.rsplit(".", 1)[-1] in _FILE_EXT:
        return name
    if low not in _hosts:
        _hosts[low] = "host-%d" % (len(_hosts) + 1)
    return _hosts[low]


def _endpoint(m) -> str:
    name, port = m.group(1), m.group(2)
    if not 1 <= int(port) <= 65535:
        return m.group(0)
    return "%s:%s" % (_host(name), port)


def _learn(m) -> None:
    if 1 <= int(m.group(2)) <= 65535:
        _host(m.group(1))


def text(s: str, bare_hosts: bool = True) -> str:
    """Redact one piece of output (call with the whole output when you can:
    host names seen anywhere as host:port are then also hidden elsewhere)."""
    if not _enabled or not s:
        return s
    s = _V4.sub(lambda m: _ip(m.group(1)), s)
    s = _V6.sub(lambda m: _ip(m.group(1)) if m.group(1).count(":") >= 2 else m.group(1), s)
    for m in _ENDPOINT.finditer(s):          # learn host names first
        _learn(m)
    s = _ENDPOINT.sub(_endpoint, s)
    if bare_hosts:
        for name, token in sorted(_hosts.items(), key=lambda kv: -len(kv[0])):
            if len(name) < 3 or name in _STOP or not token.startswith("host-"):
                continue
            s = re.sub(r"(?<![\w.\-])%s(?![\w\-]|\.\w|\()" % re.escape(name), token, s,
                       flags=re.IGNORECASE)
    return s


class Buffer:
    """Collects stdout, so host names learned late are hidden everywhere."""

    def __init__(self, stream):
        self._stream = stream
        self._parts = []

    def write(self, data):
        self._parts.append(data)
        return len(data)

    def flush(self):
        pass

    def isatty(self):
        return self._stream.isatty()

    def close_into(self):
        out = text("".join(self._parts))
        self._parts = []
        self._stream.write(out)
        self._stream.flush()

    def __getattr__(self, name):
        return getattr(self._stream, name)
