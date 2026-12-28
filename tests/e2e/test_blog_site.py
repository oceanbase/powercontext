#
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

"""Exercise bilingual publishing and the exported blog, alongside original site pages."""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import parse_qs

import pytest

ROOT = Path(__file__).resolve().parents[2]
WEBSITE = ROOT / "website"


@pytest.fixture(scope="module")
def built_blog_site() -> None:
    required = [
        WEBSITE / "node_modules/.bin/tsx",
        WEBSITE / ".generated/blog.json",
        WEBSITE / "out/en/blog/index.html",
        WEBSITE / "out/zh/blog/index.html",
    ]
    if shutil.which("pnpm") and all(path.is_file() for path in required):
        return
    message = "Blog export tests require pnpm and a successful make docs-test build."
    if os.environ.get("POWERCONTEXT_TEST_BLOG_SITE") == "1":
        pytest.fail(message)
    pytest.skip(message)


@pytest.mark.usefixtures("built_blog_site")
def test_full_size_figure_links_require_exported_image_files() -> None:
    pnpm = shutil.which("pnpm")
    assert pnpm
    output = WEBSITE / "out"
    image = next((output / "docs-assets/blog").rglob("*.png"))
    image_url = "/" + image.relative_to(output).as_posix()
    with TemporaryDirectory(prefix="figure-link-check-", dir=output) as directory:
        page = Path(directory) / "index.html"
        page.write_text(f'<a href="{image_url}">View full-size diagram</a>', encoding="utf-8")
        command = [pnpm, "exec", "tsx", "scripts/verify-static-export.ts"]
        subprocess.run(command, cwd=WEBSITE, check=True, capture_output=True, text=True)
        missing_url = image_url + ".missing.svg"
        page.write_text(f'<a href="{missing_url}">View full-size diagram</a>', encoding="utf-8")
        result = subprocess.run(command, cwd=WEBSITE, check=False, capture_output=True, text=True)
        assert result.returncode != 0
        assert "missing local assets" in result.stderr
        assert missing_url in result.stderr


@pytest.mark.usefixtures("built_blog_site")
def test_blog_i18n_pagination_and_publishing_contract() -> None:
    pnpm = shutil.which("pnpm")
    assert pnpm
    subprocess.run([pnpm, "exec", "tsx", "--test", "tests/blog.test.ts"], cwd=WEBSITE, check=True)


def _assert_exported_post(
    post: dict[str, Any], language: str, output: Path, listing: str, authors: dict[str, Any]
) -> None:
    article = (output / "blog" / post["slug"] / "index.html").read_text(encoding="utf-8")
    assert post["title"] in html.unescape(article)
    assert re.search(rf'href="/{language}/blog/{post["slug"]}/?"', listing)
    cover_url = "/docs-assets/" + post["cover"].removeprefix("assets/")
    assert f'src="{cover_url}"' in article
    assert f'src="{cover_url}"' in listing
    assert post["coverAlt"] in html.unescape(article)
    assert (WEBSITE / "out" / cover_url.lstrip("/")).is_file()
    site = os.environ.get("NEXT_PUBLIC_SITE_URL", "https://powercontext.oceanbase.io").rstrip("/")
    article_url = f"{site}/{language}/blog/{post['slug']}/"
    head = article.split("</head>", 1)[0]
    assert f'<link rel="canonical" href="{article_url}"' in head
    assert f'property="og:url" content="{article_url}"' in head
    assert f'property="og:image" content="{site}{cover_url}"' in head
    assert 'name="twitter:card" content="summary_large_image"' in head
    assert f'name="twitter:image" content="{site}{cover_url}"' in head
    assert f'name="twitter:image:alt" content="{post["coverAlt"]}"' in html.unescape(head)
    share_links = re.findall(r'<a\b[^>]*href="https://x\.com/intent/tweet\?([^"]+)"[^>]*>(.*?)</a>', article, re.S)
    assert len(share_links) == 1
    query, label = share_links[0]
    assert parse_qs(html.unescape(query)) == {"text": [post["title"]], "url": [article_url]}
    assert ("分享到 X" if language == "zh" else "Share on X") in label
    if post["slug"] == "building-durable-project-context":
        # Diagrams are HTML figures; the two product screenshots stay images.
        for number in range(1, 8):
            assert f'id="fig-figure-{number}"' in article
        for number in (8, 9):
            assert f'src="/docs-assets/blog/{post["slug"]}/figure-{number}.png"' in article
    for author_id in post["authors"]:
        _assert_exported_author(authors[author_id], author_id, output, article)


