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

import { readFileSync } from 'node:fs';
import path from 'node:path';
import type { Contributor, Evidence } from '../../lib/contributor-types';

type Person = Omit<Contributor, 'seal' | 'total' | 'latest' | 'highlights'> & {
  featured: string | number;
  records: (string | number)[];
  avatarId?: number;
  ink?: string;
  accent?: string;
  gesture?: string;
};

function rows<T>(filename: string): T[] {
  const file = path.resolve(process.cwd(), 'src/data/contributors', filename);
  return readFileSync(file, 'utf8').trimEnd().split(/\r?\n/).map((line) => JSON.parse(line) as T);
}

export const readPeople = () => rows<Person>('people.jsonl');
export const readRecords = () => rows<Evidence>('records.jsonl');
