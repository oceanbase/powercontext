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

'use client';

import { useTheme } from 'fumadocs-ui/provider/base';
import { useEffect, useId, useRef, useState } from 'react';

export function Mermaid({ chart }: { chart: string }) {
  const id = useId().replaceAll(':', '');
  const { resolvedTheme } = useTheme();
  const [svg, setSvg] = useState<string>('');
  const containerRef = useRef<HTMLDivElement>(null);
  const bindRef = useRef<((element: Element) => void) | undefined>(undefined);

  useEffect(() => {
    let cancelled = false;
    const isDark = resolvedTheme === 'dark';

    async function renderChart() {
      try {
        const { default: mermaid } = await import('mermaid');
        mermaid.initialize({
          startOnLoad: false,
          // RFC and design diagrams label nodes with HTML (`<br/>`, `<b>`).
          // No diagram registers a click handler.
          securityLevel: 'loose',
          fontFamily: 'inherit',
          theme: isDark ? 'dark' : 'default',
        });
        const { svg: rendered, bindFunctions } = await mermaid.render(
          `mermaid-${id}-${isDark ? 'dark' : 'light'}`,
          chart.replaceAll('\\n', '\n'),
        );
        if (cancelled) return;
        bindRef.current = bindFunctions;
        setSvg(rendered);
      } catch {
        if (!cancelled) {
          bindRef.current = undefined;
          setSvg('');
        }
      }
    }

    void renderChart();
    return () => {
      cancelled = true;
    };
  }, [chart, id, resolvedTheme]);

  useEffect(() => {
    if (svg && bindRef.current && containerRef.current) bindRef.current(containerRef.current);
  }, [svg]);

  if (!svg) {
    return (
      <pre className="my-4 overflow-x-auto rounded-xl border border-fd-border bg-fd-card p-4 text-sm">
        <code>{chart}</code>
      </pre>
    );
  }

  return (
    <div
      ref={containerRef}
      className="my-4 flex justify-center overflow-x-auto rounded-xl border border-fd-border bg-fd-card p-4 [&_svg]:h-auto [&_svg]:max-w-full"
      dangerouslySetInnerHTML={{ __html: svg }}
    />
  );
}
