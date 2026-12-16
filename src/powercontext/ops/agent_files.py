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

"""Bound local evidence to verified directories without resolving links in host data."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import Any, cast

from powercontext.ops.protocol import decode

_LIMIT = 2 * 1024 * 1024


def mapping(value: object) -> dict[str, Any]:
    if not isinstance(value, dict) or "$include" in value:
        raise ValueError
    return cast(dict[str, Any], value)


def _owned(info: os.stat_result) -> None:
    if info.st_uid != os.getuid() or info.st_mode & stat.S_IWOTH:
        raise PermissionError


@dataclass(frozen=True)
class Directory:
    path: Path
    fd: int

    @contextmanager
    def child(self, relative: str | Path) -> Iterator[Directory]:
        path = Path(relative)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError
        fd = os.dup(self.fd)
        try:
            for part in path.parts:
                next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = next_fd
                _owned(os.fstat(fd))
            yield Directory(self.path / path, fd)
        finally:
            os.close(fd)

    def names(self, relative: str | Path, *, limit: int) -> list[str]:
        try:
            with self.child(relative) as directory, os.scandir(directory.fd) as entries:
                names = [entry.name for entry in islice(entries, limit + 1)]
        except FileNotFoundError:
            return []
        if len(names) > limit:
            raise ValueError
        return names

    def size(self, relative: str | Path, *, private: bool = False) -> int | None:
        path = Path(relative)
        try:
            with self.child(path.parent) as parent:
                info = os.stat(path.name, dir_fd=parent.fd, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError
                _owned(info)
                if private and info.st_mode & 0o077:
                    raise PermissionError
                return info.st_size
        except FileNotFoundError:
            return None

    def read(self, relative: str | Path, *, private: bool = False) -> bytes:
        path = Path(relative)
        with self.child(path.parent) as parent:
            before = os.stat(path.name, dir_fd=parent.fd, follow_symlinks=False)
            if not stat.S_ISREG(before.st_mode):
                raise ValueError
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent.fd)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                if not os.path.samestat(before, info) or info.st_nlink != 1 or info.st_size > _LIMIT:
                    raise ValueError
                _owned(info)
                if private and info.st_mode & 0o077:
                    raise PermissionError
                data = stream.read(_LIMIT + 1)
                if len(data) != info.st_size:
                    raise ValueError
                return data

    def optional(self, relative: str | Path) -> bytes | None:
        try:
            return self.read(relative)
        except FileNotFoundError:
            return None

    def json(self, relative: str | Path) -> dict[str, Any]:
        data = self.optional(relative)
        return {} if data is None else mapping(decode(data))


@contextmanager
def user_home() -> Iterator[Directory]:
    home = Path.home()
    if not home.is_absolute() or home.is_symlink():
        raise ValueError
    home = home.resolve(strict=True)
    fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _owned(os.fstat(fd))
        yield Directory(home, fd)
    finally:
        os.close(fd)
