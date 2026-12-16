"""Explicit read-only parser and deterministic compact output."""

from __future__ import annotations

import argparse
import difflib
import json
import re
import sys
from collections.abc import Callable, Iterable
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import quote

from pwc_cli import API_CONTRACT_VERSION, __version__
from pwc_cli.edits import EditUsageError, add_commands
from pwc_cli.skills import SkillInstallError, skills_add
from pwc_cli.transport import (
    Client,
    HTTPStatusError,
    NotFoundError,
    ResponseError,
    TransportError,
)

Handler = Callable[[argparse.Namespace, Client], int]
MAX_METRIC_SCAN_ROWS = 1_000
MODERN_ARXIV_ID = re.compile(r"^\d{4}\.\d{4,5}(?:v\d+)?$", re.IGNORECASE)
LEGACY_ARXIV_ID = re.compile(r"^[a-z][a-z0-9.-]+/\d{7}(?:v\d+)?$", re.IGNORECASE)
PARAMETER_SIZE = re.compile(r"^(\d(?:_?\d)*(?:\.\d(?:_?\d)*)?)([mb])?$", re.IGNORECASE)
MAX_PARAMETER_LIMIT = 2**63 - 2
READ_MAX_BYTES = 262_144
SITE_URL = "https://paperswithcode.co"
RELATIVE_MARKDOWN_LINK = re.compile(r"\]\((/[^)\s]*)\)")
MISSING_AUTHOR = re.compile(r"^Author '(.+)' not found$")


class UsageError(ValueError):
    """Valid syntax whose option values cannot be applied together."""


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: error: {message}; run '{self.prog} --help'\n")


def _bounded(value: int, minimum: int, maximum: int, flag: str) -> int:
    if not minimum <= value <= maximum:
        raise argparse.ArgumentTypeError(f"{flag} must be {minimum}-{maximum}")
    return value


def _limit(maximum: int = 100):
    return lambda value: _bounded(int(value), 1, maximum, "--limit")


def _page(value: str) -> int:
    return _bounded(int(value), 1, 100, "--page")


def _page_size(value: str) -> int:
    return _bounded(int(value), 1, 100, "--page-size")


def _read_bytes(value: str) -> int:
    return _bounded(int(value), 1, READ_MAX_BYTES, "--max-bytes")


def _offset(value: str) -> int:
    return _bounded(int(value), 0, 2**63 - 1, "--offset")


def _benchmarks_per_task(value: str) -> int:
    return _bounded(int(value), 1, 10, "--benchmarks-per-task")


def _method_page_size(value: str) -> int:
    return _bounded(int(value), 1, 500, "--page-size")


def _metric_names(value: str) -> tuple[str, ...]:
    names = tuple(name.strip() for name in value.split(",") if name.strip())
    if not names:
        raise argparse.ArgumentTypeError("metric list must not be empty")
    return names


def _parameter_size(value: str) -> int:
    match = PARAMETER_SIZE.fullmatch(value.strip())
    if not match or ("." in match.group(1) and not match.group(2)):
        raise argparse.ArgumentTypeError(
            "expected a positive integer or decimal size with M/B suffix"
        )
    multiplier = {None: 1, "m": 1_000_000, "b": 1_000_000_000}[
        match.group(2).lower() if match.group(2) else None
    ]
    try:
        parameter_count = Decimal(match.group(1).replace("_", "")) * multiplier
    except InvalidOperation as error:
        raise argparse.ArgumentTypeError("parameter size must be numeric") from error
    if parameter_count != parameter_count.to_integral_value():
        raise argparse.ArgumentTypeError(
            "parameter size must resolve to a whole number"
        )
    count = int(parameter_count)
    if not 1 <= count <= MAX_PARAMETER_LIMIT:
        raise argparse.ArgumentTypeError(
            f"parameter size must be between 1 and {MAX_PARAMETER_LIMIT}"
        )
    return count


def _metric_bound(value: str) -> tuple[str, float]:
    name, separator, raw_threshold = value.partition("=")
    if not separator or not name.strip() or not raw_threshold.strip():
        raise argparse.ArgumentTypeError("expected METRIC=VALUE")
    try:
        threshold = float(raw_threshold)
    except ValueError as error:
        raise argparse.ArgumentTypeError("metric threshold must be numeric") from error
    return name.strip(), threshold


def _metric_sort(value: str) -> tuple[str, str]:
    name, separator, direction = value.rpartition(":")
    if not separator:
        return value.strip(), "desc"
    if not name.strip() or direction not in {"asc", "desc"}:
        raise argparse.ArgumentTypeError("expected METRIC[:asc|desc]")
    return name.strip(), direction


def _pareto_objectives(value: str) -> tuple[tuple[str, str], ...]:
    objectives = []
    for item in value.split(","):
        name, separator, direction = item.strip().rpartition(":")
        if not separator or not name.strip() or direction not in {"higher", "lower"}:
            raise argparse.ArgumentTypeError("expected METRIC:higher,METRIC:lower")
        objectives.append((name.strip(), direction))
    if len(objectives) < 2:
        raise argparse.ArgumentTypeError(
            "Pareto selection requires at least two metrics"
        )
    return tuple(objectives)


def _clean(value: object) -> str:
    if value is None:
        return ""
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace("\t", "\\t")
        .replace("\r", "")
        .replace("\n", "\\n")
    )


def _print_table(
    headers: tuple[str, ...],
    rows: list[tuple[object, ...]],
    *,
    right_align: tuple[int, ...] = (),
) -> None:
    rendered = [list(headers)] + [[_clean(value) for value in row] for row in rows]
    if not sys.stdout.isatty():
        for row in rendered:
            print("\t".join(row))
        return

    widths = [max(len(row[index]) for row in rendered) for index in range(len(headers))]
    right = set(right_align)
    for row in rendered:
        cells = []
        for index, value in enumerate(row):
            if index in right:
                cells.append(value.rjust(widths[index]))
            elif index == len(row) - 1:
                cells.append(value)
            else:
                cells.append(value.ljust(widths[index]))
        print("  ".join(cells))


def _absolute_links(text: str) -> str:
    """Make site-relative Markdown links absolute so terminals can open them."""
    return RELATIVE_MARKDOWN_LINK.sub(rf"]({SITE_URL}\1)", text)


def _rows(payload: Any) -> tuple[list[dict[str, Any]], int | None]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)], None
    if not isinstance(payload, dict):
        raise ResponseError("API returned an unexpected response shape")
    values = payload.get("results")
    if values is None:
        values = payload.get("items")
    if not isinstance(values, list):
        raise ResponseError("API response did not contain a result list")
    total = payload.get("count") or payload.get("total")
    return [item for item in values if isinstance(item, dict)], int(
        total
    ) if total is not None else None


def _name_tokens(value: object) -> frozenset[str]:
    return frozenset(re.findall(r"[a-z0-9]+", str(value or "").casefold()))


def _is_close_name(reference: str, name: str) -> bool:
    """Whether a candidate is a plausible hint for a failed lookup.

    It must share at least half of the reference's words, contain or be
    contained in it, or be a near spelling ("Transfomer"). One shared generic
    word ("identification") or a shared suffix ("FaceNet" and "WaveNet") is
    not enough.
    """
    target = _name_tokens(reference)
    if target and len(target & _name_tokens(name)) * 2 >= len(target):
        return True
    left = re.sub(r"[^a-z0-9]+", "", reference.casefold())
    right = re.sub(r"[^a-z0-9]+", "", name.casefold())
    if len(left) >= 4 and len(right) >= 4 and (left in right or right in left):
        return True
    return difflib.SequenceMatcher(None, left, right).ratio() >= 0.8


def _closest_names(reference: str, items: list[dict[str, Any]], limit: int = 3) -> str:
    """Name the close candidates sharing the most words with the reference.

    The search API ranks by its own relevance, which for short taxonomy names
    can put an unrelated entry first; word overlap with the reference keeps the
    hint useful ("person re-identification" suggests re-identification tasks,
    not language identification). No hint beats a misleading one.
    """
    target = _name_tokens(reference)
    ranked = sorted(
        (
            -len(target & _name_tokens(name)),
            index,
            name,
        )
        for index, item in enumerate(items)
        if (name := str(item.get("name") or item.get("slug") or ""))
        and _is_close_name(reference, name)
    )
    return ", ".join(name for _score, _index, name in ranked[:limit])


_TRAILING_PARENTHETICAL = re.compile(r"\s*\(([^()]*)\)\s*$")


def _normalize_entity_name(value: object) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").casefold())


def _without_abbreviation(name: str) -> str | None:
    """Drop a trailing acronym such as "(MoE)" or "(ViT)", but not "(Video)".

    The parenthetical counts as an abbreviation when it is short, starts with
    the name's first letter, and its letters appear in order inside the name.
    """
    match = _TRAILING_PARENTHETICAL.search(name)
    if match is None:
        return None
    stem = name[: match.start()]
    abbreviation = _normalize_entity_name(match.group(1))
    normalized_stem = _normalize_entity_name(stem)
    if not abbreviation or len(abbreviation) > 8 or not normalized_stem:
        return None
    if abbreviation[0] != normalized_stem[0]:
        return None
    position = 0
    for character in abbreviation:
        position = normalized_stem.find(character, position)
        if position < 0:
            return None
        position += 1
    return stem


def _normalized_entity_match(
    reference: str, items: list[dict[str, Any]], fields: tuple[str, ...]
) -> dict[str, Any] | None:
    """Match one candidate on letters and digits alone.

    Agents write "mixture of experts" for "Mixture-of-Experts (MoE)" and
    "time-series forecasting" for "Time Series Forecasting"; punctuation,
    spacing, and a trailing acronym must not turn those into lookup failures.
    Only a unique match resolves; anything else keeps the exact-name error.
    """
    target = _normalize_entity_name(reference)
    if len(target) < 3:
        return None
    matches: list[dict[str, Any]] = []
    for item in items:
        for field in fields:
            value = str(item.get(field) or "")
            if not value:
                continue
            forms = {_normalize_entity_name(value)}
            stem = _without_abbreviation(value)
            if stem is not None:
                forms.add(_normalize_entity_name(stem))
            if target in forms:
                matches.append(item)
                break
    return matches[0] if len(matches) == 1 else None


def _exact_entity_match(
    reference: str,
    items: list[dict[str, Any]],
    *,
    label: str,
    fields: tuple[str, ...] = ("name", "slug", "id"),
) -> dict[str, Any]:
    target = reference.strip().casefold()
    for field in fields:
        for item in items:
            if str(item.get(field) or "").strip().casefold() == target:
                return item
    normalized = _normalized_entity_match(reference, items, fields)
    if normalized is not None:
        return normalized
    suggestions = _closest_names(reference, items)
    suffix = f"; closest results: {suggestions}" if suggestions else ""
    raise NotFoundError(f"{label} not found: {reference}{suffix}")


def _entity_heading(name: object) -> None:
    value = str(name or "Unnamed")
    print(value if sys.stdout.isatty() else f"# {_markdown_text(value)}")


def _entity_link(label: str, url: str) -> str:
    return f"{label}: {url}" if sys.stdout.isatty() else f"[{label}]({url})"


def _paper_id(item: dict[str, Any]) -> str:
    return _clean(item.get("arxiv_id") or item.get("id"))


def _paper_reference(item: dict[str, Any]) -> str:
    return str(
        item.get("arxiv_id") or item.get("route_identifier") or item.get("id") or ""
    )


def _normalize_title(value: object) -> str:
    return " ".join(str(value or "").split()).casefold()


def _is_paper_identifier(value: str) -> bool:
    return (
        value.isdigit()
        or MODERN_ARXIV_ID.fullmatch(value) is not None
        or LEGACY_ARXIV_ID.fullmatch(value) is not None
    )


def _resolve_paper(reference: str, client: Client) -> str:
    candidate = reference.strip()
    if not candidate:
        raise ResponseError("Paper reference cannot be empty")
    if _is_paper_identifier(candidate):
        return candidate

    payload = client.get(
        "papers/search",
        {
            "q": candidate,
            "page": 1,
            "page_size": 20,
            "mode": "keyword",
        },
    ).json()
    items, _total = _rows(payload)
    target = _normalize_title(candidate)
    exact: dict[str, dict[str, Any]] = {}
    for item in items:
        resolved = _paper_reference(item)
        if resolved and _normalize_title(item.get("title")) == target:
            exact.setdefault(resolved, item)
    if len(exact) == 1:
        return next(iter(exact))

    def describe(item: dict[str, Any]) -> str:
        title = _clean(item.get("title") or "Untitled")
        resolved = _clean(_paper_reference(item) or "unknown ID")
        return f"{title} ({resolved})"

    if exact:
        matches = "; ".join(describe(item) for item in exact.values())
        raise NotFoundError(f"Paper title is ambiguous: {_clean(candidate)}; {matches}")

    suggestions = "; ".join(describe(item) for item in items[:3])
    suffix = f"; closest results: {suggestions}" if suggestions else ""
    raise NotFoundError(f"Paper title not found: {_clean(candidate)}{suffix}")


def _paper_rows(
    items: list[dict[str, Any]], *, include_implementation_coverage: bool = False
) -> None:
    rows = []
    for item in items:
        published = _clean(item.get("published") or item.get("date_published"))
        row = [
            _paper_id(item),
            item.get("title"),
            published[:4],
            item.get("citation_count"),
        ]
        if include_implementation_coverage:
            row.extend(
                (
                    "true"
                    if item.get("has_official_implementation") is True
                    else "false",
                    item.get("code_repository_count"),
                )
            )
        rows.append(tuple(row))
    headers = ["id", "title", "year", "citations"]
    right_align = [2, 3]
    if include_implementation_coverage:
        headers.extend(("official_implementation", "code_repositories"))
        right_align.append(5)
    _print_table(tuple(headers), rows, right_align=tuple(right_align))


