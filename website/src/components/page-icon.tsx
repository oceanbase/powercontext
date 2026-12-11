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

import { icons } from 'lucide-react';
import type { ReactNode } from 'react';
import { platformIcons } from '@/lib/platform-icons';
import { withBasePath } from '@/lib/urls';

/** A small decorative mark on a white tile with continuous corners. */
export function IconTile({ src, className = '' }: { src: string; className?: string }) {
  // Vendored marks are already small; next/image has nothing to optimize in a static export.
  return <img alt="" aria-hidden="true" className={`pc-icon-tile ${className}`} decoding="async" src={withBasePath(src)} />;
}

/** The icon named in a page's front matter: a platform mark or a Lucide icon. */
export function PageIcon({ name, className = '' }: { name: string; className?: string }) {
  if (platformIcons.has(name)) return <IconTile className={className} src={`/icons/platforms/${name}.svg`} />;
  const Icon = icons[name as keyof typeof icons];
  if (!Icon) throw new Error(`Unknown page icon: ${name}`);
  return (
    <span aria-hidden="true" className={`pc-icon-tile ${className}`}>
      <Icon />
    </span>
  );
}

/** An operating system's name in running text, kept on one line with its mark. */
export function PlatformMention({ name, children }: { name: string; children: ReactNode }) {
  return <span className="pc-platform"><PageIcon className="pc-icon-inline" name={name} />{children}</span>;
}
