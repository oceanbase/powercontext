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

"""Create native vector indexes with bounded recovery from DDL lock conflicts."""

import asyncio

from pyobvector import VectorIndex
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncConnection

_INDEX_DDL_RETRY_DELAYS = (0.1, 0.2, 0.4, 0.8, 1.6)


async def ensure_vector_index(connection: AsyncConnection, index: VectorIndex) -> None:
    for attempt in range(len(_INDEX_DDL_RETRY_DELAYS) + 1):
        try:
            # Recheck existence on every attempt in case another initializer finished.
            await connection.run_sync(lambda sync: index.create(sync, checkfirst=True))
        except OperationalError as error:
            if (
                error.orig is None
                or not error.orig.args
                or error.orig.args[0] != 1205
                or attempt == len(_INDEX_DDL_RETRY_DELAYS)
            ):
                raise
            await asyncio.sleep(_INDEX_DDL_RETRY_DELAYS[attempt])
        else:
            return