def _emit_json(args: argparse.Namespace, data: Any) -> int:
    """Emit one versioned JSON document, or hand it to an in-process caller.

    ``pwc_cli.queries`` sets ``args.result_sink`` so embedders such as the MCP
    server receive exactly the ``data`` that ``--json`` would print, without
    touching stdout.
    """
    sink = getattr(args, "result_sink", None)
    if sink is not None:
        sink.append(data)
        return 0
    print(
        json.dumps(
            {"schema_version": API_CONTRACT_VERSION, "data": data},
            ensure_ascii=False,
            separators=(",", ":"),
        )
    )
    return 0


def _emit_page(
    payload: Any,
    args: argparse.Namespace,
    renderer: Callable[[list[dict[str, Any]]], None],
) -> int:
    if args.json:
        return _emit_json(args, payload)
    items, total = _rows(payload)
    renderer(items)
    page = getattr(args, "page", 1)
    page_size = getattr(args, "page_size", getattr(args, "limit", len(items) or 1))
    if total is not None and page * page_size < total:
        print(f"# more: rerun with --page {page + 1}", file=sys.stderr)
    return 0


def _paginate(items: list[dict[str, Any]], args: argparse.Namespace) -> dict[str, Any]:
    """Page a catalog the API returns whole, in the shape of the paged endpoints."""
    start = (args.page - 1) * args.page_size
    more = start + args.page_size < len(items)
    return {
        "count": len(items),
        "page": args.page,
        "next_page": args.page + 1 if more else None,
        "results": items[start : start + args.page_size],
    }


def _emit_paper_page(payload: Any, args: argparse.Namespace) -> int:
    return _emit_page(
        payload,
        args,
        lambda items: _paper_rows(
            items,
            include_implementation_coverage=args.implementation_coverage,
        ),
    )


def _require_official_implementation_filter(
    payload: Any, args: argparse.Namespace
) -> None:
    if not getattr(args, "has_official_implementation", False):
        return
    applied = payload.get("applied_filters") if isinstance(payload, dict) else None
    if not isinstance(applied, dict) or applied.get(
        "has_official_implementation"
    ) not in ("true", True):
        raise ResponseError(
            "Papers API did not confirm has_official_implementation; "
            "refusing unfiltered results"
        )


def _validate_date_range(args: argparse.Namespace) -> None:
    if (
        args.start_date is not None
        and args.end_date is not None
        and args.start_date > args.end_date
    ):
        raise UsageError("start date must be on or before end date")


def search(args: argparse.Namespace, client: Client) -> int:
    query = args.query.strip()
    if not query:
        raise UsageError("search query must not be empty")
    _validate_date_range(args)
    params = {
        "q": query,
        "page": args.page,
        "page_size": args.limit,
        "mode": args.mode,
        "start_date": args.start_date,
        "end_date": args.end_date,
    }
    if args.has_official_implementation:
        params["has_official_implementation"] = True
    payload = client.get(
        "papers/search",
        params,
    ).json()
    _require_official_implementation_filter(payload, args)
    return _emit_paper_page(payload, args)


LINEAGE_EMPTY = "- No explicit catalog links (this does not mean none exist)"
RESOURCE_LIMIT = 10


def _entity_names(items: object) -> str:
    return ", ".join(
        str(item.get("name") or item.get("slug"))
        for item in items or []
        if isinstance(item, dict) and (item.get("name") or item.get("slug"))
    )


def paper_info(args: argparse.Namespace, client: Client) -> int:
    paper = _resolve_paper(args.paper, client)
    payload = client.get(
        f"papers/{quote(paper, safe='.')}",
        {"include_resources": args.include_resources},
    ).json()
    evaluations = None
    if args.include_evals:
        paper_id = payload.get("id")
        if not paper_id:
            raise ResponseError("Paper response did not contain an ID")
        evaluations = _paper_evaluations(client, paper_id)
        payload = {**payload, "evaluations": evaluations}
    if args.json:
        return _emit_json(args, payload)
    organizations = _entity_names(payload.get("organizations"))
    fields = (
        ("id", payload.get("arxiv_id") or payload.get("id")),
        ("title", payload.get("title")),
        ("published", payload.get("published")),
        ("authors", ", ".join(payload.get("authors") or [])),
        ("organizations", organizations),
        (
            "conference",
            payload.get("conference_name")
            or re.sub(r"\s+\d{1,2}$", "", str(payload.get("proceeding") or ""))
            or payload.get("conference"),
        ),
        (
            "proceeding",
            payload.get("proceeding") if payload.get("conference_name") else None,
        ),
        ("tasks", _entity_names(payload.get("tasks"))),
        ("methods", _entity_names(payload.get("methods"))),
        ("citations", payload.get("citation_count")),
        (
            "official_implementation",
            "true" if payload.get("has_official_implementation") is True else "false",
        ),
        ("code_repositories", payload.get("code_repository_count")),
        ("url", payload.get("url_abs") or payload.get("source_url")),
        ("tldr", payload.get("tldr")),
    )
    for label, value in fields:
        if value not in (None, "", []):
            print(f"{label}: {_clean(value)}")

    abstract = payload.get("abstract")
    if abstract:
        print("\n## Abstract\n")
        print(str(abstract).replace("\r", "").strip())

    if evaluations is not None:
        _render_paper_evaluations(evaluations["results"])

    print("\n## Paper lineage")
    for title, papers in (
        ("Predecessors", payload.get("predecessor_papers") or []),
        ("Successors", payload.get("successor_papers") or []),
    ):
        print(f"\n### {title}\n")
        if papers:
            for related_paper in papers:
                print(_paper_info_lineage_markdown(related_paper))
        else:
            print(LINEAGE_EMPTY)

    if args.include_resources:
        for title, field in (
            ("Repositories", "repositories"),
            ("Project pages", "project_pages"),
        ):
            resources = [
                resource
                for resource in payload.get(field) or []
                if (resource.get("url") if isinstance(resource, dict) else resource)
            ]
            resources.sort(
                key=lambda resource: (
                    not (
                        isinstance(resource, dict)
                        and resource.get("is_official") is True
                    )
                )
            )
            if resources:
                print(f"\n## {title}\n")
                for resource in resources[:RESOURCE_LIMIT]:
                    if isinstance(resource, dict):
                        official = (
                            "**Official:** " if resource.get("is_official") else ""
                        )
                        url = resource["url"]
                    else:
                        official = ""
                        url = resource
                    print(f"- {official}{_clean(url)}")
                if len(resources) > RESOURCE_LIMIT:
                    hidden = len(resources) - RESOURCE_LIMIT
                    print(f"- … and {hidden:,} more (use --json for all)")

        artifacts = [
            (label, url)
            for label, field in (
                ("Model", "hf_models"),
                ("Dataset", "hf_datasets"),
                ("Space", "hf_spaces"),
            )
            for url in payload.get(field) or []
            if url
        ]
        if artifacts:
            print("\n## Hugging Face artifacts\n")
            for label, url in artifacts:
                print(f"- **{label}:** {_clean(url)}")

        threads = [
            thread for thread in payload.get("x_threads") or [] if thread.get("url")
        ]
        if threads:
            print("\n## X threads\n")
            for thread in threads:
                author = _clean(thread.get("author_name") or "")
                handle = _clean(thread.get("author_handle") or "")
                print(f"- **{author} (@{handle}):** {_clean(thread['url'])}")
    return 0


def paper_evaluations(args: argparse.Namespace, client: Client) -> int:
    paper = _resolve_paper(args.paper, client)
    detail = client.get(
        f"papers/{quote(paper, safe='.')}", {"include_resources": False}
    ).json()
    paper_id = detail.get("id") if isinstance(detail, dict) else None
    if not paper_id:
        raise ResponseError("Paper response did not contain an ID")
    payload = client.get(
        "evaluations/",
        {
            "page": args.page,
            "page_size": args.page_size,
            "paper_id": paper_id,
            "ordering": "-benchmark_popularity",
        },
    ).json()
    items, count = _rows(payload)
    data = {
        "count": count if count is not None else len(items),
        "page": args.page,
        "next_page": payload.get("next_page") if isinstance(payload, dict) else None,
        "results": _merged_evaluations(items),
    }
    if args.json:
        return _emit_json(args, data)
    _render_paper_evaluations(data["results"])
    return 0


def _paper_info_lineage_markdown(item: dict[str, Any]) -> str:
    reference = item.get("route_identifier")
    title = (
        str(item.get("title") or reference or "Unknown paper")
        .replace("\\", "\\\\")
        .replace("[", "\\[")
        .replace("]", "\\]")
    )
    published = f" ({item['published']})" if item.get("published") else ""
    if not reference:
        return f"- {title}{published}"
    url = f"https://paperswithcode.co/paper/{quote(str(reference), safe='.')}"
    return f"- [{title}]({url}){published}"


def paper_read(args: argparse.Namespace, client: Client) -> int:
    paper = _resolve_paper(args.paper, client)
    path = f"research/papers/{quote(paper, safe='.')}/read"
    chunked = args.offset is not None or args.max_bytes is not None
    offset = args.offset or 0
    params: dict[str, object | None] = {}
    if chunked:
        params = {"offset": offset, "limit": args.max_bytes or READ_MAX_BYTES}
    if offset:
        # A nonzero offset must name the content version it continues.
        probe = client.get(path, {"offset": 0, "limit": 1})
        params["content_version"] = probe.headers.get("x-pwc-content-version")
    response = client.get(path, params or None)
    markdown = response.body.decode("utf-8", errors="replace")
    next_text = response.headers.get("x-pwc-next-offset") if chunked else None
    next_offset = int(next_text) if next_text else None
    if args.json:
        data: dict[str, Any] = {"paper": paper, "markdown": markdown}
        if chunked:
            data.update(offset=offset, next_offset=next_offset)
        return _emit_json(args, data)
    sys.stdout.write(markdown)
    if markdown and not markdown.endswith("\n"):
        sys.stdout.write("\n")
    if next_offset is not None:
        print(f"# more: rerun with --offset {next_offset}", file=sys.stderr)
    return 0


def _is_missing_paper(error: Exception) -> bool:
    if isinstance(error, HTTPStatusError):
        return error.status == 404
    return isinstance(error, ResponseError) and str(error).startswith(
        "Paper title not found"
    )


def _public_paper(reference: str, client: Client) -> dict[str, Any] | None:
    """The public-metadata API's record for a reference, or None (best effort)."""
    try:
        payload = client.get(
            f"papers/{quote(reference.strip(), safe='/:')}/public-metadata"
        ).json()
    except (TransportError, ResponseError):
        return None
    return payload if isinstance(payload, dict) and payload.get("title") else None


def _print_public_paper(record: dict[str, Any]) -> None:
    links = [
        link
        for link in record.get("available_at") or []
        if isinstance(link, dict) and link.get("url")
    ]
    lines = [
        "Not indexed on Papers With Code — available at:"
        if links
        else "Not indexed on Papers With Code."
    ]
    lines.extend(
        f"- {_clean(link.get('label') or link.get('kind') or 'Link')}: "
        f"{_clean(link['url'])}"
        for link in links
    )
    lines.append("")
    for label, value in (
        ("title", record.get("title")),
        ("published", record.get("published")),
        ("authors", ", ".join(str(name) for name in record.get("authors") or [])),
        ("metadata_source", record.get("metadata_source")),
    ):
        if value:
            lines.append(f"{label}: {_clean(value)}")
    if record.get("abstract"):
        lines.extend(["", "## Abstract", "", str(record["abstract"]).strip()])
    print("\n".join(lines) + "\n", file=sys.stderr)


def _with_public_metadata(args: argparse.Namespace, client: Client) -> int:
    """Run ``paper info`` or ``paper read``, explaining papers outside the catalog.

    A miss raises a not-found error (exit status 5); stderr adds
    the public-metadata API's record and where the paper is available. A
    reference the API resolves to a catalog paper (an arXiv or Hugging Face
    URL, say) is retried with its arXiv or catalog ID. Embedders calling the handlers directly (the MCP server)
    get the plain error and run their own fallback.
    """
    try:
        return args.handler(args, client)
    except (HTTPStatusError, ResponseError) as error:
        if not _is_missing_paper(error):
            raise
        record = _public_paper(args.paper, client)
        if record is None:
            raise
        # Markdown reads key arXiv papers by arXiv ID, not the numeric ID.
        catalog_id = str(record.get("arxiv_id") or record.get("catalog_id") or "")
        if record.get("in_catalog") is not True:
            _print_public_paper(record)
            if isinstance(error, HTTPStatusError):
                raise NotFoundError(
                    f"Paper not indexed on Papers With Code: {args.paper.strip()}"
                ) from error
            raise
        if not catalog_id.strip() or catalog_id.strip() == args.paper.strip():
            raise
    args.paper = catalog_id.strip()
    return args.handler(args, client)


def paper_list(args: argparse.Namespace, client: Client) -> int:
    _validate_date_range(args)
    if len(args.author) > 10:
        raise UsageError("at most 10 author filters are allowed")
    requested_filters = {
        name: value
        for name, value in {
            "task": args.task,
            "method": args.method,
            "conference": args.conference,
            "framework": args.framework,
            "organization": args.organization,
            "start_date": args.start_date.isoformat()
            if args.start_date is not None
            else None,
            "end_date": args.end_date.isoformat()
            if args.end_date is not None
            else None,
            "has_official_implementation": "true"
            if args.has_official_implementation
            else None,
        }.items()
        if value is not None
    }
    params = {
        "page": args.page,
        "page_size": args.page_size,
        "search": args.search,
        "start_date": args.start_date,
        "end_date": args.end_date,
        "task": args.task,
        "method": args.method,
        "conference": args.conference,
        "framework": args.framework,
        "organization": args.organization,
        "author": args.author or None,
        "latest_only": not args.all_versions,
        "order_by": args.order_by,
        "order_dir": args.order_dir,
        "include_resources": args.include_resources,
    }
    if args.has_official_implementation:
        params["has_official_implementation"] = True
    try:
        payload = client.get("papers/", params).json()
    except HTTPStatusError as error:
        missing = MISSING_AUTHOR.match(_http_error_detail(error))
        if args.author and error.status == 404 and missing:
            raise _author_not_found(missing.group(1), client) from error
        if args.author and error.status in {404, 409, 422}:
            raise UsageError(_author_filter_error_message(error)) from error
        if error.status == 404:
            _validate_paper_list_filters(args, client)
        raise
    if requested_filters:
        applied = payload.get("applied_filters")
        if not isinstance(applied, dict) or any(
            str(applied.get(name, "")).casefold() != str(value).casefold()
            for name, value in requested_filters.items()
        ):
            raise ResponseError(
                "Papers API did not confirm the requested catalog filters; "
                "the server must be upgraded before using these flags"
            )
    if args.author:
        applied_authors = (payload.get("applied_filters") or {}).get("authors")
        if not _authors_confirmed(args.author, applied_authors):
            raise ResponseError(
                "Papers API did not confirm the requested author filters; "
                "the server must be upgraded before using --author"
            )
    items, _total = _rows(payload)
    if not items:
        _validate_paper_list_filters(args, client)
    return _emit_paper_page(payload, args)