def _assert_exported_author(author: dict[str, Any], author_id: str, output: Path, article: str) -> None:
    assert author["name"] in article
    profile = (output / "blog/authors" / author_id / "index.html").read_text(encoding="utf-8")
    assert author["description"] in profile
    assert author["name"] in profile
    for platform, handle in author["socials"].items():
        domain = "github.com" if platform == "github" else "x.com"
        for page in (article, profile):
            assert f'href="https://{domain}/{handle}"' in page
            assert f"@{handle}</span>" in re.sub(r"<!--.*?-->", "", page)
    assert "GitHub user:" not in article
    assert "GitHub 用户" not in article


@pytest.mark.usefixtures("built_blog_site")
def test_exported_blog_and_original_pages() -> None:
    content = json.loads((WEBSITE / ".generated/blog.json").read_text(encoding="utf-8"))
    for language in ("en", "zh"):
        output = WEBSITE / "out" / language
        posts = content[language]["posts"]
        # The publishing contract puts ten posts on each listing page.
        for start in range(0, max(1, len(posts)), 10):
            page = start // 10 + 1
            route = "blog/index.html" if page == 1 else f"blog/page/{page}/index.html"
            listing = (output / route).read_text(encoding="utf-8")
            assert f'<html lang="{language}"' in listing
            assert 'href="https://x.com/intent/tweet?' not in listing
            expected_posts = posts[start : start + 10]
            listed_slugs = {
                post["slug"] for post in posts if re.search(rf'href="/{language}/blog/{post["slug"]}/?"', listing)
            }
            assert listed_slugs == {post["slug"] for post in expected_posts}
            for post in expected_posts:
                _assert_exported_post(post, language, output, listing, content[language]["authors"])
        for route in ("index.html", "docs/index.html", "benchmarks/index.html", "docs/changelog/index.html"):
            document = (output / route).read_text(encoding="utf-8")
            assert re.search(rf'href="/{language}/blog/?"', document)
            markup = re.sub(r"<script\b[^>]*>[\s\S]*?</script>", "", document)
            assert "blog-module" not in markup
            for name in ("docs", "benchmarks", "docs/changelog"):
                assert re.search(rf'href="/{language}/{name}/?"', markup)


