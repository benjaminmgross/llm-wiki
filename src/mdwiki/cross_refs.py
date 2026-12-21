"""Deterministically materialize plan cross-references as Markdown links."""

from __future__ import annotations

import dataclasses
import posixpath
from collections import Counter, defaultdict
from collections.abc import Callable
from pathlib import Path
from urllib.parse import quote, unquote

from mdwiki.markdown import markdown_inline_links, markdown_links, parse_commonmark
from mdwiki.plan import CrossRef, NewPage, Plan
from mdwiki.semantic_pages import is_semantic_page_path

_BLOCK_START = "<!-- mdwiki:cross-refs -->"
_BLOCK_END = "<!-- /mdwiki:cross-refs -->"


class CrossRefMaterializationError(ValueError):
    """Raised when a cross-reference cannot be applied to the current wiki."""


def materialize_cross_refs(*, wiki_root: Path, plan: Plan) -> dict[str, str]:
    """Return final page bodies after applying every planned cross-reference."""
    page_bodies = {new_page.path: new_page.content for new_page in plan.new_pages}
    page_bodies.update({update.page: update.content for update in plan.updates})
    update_paths = {update.page for update in plan.updates}
    grouped: dict[str, list[CrossRef]] = defaultdict(list)
    for cross_ref in plan.cross_refs:
        _require_endpoint(wiki_root=wiki_root, page_bodies=page_bodies, path=cross_ref.from_page)
        _require_endpoint(wiki_root=wiki_root, page_bodies=page_bodies, path=cross_ref.to_page)
        grouped[cross_ref.from_page].append(cross_ref)

    for from_page in sorted(set(grouped) | update_paths):
        source_path = wiki_root / from_page
        existing_body = (
            source_path.read_text()
            if source_path.is_file() and (from_page in update_paths or from_page not in page_bodies)
            else None
        )
        source_body = page_bodies.get(from_page)
        if source_body is None:
            source_body = existing_body
        if source_body is None:  # pragma: no cover - guarded by _require_endpoint
            raise CrossRefMaterializationError(f"Cross-reference source {from_page} does not exist after planned page writes.")
        page_bodies[from_page] = _materialize_page(
            source_body,
            from_page=from_page,
            refs=grouped[from_page],
            existing_content=existing_body,
        )
    return page_bodies


def drop_unresolvable_cross_refs(*, wiki_root: Path, plan: Plan) -> tuple[Plan, tuple[CrossRef, ...]]:
    """Split off planned cross-references whose endpoints will not exist after the plan's writes.

    The model sometimes names a page it neither proposes nor can see. Such an
    edge cannot be materialized without a ``broken-ref``, so it is returned
    separately for the caller to report instead of failing the whole source.
    """
    written = {new_page.path for new_page in plan.new_pages} | {update.page for update in plan.updates}

    def exists(path: str) -> bool:
        return path in written or (wiki_root / path).is_file()

    dropped = tuple(ref for ref in plan.cross_refs if not (exists(ref.from_page) and exists(ref.to_page)))
    if not dropped:
        return plan, ()
    kept = tuple(ref for ref in plan.cross_refs if ref not in dropped)
    return dataclasses.replace(plan, cross_refs=kept), dropped


def needs_inbound_link(path: str) -> bool:
    """Return whether lint's ``orphan`` rule applies to ``path`` (syntheses are exempt)."""
    return is_semantic_page_path(path) and not path.startswith("wiki/syntheses/")


def inbound_link_candidates(
    *, new_page: NewPage, plan: Plan, content: str, page_exists: Callable[[str], bool]
) -> list[str]:
    """Rank pages that could carry the link which keeps ``new_page`` from being an orphan.

    Preference order: pages the new page cross-references (the reverse edge),
    pages the plan updates, pages the new page's content links to, then the
    plan's other new pages.
    """
    ranked: list[str] = []

    def add(path: str | None) -> None:
        if path is None or path == new_page.path or path in ranked:
            return
        if is_semantic_page_path(path) and page_exists(path):
            ranked.append(path)

    for ref in plan.cross_refs:
        if ref.from_page == new_page.path:
            add(ref.to_page)
    for update in plan.updates:
        add(update.page)
    for _, raw_target in markdown_inline_links(content):
        add(resolve_page_link_target(from_page=new_page.path, raw_target=raw_target))
    for other in plan.new_pages:
        add(other.path)
    return ranked