def _validate_paper_list_filters(args: argparse.Namespace, client: Client) -> None:
    lookups = (
        (args.task, _find_task),
        (args.method, _find_method),
        (args.conference, _find_conference_filter),
        (args.organization, _find_organization),
        (args.framework, _find_framework),
    )
    for reference, find in lookups:
        if reference is not None and not reference.strip().isdigit():
            find(reference, client)


def _find_conference_filter(name: str, client: Client) -> dict[str, Any]:
    return _find_conference(name, client, ("name", "slug", "short_name", "id"))


def _authors_confirmed(requested: list[str], applied: object) -> bool:
    if not isinstance(applied, list) or not applied:
        return False
    if any(
        not isinstance(author, dict)
        or not str(author.get("id", "")).isdigit()
        or not str(author.get("name", "")).strip()
        for author in applied
    ):
        return False

    def matches(reference: str, author: dict) -> bool:
        value = reference.strip()
        if value.isdigit():
            return int(value) == int(author["id"])
        if value.startswith("@"):
            return value[1:].strip().casefold() == str(
                author.get("hf_username") or ""
            ).casefold()
        return " ".join(value.split()).casefold() == " ".join(
            str(author["name"]).split()
        ).casefold()

    return all(
        any(matches(reference, author) for author in applied)
        for reference in requested
    )


def _author_not_found(reference: str, client: Client) -> NotFoundError:
    try:
        payload = client.get("authors/", {"search": reference, "page_size": 5}).json()
        candidates, _total = _rows(payload)
    except (TransportError, ResponseError):
        candidates = []
    choices = [
        f"{item['full_name']} (--author {item['id']})"
        for item in candidates
        if item.get("full_name") and str(item.get("id", "")).isdigit()
    ][:3]
    suffix = f"; closest results: {', '.join(choices)}" if choices else ""
    return NotFoundError(f"Author not found: {reference}{suffix}")


def _author_filter_error_message(error: HTTPStatusError) -> str:
    try:
        payload = json.loads(error.detail)
    except json.JSONDecodeError:
        return f"author filter request failed ({error.status})"
    detail = payload.get("detail") if isinstance(payload, dict) else None
    if isinstance(detail, str):
        return detail
    if not isinstance(detail, dict) or detail.get("code") != "ambiguous_author":
        return f"author filter request failed ({error.status})"

    reference = str(detail.get("reference") or "Author")
    choices = []
    for candidate in detail.get("candidates") or []:
        if not isinstance(candidate, dict) or not str(candidate.get("id", "")).isdigit():
            continue
        metadata = [str(candidate.get("name") or reference)]
        if candidate.get("hf_username"):
            metadata.append(f"@{candidate['hf_username']}")
        choices.append(f"--author {candidate['id']} ({', '.join(metadata)})")
    suffix = f"; retry with {' or '.join(choices)}" if choices else ""
    return f"{reference} is ambiguous{suffix}"


def paper_recent(args: argparse.Namespace, client: Client) -> int:
    return _emit_paper_page(
        client.get("papers/recent", {"limit": args.limit}).json(), args
    )


def paper_trending(args: argparse.Namespace, client: Client) -> int:
    return _emit_paper_page(
        client.get(
            "papers/trending",
            {
                "limit": args.limit,
                "max_age_days": args.max_age_days,
                "min_velocity": args.min_velocity,
            },
        ).json(),
        args,
    )


def paper_related(args: argparse.Namespace, client: Client) -> int:
    paper = _resolve_paper(args.paper, client)
    return _emit_paper_page(
        client.get(
            f"papers/{quote(paper, safe='.')}/related", {"limit": args.limit}
        ).json(),
        args,
    )


def _lineage_markdown(item: dict[str, Any]) -> str:
    reference = item.get("reference")
    title = (
        str(item.get("title") or reference or "Unknown paper")
        .replace("\\", "\\\\")
        .replace("[", "\\[")
        .replace("]", "\\]")
    )
    if not reference:
        return f"- {title}"
    url = f"https://paperswithcode.co/paper/{quote(str(reference), safe='.')}"
    return f"- [{title}]({url}) (`{_clean(reference)}`)"


def paper_lineage(args: argparse.Namespace, client: Client) -> int:
    paper_reference = _resolve_paper(args.paper, client)
    payload = client.get(
        f"research/papers/{quote(paper_reference, safe='.')}/lineage"
    ).json()
    if args.json:
        return _emit_json(args, payload)
    paper = payload.get("paper") or {}
    print("# Paper lineage")
    for title, items in (
        ("Paper", [paper] if paper else []),
        ("Predecessors", payload.get("predecessors") or []),
        ("Successors", payload.get("successors") or []),
    ):
        print(f"\n## {title}\n")
        if items:
            for item in items:
                print(_lineage_markdown(item))
        else:
            print("- None" if title == "Paper" else LINEAGE_EMPTY)
    return 0


def _area_catalog(client: Client) -> list[dict[str, Any]]:
    payload = client.get(
        "areas/",
        {"page": 1, "page_size": 500, "ordering": "name"},
    ).json()
    areas, _total = _rows(payload)
    return areas


# Common names for the catalog's areas, which agents and users reach for first.
AREA_ALIASES = {
    "computer vision": "vision",
    "cv": "vision",
    "image": "vision",
    "images": "vision",
    "nlp": "language",
    "natural language": "language",
    "natural language processing": "language",
    "text": "language",
    "speech": "audio",
    "speech processing": "audio",
    "audio and speech": "audio",
    "videos": "video",
}


def _area_target(reference: str, areas: Iterable[tuple[str, str]]) -> str:
    """The casefolded area ID or name to match; a common name maps to its area
    unless an area is literally called that."""
    target = reference.strip().casefold()
    known = {value.casefold() for pair in areas for value in pair}
    return target if target in known else AREA_ALIASES.get(target, target)


def _resolve_area(
    reference: str | None, client: Client
) -> tuple[str | None, dict[str, str]]:
    areas = _area_catalog(client)
    names = {
        str(item.get("id")): str(item.get("name"))
        for item in areas
        if item.get("id") is not None and item.get("name")
    }
    if reference is None:
        return None, names

    target = _area_target(reference, names.items())
    for area_id, name in names.items():
        if target in (area_id.casefold(), name.casefold()):
            return area_id, names

    available = ", ".join(sorted(names.values(), key=str.casefold))
    raise NotFoundError(f"Area not found: {reference}; available areas: {available}")


def _ordering(field: str, direction: str) -> str:
    return f"-{field}" if direction == "desc" else field


def _task_list_grouped(args: argparse.Namespace, client: Client) -> int:
    if args.page != 1 or args.page_size != 50 or args.level is not None:
        raise UsageError(
            "--group-by-area cannot be combined with pagination or --level; "
            "use --flat for the complete task endpoint"
        )

    payload = client.get("areas/with-tasks/").json()
    areas, _total = _rows(payload)
    if args.area:
        available_areas = areas
        target = _area_target(
            args.area,
            ((str(area.get("id") or ""), str(area.get("name") or "")) for area in areas),
        )
        areas = [
            area
            for area in areas
            if target
            in (
                str(area.get("id") or "").casefold(),
                str(area.get("name") or "").casefold(),
            )
        ]
        if not areas:
            names = ", ".join(
                sorted(
                    (
                        str(area.get("name"))
                        for area in available_areas
                        if area.get("name")
                    ),
                    key=str.casefold,
                )
            )
            raise NotFoundError(
                f"Area not found: {args.area}; available areas: {names}"
            )

    reverse = args.order_dir == "desc"

    def sort_key(item: dict[str, Any]):
        value = item.get(args.order_by)
        if isinstance(value, str):
            value = value.casefold()
        return value is None, value

    grouped = []
    for area in areas:
        tasks = [task for task in area.get("tasks") or [] if isinstance(task, dict)]
        tasks.sort(key=sort_key, reverse=reverse)
        grouped.append({**area, "tasks": tasks})
    data = {"results": grouped}
    if args.json:
        return _emit_json(args, data)

    for area_index, area in enumerate(grouped):
        if area_index:
            print()
        print(f"# Area: {_clean(area.get('name'))}")
        tasks = area["tasks"]
        if not tasks:
            print("\n- None")
            continue
        for task in tasks:
            name = _clean(task.get("name") or task.get("slug") or "Unnamed task")
            slug = _clean(task.get("slug"))
            counts = []
            for field, singular, plural in (
                ("paper_count", "paper", "papers"),
                ("benchmark_count", "benchmark", "benchmarks"),
                ("evaluation_count", "eval", "evals"),
            ):
                count = task.get(field)
                count_text = f"{int(count):,}" if count is not None else "unknown"
                counts.append(f"{count_text} {singular if count == 1 else plural}")
            slug_text = f" (`{slug}`)" if slug else ""
            print(f"- **{name}**{slug_text} — {' · '.join(counts)}")
    return 0


def task_list(args: argparse.Namespace, client: Client) -> int:
    automatic_grouping = (
        sys.stdout.isatty()
        and not args.json
        and not args.flat
        and args.page == 1
        and args.page_size == 50
        and args.search is None
        and args.level is None
    )
    if args.group_by_area or automatic_grouping:
        return _task_list_grouped(args, client)

    area_id, area_names = _resolve_area(args.area, client)
    payload = client.get(
        "tasks/",
        {
            "page": args.page,
            "page_size": args.page_size,
            **({"q": args.search} if args.search else {}),
            "area_id": area_id,
            "level": args.level,
            "visible_only": args.visible_only,
            "ordering": _ordering(args.order_by, args.order_dir),
        },
    ).json()

    def render(items: list[dict[str, Any]]) -> None:
        _print_table(
            (
                "id",
                "slug",
                "name",
                "area",
                "level",
                "papers",
                "benchmarks",
                "evals",
            ),
            [
                (
                    item.get("id"),
                    item.get("slug"),
                    item.get("name"),
                    area_names.get(str(item.get("area_id")), ""),
                    item.get("level"),
                    item.get("paper_count"),
                    item.get("benchmark_count"),
                    item.get("evaluation_count"),
                )
                for item in items
            ],
            right_align=(4, 5, 6, 7),
        )

    return _emit_page(payload, args, render)


def _task_match(name: str, items: list[dict[str, Any]]) -> dict[str, Any] | None:
    target = name.strip().casefold()
    fields = ("name", "slug", "id")
    for field in fields:
        for item in items:
            if str(item.get(field) or "").strip().casefold() == target:
                return item
    return _normalized_entity_match(name, items, fields)


def _full_catalog(client: Client, path: str, page_size: int) -> list[dict[str, Any]]:
    """Return every row of a paginated list API, page by page."""
    items: list[dict[str, Any]] = []
    page = 1
    while True:
        rows, total = _rows(
            client.get(path, {"page": page, "page_size": page_size}).json()
        )
        items.extend(rows)
        if not rows or total is None or len(items) >= total:
            return items
        page += 1


def _task_catalog(client: Client) -> list[dict[str, Any]]:
    """Return every task; the task list API serves at most 100 per page."""
    return _full_catalog(client, "tasks/", 100)


