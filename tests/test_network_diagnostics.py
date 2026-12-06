import ctypes as ct
from pathlib import Path
import sqlite3

import pytest

from claude_usage_manager import network_diagnostics as nd


def test_native_row_layout_and_ipv4_byte_order():
    assert ct.sizeof(nd._Tcp4) == 24
    assert ct.sizeof(nd._Tcp6) == 56
    row = nd._Tcp4(state=5, remote_addr=0x0100007f, local_addr=0x0200007f, pid=42)
    raw = b"\x01\x00\x00\x00" + bytes(row)
    assert nd._decode_table(raw, nd.AF_INET) == [
        nd.TcpRow(42, 5, b"\x7f\x00\x00\x01", b"\x7f\x00\x00\x02")
    ]
    with pytest.raises(ValueError):
        nd._decode_table(raw[:-1], nd.AF_INET)


def test_ipv6_loopback_and_mapped():
    row = nd._Tcp6(state=5, pid=4)
    row.remote_addr[:] = bytes.fromhex("00000000000000000000ffff7f000001")
    decoded = nd._decode_table(b"\x01\x00\x00\x00" + bytes(row), nd.AF_INET6)
    assert nd._scope(decoded[0]) == "loopback"


def test_aggregate_excludes_other_processes_and_listeners_are_not_remote():
    owners = {3: "claude", 4: "codex"}
    rows = [nd.TcpRow(3, 5, b"\x7f\x00\x00\x01"),
            nd.TcpRow(3, 3, b"\xc0\x00\x02\x01"),
            nd.TcpRow(4, 2, b"\x00\x00\x00\x00"),
            nd.TcpRow(999, 5, b"\xc0\x00\x02\x02")]
    result = nd._summarize(rows, owners)
    assert result["claude"]["rows"] == 2
    assert result["claude"]["states"] == {"established": 1, "syn_sent": 1}
    assert result["claude"]["remote_scope"] == {"loopback": 1, "nonloopback": 1, "no_remote": 0}
    assert result["codex"]["remote_scope"]["no_remote"] == 1
    assert result["grok"]["rows"] == 0


def test_partial_does_not_turn_unknown_into_zero():
    def reader(family):
        if family == nd.AF_INET6:
            raise OSError()
        return []
    sample = nd.collect(lambda: {1: "claude"}, reader)
    assert sample["status"] == "partial"
    assert sample["agents"]["claude"]["ipv4"]["rows"] == 0
    assert sample["agents"]["claude"]["ipv6"] is None


def test_process_identity_changes_are_excluded():
    owners = iter([{5: "claude", 7: "codex"}, {5: "grok", 7: "codex"}])
    sample = nd.collect(lambda: next(owners), lambda _: [nd.TcpRow(5, 5, b"\xc0\x00\x02\x01")])
    assert sample["status"] == "partial"
    assert sample["process_churn"] == 2
    assert sample["agents"]["claude"]["processes"] == 0
    assert sample["agents"]["grok"]["ipv4"]["rows"] == 0
    assert sample["agents"]["codex"]["processes"] == 1


def test_process_enumeration_failure_is_unavailable():
    def failure():
        raise OSError()
    sample = nd.collect(failure, lambda _: pytest.fail("must not read TCP"))
    assert sample["status"] == "unavailable"
    assert sample["agents"]["claude"]["processes"] is None
    assert sample["agents"]["claude"]["ipv4"] is None


def test_dedicated_history_and_refuses_unrelated_database(tmp_path: Path):
    path = tmp_path / "pilot.sqlite3"
    sample = nd.collect(lambda: {1: "claude"}, lambda _: [])
    nd.store(path, sample)
    nd.store(path, sample)
    result = nd.report(path)
    assert result["samples"] == 2
    assert result["latest"] == sample
    other = tmp_path / "usage.db"
    with sqlite3.connect(other) as conn:
        conn.execute("CREATE TABLE usage (id INTEGER)")
    before = other.read_bytes()
    with pytest.raises(ValueError, match="not a network pilot database"):
        nd.store(other, sample)
    assert other.read_bytes() == before
