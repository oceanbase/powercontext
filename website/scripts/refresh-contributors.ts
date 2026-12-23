/*
 * Copyright (c) 2026 OceanBase.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

import { mkdir, writeFile } from 'node:fs/promises';
import { readPeople, readRecords, refreshedDirectory, reviewedDirectory } from '../src/data/contributors/snapshot';
import { fetchActivity, mergeActivity } from './contributor-activity';

const people = readPeople(reviewedDirectory);
const records = readRecords(reviewedDirectory);
const previous = people.length;
const activity = await fetchActivity(process.env.GITHUB_TOKEN);
mergeActivity(people, records, activity);

await mkdir(refreshedDirectory, { recursive: true });
for (const [name, rows] of Object.entries({ people, records })) {
  await writeFile(`${refreshedDirectory}/${name}.jsonl`, rows.map((row) => JSON.stringify(row)).join('\n') + '\n');
}
console.log(`Contributors: ${previous} -> ${people.length} (${records.length} records)`);
