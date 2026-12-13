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

import { isValidElement, type ComponentProps, type FC, type ReactNode } from 'react';
import defaultMdxComponents, { createRelativeLink } from 'fumadocs-ui/mdx';
import type { MDXComponents } from 'mdx/types';
import { Mermaid } from '@/components/mermaid';
import { IconTile, PageIcon, PlatformMention } from '@/components/page-icon';
import { faviconPath } from '@/lib/favicons';
import { source } from '@/lib/source';
import { basePath, withBasePath } from '@/lib/urls';

type SourcePage = ReturnType<typeof source.getPages>[number];

function normalizeRelativeMarkdownHref(href: string) {
  const pathname = href.split(/[?#]/, 1)[0];
  if (
    !/\.mdx?$/.test(pathname)
    || pathname.startsWith('/')
    || /^[a-z][a-z\d+.-]*:/i.test(pathname)
    || pathname.startsWith('.')
  ) {
    return href;
  }

  return `./${href}`;
}

/** Links around an image or badge already carry a mark. */
function isTextLink(children: ReactNode): boolean {
  if (Array.isArray(children)) return children.length > 0 && children.every(isTextLink);
  if (!isValidElement<{ children?: ReactNode; src?: string }>(children)) return children !== undefined && children !== null;
  return !children.props.src && (children.props.children === undefined || isTextLink(children.props.children));
}

export function createPageLink(page: SourcePage): FC<ComponentProps<'a'>> {
  const localePrefix = page.locale ? `${page.locale}/` : '';
  const localizedPage = {
    ...page,
    path: localePrefix && page.path.startsWith(localePrefix) ? page.path.slice(localePrefix.length) : page.path,
  };
  const RelativeLink = createRelativeLink(source, localizedPage);

  return function PageLink({ href, children, ...props }) {
    const target = href ? normalizeRelativeMarkdownHref(href) : href;
    let icon: ReactNode;
    if (target && !target.startsWith('#') && isTextLink(children)) {
      const favicon = faviconPath(target);
      const linked = source.getPageByHref(target, {
        dir: localizedPage.path.split('/').slice(0, -1).join('/'),
        language: page.locale,
      });
      if (favicon) icon = <IconTile className="pc-icon-inline" src={favicon} />;
      else if (linked?.page.data.icon && !linked.hash) icon = <PageIcon className="pc-icon-inline" name={linked.page.data.icon} />;
    }
    return <RelativeLink href={target} {...props}>{icon}{children}</RelativeLink>;
  };
}

/** The page's first-level heading, led by the icon from its front matter. */
export function createPageTitle(page: SourcePage): FC<ComponentProps<'h1'>> {
  const { icon } = page.data;
  const Heading = defaultMdxComponents.h1;
  return function PageTitle({ children, ...props }) {
    return <Heading {...props}>{icon ? <PageIcon className="pc-icon-title" name={icon} /> : null}{children}</Heading>;
  };
}

export function getMDXComponents(components?: MDXComponents) {
  return {
    ...defaultMdxComponents,
    Mermaid,
    PlatformMention,
    img: ({ src, width, height, ...props }: ComponentProps<'img'>) => {
      const Image = defaultMdxComponents.img;
      const localSource = typeof src === 'string' && src.startsWith('/') && !src.startsWith('//');
      const imageSource = localSource && basePath && !src.startsWith(`${basePath}/`) ? withBasePath(src) : src;
      // SVG sizes can be fractional; next/image accepts whole pixels only.
      const pixels = (value: typeof width) => {
        const number = Number(value);
        return value === undefined || Number.isNaN(number) ? value : Math.round(number);
      };
      return <Image {...props} height={pixels(height)} src={imageSource} width={pixels(width)} />;
    },
    ...components,
  } satisfies MDXComponents;
}

export const useMDXComponents = getMDXComponents;

declare global {
  type MDXProvidedComponents = ReturnType<typeof getMDXComponents>;
}