def has_inbound_link(*, page: str, plan: Plan, page_bodies: dict[str, str]) -> bool:
    """Return whether another planned body or planned cross-reference links to ``page``."""
    if any(ref.to_page == page and ref.from_page != page for ref in plan.cross_refs):
        return True
    return any(page in _linked_pages(body, from_page=other) for other, body in page_bodies.items() if other != page)


def link_new_pages(*, wiki_root: Path, plan: Plan, page_bodies: dict[str, str]) -> dict[str, str]:
    """Give every planned new page an inbound link so lint never reports it as an orphan.

    ``page_bodies`` are the final bodies after cross-reference materialization
    and link repair. A new page nobody links to receives a managed ``Related``
    edge from its best-ranked candidate (see ``inbound_link_candidates``),
    which may be an existing page outside the plan. A new page with no
    candidate is left as is; callers decide whether that is an error.
    """
    bodies = dict(page_bodies)

    def page_exists(path: str) -> bool:
        return path in bodies or (wiki_root / path).is_file()

    for new_page in plan.new_pages:
        if not needs_inbound_link(new_page.path) or has_inbound_link(page=new_page.path, plan=plan, page_bodies=bodies):
            continue
        candidates = inbound_link_candidates(
            new_page=new_page, plan=plan, content=bodies.get(new_page.path, new_page.content), page_exists=page_exists
        )
        if not candidates:
            continue
        from_page = candidates[0]
        disk_path = wiki_root / from_page
        existing = disk_path.read_text() if disk_path.is_file() else None
        current = bodies.get(from_page, existing)
        assert current is not None  # guaranteed by page_exists
        bodies[from_page] = _materialize_page(
            current,
            from_page=from_page,
            refs=[CrossRef(from_page=from_page, to_page=new_page.path, anchor_text=page_title(new_page.path, new_page.content))],
            existing_content=existing,
        )
    return bodies


def page_title(path: str, content: str) -> str:
    """Return plain single-line anchor text for a page: its first H1, else its filename."""
    tokens = parse_commonmark(content)
    for opening, inline in zip(tokens, tokens[1:], strict=False):
        if opening.type == "heading_open" and opening.tag == "h1" and (title := _plain_anchor(inline.content)):
            return title
    return _plain_anchor(posixpath.splitext(posixpath.basename(path))[0].replace("-", " ").replace("_", " ")) or path


def _plain_anchor(text: str) -> str:
    cleaned = "".join(" " if ch < " " else ch for ch in text).replace("[", "").replace("]", "")
    return " ".join(cleaned.split())


def _materialize_page(content: str, *, from_page: str, refs: list[CrossRef], existing_content: str | None = None) -> str:
    owned_ranges = _managed_block_ranges(content)
    ordinary_content = _without_managed_blocks(content, ranges=owned_ranges)
    ordinary_targets = _linked_pages(ordinary_content, from_page=from_page)
    managed: dict[str, str] = {}
    if existing_content is not None:
        existing_ranges = _managed_block_ranges(existing_content)
        managed.update(_managed_targets(existing_content, from_page=from_page, ranges=existing_ranges))
    managed.update(_managed_targets(content, from_page=from_page, ranges=owned_ranges))
    managed = {target: anchor for target, anchor in managed.items() if target not in ordinary_targets}
    chosen: dict[str, str] = {}
    for ref in sorted(refs, key=lambda item: (item.to_page, item.anchor_text)):
        if ref.to_page in ordinary_targets:
            continue
        _ = chosen.setdefault(ref.to_page, ref.anchor_text)
    managed.update(chosen)
    if not managed:
        return ordinary_content if owned_ranges else content
    links = [
        f"- [{_encode_link_text(anchor)}]({encode_page_link_target(from_page=from_page, to_page=target)})"
        for target, anchor in sorted(managed.items())
    ]
    rendered_links = "\n".join(links)
    block = f"{_BLOCK_START}\n## Related\n\n{rendered_links}\n{_BLOCK_END}"
    if not ordinary_content or ordinary_content.endswith("\n\n"):
        separator = ""
    elif ordinary_content.endswith("\n"):
        separator = "\n"
    else:
        separator = "\n\n"
    return f"{ordinary_content}{separator}{block}\n"


def _managed_targets(content: str, *, from_page: str, ranges: list[tuple[int, int]]) -> dict[str, str]:
    targets: dict[str, str] = {}
    for start, end in ranges:
        for anchor, raw_target in markdown_inline_links(content[start:end]):
            resolved = resolve_page_link_target(from_page=from_page, raw_target=raw_target)
            if resolved is None:
                continue
            _ = targets.setdefault(resolved, anchor)
    return targets


