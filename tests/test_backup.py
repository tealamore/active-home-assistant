"""scripts/backup.sh, with a stand-in for docker."""
import gzip
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts" / "backup.sh"
DUMP = "CREATE TABLE public.tasks (id bigint);\nCOPY public.tasks (id) FROM stdin;\n1\n\\.\n"


def back_up(folder: Path, dump: str, code: int = 0) -> subprocess.CompletedProcess:
    (folder / "dump.sql").write_text(dump)
    docker = folder / "bin" / "docker"
    docker.parent.mkdir(exist_ok=True)
    docker.write_text(f"#!/bin/sh\ncat {folder}/dump.sql\nexit {code}\n")
    docker.chmod(0o755)
    return subprocess.run(["sh", SCRIPT], cwd=folder, capture_output=True, text=True,
                          env={**os.environ, "PATH": f"{docker.parent}:{os.environ['PATH']}"})


def test_a_backup(tmp_path):
    assert back_up(tmp_path, DUMP).returncode == 0
    (file,) = (tmp_path / "backups").iterdir()
    assert gzip.decompress(file.read_bytes()).decode() == DUMP and file.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("dump,code", [
    ("", 0), ("-- PostgreSQL database dump complete\n", 0),   # an empty database
    ("CREATE TABLE public.other (id bigint);\nCOPY public.other (id) FROM stdin;\n\\.\n", 0),
    ("", 1), (DUMP, 1),   # Docker is off, or it broke halfway
])
def test_a_backup_that_failed_says_so_and_leaves_the_others(tmp_path, dump, code):
    back_up(tmp_path, DUMP)
    (before,) = (tmp_path / "backups").iterdir()
    old = before.with_name("assistant-2020-01-01.sql.gz")
    old.write_bytes(b"old")
    os.utime(old, (0, 0))
    kept = {f.name: f.read_bytes() for f in (before, old)}
    done = back_up(tmp_path, dump, code)
    assert done.returncode != 0 and "wrote" not in done.stdout
    assert {f.name: f.read_bytes() for f in (tmp_path / "backups").iterdir()} == kept
    assert code or "Not backed up" in done.stderr


def test_only_backups_older_than_14_days_go(tmp_path):
    back_up(tmp_path, DUMP)
    (new,) = (tmp_path / "backups").iterdir()
    old, notes = new.with_name("assistant-2020-01-01.sql.gz"), new.with_name("notes.txt")
    for file in (old, notes):
        file.write_text("x")
        os.utime(file, (0, 0))
    assert back_up(tmp_path, DUMP).returncode == 0
    assert set((tmp_path / "backups").iterdir()) == {new, notes}
