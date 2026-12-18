"""The per-call memory log: it has to name the call that was running when memory ran out."""

import asyncio
import logging
from types import SimpleNamespace

import pytest

from leafbridge import memwatch


@pytest.fixture
def lines():
    """The logger does not pass records on, so collect them from it directly."""
    got: list[str] = []

    class Collect(logging.Handler):
        def emit(self, record):
            got.append(record.getMessage())

    handler = Collect()
    memwatch.log.addHandler(handler)
    yield got
    memwatch.log.removeHandler(handler)


def _context(name):
    return SimpleNamespace(message=SimpleNamespace(name=name))


def test_reads_both_cgroup_layouts_and_leaves_file_cache_out(tmp_path):
    v1 = tmp_path / "v1" / "memory"
    v1.mkdir(parents=True)
    (v1 / "memory.stat").write_text("cache 900000000\ntotal_cache 900000000\ntotal_rss 209715200\n")
    assert memwatch.in_use_mb(tmp_path / "v1") == 200
    v2 = tmp_path / "v2"
    v2.mkdir()
    (v2 / "memory.stat").write_text("anon 314572800\nfile 900000000\n")
    assert memwatch.in_use_mb(v2) == 300
    assert memwatch.in_use_mb(tmp_path / "nothing") is None


async def test_logs_start_and_end_with_the_peak_seen_while_running(lines):
    reading = [200]
    watch = memwatch.MemoryLog(read=lambda: reading[0], interval=0.01)

    async def call_next(_):
        reading[0] = 450
        await asyncio.sleep(0.1)
        reading[0] = 220
        return "done"

    assert await watch.on_call_tool(_context("check_compile"), call_next) == "done"
    assert lines[0] == "call 1 start check_compile, 200 MB in use"
    assert lines[-1].startswith("call 1 end check_compile, peak 450 MB")
    assert not any("HIGH" in line for line in lines)


async def test_says_so_while_the_call_is_still_running_when_memory_gets_high(lines):
    """If the copy is killed there is no end line, so the warning has to come first."""
    reading = [300]
    watch = memwatch.MemoryLog(read=lambda: reading[0], interval=0.01)

    async def call_next(_):
        reading[0] = 750
        await asyncio.sleep(0.1)
        assert any(line.startswith("HIGH 750 MB while running call 1 show_table") for line in lines)
        reading[0] = 900
        await asyncio.sleep(0.1)

    await watch.on_call_tool(_context("show_table"), call_next)
    assert sum("HIGH" in line for line in lines) == 2      # one per step, not one per sample


async def test_a_failing_call_still_gets_its_end_line_and_names_are_cleaned(lines):
    watch = memwatch.MemoryLog(read=lambda: 100, interval=0.01)

    async def boom(_):
        raise RuntimeError("no")

    with pytest.raises(RuntimeError):
        await watch.on_call_tool(_context("bad\nname memory: call 9 {x}"), boom)
    assert lines[0] == "call 1 start badnamememorycall9x, 100 MB in use"
    assert lines[1].startswith("call 1 end badnamememorycall9x")
    assert not watch._running


async def test_does_nothing_where_memory_cannot_be_read(lines):
    watch = memwatch.MemoryLog(read=lambda: None)

    async def call_next(_):
        return 7

    assert await watch.on_call_tool(_context("list_files"), call_next) == 7
    assert lines == []


def test_the_server_uses_it(tmp_path):
    from leafbridge.hosted import create_hosted_server
    from leafbridge.store import InMemoryStore, TokenCipher

    mcp = create_hosted_server(store=InMemoryStore(), cipher=TokenCipher(TokenCipher.generate_key()),
                               data_dir=tmp_path, auth=False, identity_provider=lambda: ("u", "t@x.com"))
    assert any(isinstance(m, memwatch.MemoryLog) for m in mcp.middleware)
