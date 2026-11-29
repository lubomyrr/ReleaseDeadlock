"""Sync Deadlock Wiki hero and item articles to local Markdown files."""

import argparse
import json
import re
import sys
from collections import Counter
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote, unquote, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup, Tag

if __package__:
    from .fetch_patch import article_to_markdown
else:
    from fetch_patch import article_to_markdown


WIKI = "https://deadlock.wiki"
DATA_DIR = Path(__file__).resolve().parents[1] / "data"
IGNORE_PATH = Path(__file__).with_name(".ignore")
CATALOGS = {
    "heroes": ("Heroes", ".heronav-grid .hero-link-wrapper a[href]", ("Unused_Heroes", "Hero_Labs_heroes")),
    "items": ("Items", ".itemnav-container .item-nav-search-item a[href]", ("Cosmetic_Items", "Removed_items")),
}
LICENSE = "https://creativecommons.org/licenses/by-nc-sa/4.0/"
CACHE_VERSION = 1


def listed_pages(article: Tag, section_id: str) -> list[Tag]:
    heading = article.find(re.compile(r"^h[2-6]$"), id=section_id)
    if heading is None:
        return []
    section = heading.parent if "mw-heading" in heading.parent.get("class", []) else heading
    for sibling in section.next_siblings:
        if not isinstance(sibling, Tag):
            continue
        if sibling.name in {"h2", "h3", "h4", "h5", "h6"} or "mw-heading" in sibling.get("class", []):
            break
        if sibling.name == "ul":
            return sibling.select("li a[href]")
    return []


def discover_pages(html: str, catalog: str) -> dict[str, str]:
    title, selector, extra_sections = CATALOGS[catalog]
    soup = BeautifulSoup(html, "html.parser")
    article = soup.select_one("#mw-content-text .mw-parser-output")
    links = article.select(selector) if article else []
    if not links:
        raise ValueError(f"No entries found in the {title} catalog; check the Wiki layout")
    for section_id in extra_sections:
        links.extend(listed_pages(article, section_id))

    pages = {}
    for link in links:
        parts = urlsplit(urljoin(WIKI, link["href"]))
        name = unquote(parts.path.removeprefix("/")).replace(" ", "_")
        if parts.netloc != "deadlock.wiki" or parts.query or parts.fragment or "/" in name or ":" in name:
            continue
        stem = re.sub(r"[\W_]+", "_", name.replace("'", "").replace("’", "").lower()).strip("_")
        if not stem or name == title:
            continue
        url = f"{WIKI}/{quote(name)}"
        filename = f"{stem}.md"
        if filename in pages and pages[filename] != url:
            raise ValueError(f"Multiple Wiki pages map to {filename}: {pages[filename]} and {url}")
        pages[filename] = url
    if not pages:
        raise ValueError(f"No valid article links found in the {title} catalog")
    return pages


def write_if_changed(path: Path, content: bytes) -> str:
    exists = path.is_file()
    if exists and path.read_bytes() == content:
        return "unchanged"

    # Replace atomically so a failed write cannot truncate the current copy.
    with NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
        temporary_path = Path(temporary.name)
        try:
            temporary.write(content)
            temporary.close()
            temporary_path.replace(path)
        finally:
            temporary_path.unlink(missing_ok=True)
    return "updated" if exists else "created"


def request_page(client: httpx.Client, url: str, headers: dict[str, str] | None = None) -> httpx.Response:
    response = client.get(url, headers=headers)
    if response.headers.get("cf-mitigated") == "challenge" or response.status_code in {403, 429}:
        raise ConnectionError(f"Wiki refused the request (HTTP {response.status_code}): {url}")
    if response.status_code != 304:
        response.raise_for_status()
    return response


def normalize_heading(title: str) -> str:
    return " ".join(title.split()).casefold()


def strip_ignored_sections(markdown: str, ignored_sections: set[str]) -> str:
    kept = []
    ignored_level = None
    in_code_block = False
    for line in markdown.splitlines():
        if line.startswith("```"):
            in_code_block = not in_code_block
        if not in_code_block and (heading := re.fullmatch(r"(#{2,6})[ \t]+(.+)", line)):
            level = len(heading[1])
            if ignored_level is None or level <= ignored_level:
                ignored_level = level if normalize_heading(heading[2]) in ignored_sections else None
        if ignored_level is None:
            kept.append(line)
    return "\n".join(kept).rstrip() + "\n"