def _without_managed_blocks(content: str, *, ranges: list[tuple[int, int]]) -> str:
    pieces: list[str] = []
    cursor = 0
    for start, end in ranges:
        pieces.append(content[cursor:start])
        cursor = end
    pieces.append(content[cursor:])
    return "".join(pieces)


def _managed_block_ranges(content: str) -> list[tuple[int, int]]:
    """Return character ranges for paired mdwiki-owned HTML markers.

    ``markdown-it-py`` identifies block HTML and supplies source line maps, so
    marker-looking text in code fences or inline prose cannot become ownership
    boundaries. A second start marker supersedes an unmatched earlier start.
    """
    line_offsets = [0]
    for line in content.splitlines(keepends=True):
        line_offsets.append(line_offsets[-1] + len(line))

    ranges: list[tuple[int, int]] = []
    pending_start: int | None = None
    for token in parse_commonmark(content):
        if token.type != "html_block" or token.map is None:
            continue
        start_line, end_line = token.map
        if end_line != start_line + 1:
            continue
        line_start = line_offsets[start_line]
        line_end = line_offsets[end_line]
        marker = content[line_start:line_end].rstrip("\r\n")
        if marker == _BLOCK_START:
            pending_start = line_start
        elif marker == _BLOCK_END and pending_start is not None:
            ranges.append((pending_start, line_end))
            pending_start = None
    return ranges


def _encode_link_text(anchor: str) -> str:
    return anchor.replace("\\", "\\\\")


def _require_endpoint(*, wiki_root: Path, page_bodies: dict[str, str], path: str) -> None:
    if path not in page_bodies and not (wiki_root / path).is_file():
        raise CrossRefMaterializationError(f"Cross-reference endpoint {path} does not exist after planned page writes.")


def _linked_pages(content: str, *, from_page: str) -> set[str]:
    return {
        target
        for _, raw_target in markdown_inline_links(content)
        if (target := resolve_page_link_target(from_page=from_page, raw_target=raw_target)) is not None
    }


def encode_page_link_target(*, from_page: str, to_page: str) -> str:
    """Return a relative, URI-safe Markdown target for one semantic page."""
    relative = posixpath.relpath(to_page, posixpath.dirname(from_page))
    return quote(relative, safe="/-._~")


def resolve_page_link_target(*, from_page: str, raw_target: str) -> str | None:
    """Resolve a local Markdown target to a canonical wiki path.

    A literal ``#`` denotes a Markdown fragment. Percent-decoding happens
    afterwards, so ``%23`` round-trips as a filename character instead.
    """
    path_part = raw_target.split("#", 1)[0]
    if path_part.startswith(("http://", "https://", "mailto:")):
        return None
    decoded = unquote(path_part)
    return posixpath.normpath(posixpath.join(posixpath.dirname(from_page), decoded))


def repair_unresolved_page_links(
    content: str,
    *,
    from_page: str,
    source_path: str,
    page_exists: Callable[[str], bool],
    page_for_source: Callable[[str], str | None],
) -> str:
    """Repair links that would be ``broken-ref`` lint findings once ``content`` is written.

    Generated pages often keep a source document's relative links verbatim, so
    they resolve against the source file instead of ``from_page``. Each local
    semantic-page link that does not resolve is re-read relative to
    ``source_path``; when ``page_for_source`` maps that linked source to a wiki
    page the link is repointed there (the source fragment is dropped), otherwise
    the link markup is removed and its label kept as prose. A source form that
    also occurs outside parsed links (for example in a code span) is left alone.
    """
    links = [link for link in markdown_links(content) if link.source_markup and link.source_text is not None]
    occurrences = Counter(link.source_markup for link in links)
    replacements: dict[str, str] = {}
    for link in links:
        needle = link.source_markup
        assert needle is not None and link.source_text is not None
        if needle in replacements:
            continue
        resolved = resolve_page_link_target(from_page=from_page, raw_target=link.target)
        if resolved is None or not is_semantic_page_path(resolved) or page_exists(resolved):
            continue
        replacement = link.source_text
        linked_source = resolve_page_link_target(from_page=source_path, raw_target=link.target)
        if linked_source is not None and linked_source != ".." and not linked_source.startswith("../"):
            mapped = page_for_source(linked_source)
            if mapped is not None and mapped != from_page:
                replacement = f"[{link.source_text}]({encode_page_link_target(from_page=from_page, to_page=mapped)})"
        replacements[needle] = replacement
    for needle, replacement in replacements.items():
        if content.count(needle) == occurrences[needle]:
            content = content.replace(needle, replacement)
    return content
