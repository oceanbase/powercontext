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

import assert from 'node:assert/strict';
import test from 'node:test';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { Mermaid } from '../src/components/mermaid';

const chart = `flowchart LR
  A["config init"] --> B["生成 .env"] --> C["启动 Server"]`;

test('a diagram shows its steps before the SVG is ready', () => {
  const markup = renderToStaticMarkup(createElement(Mermaid, { chart }));
  assert.match(markup, /^<pre[\s>]/);
  assert.match(markup, /config init/);
  assert.match(markup, /生成 \.env/);
  assert.match(markup, /启动 Server/);
  assert.doesNotMatch(markup, /<svg/);
});