def render_page(response: httpx.Response, ignored_sections: set[str]) -> bytes:
    soup = BeautifulSoup(response.text, "html.parser")
    article = soup.select_one("#mw-content-text .mw-parser-output")
    heading = soup.select_one("#firstHeading .mw-page-title-main") or soup.select_one("#firstHeading")
    if article is None or heading is None:
        raise ValueError("Wiki article or title not found")
    for element in article.select(".page-tabs, button, audio, video"):
        element.decompose()
    # Markdown tables cannot contain tables. Convert the layout cells to blocks
    # so the inner stat tables render independently.
    for table in article.select("table:has(table)"):
        for cell in table.select("caption, thead, tbody, tfoot, tr, td, th"):
            if cell.find_parent("table") is table:
                cell.name = "div"
        table.name = "div"
    markdown = article_to_markdown(article, heading.get_text(" ", strip=True))
    markdown = strip_ignored_sections(markdown, ignored_sections)
    markdown += f"\n---\n\nSource: <{response.url}> · [CC BY-NC-SA 4.0]({LICENSE}) · Converted to Markdown.\n"
    return markdown.encode("utf-8")


def sync_page(
    client: httpx.Client, path: Path, url: str, cache: dict[str, dict[str, str]], ignored_sections: set[str]
) -> str:
    headers = cache.get(url, {}) if path.is_file() else {}
    response = request_page(client, url, headers)
    if response.status_code == 304:
        if not headers:
            raise ValueError("Wiki returned HTTP 304 without a cached copy")
        return "cached"

    result = write_if_changed(path, render_page(response, ignored_sections))
    validators = {}
    if etag := response.headers.get("ETag"):
        validators["If-None-Match"] = etag
    if modified := response.headers.get("Last-Modified"):
        validators["If-Modified-Since"] = modified
    if validators:
        cache[url] = validators
    else:
        cache.pop(url, None)
    return result


def sync(client: httpx.Client, data_dir: Path, *, ignore_path: Path = IGNORE_PATH) -> Counter[str]:
    ignored_sections = {
        normalize_heading(line) for line in ignore_path.read_text(encoding="utf-8-sig").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    rules_hash = sha256("\n".join(sorted(ignored_sections)).encode("utf-8")).hexdigest()
    cache_path = data_dir / ".wiki-sync-cache.json"
    saved = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.is_file() else {}
    cache = saved["pages"] if saved.get("version") == CACHE_VERSION and saved.get("rules_hash") == rules_hash else {}
    counts = Counter()
    try:
        for catalog, (title, _, _) in CATALOGS.items():
            pages = discover_pages(request_page(client, f"{WIKI}/{title}").text, catalog)
            directory = data_dir / catalog
            directory.mkdir(parents=True, exist_ok=True)
            print(f"{catalog}: {len(pages)} pages", flush=True)
            for filename, url in sorted(pages.items()):
                try:
                    result = sync_page(client, directory / filename, url, cache, ignored_sections)
                except ConnectionError:
                    raise
                except (httpx.HTTPError, ValueError, OSError) as exc:
                    counts["failed"] += 1
                    print(f"Error syncing {url}: {exc}", file=sys.stderr)
                    continue
                counts[result] += 1
                if result in {"created", "updated"}:
                    print(f"{result}: {catalog}/{filename}")
    finally:
        if cache or cache_path.is_file():
            content = json.dumps(
                {"version": CACHE_VERSION, "rules_hash": rules_hash, "pages": cache}, indent=2, sort_keys=True
            ) + "\n"
            write_if_changed(cache_path, content.encode("utf-8"))
    return counts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    try:
        with httpx.Client(
            follow_redirects=True,
            timeout=30.0,
            headers={"User-Agent": "ReleaseDeadlock-WikiSync/1.0", "Accept": "text/html"},
        ) as client:
            counts = sync(client, DATA_DIR)
    except (httpx.HTTPError, ValueError, OSError) as exc:
        print(f"Sync stopped: {exc}", file=sys.stderr)
        return 1
    print(" | ".join(f"{key}={counts[key]}" for key in ("created", "updated", "unchanged", "cached", "failed")))
    return int(bool(counts["failed"]))


if __name__ == "__main__":
    raise SystemExit(main())
