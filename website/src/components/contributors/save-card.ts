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

// SVG images used as canvas sources cannot load external resources. Embed each
// same-origin asset first and remove motion from the illustrated tool.
async function inlineAsset(href: string) {
  const url = new URL(href, location.href);
  if (url.origin !== location.origin) throw new Error('Unexpected card asset origin');
  const response = await fetch(url);
  if (!response.ok) throw new Error('Could not load card asset');
  let blob = await response.blob();
  if (url.pathname.endsWith('.svg')) {
    const svg = new DOMParser().parseFromString(await blob.text(), 'image/svg+xml');
    svg.querySelectorAll('style').forEach((style) => style.remove());
    blob = new Blob([new XMLSerializer().serializeToString(svg)], { type: 'image/svg+xml' });
  }
  return new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(blob);
  });
}

export async function saveCard(container: HTMLElement, login: string) {
  const assets = new Map<string, Promise<string>>();
  const canvas = document.createElement('canvas');
  canvas.width = 1200;
  canvas.height = 1440;
  const ctx = canvas.getContext('2d');
  if (!ctx) throw new Error('Canvas is unavailable');
  ctx.fillStyle = '#faf8f5';
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  const faces = container.querySelectorAll<SVGSVGElement>('svg[data-side], .card-face > svg');
  if (faces.length !== 2) throw new Error('Both card faces are required');
  for (const [i, face] of Array.from(faces).entries()) {
    const clone = face.cloneNode(true) as SVGSVGElement;
    clone.removeAttribute('style');
    await Promise.all(
      Array.from(clone.querySelectorAll('image'), async (image) => {
        const href = image.getAttribute('href')!;
        let asset = assets.get(href);
        if (!asset) {
          asset = inlineAsset(href);
          assets.set(href, asset);
        }
        image.setAttribute('href', await asset);
      }),
    );
    const blob = new Blob([new XMLSerializer().serializeToString(clone)], { type: 'image/svg+xml' });
    const url = URL.createObjectURL(blob);
    try {
      const img = new Image();
      img.src = url;
      await img.decode();
      ctx.drawImage(img, 48, 64 + i * 680, 1104, 624);
    } finally {
      URL.revokeObjectURL(url);
    }
  }
  const blob = await new Promise<Blob>((resolve, reject) =>
    canvas.toBlob((png) => (png ? resolve(png) : reject(new Error('Could not encode PNG'))), 'image/png'),
  );
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = `powercontext-${login}.png`;
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 30000);
}