def test_blog_language_is_consistent_in_text_examples_and_diagrams() -> None:
    """Catch untranslated prompts/comments and accidental cross-language image reuse."""
    original_images = {
        # Original report excerpts retain their axes and legends; captions are localized.
        *(f"minimax-m4-agent-token-efficiency/m4-figure-{number:02d}.png" for number in (2, 3, 11, 16, 28)),
        # Product screenshots keep their interface language in both editions.
        *(f"building-durable-project-context/figure-{number}.png" for number in (8, 9)),
        # Original email and community screenshots have localized captions in both editions.
        "codex-tool-output-compression/usage-notice.png",
        "codex-tool-output-compression/community-estimate.png",
        "deepseek-harness-powercontext/dsh-web.png",
        "deepseek-harness-powercontext/plugin-list.png",
        "deepseek-harness-powercontext/pc-command.png",
        *(
            f"openclaw-powercontext-memory-handoff/{name}.png"
            for name in (
                "recall-new-session",
                "pc-help",
                "pc-status",
                "pc-handoff-tools",
                "second-session-recall",
                "doctor-openclaw",
            )
        ),
        # The conference photograph and original demo footage are shared across locales.
        "xiaozhi-desktop/conference.jpg",
        "xiaozhi-desktop/dance.gif",
        "xiaozhi-desktop/fish.gif",
        # The Lody session screenshot keeps its English interface in both editions.
        "lody-powercontext-shared-memory/pi-session-reply.png",
        # Preserve the reviewed project screenshots, paired by interface language.
        *(
            f"magpie-gateway-powercontext-memory/{name}.{language}.png"
            for name in ("magpie-agents", "magpie-routing", "powercontext-memory", "powercontext-handoff")
            for language in ("en", "zh")
        ),
        *(
            f"lody-powercontext-shared-memory/{name}.{language}.png"
            for name in ("connect-confirm", "connected")
            for language in ("en", "zh")
        ),
    }
    han = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
    for language in ("en", "zh"):
        for source in (ROOT / "docs" / language / "blog/posts").rglob("*.md"):
            markdown = source.read_text(encoding="utf-8")
            if language == "en":
                assert not han.search(markdown), f"Untranslated Chinese in {source}"
                assert "--language zh" not in markdown, source
            other = "zh" if language == "en" else "en"
            assert f"https://powercontext.oceanbase.io/{other}/" not in markdown, source
            for image in re.findall(r"!\[[^\]]*\]\(\.\./\.\./\.\./assets/blog/([^\s)]+)\)", markdown):
                if image in original_images:
                    assert (ROOT / "docs/assets/blog" / image).is_file()
                    if re.search(r"\.(en|zh)\.png$", image):
                        assert image.endswith(f".{language}.png"), f"Wrong screenshot language: {source}: {image}"
                        counterpart = image.replace(f".{language}.png", f".{other}.png")
                        assert (ROOT / "docs/assets/blog" / counterpart).is_file()
                    continue
                asset = ROOT / "docs/assets/blog" / image
                if image in {"xiaozhi-desktop/architecture.en.png", "xiaozhi-desktop/architecture.zh.png"}:
                    assert image.endswith(f".{language}.png"), f"Wrong diagram language: {source}: {image}"
                    assert asset.is_file()
                    assert asset.with_name(f"architecture.{other}.png").is_file()
                    continue
                assert image.endswith(f".{language}.svg"), f"Unlocalized diagram: {source}: {image}"
                svg = asset.read_text(encoding="utf-8")
                assert asset.with_name(asset.name.replace(f".{language}.svg", f".{other}.svg")).is_file()
                if language == "en":
                    assert not han.search(svg), f"Untranslated diagram text in {asset}"


def test_html_figures_are_paired_and_labelled() -> None:
    """Every diagram written as an HTML figure exists in both editions, each with an accessible label."""
    figure = re.compile(
        r'<figure class="fig" id="([a-z0-9-]+)">\n<div class="fig-canvas" style="--fw:\d+;--fh:\d+" role="img" aria-label="([^"]+)">'
    )
    for source in (ROOT / "docs/en/blog/posts").rglob("*.md"):
        counterpart = ROOT / "docs/zh/blog/posts" / source.name
        english = figure.findall(source.read_text(encoding="utf-8"))
        chinese = figure.findall(counterpart.read_text(encoding="utf-8"))
        assert [name for name, _ in english] == [name for name, _ in chinese], source.name
        assert len({name for name, _ in english}) == len(english), f"Duplicate figure ids in {source.name}"


@pytest.mark.usefixtures("built_blog_site")
@pytest.mark.parametrize("language", ("en", "zh"))
def test_power_system_diagrams_render_as_html_figures(language: str) -> None:
    """Keep the article's flowcharts visible as text, without a Mermaid renderer or image files."""
    output = WEBSITE / "out"
    article = (output / language / "blog/power-system-agent-memory/index.html").read_text(encoding="utf-8")
    assert "language-mermaid" not in article, "Flowcharts must render as figures, not diagram source"
    for name in ("memory-validation", "task-lifecycle", "diagnosis-workflow"):
        assert f'id="fig-{name}"' in article
    assert 'marker-end="url(#fig-arrow' in article
    assert 'id="fig-arrow"' in article, "Arrowheads are defined once per article"
