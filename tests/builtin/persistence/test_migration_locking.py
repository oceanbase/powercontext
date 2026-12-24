# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Migration callbacks require an OS-backed lock."""

from __future__ import annotations

import errno
import sys
from pathlib import Path

import pytest
from filelock import FileLock, SoftFileLock

from powercontext.builtin.persistence.migrations.locking import local_migration_lock
from powercontext.builtin.persistence.migrations.models import MigrationError


def test_soft_lock_only_platform_rejects_migration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("powercontext.builtin.persistence.migrations.locking.FileLock", SoftFileLock)
    with pytest.raises(MigrationError, match="migration_lock_unsupported"), local_migration_lock(tmp_path / "database"):
        pytest.fail("Migration entered without an OS lock")


@pytest.mark.skipif(sys.platform == "win32", reason="flock capability detection is a Unix filesystem boundary")
def test_native_flock_unsupported_does_not_enter_a_migration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import fcntl

    target = tmp_path / "database"

    def unsupported_flock(_descriptor: int, _operation: int) -> None:
        raise OSError(errno.ENOSYS, "Native flock is unavailable on this filesystem.")

    with monkeypatch.context() as patch:
        patch.setattr(fcntl, "flock", unsupported_flock)
        with pytest.raises(MigrationError, match="migration_lock_unsupported"), local_migration_lock(target):
            pytest.fail("Migration entered without an OS lock")

    with local_migration_lock(target):
        pass


def test_cleanup_failure_does_not_replace_the_migration_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "database"
    original_release = FileLock.release
    failure = MigrationError("verification_failed", "Migration verification failed.")

    def release(lock, force: bool = False) -> None:
        was_locked = lock.is_locked
        original_release(lock, force)
        if was_locked:
            message = "Release failed after closing the lock."
            raise OSError(message)

    with monkeypatch.context() as patch:
        patch.setattr(FileLock, "release", release)
        with pytest.raises(MigrationError) as error, local_migration_lock(target):
            raise failure

    assert error.value is failure
    with local_migration_lock(target):
        pass


def test_startup_lock_probe_does_not_create_or_modify_files(tmp_path):
    from powercontext.builtin.persistence.migrations.locking import assert_no_local_migration

    target = tmp_path / "absent" / "database"
    assert_no_local_migration(target)
    assert not list(tmp_path.iterdir())
    target = tmp_path / "database"
    lock_path = target.with_name(target.name + ".pc-migration.lock")
    with local_migration_lock(target):
        original = lock_path.read_bytes()
        before = lock_path.stat()
        with pytest.raises(MigrationError, match="migration_locked"):
            assert_no_local_migration(target)
        assert lock_path.read_bytes() == original
        assert lock_path.stat().st_mtime_ns == before.st_mtime_ns
    assert_no_local_migration(target)
    assert not target.exists()
