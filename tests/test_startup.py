import subprocess
import sys

from mcp_google_health import startup


def test_record_lists_files_the_server_needs(tmp_path):
    output = tmp_path / "files.txt"
    # A new process, because this one has already imported everything.
    subprocess.run(
        [sys.executable, "-c",
         f"from mcp_google_health.startup import record; record({str(output)!r})"],
        check=True, timeout=60)
    names = output.read_text().splitlines()
    assert len(names) > 500
    assert any("fastmcp" in name for name in names)
    assert any("firestore" in name for name in names)


def test_prefetch_survives_missing_files(tmp_path):
    assert startup.prefetch(tmp_path / "none.txt") == []
    listing = tmp_path / "files.txt"
    listing.write_text(f"{tmp_path}/gone\n{__file__}")
    threads = startup.prefetch(listing)
    for thread in threads:
        thread.join(timeout=5)
    assert threads and not any(thread.is_alive() for thread in threads)