def _task_keyword_match(
    reference: str, tasks: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """Resolve a curated synonym such as "lip reading" from the tasks' keywords.

    The task search matches names only. Parents often repeat a subtask's
    keywords ("dehazing" is on Image Restoration and Image Dehazing), so the
    most specific task wins when it is the only match at the deepest level;
    any other shared keyword stays unresolved.
    """
    target = _normalize_entity_name(reference)
    if len(target) < 3:
        return None
    matches = [
        task
        for task in tasks
        if target
        in {
            _normalize_entity_name(keyword)
            for keyword in str(task.get("keywords") or "").split(",")
        }
    ]
    if not matches:
        return None
    deepest = max(int(task.get("level") or 0) for task in matches)
    specific = [task for task in matches if int(task.get("level") or 0) == deepest]
    return specific[0] if len(specific) == 1 else None


def _task_reference(item: dict[str, Any], *, markdown: bool) -> str:
    name = str(item.get("name") or item.get("slug") or item.get("id") or "Task")
    slug = item.get("slug") or item.get("id")
    url = f"https://paperswithcode.co/tasks/{quote(str(slug), safe='-')}"
    return f"[{_markdown_text(name)}]({url})" if markdown else f"{name} [{slug}]"


def _task_paper_reference(item: dict[str, Any], *, markdown: bool) -> str:
    title = str(item.get("title") or item.get("arxiv_id") or item.get("id") or "Paper")
    reference = item.get("arxiv_id") or item.get("id")
    url = item.get("url_abs") or (
        f"https://paperswithcode.co/paper/{quote(str(reference), safe='.')}"
        if reference
        else None
    )
    if markdown and url:
        return f"[{_markdown_text(title)}]({url})"
    return f"{title} [{reference}]" if reference else title


def _common_methods(papers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    counts: dict[str, dict[str, Any]] = {}
    for paper in papers:
        for method in paper.get("methods") or []:
            if not isinstance(method, dict):
                continue
            key = str(method.get("slug") or method.get("id") or "")
            if not key:
                continue
            entry = counts.setdefault(key, {**method, "paper_count": 0})
            entry["paper_count"] += 1
    return sorted(
        counts.values(),
        key=lambda item: (
            -int(item["paper_count"]),
            str(item.get("name") or "").casefold(),
        ),
    )[:8]


def _api_ranked_benchmarks(
    page_benchmarks: object,
    trend_payload: object,
) -> list[dict[str, Any]]:
    if not isinstance(page_benchmarks, list):
        raise ResponseError("task page API did not contain a benchmark list")
    if not isinstance(trend_payload, dict) or not isinstance(
        trend_payload.get("results"), list
    ):
        raise ResponseError(
            "benchmark trends API returned an unexpected response shape"
        )

    benchmarks = [item for item in page_benchmarks if isinstance(item, dict)]
    by_id = {str(item.get("id")): item for item in benchmarks}
    ranked = []
    ranked_ids = set()
    for trend in trend_payload["results"]:
        if not isinstance(trend, dict):
            continue
        benchmark_id = str(trend.get("id"))
        benchmark = by_id.get(benchmark_id)
        if benchmark is None:
            continue
        ranked.append({**benchmark, **trend})
        ranked_ids.add(benchmark_id)
    ranked.extend(
        benchmark
        for benchmark in benchmarks
        if str(benchmark.get("id")) not in ranked_ids
    )
    return ranked


def _find_task(name: str, client: Client) -> dict[str, Any]:
    search_payload = client.get(
        "tasks/",
        {"q": name, "page": 1, "page_size": 100},
    ).json()
    candidates, _total = _rows(search_payload)
    summary = _task_match(name, candidates) or _task_keyword_match(
        name, _task_catalog(client)
    )
    if summary is None:
        suggestions = _closest_names(name, candidates)
        suffix = f"; closest results: {suggestions}" if suggestions else ""
        raise NotFoundError(f"Task not found: {name}{suffix}")
    return summary


def task_detail(args: argparse.Namespace, client: Client) -> int:
    if not args.name:
        raise ResponseError("task inspection requires --name")
    if args.name.strip().isdigit():
        summary = client.get(f"tasks/{quote(args.name.strip(), safe='')}").json()
    else:
        summary = _find_task(args.name, client)

    task_id = str(summary["id"])
    page = client.get(f"tasks/{quote(task_id, safe='')}/page").json()
    if not isinstance(page, dict) or not isinstance(page.get("task"), dict):
        raise ResponseError("task page API returned an unexpected response shape")
    benchmark_trends = client.get(
        f"tasks/{quote(task_id, safe='')}/trending-benchmarks",
        {"limit": 100, "min_recent_papers": 0},
    ).json()
    benchmarks = _api_ranked_benchmarks(page.get("benchmarks"), benchmark_trends)
    papers_payload = client.get(
        f"tasks/{quote(task_id, safe='')}/papers",
        {
            "page": 1,
            "page_size": 100,
            "order_by": "trending",
            "order_dir": "desc",
            "include_resources": True,
        },
    ).json()
    papers, paper_total = _rows(papers_payload)
    areas = _area_catalog(client)
    area = next(
        (item for item in areas if str(item.get("id")) == str(summary.get("area_id"))),
        None,
    )

    task = {**page["task"]}
    for field in ("paper_count", "benchmark_count", "evaluation_count"):
        if summary.get(field) is not None:
            task[field] = summary[field]
    data = {
        "task": task,
        "area": area,
        "parents": page.get("parents") or [],
        "sisters": page.get("sisters") or [],
        "recommended_frameworks": page.get("recommended_frameworks") or [],
        "children": page.get("children") or [],
        "benchmarks": benchmarks,
        "subtask_benchmarks": page.get("subtask_benchmarks") or [],
        "common_methods": _common_methods(papers),
        "paper_sample_size": len(papers),
        "paper_count": paper_total if paper_total is not None else len(papers),
        "papers": papers[:10],
    }
    if args.json:
        return _emit_json(args, data)

    interactive = sys.stdout.isatty()
    markdown = not interactive
    name = str(task.get("name") or task.get("slug") or args.name)
    print(name if interactive else f"# {_markdown_text(name)}")
    metadata = []
    if area and area.get("name"):
        metadata.append(f"Area: {area['name']}")
    if task.get("level") is not None:
        metadata.append(f"Level: {task['level']}")
    for field, label in (
        ("paper_count", "papers"),
        ("benchmark_count", "benchmarks"),
        ("evaluation_count", "evaluations"),
    ):
        if task.get(field) is not None:
            metadata.append(f"{int(task[field]):,} {label}")
    if metadata:
        print(f"\n{' · '.join(metadata)}")
    if task.get("description"):
        description = _absolute_links(
            str(task["description"]).replace("\r", " ").replace("\n", " ")
        )
        print(f"\n{_markdown_text(description) if markdown else description}")
    task_slug = task.get("slug") or task.get("id")
    task_url = f"https://paperswithcode.co/tasks/{quote(str(task_slug), safe='-')}"
    task_link = f"[View task]({task_url})" if markdown else f"View task: {task_url}"
    print(f"\n{task_link}")

    def heading(title: str) -> None:
        print(f"\n{'## ' if markdown else ''}{title}\n")

    parents = data["parents"]
    if parents:
        heading("Task hierarchy")
        chain = list(reversed(parents)) + [task]
        print(" → ".join(_task_reference(item, markdown=markdown) for item in chain))

    trends = task.get("research_trends") or []
    if trends:
        heading("Research trends")
        for trend in trends:
            print(f"- {_markdown_text(trend) if markdown else str(trend)}")

    frameworks = data["recommended_frameworks"]
    if frameworks:
        heading("Recommended frameworks")
        for framework in frameworks:
            framework_name = "/".join(
                part for part in (framework.get("owner"), framework.get("name")) if part
            ) or str(framework.get("url") or framework.get("id"))
            stars = int(framework.get("num_stars") or 0)
            if markdown:
                print(
                    f"- [{_markdown_text(framework_name)}]({framework.get('url')}) — {stars:,} stars"
                )
            else:
                print(f"- {framework_name} — {stars:,} stars — {framework.get('url')}")

    for title, items in (
        ("Sister tasks", data["sisters"]),
        ("Subtasks", data["children"]),
    ):
        if items:
            heading(title)
            for item in items:
                print(f"- {_task_reference(item, markdown=markdown)}")

    methods = data["common_methods"]
    if methods:
        heading(f"Common methods (from {len(papers)} sampled papers)")
        for method in methods:
            method_name = str(
                method.get("name") or method.get("slug") or method.get("id")
            )
            method_slug = method.get("slug") or method.get("id")
            method_url = (
                f"https://paperswithcode.co/methods/{quote(str(method_slug), safe='-')}"
            )
            label = (
                f"[{_markdown_text(method_name)}]({method_url})"
                if markdown
                else f"{method_name} [{method_slug}]"
            )
            print(f"- {label} — {int(method['paper_count']):,} papers")

    benchmarks = data["benchmarks"]
    if benchmarks:
        heading("Benchmarks")
        for benchmark in benchmarks:
            benchmark_name = str(
                benchmark.get("name") or benchmark.get("slug") or benchmark.get("id")
            )
            benchmark_slug = benchmark.get("slug") or benchmark.get("id")
            benchmark_url = f"https://paperswithcode.co/benchmark/{quote(str(benchmark_slug), safe='-')}"
            label = (
                f"[{_markdown_text(benchmark_name)}]({benchmark_url})"
                if markdown
                else f"{benchmark_name} [{benchmark_slug}]"
            )
            details = []
            if benchmark.get("paper_count") is not None:
                details.append(f"{int(benchmark['paper_count']):,} papers")
            if benchmark.get("support_weighted_score") is not None:
                details.append(
                    f"trend score: {float(benchmark['support_weighted_score']):.2f}"
                )
            if benchmark.get("best_model_name"):
                details.append(f"best model: {benchmark['best_model_name']}")
            suffix = f" — {', '.join(details)}" if details else ""
            print(f"- {label}{suffix}")

    subtask_benchmarks = {
        str(item.get("subtask_id")): item.get("benchmarks") or []
        for item in data["subtask_benchmarks"]
        if isinstance(item, dict)
    }
    if any(subtask_benchmarks.values()):
        heading("Benchmarks by subtask")
        for child in data["children"]:
            child_benchmarks = subtask_benchmarks.get(str(child.get("id")), [])
            if not child_benchmarks:
                continue
            print(f"- {_task_reference(child, markdown=markdown)}")
            for benchmark in child_benchmarks:
                benchmark_name = str(
                    benchmark.get("name")
                    or benchmark.get("slug")
                    or benchmark.get("id")
                )
                benchmark_slug = benchmark.get("slug") or benchmark.get("id")
                benchmark_url = (
                    "https://paperswithcode.co/benchmark/"
                    f"{quote(str(benchmark_slug), safe='-')}"
                )
                label = (
                    f"[{_markdown_text(benchmark_name)}]({benchmark_url})"
                    if markdown
                    else f"{benchmark_name} [{benchmark_slug}]"
                )
                print(f"  - {label}")

    top_papers = data["papers"]
    if top_papers:
        heading(f"Trending papers (top {len(top_papers)} of {data['paper_count']})")
        for paper in top_papers:
            details = []
            if paper.get("published"):
                details.append(str(paper["published"]))
            if paper.get("citation_count") is not None:
                details.append(f"{int(paper['citation_count']):,} citations")
            suffix = f" — {', '.join(details)}" if details else ""
            print(f"- {_task_paper_reference(paper, markdown=markdown)}{suffix}")
    return 0


def _method_keyword_match(
    reference: str, methods: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """Resolve a curated alias such as "GDBT" from the methods' keywords.

    The methods search ignores keywords, so callers pass every method. Only a
    unique match resolves; an alias shared by several methods stays ambiguous.
    When no keyword matches, curated aliases and trailing acronyms such as the
    "ICP" in "Iterative Closest Point (ICP)" resolve under the same rule.
    """
    target = _normalize_entity_name(reference)
    if len(target) < 3:
        return None
    matches = [
        method
        for method in methods
        if target
        in {
            _normalize_entity_name(keyword)
            for keyword in str(method.get("keywords") or "").split(",")
        }
    ]
    if matches:
        return matches[0] if len(matches) == 1 else None
    matches = [method for method in methods if target in _method_alias_forms(method)]
    return matches[0] if len(matches) == 1 else None


def _trailing_abbreviation(name: str) -> str | None:
    """Read the acronym from a name such as "Advantage Actor-Critic (A2C)".

    Digits in the acronym, like the 2 in A2C, need not appear in the name,
    but at least two letters must.
    """
    match = _TRAILING_PARENTHETICAL.search(name)
    if match is None:
        return None
    abbreviation = _normalize_entity_name(match.group(1))
    letters = re.sub(r"[0-9]+", "", abbreviation)
    if len(letters) < 2:
        return None
    if _without_abbreviation(f"{name[: match.start()]} ({letters})") is None:
        return None
    return abbreviation


def _method_alias_forms(method: dict[str, Any]) -> set[str]:
    """Name a method by its curated aliases and its names' trailing acronyms.

    "Iterative Closest Point (ICP)" answers to "ICP" without making ICP a
    paper-tagging keyword, where it would match inside unrelated acronyms.
    """
    aliases = [str(alias) for alias in method.get("aliases") or [] if alias]
    forms = {_normalize_entity_name(alias) for alias in aliases}
    forms.update(
        _normalize_entity_name(_TRAILING_PARENTHETICAL.sub("", alias))
        for alias in aliases
        if _trailing_abbreviation(alias)
    )
    for value in [method.get("name"), method.get("full_name"), *aliases]:
        abbreviation = _trailing_abbreviation(str(value or ""))
        if abbreviation:
            forms.add(abbreviation)
    forms.discard("")
    return forms


def _find_method(name: str, client: Client) -> dict[str, Any]:
    payload = client.get(
        "methods/",
        {"q": name, "page": 1, "page_size": 100},
    ).json()
    candidates, _total = _rows(payload)
    try:
        return _exact_entity_match(
            name,
            candidates,
            label="Method",
            fields=("name", "full_name", "slug", "id"),
        )
    except NotFoundError:
        # The method list API serves at most 500 rows per page.
        catalog = _full_catalog(client, "methods/", 500)
        summary = _method_keyword_match(name, catalog)
        if summary is None:
            raise
        return summary


def method_detail(args: argparse.Namespace, client: Client) -> int:
    if not args.name:
        raise ResponseError("method inspection requires --name")
    if args.name.strip().isdigit():
        method = client.get(f"methods/{quote(args.name.strip(), safe='')}").json()
    else:
        summary = _find_method(args.name, client)
        method_id = quote(str(summary.get("id") or summary.get("slug")), safe="")
        method = client.get(f"methods/{method_id}").json()
    area = next(
        (
            item
            for item in _area_catalog(client)
            if str(item.get("id")) == str(method.get("area_id"))
        ),
        None,
    )
    data = {"method": method, "area": area}
    if args.json:
        return _emit_json(args, data)

    _entity_heading(method.get("name") or method.get("slug"))
    metadata = []
    if area and area.get("name"):
        metadata.append(f"Area: {area['name']}")
    if method.get("introduced_year") is not None:
        metadata.append(f"Introduced: {method['introduced_year']}")
    if method.get("paper_count") is not None:
        metadata.append(f"{int(method['paper_count']):,} papers")
    if metadata:
        print(f"\n{' · '.join(metadata)}")
    if method.get("description"):
        print(f"\n{_absolute_links(str(method['description']).strip())}")
    source_url = method.get("source_url")
    if source_url:
        if str(source_url).startswith("/"):
            source_url = f"https://paperswithcode.co{source_url}"
        source_label = method.get("source_title") or "Source paper"
        print(f"\n{_entity_link(str(source_label), str(source_url))}")
    slug = method.get("slug") or method.get("id")
    url = f"https://paperswithcode.co/methods/{quote(str(slug), safe='-')}"
    print(f"\n{_entity_link('View method', url)}")
    return 0


def method_list(args: argparse.Namespace, client: Client) -> int:
    area_id, area_names = _resolve_area(args.area, client)
    payload = client.get(
        "methods/",
        {
            "page": args.page,
            "page_size": args.page_size,
            **({"q": args.search} if args.search else {}),
            "area_id": area_id,
            "introduced_year": args.introduced_year,
            "ordering": _ordering(args.order_by, args.order_dir),
        },
    ).json()

    def render(items: list[dict[str, Any]]) -> None:
        _print_table(
            ("id", "slug", "name", "full_name", "area", "introduced", "papers"),
            [
                (
                    item.get("id"),
                    item.get("slug"),
                    item.get("name"),
                    item.get("full_name"),
                    area_names.get(str(item.get("area_id")), ""),
                    item.get("introduced_year"),
                    item.get("paper_count"),
                )
                for item in items
            ],
            right_align=(5, 6),
        )

    return _emit_page(payload, args, render)


def _series(item: dict[str, Any]) -> str:
    return str(item.get("short_name") or "").strip().casefold()


def _match_conference(
    name: str,
    conferences: list[dict[str, Any]],
    fields: tuple[str, ...] = ("name", "slug", "id"),
) -> dict[str, Any]:
    """Match an edition, or resolve a series name ("NeurIPS") to its latest edition."""
    target = name.strip().casefold()
    exact = any(
        str(item.get(field) or "").strip().casefold() == target
        for item in conferences
        for field in fields
    )
    editions = [item for item in conferences if _series(item) == target]
    if editions and not exact:
        return max(editions, key=lambda item: int(item.get("year") or 0))
    return _exact_entity_match(name, conferences, label="Conference", fields=fields)


def _find_conference(
    name: str, client: Client, fields: tuple[str, ...] = ("name", "slug", "id")
) -> dict[str, Any]:
    conferences, _total = _rows(client.get("conferences/").json())
    return _match_conference(name, conferences, fields)


def conference_detail(args: argparse.Namespace, client: Client) -> int:
    if not args.name:
        raise ResponseError("conference inspection requires --name")
    conferences, _total = _rows(client.get("conferences/").json())
    summary = _match_conference(args.name, conferences)
    slug = str(summary.get("slug") or summary.get("id"))
    conference = client.get(f"conferences/{quote(slug, safe='')}").json()
    other_editions = sorted(
        str(item.get("name") or item.get("slug"))
        for item in conferences
        if _series(item)
        and _series(item) == _series(summary)
        and item.get("id") != summary.get("id")
    )
    if other_editions:
        conference = {**conference, "other_editions": other_editions}
    if args.json:
        return _emit_json(args, conference)

    _entity_heading(conference.get("name") or conference.get("slug"))
    metadata = []
    if conference.get("year") is not None:
        metadata.append(str(conference["year"]))
    if conference.get("paper_count") is not None:
        metadata.append(f"{int(conference['paper_count']):,} papers")
    if conference.get("tier"):
        metadata.append(f"Tier: {str(conference['tier']).upper()}")
    if metadata:
        print(f"\n{' · '.join(metadata)}")
    if other_editions:
        print(f"Other editions: {', '.join(other_editions)}")
    dates = " – ".join(
        str(value)
        for value in (conference.get("start_date"), conference.get("end_date"))
        if value
    )
    venue = ", ".join(
        str(value)
        for value in (conference.get("venue"), conference.get("location"))
        if value
    )
    if dates:
        print(f"\nDates: {dates}")
    if venue:
        print(f"Venue: {venue}")
    if conference.get("description"):
        print(f"\n{_absolute_links(str(conference['description']).strip())}")
    for label, field in (("Conference website", "url"), ("Hugging Face", "hf_url")):
        if conference.get(field):
            print(f"\n{_entity_link(label, str(conference[field]))}")
    url = f"https://paperswithcode.co/conferences/{quote(slug, safe='-')}"
    print(f"\n{_entity_link('View conference', url)}")
    return 0


def conference_list(args: argparse.Namespace, client: Client) -> int:
    payload = client.get("conferences/").json()
    items, _total = _rows(payload)
    if args.year is not None:
        items = [item for item in items if item.get("year") == args.year]
    filtered = _paginate(items, args)

    def render(rows: list[dict[str, Any]]) -> None:
        _print_table(
            ("slug", "name", "year", "papers", "location"),
            [
                (
                    item.get("slug"),
                    item.get("name"),
                    item.get("year"),
                    item.get("paper_count"),
                    item.get("location"),
                )
                for item in rows
            ],
            right_align=(2, 3),
        )

    return _emit_page(filtered, args, render)


def _find_organization(name: str, client: Client) -> dict[str, Any]:
    payload = client.get("organizations/", {"featured_only": False}).json()
    organizations, _total = _rows(payload)
    return _exact_entity_match(name, organizations, label="Organization")


def organization_detail(args: argparse.Namespace, client: Client) -> int:
    if not args.name:
        raise ResponseError("organization inspection requires --name")
    summary = _find_organization(args.name, client)
    slug = str(summary.get("slug") or summary.get("id"))
    organization = client.get(f"organizations/{quote(slug, safe='')}").json()
    if args.json:
        return _emit_json(args, organization)

    _entity_heading(organization.get("name") or organization.get("slug"))
    metadata = []
    if organization.get("paper_count") is not None:
        metadata.append(f"{int(organization['paper_count']):,} papers")
    if organization.get("trending_rank") is not None:
        metadata.append(f"Trending rank: {int(organization['trending_rank']):,}")
    if organization.get("is_featured"):
        metadata.append("Featured")
    if metadata:
        print(f"\n{' · '.join(metadata)}")
    years = [
        value
        for value in (
            organization.get("first_paper_year"),
            organization.get("latest_paper_year"),
        )
        if value is not None
    ]
    if years:
        print(f"\nPaper years: {'–'.join(str(value) for value in years)}")
    if organization.get("description"):
        print(f"\n{_absolute_links(str(organization['description']).strip())}")
    for label, field in (
        ("Website", "website_url"),
        ("GitHub", "github_url"),
        ("Hugging Face", "hf_url"),
    ):
        if organization.get(field):
            print(f"\n{_entity_link(label, str(organization[field]))}")
    url = f"https://paperswithcode.co/orgs/{quote(slug, safe='-')}"
    print(f"\n{_entity_link('View organization', url)}")
    return 0


def organization_list(args: argparse.Namespace, client: Client) -> int:
    items, _total = _rows(
        client.get("organizations/", {"featured_only": args.featured_only}).json()
    )
    payload = _paginate(items, args)

    def render(items: list[dict[str, Any]]) -> None:
        _print_table(
            ("id", "slug", "name", "papers", "featured", "trend_rank"),
            [
                (
                    item.get("id"),
                    item.get("slug"),
                    item.get("name"),
                    item.get("paper_count"),
                    "yes" if item.get("is_featured") else "no",
                    item.get("trending_rank"),
                )
                for item in items
            ],
            right_align=(3, 5),
        )

    return _emit_page(payload, args, render)


def _framework_catalog_items(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict) or not isinstance(payload.get("domains"), list):
        raise ResponseError("framework catalog returned an unexpected response shape")
    items = []
    for domain in payload["domains"]:
        if not isinstance(domain, dict):
            continue
        for category in domain.get("categories") or []:
            if not isinstance(category, dict):
                continue
            for framework in category.get("frameworks") or []:
                if isinstance(framework, dict):
                    items.append(
                        {
                            **framework,
                            "domain_slug": domain.get("slug"),
                            "domain_name": domain.get("name"),
                            "category_slug": category.get("slug"),
                            "category_name": category.get("name"),
                        }
                    )
    return items


def _find_framework(name: str, client: Client) -> dict[str, Any]:
    items = _framework_catalog_items(client.get("frameworks/").json())
    return _exact_entity_match(name, items, label="Framework")


def framework_detail(args: argparse.Namespace, client: Client) -> int:
    if not args.name:
        raise ResponseError("framework inspection requires --name")
    framework = _find_framework(args.name, client)
    if args.json:
        return _emit_json(args, framework)

    _entity_heading(framework.get("name") or framework.get("slug"))
    metadata = [
        value
        for value in (
            framework.get("domain_name"),
            framework.get("category_name"),
            framework.get("organization_name"),
        )
        if value
    ]
    if framework.get("paper_count") is not None:
        metadata.append(f"{int(framework['paper_count']):,} papers")
    if metadata:
        print(f"\n{' · '.join(str(value) for value in metadata)}")
    if framework.get("description"):
        print(f"\n{_absolute_links(str(framework['description']).strip())}")
    if framework.get("when_to_use"):
        print(f"\nWhen to use: {_absolute_links(str(framework['when_to_use']).strip())}")
    platforms = framework.get("platforms") or []
    if platforms:
        print(f"\nPlatforms: {', '.join(str(value) for value in platforms)}")
    for label, field in (("GitHub", "github_url"), ("Documentation", "docs_url")):
        if framework.get(field):
            print(f"\n{_entity_link(label, str(framework[field]))}")
    paper = framework.get("introducing_paper_arxiv_id")
    if paper:
        url = f"https://paperswithcode.co/paper/{quote(str(paper), safe='.')}"
        print(f"\n{_entity_link(f'Introducing paper {paper}', url)}")
    slug = framework.get("slug") or framework.get("id")
    url = f"https://paperswithcode.co/frameworks/{quote(str(slug), safe='-')}"
    print(f"\n{_entity_link('View framework', url)}")
    return 0


def framework_list(args: argparse.Namespace, client: Client) -> int:
    items = _framework_catalog_items(client.get("frameworks/").json())
    for field, value in (
        ("domain_slug", args.domain),
        ("category_slug", args.category),
    ):
        if value:
            target = value.strip().casefold()
            name_field = field.replace("slug", "name")
            items = [
                item
                for item in items
                if target
                in {
                    str(item.get(field) or "").casefold(),
                    str(item.get(name_field) or "").casefold(),
                }
            ]
    if args.platform:
        target = args.platform.strip().casefold()
        items = [
            item
            for item in items
            if target
            in {str(value).casefold() for value in item.get("platforms") or []}
        ]
    payload = _paginate(items, args)

    def render(rows: list[dict[str, Any]]) -> None:
        _print_table(
            ("id", "slug", "name", "domain", "category", "platforms", "papers"),
            [
                (
                    item.get("id"),
                    item.get("slug"),
                    item.get("name"),
                    item.get("domain_name"),
                    item.get("category_name"),
                    ",".join(str(value) for value in item.get("platforms") or []),
                    item.get("paper_count"),
                )
                for item in rows
            ],
            right_align=(6,),
        )

    return _emit_page(payload, args, render)


def benchmark_list(args: argparse.Namespace, client: Client) -> int:
    if getattr(args, "max_parameters", None) is not None:
        raise UsageError("--max-parameters is only valid with benchmark --name")
    flat_filters = (
        args.task
        or args.search
        or args.include_descendants
        or args.is_open is not None
        or args.order_by is not None
        or args.order_dir != "asc"
        or args.page != 1
        or args.page_size != 50
    )
    automatic_grouping = (
        sys.stdout.isatty()
        and not args.json
        and not args.flat
        and not args.task
        and not args.search
        and not args.include_descendants
        and args.is_open is None
        and args.order_by is None
        and args.order_dir == "asc"
        and args.page == 1
        and args.page_size == 50
    )
    grouped = (
        args.group_by_area or bool(args.area) or automatic_grouping
    ) and not flat_filters
    if args.area and flat_filters:
        raise UsageError(
            "--area cannot be combined with task/search/pagination filters"
        )
    if args.group_by_area and flat_filters and not args.json:
        print(
            "# filters select task-scoped flat output; --group-by-area ignored",
            file=sys.stderr,
        )
    if grouped:
        return _benchmark_list_grouped(args, client)

    if args.task and args.order_by in (None, "trending"):
        trend_payload = client.get(
            f"tasks/{quote(args.task, safe='')}/trending-benchmarks",
            {
                "limit": 100,
                "min_recent_papers": 0,
                "include_descendants": args.include_descendants,
                "is_open": args.is_open,
            },
        ).json()
        if not isinstance(trend_payload, dict) or not isinstance(
            trend_payload.get("results"), list
        ):
            raise ResponseError("API response did not contain benchmark trends")
        items = [
            item
            for item in trend_payload["results"]
            if isinstance(item, dict)
            and (
                not args.search
                or args.search.casefold()
                in " ".join(
                    str(item.get(field) or "")
                    for field in ("name", "full_name", "slug")
                ).casefold()
            )
            and (
                args.min_eval_count is None
                or int(item.get("all_time_paper_count") or 0) >= args.min_eval_count
            )
        ]
        start = (args.page - 1) * args.page_size
        payload = {
            **trend_payload,
            "count": len(items),
            "results": items[start : start + args.page_size],
        }

        def render_trends(rows: list[dict[str, Any]]) -> None:
            _print_table(
                (
                    "id",
                    "slug",
                    "name",
                    "hf_url",
                    "recent_papers",
                    "ranking_score",
                    "best_model",
                    "paper_title",
                    "code",
                ),
                [
                    (
                        item.get("id"),
                        item.get("slug"),
                        item.get("name"),
                        item.get("hf_url"),
                        item.get("recent_paper_count"),
                        item.get("support_weighted_score", item.get("trend_score")),
                        item.get("best_model_name"),
                        item.get("best_paper_title"),
                        item.get("best_code_url"),
                    )
                    for item in rows
                ],
                right_align=(0, 4, 5),
            )

        return _emit_page(payload, args, render_trends)

    if args.order_by == "trending":
        raise UsageError("--order-by trending requires --task")
    ordering = _ordering(args.order_by or "name", args.order_dir)
    payload = client.get(
        "datasets/",
        {
            "page": args.page,
            "page_size": args.page_size,
            "q": args.search,
            "task": args.task,
            "include_descendants": args.include_descendants,
            "min_eval_count": args.min_eval_count,
            "is_open": args.is_open,
            "ordering": ordering,
        },
    ).json()

    def render(items: list[dict[str, Any]]) -> None:
        _print_table(
            ("id", "name", "hf_url", "full_name", "evals"),
            [
                (
                    item.get("id"),
                    item.get("name"),
                    item.get("hf_url"),
                    item.get("full_name"),
                    item.get("paper_count"),
                )
                for item in items
            ],
            right_align=(0, 4),
        )

    return _emit_page(payload, args, render)


def _benchmark_list_grouped(args: argparse.Namespace, client: Client) -> int:
    payload = client.get(
        "areas/with-task-benchmarks/",
        {
            "benchmarks_per_task": args.benchmarks_per_task,
            "min_eval_count": (
                args.min_eval_count if args.min_eval_count is not None else 2
            ),
        },
    ).json()
    areas, _total = _rows(payload)
    if args.area:
        target = _area_target(
            args.area,
            ((str(area.get("id") or ""), str(area.get("name") or "")) for area in areas),
        )
        available = areas
        areas = [
            area
            for area in areas
            if target
            in (
                str(area.get("id") or "").casefold(),
                str(area.get("name") or "").casefold(),
            )
        ]
        if not areas:
            names = ", ".join(
                sorted(
                    (str(area.get("name")) for area in available if area.get("name")),
                    key=str.casefold,
                )
            )
            raise NotFoundError(
                f"Area not found: {args.area}; available areas: {names}"
            )

    grouped = {"results": areas}
    if args.json:
        return _emit_json(args, grouped)

    for area_index, area in enumerate(areas):
        if area_index:
            print()
        print(f"# Area: {_clean(area.get('name') or 'Uncategorized')}")
        print("\nInspect a benchmark with `pwc benchmark --name SLUG`.")
        for task in area.get("tasks") or []:
            task_name = _clean(task.get("name") or task.get("slug") or "Unnamed task")
            task_slug = _clean(task.get("slug"))
            slug_text = f" (`{task_slug}`)" if task_slug else ""
            print(f"\n## {task_name}{slug_text}\n")
            for benchmark in task.get("benchmarks") or []:
                name = _clean(
                    benchmark.get("name") or benchmark.get("slug") or "Benchmark"
                )
                full_name = _clean(benchmark.get("full_name"))
                slug = _clean(benchmark.get("slug"))
                benchmark_id = _clean(benchmark.get("id"))
                identifiers = []
                description = _clean(
                    _absolute_links(str(benchmark.get("description") or ""))
                )
                hf_url = _clean(benchmark.get("hf_url"))
                if description:
                    identifiers.append(f"description: {description}")
                if hf_url:
                    identifiers.append(f"HF: {hf_url}")
                if full_name and full_name != name:
                    identifiers.append(f"full name: {full_name}")
                if slug:
                    identifiers.append(f"slug: `{slug}`")
                identifiers.append(f"ID: `{benchmark_id}`")
                count = int(benchmark.get("evaluation_count") or 0)
                noun = "evaluation" if count == 1 else "evaluations"
                details = "; ".join(identifiers)
                print(f"- {name} — {details}; {count:,} {noun}")
    return 0


def _benchmark_match(name: str, items: list[dict[str, Any]]) -> dict[str, Any] | None:
    target = name.strip().casefold()
    for field in ("name", "full_name", "slug", "id"):
        for item in items:
            if str(item.get(field) or "").strip().casefold() == target:
                return item
    return None


def _merged_evaluations(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge equivalent metric rows while retaining every task-scoped rank."""
    merged: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for item in items:
        methodology = str(item.get("methodology") or "")
        shot_match = re.search(r"\b(\d+)\s*[- ]?shot\b", methodology, re.IGNORECASE)
        key = (
            *(
                str(item.get(field) or "")
                for field in ("paper_id", "dataset_id", "model_name", "harness")
            ),
            str(
                item.get("split")
                or item.get("split_name")
                or item.get("evaluated_on")
                or ""
            ),
            shot_match.group(1) if shot_match else "",
        )
        metrics = dict(item.get("metrics") or {})
        candidates = merged.setdefault(key, [])
        existing = next(
            (
                candidate
                for candidate in candidates
                if all(
                    name not in candidate["metrics"]
                    or candidate["metrics"][name] == value
                    for name, value in metrics.items()
                )
            ),
            None,
        )
        count = item.get("num_parameters")
        valid_count = (
            count
            if isinstance(count, int) and not isinstance(count, bool) and count > 0
            else None
        )
        scope = {
            "task_id": (
                str(item["task_id"]) if item.get("task_id") is not None else None
            ),
            "task_name": item.get("task_name"),
            "task_slug": item.get("task_slug"),
            "rank": item.get("best_rank"),
        }
        if existing is None:
            candidates.append(
                {
                    **item,
                    "metrics": metrics,
                    "rank_scopes": [scope],
                    "_parameter_counts": {valid_count},
                }
            )
            continue
        existing["metrics"].update(metrics)
        known_scope = next(
            (
                value
                for value in existing["rank_scopes"]
                if value.get("task_id") == scope["task_id"]
            ),
            None,
        )
        if known_scope is None:
            existing["rank_scopes"].append(scope)
        else:
            scope_ranks = [
                rank
                for rank in (known_scope.get("rank"), scope.get("rank"))
                if isinstance(rank, int)
            ]
            known_scope["rank"] = min(scope_ranks) if scope_ranks else None
        existing["_parameter_counts"].add(valid_count)
        ranks = [
            rank
            for rank in (existing.get("best_rank"), item.get("best_rank"))
            if isinstance(rank, int)
        ]
        existing["best_rank"] = min(ranks) if ranks else None
        if not existing.get("best_metric") and item.get("best_metric"):
            existing["best_metric"] = item["best_metric"]
    rows = [row for candidates in merged.values() for row in candidates]
    for row in rows:
        counts = row.pop("_parameter_counts")
        parameter_count = next(iter(counts)) if len(counts) == 1 else None
        row["num_parameters"] = parameter_count
    return sorted(
        rows,
        key=lambda item: (
            item.get("best_rank")
            if isinstance(item.get("best_rank"), int)
            else sys.maxsize,
            str(item.get("model_name") or "").casefold(),
            str(item.get("paper_id") or ""),
        ),
    )


def _markdown_text(value: object) -> str:
    return (
        str(value or "—")
        .replace("\\", "\\\\")
        .replace("|", "\\|")
        .replace("\r", " ")
        .replace("\n", " ")
    )


def _metric_summary(item: dict[str, Any]) -> str:
    metrics = item.get("metrics") or {}
    if not isinstance(metrics, dict) or not metrics:
        return "—"
    best_metric = item.get("best_metric")
    names = sorted(
        metrics,
        key=lambda name: (
            0 if name == best_metric else 1,
            str(name).casefold(),
        ),
    )
    return ", ".join(f"{name}: {metrics[name]}" for name in names)


def _parameter_summary(item: dict[str, Any]) -> str:
    count = item.get("num_parameters")
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        return "—"
    for suffix, divisor in (("B", 1_000_000_000), ("M", 1_000_000)):
        if count >= divisor:
            value = Decimal(count) / divisor
            rounded = round(value, max(0, 2 - value.adjusted()))
            rendered = format(rounded, "f")
            if "." in rendered:
                rendered = rendered.rstrip("0").rstrip(".")
            return f"{rendered}{suffix}"
    return f"{count:,}"


def _paper_evaluations(client: Client, paper_id: object) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    total: int | None = None
    page = 1
    while True:
        payload = client.get(
            "evaluations/",
            {
                "page": page,
                "page_size": 100,
                "paper_id": paper_id,
                "ordering": "-benchmark_popularity",
            },
        ).json()
        items, page_total = _rows(payload)
        results.extend(items)
        if total is None:
            total = page_total
        if not items or total is None or len(results) >= total:
            break
        page += 1
    return {"count": total if total is not None else len(results), "results": results}


def _evaluation_source_markdown(item: dict[str, Any]) -> str:
    url = item.get("result_url") or item.get("source_url")
    if not url:
        return "—"
    return f"[source](<{str(url).replace('>', '%3E')}>)"


def _render_paper_evaluations(items: list[dict[str, Any]]) -> None:
    print("\n## Evaluations")
    if not items:
        print("\nNo evaluations found.")
        return
    print("\n| Benchmark | Model | Scores | Rank | Task | Open | Source |")
    print("| --- | --- | --- | ---: | --- | :---: | --- |")
    for item in items:
        model = item.get("model_name") or "—"
        if item.get("harness"):
            model = f"{model} ({item['harness']})"
        print(
            "| "
            + " | ".join(
                (
                    _markdown_text(item.get("dataset_name")),
                    _markdown_text(model),
                    _markdown_text(_metric_summary(item)),
                    _markdown_text(item.get("best_rank")),
                    _markdown_text(item.get("task_name")),
                    "yes" if item.get("is_open", True) else "no",
                    _evaluation_source_markdown(item),
                )
            )
            + " |"
        )


def _metric_value(item: dict[str, Any], requested: str) -> float | None:
    metrics = item.get("metrics") or {}
    if not isinstance(metrics, dict):
        return None
    target = requested.casefold()
    value = next(
        (value for name, value in metrics.items() if str(name).casefold() == target),
        None,
    )
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        return None
    normalized = value.strip().replace(",", "")
    if normalized.endswith("%"):
        normalized = normalized[:-1].strip()
    try:
        return float(normalized)
    except ValueError:
        return None


def _available_metrics(items: list[dict[str, Any]]) -> dict[str, str]:
    available: dict[str, str] = {}
    for item in items:
        metrics = item.get("metrics") or {}
        if not isinstance(metrics, dict):
            continue
        for name in metrics:
            available.setdefault(str(name).casefold(), str(name))
    return available


def _metric_requests(args: argparse.Namespace) -> tuple[str, ...]:
    requested = list(args.require_metrics)
    requested.extend(name for name, _threshold in args.minimum_metrics)
    requested.extend(name for name, _threshold in args.maximum_metrics)
    if args.sort_metric:
        requested.append(args.sort_metric[0])
    if args.pareto:
        requested.extend(name for name, _direction in args.pareto)
    return tuple(dict.fromkeys(name.casefold() for name in requested))


# Normalised (lower-case alphanumeric) spellings agents use for the same metric.
METRIC_ALIASES: dict[str, tuple[str, ...]] = {
    "ap": ("map", "boxap", "ap5095"),
    "map": ("ap", "boxap"),
    "maskap": ("map", "ap"),
    "boxap": ("map", "ap"),
    "top1": ("accuracy", "top1accuracy", "acc"),
    "top1accuracy": ("accuracy", "top1", "acc"),
    "acc": ("accuracy", "top1accuracy", "top1"),
    "accuracy": ("top1accuracy", "top1", "acc"),
    "top5": ("top5accuracy",),
    "top5accuracy": ("top5",),
    "auroc": ("auc", "rocauc"),
    "auc": ("auroc", "rocauc"),
    "rocauc": ("auc", "auroc"),
    "f1": ("f1score", "fscore", "fmeasure"),
    "f1score": ("f1", "fscore", "fmeasure"),
    "fscore": ("f1", "f1score", "fmeasure"),
    "fmeasure": ("f1", "f1score", "fscore"),
    "miou": ("meaniou", "iou"),
    "meaniou": ("miou", "iou"),
    "bleu": ("bleuscore",),
    "bleuscore": ("bleu",),
    "totalscore": ("total", "overall", "overallscore", "score"),
    "score": ("totalscore", "overallscore", "overall"),
    "overall": ("overallscore", "totalscore", "score", "total", "average"),
    "overallscore": ("overall", "totalscore", "score"),
    "pass1": ("passrate", "pass1accuracy", "accuracy", "successrate", "resolved"),
    "passrate": ("pass1", "successrate", "accuracy"),
    "successrate": ("passrate", "pass1", "success"),
    "imagelevelauroc": ("detectionauroc", "imageauroc", "auroc", "iauroc"),
    "pixellevelauroc": ("segmentationauroc", "pixelauroc", "pauroc"),
    "wer": ("worderrorrate",),
    "worderrorrate": ("wer",),
    "cer": ("charactererrorrate",),
    "charactererrorrate": ("cer",),
    "em": ("exactmatch",),
    "exactmatch": ("em",),
}


def _normalize_metric_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.casefold())


def _resolve_metric_name(requested: str, available: dict[str, str]) -> str | None:
    """Map a requested metric onto the leaderboard's own name, or None.

    Resolution order: exact name, spelling ignoring case and punctuation,
    common aliases, then the one leaderboard name containing the request or
    an alias of it (or contained in the request): "Normalized Score" answers
    "D4RL Normalized Score", "GenEval Score" answers "Overall" through the
    "score" alias, "Detection AUROC" answers "image-level AUROC".
    """
    key = requested.casefold()
    if key in available:
        return available[key]
    normalized = _normalize_metric_name(requested)
    by_normalized: dict[str, str] = {}
    for name in available.values():
        by_normalized.setdefault(_normalize_metric_name(name), name)
    spellings = (normalized, *METRIC_ALIASES.get(normalized, ()))
    for spelling in spellings:
        if spelling in by_normalized:
            return by_normalized[spelling]
    for spelling in spellings:
        if len(spelling) < 2:
            continue
        containing = [
            name
            for candidate, name in by_normalized.items()
            if len(candidate) >= 2
            and (spelling in candidate or candidate in spelling)
        ]
        if len(containing) == 1:
            return containing[0]
    return None


def _apply_metric_names(args: argparse.Namespace, mapping: dict[str, str]) -> None:
    def rename(name: str) -> str:
        return mapping.get(name.casefold(), name)

    args.require_metrics = [rename(name) for name in args.require_metrics]
    args.minimum_metrics = [(rename(n), t) for n, t in args.minimum_metrics]
    args.maximum_metrics = [(rename(n), t) for n, t in args.maximum_metrics]
    if args.sort_metric:
        name, direction = args.sort_metric
        args.sort_metric = (rename(name), direction)
    if args.pareto:
        args.pareto = [(rename(n), d) for n, d in args.pareto]


def _select_metric_rows(
    items: list[dict[str, Any]], args: argparse.Namespace
) -> list[dict[str, Any]]:
    requested = _metric_requests(args)
    if not requested:
        return items
    available = _available_metrics(items)
    renamed = {
        name: resolved
        for name in requested
        if name not in available
        and (resolved := _resolve_metric_name(name, available)) is not None
    }
    if renamed:
        _apply_metric_names(args, renamed)
        requested = _metric_requests(args)
    unknown = [name for name in requested if name not in available]
    if unknown:
        choices = ", ".join(sorted(available.values(), key=str.casefold)) or "none"
        raise UsageError(
            f"unknown metric(s): {', '.join(unknown)}; available metrics: {choices}"
        )

    required = {name.casefold() for name in args.require_metrics}
    required.update(name.casefold() for name, _threshold in args.minimum_metrics)
    required.update(name.casefold() for name, _threshold in args.maximum_metrics)
    if args.sort_metric:
        required.add(args.sort_metric[0].casefold())
    if args.pareto:
        required.update(name.casefold() for name, _direction in args.pareto)

    selected = [
        item
        for item in items
        if all(_metric_value(item, name) is not None for name in required)
        and all(
            (_metric_value(item, name) or 0) >= threshold
            for name, threshold in args.minimum_metrics
        )
        and all(
            (_metric_value(item, name) or 0) <= threshold
            for name, threshold in args.maximum_metrics
        )
    ]
    if args.pareto:
        frontier = []
        for candidate in selected:
            dominated = False
            for other in selected:
                if other is candidate:
                    continue
                comparisons = []
                for name, direction in args.pareto:
                    candidate_value = _metric_value(candidate, name)
                    other_value = _metric_value(other, name)
                    assert candidate_value is not None and other_value is not None
                    comparisons.append(
                        other_value >= candidate_value
                        if direction == "higher"
                        else other_value <= candidate_value
                    )
                strictly_better = any(
                    (_metric_value(other, name) or 0)
                    > (_metric_value(candidate, name) or 0)
                    if direction == "higher"
                    else (_metric_value(other, name) or 0)
                    < (_metric_value(candidate, name) or 0)
                    for name, direction in args.pareto
                )
                if all(comparisons) and strictly_better:
                    dominated = True
                    break
            if not dominated:
                frontier.append(candidate)
        selected = frontier
    if args.sort_metric:
        name, direction = args.sort_metric
        selected.sort(
            key=lambda item: _metric_value(item, name) or 0,
            reverse=direction == "desc",
        )
    elif args.pareto:
        name, direction = args.pareto[0]
        selected.sort(
            key=lambda item: _metric_value(item, name) or 0,
            reverse=direction == "higher",
        )
    return selected


def _benchmark_evaluations(
    client: Client,
    benchmark_id: object,
    *,
    is_open: str | None,
    max_parameters: int | None,
    scan_all: bool,
    page: int,
    page_size: int,
) -> tuple[list[dict[str, Any]], int, int | None]:
    evaluations = []
    upstream_page = 1 if scan_all else page
    total = 0
    while True:
        if max_parameters is None:
            path = f"datasets/{quote(str(benchmark_id), safe='')}/evaluations/"
            params = {
                "page": upstream_page,
                "page_size": 100 if scan_all else page_size,
                "ordering": "best_rank",
                "is_open": is_open,
            }
        else:
            path = "evaluations/"
            params = {
                "page": upstream_page,
                "page_size": 100 if scan_all else page_size,
                "dataset_id": str(benchmark_id),
                "ordering": "best_rank",
                "is_open": is_open,
                "max_parameters_exclusive": max_parameters + 1,
            }
        payload = client.get(path, params).json()
        if max_parameters is not None and (
            not isinstance(payload, dict)
            or not isinstance(payload.get("parameter_coverage_known"), int)
            or not isinstance(payload.get("parameter_coverage_total"), int)
        ):
            raise ResponseError(
                "parameter filtering requires a compatible API; server must be upgraded"
            )
        current, count = _rows(payload)
        evaluations.extend(current)
        total = count if count is not None else len(evaluations)
        next_page = payload.get("next_page") if isinstance(payload, dict) else None
        if (
            not scan_all
            or (max_parameters is None and len(evaluations) >= total)
            or (max_parameters is not None and next_page is None)
        ):
            return evaluations, total, next_page if isinstance(next_page, int) else None
        if len(evaluations) >= MAX_METRIC_SCAN_ROWS:
            raise ResponseError(
                f"metric selection requires scanning {total} evaluation rows; "
                f"safety limit is {MAX_METRIC_SCAN_ROWS}"
            )
        if max_parameters is not None:
            if not isinstance(next_page, int) or next_page <= upstream_page:
                raise ResponseError("API returned invalid evaluation pagination")
            upstream_page = next_page
        else:
            upstream_page += 1


def _paper_markdown(item: dict[str, Any]) -> str:
    title = _markdown_text(
        item.get("paper_title")
        or item.get("paper_arxiv_id")
        or f"Paper {item.get('paper_id')}"
    )
    reference = item.get("paper_arxiv_id") or item.get("paper_id")
    if not reference:
        return title
    url = f"https://paperswithcode.co/paper/{quote(str(reference), safe='.')}"
    return f"[{title}]({url})"


def _paper_terminal(item: dict[str, Any]) -> str:
    """Render a compact paper reference for an aligned terminal table."""
    title = (
        str(
            item.get("paper_title")
            or item.get("paper_arxiv_id")
            or f"Paper {item.get('paper_id')}"
        )
        .replace("\r", " ")
        .replace("\n", " ")
    )
    reference = item.get("paper_arxiv_id") or item.get("paper_id")
    return f"{title} [{reference}]" if reference else title


def _benchmark_by_id(benchmark_id: str, client: Client) -> dict[str, Any] | None:
    try:
        item = client.get(f"datasets/{benchmark_id}").json()
    except HTTPStatusError as error:
        if error.status == 404:
            return None
        raise
    if not isinstance(item, dict) or str(item.get("id")) != benchmark_id:
        return None
    return item


def benchmark_detail(args: argparse.Namespace, client: Client) -> int:
    if not args.name:
        raise ResponseError("benchmark inspection requires --name")
    search_payload = client.get(
        "datasets/",
        {"q": args.name, "page": 1, "page_size": 100},
    ).json()
    candidates, _total = _rows(search_payload)
    benchmark = _benchmark_match(args.name, candidates)
    if benchmark is None and args.name.strip().isdigit():
        benchmark = _benchmark_by_id(args.name.strip(), client)
    if benchmark is None:
        suggestions = _closest_names(args.name, candidates)
        suffix = f"; closest results: {suggestions}" if suggestions else ""
        raise NotFoundError(f"Benchmark not found: {args.name}{suffix}")

    scan_all = bool(_metric_requests(args))
    evaluations, total, next_page = _benchmark_evaluations(
        client,
        benchmark["id"],
        is_open=args.is_open,
        max_parameters=args.max_parameters,
        scan_all=scan_all,
        page=args.page,
        page_size=args.limit,
    )
    merged = _merged_evaluations(evaluations)
    if args.max_parameters is not None and any(
        isinstance(item.get("num_parameters"), bool)
        or not isinstance(item.get("num_parameters"), int)
        or item["num_parameters"] > args.max_parameters
        for item in merged
    ):
        raise ResponseError(
            "API returned a model outside the requested parameter limit"
        )
    selected = _select_metric_rows(merged, args)
    if scan_all:
        start = (args.page - 1) * args.limit
        rows = selected[start : start + args.limit]
        next_page = args.page + 1 if start + args.limit < len(selected) else None
    else:
        rows = selected[: args.limit]
    data = {
        "benchmark": benchmark,
        "count": total,
        "matched_count": len(selected),
        "page": args.page,
        "next_page": next_page,
        "results": rows,
    }
    if args.json:
        return _emit_json(args, data)

    interactive = sys.stdout.isatty()
    title = (
        _clean(benchmark.get("name"))
        if interactive
        else _markdown_text(benchmark.get("name"))
    )
    full_name = benchmark.get("full_name")
    print(title if interactive else f"# {title}")
    if full_name and str(full_name).casefold() != str(benchmark.get("name")).casefold():
        print(f"\n{_clean(full_name) if interactive else _markdown_text(full_name)}")
    if benchmark.get("description"):
        absolute = _absolute_links(str(benchmark["description"]))
        description = _clean(absolute) if interactive else _markdown_text(absolute)
        print(f"\n{description}")
    slug = benchmark.get("slug") or benchmark.get("id")
    benchmark_url = f"https://paperswithcode.co/benchmark/{quote(str(slug), safe='-')}"
    link = (
        f"View benchmark: {benchmark_url}"
        if interactive
        else (f"[View benchmark]({benchmark_url})")
    )
    print(f"\n{link}")
    if scan_all:
        matching = "matching " if len(selected) < len(merged) else ""
        duplicates = len(evaluations) - len(merged)
        merged_note = (
            f" ({duplicates} duplicate rows for the same model were merged)"
            if duplicates > 0
            else ""
        )
        print(
            f"\nShowing {len(rows)} of {len(selected)} {matching}results{merged_note}.\n"
        )
    else:
        print(f"\nTop {len(rows)} of {data['count']} results.\n")

    if interactive:
        table_rows = []
        for item in rows:
            model = item.get("model_name") or "—"
            if item.get("harness"):
                model = f"{model} ({item['harness']})"
            table_rows.append(
                (
                    item.get("best_rank") or "—",
                    model,
                    _parameter_summary(item),
                    _metric_summary(item),
                    item.get("task_name") or "—",
                    _paper_terminal(item),
                    item.get("paper_published_date") or "—",
                    "yes" if item.get("is_open", True) else "no",
                )
            )
        _print_table(
            (
                "Rank",
                "Model",
                "Parameters",
                "Scores",
                "Task",
                "Paper",
                "Published",
                "Open",
            ),
            table_rows,
            right_align=(0,),
        )
        return 0

    print("| Rank | Model | Parameters | Scores | Task | Paper | Published | Open |")
    print("| ---: | --- | ---: | --- | --- | --- | --- | :---: |")
    for item in rows:
        model = item.get("model_name") or "—"
        if item.get("harness"):
            model = f"{model} ({item['harness']})"
        print(
            "| "
            + " | ".join(
                (
                    _markdown_text(item.get("best_rank")),
                    _markdown_text(model),
                    _markdown_text(_parameter_summary(item)),
                    _markdown_text(_metric_summary(item)),
                    _markdown_text(item.get("task_name")),
                    _paper_markdown(item),
                    _markdown_text(item.get("paper_published_date")),
                    "yes" if item.get("is_open", True) else "no",
                )
            )
            + " |"
        )
    return 0


def version(_args: argparse.Namespace, _client: Client) -> int:
    print(f"pwc {__version__}\tapi {API_CONTRACT_VERSION}")
    return 0


def _json(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--json", action="store_true", help="emit stable versioned JSON"
    )


def _implementation_coverage(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--implementation-coverage",
        action="store_true",
        help="add official-implementation status and repository count columns",
    )


def _pagination(
    parser: argparse.ArgumentParser,
    default: int,
    page_size: Callable[[str], int] = _page_size,
    maximum: int = 100,
) -> None:
    parser.add_argument("--page", type=_page, default=1, help="page, 1-100 (default: 1)")
    parser.add_argument(
        "--page-size",
        "--limit",
        dest="page_size",
        type=page_size,
        default=default,
        help=f"results per page, 1-{maximum} (default: {default})",
    )


def _remember_command_parsers(parser: argparse.ArgumentParser) -> None:
    """Let each command report unknown options with its own usage."""
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for command in action.choices.values():
                command.set_defaults(usage_parser=command)
                _remember_command_parsers(command)


def build_parser(
    *, parser_class: type[argparse.ArgumentParser] = Parser
) -> argparse.ArgumentParser:
    """Build the pwc parser; subparsers inherit ``parser_class``."""
    parser = parser_class(
        prog="pwc",
        description="Papers With Code research and paper-editing CLI",
        epilog=(
            'Examples:\n  pwc search "small VLMs" --limit 10\n'
            "  pwc paper info 2501.01234\n"
            '  pwc task --name "scene-text-recognition"\n'
            '  pwc organization --name "NVIDIA"\n'
            "  pwc benchmark list --task OCR\n"
            '  pwc benchmark --name "SWE-Bench Pro"'
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"pwc {__version__}\tapi {API_CONTRACT_VERSION}",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    search_parser = commands.add_parser(
        "search",
        help="search papers",
        description="Search the paper catalog. Default output is compact TSV.",
    )
    search_parser.add_argument("query", help="title, topic, author, or ArXiv ID")
    search_parser.add_argument(
        "--limit",
        "--page-size",
        type=_limit(),
        default=10,
        help="results per page, 1-100 (default: 10)",
    )
    search_parser.add_argument(
        "--page", type=_page, default=1, help="page, 1-100 (default: 1)"
    )
    search_parser.add_argument(
        "--mode", choices=("hybrid", "keyword", "semantic"), default="hybrid"
    )
    search_parser.add_argument("--start-date", type=date.fromisoformat)
    search_parser.add_argument("--end-date", type=date.fromisoformat)
    search_parser.add_argument(
        "--has-official-implementation",
        action="store_true",
        help="only return papers with a catalog-linked official code repository",
    )
    _implementation_coverage(search_parser)
    _json(search_parser)
    search_parser.set_defaults(handler=search)

    paper = commands.add_parser("paper", help="inspect papers")
    paper_commands = paper.add_subparsers(dest="paper_command", required=True)
    info = paper_commands.add_parser(
        "info", help="show paper metadata including abstract"
    )
    info.add_argument(
        "paper", help="ArXiv ID, external-paper numeric ID, or exact paper title"
    )
    info.add_argument("--include-resources", action="store_true")
    info.add_argument(
        "--include-evals",
        action="store_true",
        help="include all paper evaluations and render them as Markdown",
    )
    _json(info)
    info.set_defaults(handler=paper_info)
    evaluations = paper_commands.add_parser(
        "evaluations", help="list one paper's benchmark evaluations"
    )
    evaluations.add_argument(
        "paper", help="ArXiv ID, external-paper numeric ID, or exact paper title"
    )
    _pagination(evaluations, 20)
    _json(evaluations)
    evaluations.set_defaults(handler=paper_evaluations)
    read = paper_commands.add_parser("read", help="print stored paper Markdown")
    read.add_argument("paper", help="modern ArXiv ID or exact paper title")
    read.add_argument(
        "--max-bytes",
        type=_read_bytes,
        help=f"print at most this many UTF-8 bytes, 1-{READ_MAX_BYTES}",
    )
    read.add_argument(
        "--offset",
        type=_offset,
        help="start at this UTF-8 byte offset (from a previous '# more' hint)",
    )
    _json(read)
    read.set_defaults(handler=paper_read)
    listing = paper_commands.add_parser("list", help="list and filter papers")
    _pagination(listing, 20)
    listing.add_argument("--search")
    listing.add_argument("--start-date", type=date.fromisoformat)
    listing.add_argument("--end-date", type=date.fromisoformat)
    listing.add_argument("--task", help="exact task name, slug, or ID")
    listing.add_argument("--method", help="exact method name, full name, slug, or ID")
    listing.add_argument("--conference")
    listing.add_argument(
        "--framework",
        help=(
            "exact framework name, slug, or ID; lists papers about the framework "
            "itself (linked to its repository), not papers that use it"
        ),
    )
    listing.add_argument("--organization", help="exact organization name, slug, or ID")
    listing.add_argument(
        "--author",
        action="append",
        default=[],
        help="exact author name, numeric ID, or @HF username; repeatable (AND)",
    )
    listing.add_argument("--all-versions", action="store_true")
    listing.add_argument(
        "--order-by",
        choices=("trending", "date_published", "citation_count"),
        default="trending",
    )
    listing.add_argument("--order-dir", choices=("asc", "desc"), default="desc")
    listing.add_argument("--include-resources", action="store_true")
    listing.add_argument(
        "--has-official-implementation",
        action="store_true",
        help="only return papers with a catalog-linked official code repository",
    )
    _implementation_coverage(listing)
    _json(listing)
    listing.set_defaults(handler=paper_list)
    for name, handler, default_limit, maximum in (
        ("recent", paper_recent, 10, 100),
        ("trending", paper_trending, 20, 100),
    ):
        leaf = paper_commands.add_parser(name, help=f"list {name} papers")
        leaf.add_argument(
            "--limit", "--page-size", type=_limit(maximum), default=default_limit
        )
        if name == "trending":
            leaf.add_argument(
                "--max-age-days",
                type=lambda value: _bounded(int(value), 1, 365, "--max-age-days"),
                default=180,
            )
            leaf.add_argument("--min-velocity", type=float)
        _implementation_coverage(leaf)
        _json(leaf)
        leaf.set_defaults(handler=handler)
    related = paper_commands.add_parser("related", help="list related papers")
    related.add_argument(
        "paper", help="ArXiv ID, external-paper numeric ID, or exact paper title"
    )
    related.add_argument("--limit", "--page-size", type=_limit(20), default=4)
    _implementation_coverage(related)
    _json(related)
    related.set_defaults(handler=paper_related)
    lineage = paper_commands.add_parser("lineage", help="inspect paper lineage")
    lineage_commands = lineage.add_subparsers(dest="lineage_command", required=True)
    lineage_list = lineage_commands.add_parser(
        "list", help="list predecessors and successors"
    )
    lineage_list.add_argument(
        "paper", help="ArXiv ID, external-paper numeric ID, or exact paper title"
    )
    _json(lineage_list)
    lineage_list.set_defaults(handler=paper_lineage)

    task = commands.add_parser("task", help="inspect or list research tasks")
    task.add_argument("--name", help="exact task name, slug, or ID")
    _json(task)
    task.set_defaults(handler=task_detail)
    task_commands = task.add_subparsers(dest="task_command")
    tasks = task_commands.add_parser("list", help="list and filter research tasks")
    _pagination(tasks, 50)
    tasks.add_argument("--search", help="search task names and slugs")
    task_display = tasks.add_mutually_exclusive_group()
    task_display.add_argument(
        "--group-by-area",
        action="store_true",
        help="render the complete visible top-level taxonomy as Markdown",
    )
    task_display.add_argument(
        "--flat",
        action="store_true",
        help="force the paginated flat table in an interactive terminal",
    )
    tasks.add_argument(
        "--area",
        help="case-insensitive exact area name (for example Vision) or area ID",
    )
    tasks.add_argument("--level", type=int)
    tasks.add_argument("--visible-only", action="store_true")
    tasks.add_argument(
        "--order-by",
        choices=("name", "created_at", "level", "paper_count"),
        default="name",
    )
    tasks.add_argument("--order-dir", choices=("asc", "desc"), default="asc")
    _json(tasks)
    tasks.set_defaults(handler=task_list)

    method = commands.add_parser("method", help="inspect or list research methods")
    method.add_argument("--name", help="exact method name, full name, slug, or ID")
    _json(method)
    method.set_defaults(handler=method_detail)
    method_commands = method.add_subparsers(dest="method_command")
    methods = method_commands.add_parser(
        "list", help="list and filter research methods"
    )
    _pagination(methods, 50, _method_page_size, 500)
    methods.add_argument("--search", help="search method names, full names, and slugs")
    methods.add_argument(
        "--area",
        help="case-insensitive exact area name (for example Audio) or area ID",
    )
    methods.add_argument("--introduced-year", type=int)
    methods.add_argument(
        "--order-by",
        choices=("name", "full_name", "introduced_year", "created_at", "paper_count"),
        default="name",
    )
    methods.add_argument("--order-dir", choices=("asc", "desc"), default="asc")
    _json(methods)
    methods.set_defaults(handler=method_list)

    conference = commands.add_parser("conference", help="inspect or list conferences")
    conference.add_argument(
        "--name",
        help="exact conference name, slug, or ID, or a series (NeurIPS) for its latest edition",
    )
    _json(conference)
    conference.set_defaults(handler=conference_detail)
    conference_commands = conference.add_subparsers(dest="conference_command")
    conferences = conference_commands.add_parser(
        "list", help="list conferences with imported papers"
    )
    conferences.add_argument("--year", type=int)
    _pagination(conferences, 50)
    _json(conferences)
    conferences.set_defaults(handler=conference_list)

    organization = commands.add_parser(
        "organization", help="inspect or list research organizations"
    )
    organization.add_argument("--name", help="exact organization name, slug, or ID")
    _json(organization)
    organization.set_defaults(handler=organization_detail)
    organization_commands = organization.add_subparsers(dest="organization_command")
    organizations = organization_commands.add_parser(
        "list", help="list research organizations"
    )
    organizations.add_argument(
        "--featured-only",
        action="store_true",
        help="return only curated featured organizations",
    )
    _pagination(organizations, 50)
    _json(organizations)
    organizations.set_defaults(handler=organization_list)

    framework = commands.add_parser(
        "framework", help="inspect or list research frameworks"
    )
    framework.add_argument("--name", help="exact framework name, slug, or ID")
    _json(framework)
    framework.set_defaults(handler=framework_detail)
    framework_commands = framework.add_subparsers(dest="framework_command")
    frameworks = framework_commands.add_parser("list", help="list research frameworks")
    frameworks.add_argument("--domain", help="exact framework domain name or slug")
    frameworks.add_argument("--category", help="exact framework category name or slug")
    frameworks.add_argument("--platform", help="exact platform name")
    _pagination(frameworks, 50)
    _json(frameworks)
    frameworks.set_defaults(handler=framework_list)

    benchmark = commands.add_parser("benchmark", help="inspect benchmarks")
    benchmark.add_argument(
        "--name", help="exact benchmark name, full name, slug, or ID"
    )
    benchmark.add_argument(
        "--limit",
        "--page-size",
        type=_limit(),
        default=20,
        help="maximum leaderboard rows, 1-100 (default: 20)",
    )
    benchmark.add_argument("--page", type=_page, default=1)
    benchmark.add_argument("--is-open", choices=("true", "false"))
    benchmark.add_argument(
        "--max-parameters",
        type=_parameter_size,
        metavar="SIZE",
        help="keep models with at most SIZE parameters (for example 500M or 3B)",
    )
    benchmark.add_argument(
        "--require-metrics",
        type=_metric_names,
        default=(),
        metavar="METRIC[,METRIC]",
        help="keep rows containing numeric values for every named metric",
    )
    benchmark.add_argument(
        "--min",
        dest="minimum_metrics",
        type=_metric_bound,
        action="append",
        default=[],
        metavar="METRIC=VALUE",
        help="keep rows at or above a metric threshold; repeatable",
    )
    benchmark.add_argument(
        "--max",
        dest="maximum_metrics",
        type=_metric_bound,
        action="append",
        default=[],
        metavar="METRIC=VALUE",
        help="keep rows at or below a metric threshold; repeatable",
    )
    benchmark.add_argument(
        "--sort",
        dest="sort_metric",
        type=_metric_sort,
        metavar="METRIC[:asc|desc]",
        help="sort matching rows by a numeric metric (default direction: desc)",
    )
    benchmark.add_argument(
        "--pareto",
        type=_pareto_objectives,
        metavar="METRIC:higher,METRIC:lower",
        help="keep the multi-metric Pareto frontier",
    )
    _json(benchmark)
    benchmark.set_defaults(handler=benchmark_detail)
    benchmark_commands = benchmark.add_subparsers(dest="benchmark_command")
    benchmarks = benchmark_commands.add_parser(
        "list", help="list and filter benchmarks"
    )
    _pagination(benchmarks, 50)
    benchmarks.add_argument("--search")
    benchmarks.add_argument("--task")
    benchmark_display = benchmarks.add_mutually_exclusive_group()
    benchmark_display.add_argument(
        "--group-by-area",
        action="store_true",
        help="render top benchmarks under each visible task as Markdown",
    )
    benchmark_display.add_argument(
        "--flat",
        action="store_true",
        help="force the paginated flat table in an interactive terminal",
    )
    benchmarks.add_argument(
        "--area",
        help="case-insensitive exact area name or ID for grouped output",
    )
    benchmarks.add_argument(
        "--benchmarks-per-task",
        type=_benchmarks_per_task,
        default=3,
        help="top benchmarks per task in grouped output, 1-10 (default: 3)",
    )
    benchmarks.add_argument("--include-descendants", action="store_true")
    benchmarks.add_argument("--min-eval-count", type=int)
    benchmarks.add_argument("--is-open", choices=("true", "false"))
    benchmarks.add_argument(
        "--order-by",
        choices=("trending", "name", "full_name", "created_at", "paper_count"),
        help=(
            "defaults to trending (most recent paper activity) with --task and to "
            "name otherwise; use paper_count --order-dir desc for the most-used"
        ),
    )
    benchmarks.add_argument("--order-dir", choices=("asc", "desc"), default="asc")
    _json(benchmarks)
    benchmarks.set_defaults(handler=benchmark_list)
    skills = commands.add_parser("skills", help="manage the Skill for AI coding agents")
    skill_commands = skills.add_subparsers(dest="skills_command", required=True)
    add_skill = skill_commands.add_parser(
        "add",
        help="install the version-matched pwc CLI Skill",
        description=(
            "Install the pwc CLI Skill for Codex, Cursor, OpenCode, Claude Code, "
            "or another coding-agent harness."
        ),
    )
    add_skill.add_argument(
        "--global",
        "-g",
        dest="global_",
        action="store_true",
        help="install in the user-level skills directory (the default)",
    )
    add_skill.add_argument(
        "--project",
        action="store_true",
        help="install in the current folder's .agents/skills instead",
    )
    add_skill.add_argument(
        "--claude",
        action="store_true",
        help=(
            "also link the Skill into Claude's skills directory "
            "(automatic inside Claude Code)"
        ),
    )
    add_skill.add_argument(
        "--dest",
        type=Path,
        help="install into a custom skills directory",
    )
    add_skill.add_argument(
        "--force",
        action="store_true",
        help="overwrite an existing pwc CLI Skill",
    )
    add_skill.set_defaults(handler=skills_add)
    version_parser = commands.add_parser(
        "version", help="show CLI and API contract versions"
    )
    version_parser.set_defaults(handler=version)
    add_commands(commands, paper_commands)
    _remember_command_parsers(parser)
    return parser


def _http_error_detail(error: HTTPStatusError) -> str:
    try:
        payload = json.loads(error.detail)
    except json.JSONDecodeError:
        return f"not found ({error.status}): {error.detail}"
    detail = payload.get("detail") if isinstance(payload, dict) else None
    if isinstance(detail, str) and detail:
        return detail
    return f"not found ({error.status}): {error.detail}"


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args, unknown = parser.parse_known_args(argv)
    if unknown:
        getattr(args, "usage_parser", parser).error(
            f"unrecognized arguments: {' '.join(unknown)}"
        )
    try:
        if args.handler in (paper_info, paper_read):
            return _with_public_metadata(args, Client())
        return args.handler(args, Client())
    except HTTPStatusError as error:
        if error.status != 404:
            print(f"pwc: {error}", file=sys.stderr)
            return 3
        print(f"pwc: {_http_error_detail(error)}", file=sys.stderr)
        return 5
    except TransportError as error:
        print(f"pwc: {error}", file=sys.stderr)
        return 3
    except (EditUsageError, OSError, json.JSONDecodeError) as error:
        print(f"pwc: {error}", file=sys.stderr)
        return 2
    except UsageError as error:
        print(f"pwc: {error}", file=sys.stderr)
        return 2
    except SkillInstallError as error:
        print(f"pwc: {error}", file=sys.stderr)
        return 2
    except NotFoundError as error:
        print(f"pwc: {error}", file=sys.stderr)
        return 5
    except ResponseError as error:
        print(f"pwc: {error}", file=sys.stderr)
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
