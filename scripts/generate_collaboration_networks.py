#!/usr/bin/env python3
"""Generate VOSviewer co-authorship networks for people listed in authors.yml.

Only researchers with an ``openalex_id`` field are processed. All network
payloads are built and validated before any output is replaced, so an API
failure cannot leave a mixture of fresh and partial data.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import html
import json
import math
import os
from pathlib import Path
import re
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
import unicodedata

import networkx as nx
import yaml

ROOT = Path(__file__).resolve().parents[1]
AUTHORS_FILE = ROOT / "_data" / "authors.yml"
OUTPUT_DIR = ROOT / "data" / "vosviewer"
MANIFEST_PATH = OUTPUT_DIR / ".generated-networks.json"
OPENALEX_WORKS_URL = "https://api.openalex.org/works"
OPENALEX_WORK_URL = "https://api.openalex.org/works/"
PER_PAGE = 100
USER_AGENT = "PerinatalLaboratoryCollaborationMaps/1.0 (mailto:perinatallab@gu.se)"
OPENALEX_ID_PATTERN = re.compile(r"^(?:https?://openalex\.org/)?(A\d+)$", re.IGNORECASE)


def slugify(value: str) -> str:
    value = unicodedata.normalize("NFKD", str(value))
    value = value.encode("ascii", "ignore").decode("ascii").lower()
    value = re.sub(r"[^a-z0-9]+", "-", value)
    return value.strip("-")


def normalize_openalex_id(value: Any) -> str:
    """Accept either A123... or https://openalex.org/A123..."""
    raw = str(value or "").strip().rstrip("/")
    match = OPENALEX_ID_PATTERN.fullmatch(raw)
    if not match:
        raise ValueError(
            f"Invalid OpenAlex author ID {value!r}. Expected A followed by digits, "
            "optionally as https://openalex.org/A..."
        )
    return match.group(1).upper()


def fetch_json(url: str) -> dict[str, Any]:
    """Fetch JSON with retries for transient errors and rate limiting."""
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    for attempt in range(4):
        request = Request(url, headers=headers)
        try:
            with urlopen(request, timeout=60) as response:
                payload = json.load(response)
                if not isinstance(payload, dict):
                    raise RuntimeError("OpenAlex returned a non-object JSON response")
                return payload
        except HTTPError as exc:
            if exc.code not in (429, 500, 502, 503, 504) or attempt == 3:
                detail = exc.read().decode("utf-8", errors="replace")[:500]
                raise RuntimeError(f"OpenAlex returned HTTP {exc.code}: {detail}") from exc
        except (URLError, TimeoutError) as exc:
            if attempt == 3:
                raise RuntimeError(f"Could not reach OpenAlex: {exc}") from exc
        time.sleep(2**attempt)
    raise AssertionError("Unreachable retry state")


def fetch_author_works(openalex_id: str, api_key: str | None) -> list[dict[str, Any]]:
    """Retrieve all works that list this OpenAlex author, using cursor paging."""
    works: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    cursor: str | None = "*"
    filter_id = openalex_id

    while cursor:
        params = {
            "filter": f"authorships.author.id:{filter_id}",
            "per_page": str(PER_PAGE),
            "cursor": cursor,
            "select": "id,display_name,publication_year,publication_date,authorships,is_authors_truncated",
        }
        if api_key:
            params["api_key"] = api_key
        payload = fetch_json(f"{OPENALEX_WORKS_URL}?{urlencode(params)}")
        results = payload.get("results")
        if not isinstance(results, list):
            raise RuntimeError(f"OpenAlex returned no results list for {openalex_id}")

        for work in results:
            work_id = str(work.get("id") or "").strip()
            if work_id and work_id not in seen_ids:
                seen_ids.add(work_id)
                # List responses truncate very large author lists at 100. Fetch
                # the individual work record when flagged so the target author
                # and all co-authors are represented in the map.
                if work.get("is_authors_truncated"):
                    short_work_id = work_id.rstrip("/").split("/")[-1]
                    detail_params = {"select": "id,display_name,publication_year,publication_date,authorships,is_authors_truncated"}
                    if api_key:
                        detail_params["api_key"] = api_key
                    detail_url = f"{OPENALEX_WORK_URL}{short_work_id}?{urlencode(detail_params)}"
                    work = fetch_json(detail_url)
                works.append(work)

        next_cursor = (payload.get("meta") or {}).get("next_cursor")
        print(f"  {openalex_id}: retrieved {len(results)} works; {len(works)} unique")
        if next_cursor and not api_key:
            raise RuntimeError(
                f"{openalex_id} has more than 100 works. Add a free OpenAlex API key "
                "as the GitHub Actions secret OPENALEX_API_KEY to enable complete paging."
            )
        cursor = next_cursor

    if not works:
        raise RuntimeError(
            f"OpenAlex returned no works for {openalex_id}. Check the ID and its public records."
        )
    return works


def author_identity(author: dict[str, Any]) -> str | None:
    """Use OpenAlex ID as the primary identity to avoid name-based collisions."""
    author_id = author.get("id")
    if author_id:
        return str(author_id).rstrip("/").split("/")[-1].upper()
    orcid = author.get("orcid")
    if orcid:
        return "ORCID-" + str(orcid).rstrip("/").split("/")[-1].upper()
    name = str(author.get("display_name") or "").strip()
    return f"name:{name.casefold()}" if name else None


def extract_authors(work: dict[str, Any]) -> list[dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    authorships = work.get("authorships") or []
    if not isinstance(authorships, list):
        return []

    for authorship in authorships:
        if not isinstance(authorship, dict):
            continue
        author = authorship.get("author") or {}
        if not isinstance(author, dict):
            continue
        key = author_identity(author)
        name = str(author.get("display_name") or "").strip()
        if not key or not name:
            continue
        url = str(author.get("id") or "")
        result[key] = {"key": key, "name": name, "url": url}
    return list(result.values())


def build_network(
    works: list[dict[str, Any]],
    researcher_name: str,
    openalex_id: str,
) -> dict[str, Any]:
    """Build a weighted co-authorship graph in VOSviewer Online JSON format."""
    target_key = openalex_id
    author_data: dict[str, dict[str, str]] = {}
    document_counts: Counter[str] = Counter()
    link_counts: Counter[tuple[str, str]] = Counter()
    work_years: list[int] = []
    used_work_count = 0

    for work in works:
        authors = extract_authors(work)
        if not authors:
            continue
        keys = sorted({author["key"] for author in authors})
        by_key = {author["key"]: author for author in authors}
        # A filtered result should contain the selected author. Skip any
        # malformed record that does not, rather than polluting the map.
        if target_key not in by_key:
            continue

        used_work_count += 1
        year = work.get("publication_year")
        if isinstance(year, int):
            work_years.append(year)

        for key in keys:
            author_data.setdefault(key, by_key[key])
            document_counts[key] += 1
        for index, source in enumerate(keys):
            for target in keys[index + 1:]:
                link_counts[(source, target)] += 1

    if target_key not in author_data:
        raise RuntimeError(
            f"The selected author {researcher_name} ({openalex_id}) was not found in the "
            "returned authorships. Check the OpenAlex author ID before publishing."
        )

    graph = nx.Graph()
    graph.add_nodes_from(sorted(author_data))
    for (source, target), strength in sorted(link_counts.items()):
        graph.add_edge(source, target, weight=int(strength))

    if graph.number_of_edges() == 0:
        communities = [{node} for node in sorted(graph.nodes)]
    else:
        communities = list(nx.community.greedy_modularity_communities(graph, weight="weight"))
        communities.sort(key=lambda group: min(group))

    cluster_for: dict[str, int] = {}
    for cluster_id, community in enumerate(communities, start=1):
        for node in community:
            cluster_for[node] = cluster_id

    if graph.number_of_nodes() == 1:
        positions = {next(iter(graph.nodes)): (0.0, 0.0)}
    else:
        positions = nx.spring_layout(
            graph,
            seed=42,
            weight="weight",
            iterations=300,
            k=1.2 / math.sqrt(max(graph.number_of_nodes(), 2)),
        )

    sorted_keys = sorted(author_data, key=lambda key: (author_data[key]["name"].casefold(), key))
    numeric_id = {key: index for index, key in enumerate(sorted_keys, start=1)}
    items = []
    for key in sorted_keys:
        author = author_data[key]
        total_strength = sum(data["weight"] for _, _, data in graph.edges(key, data=True))
        escaped_name = html.escape(author["name"])
        description = (
            f"<b>{escaped_name}</b><br>"
            f"Co-authored works in this dataset: {document_counts[key]}<br>"
            f"Collaborators in this network: {graph.degree[key]}"
        )
        items.append({
            "id": numeric_id[key],
            "label": author["name"],
            "description": description,
            "url": author["url"] or "",
            "x": round(float(positions[key][0]), 6),
            "y": round(float(positions[key][1]), 6),
            "cluster": int(cluster_for[key]),
            "weights": {
                "Documents": int(document_counts[key]),
                "Links": int(graph.degree[key]),
                "Total link strength": int(total_strength),
            },
            "scores": {researcher_name: 1 if key == target_key else 0},
        })

    links = [
        {"source_id": numeric_id[source], "target_id": numeric_id[target], "strength": int(strength)}
        for (source, target), strength in sorted(link_counts.items())
    ]
    cluster_items = [
        {"cluster": cluster_id, "label": f"Collaboration cluster {cluster_id}"}
        for cluster_id in range(1, len(communities) + 1)
    ]

    first_year = min(work_years) if work_years else None
    last_year = max(work_years) if work_years else None
    year_range = f"{first_year}–{last_year}" if first_year and last_year else "all available years"
    generated_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")

    return {
        "network": {"items": items, "links": links, "clusters": cluster_items},
        "info": {
            "title": f"Co-authorship network of {researcher_name}",
            "description": (
                f"Based on {used_work_count} works retrieved from OpenAlex for "
                f"{researcher_name} ({openalex_id}; {year_range}). Link strength is the "
                "number of works co-authored by the connected researchers. Data refreshed "
                f"{generated_at}."
            ),
        },
    }


def configured_researchers() -> list[dict[str, str]]:
    with AUTHORS_FILE.open(encoding="utf-8") as file:
        authors = yaml.safe_load(file) or {}

    researchers: list[dict[str, str]] = []
    slugs: set[str] = set()
    for author_key, author_data in authors.items():
        if not isinstance(author_data, dict) or not author_data.get("openalex_id"):
            continue
        name = str(author_data.get("name") or author_key).strip()
        slug = slugify(str(author_data.get("slug") or author_key))
        if not name or not slug:
            raise ValueError(f"Missing name or invalid slug for author entry {author_key!r}")
        if slug in slugs:
            raise ValueError(f"Duplicate collaboration-map slug: {slug}")
        slugs.add(slug)
        researchers.append({
            "key": str(author_key),
            "name": name,
            "slug": slug,
            "openalex_id": normalize_openalex_id(author_data["openalex_id"]),
        })
    return researchers


def main() -> None:
    api_key = os.environ.get("OPENALEX_API_KEY", "").strip() or None
    researchers = configured_researchers()
    if not researchers:
        raise RuntimeError(
            f"No researchers have an openalex_id in {AUTHORS_FILE.relative_to(ROOT)}"
        )

    # Build every configured map before writing anything. This keeps last
    # week's complete maps intact if one researcher's API call fails.
    generated: dict[str, str] = {}
    for researcher in researchers:
        name = researcher["name"]
        openalex_id = researcher["openalex_id"]
        output_name = f"{researcher['slug']}.json"
        print(f"Generating collaboration network for {name} ({openalex_id})")
        works = fetch_author_works(openalex_id, api_key)
        document = build_network(works, name, openalex_id)
        generated[output_name] = json.dumps(document, indent=2, ensure_ascii=False) + "\n"

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    previous_files: set[str] = set()
    if MANIFEST_PATH.exists():
        try:
            previous_files = set(json.loads(MANIFEST_PATH.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, TypeError):
            raise RuntimeError(f"Invalid generated-network manifest: {MANIFEST_PATH}")

    for filename, rendered in generated.items():
        output_path = OUTPUT_DIR / filename
        if not output_path.exists() or output_path.read_text(encoding="utf-8") != rendered:
            output_path.write_text(rendered, encoding="utf-8")
            print(f"Wrote {output_path.relative_to(ROOT)}")
        else:
            print(f"No changes: {output_path.relative_to(ROOT)}")

    # Remove only old files that this script previously recorded as generated.
    current_files = set(generated)
    for stale_name in sorted(previous_files - current_files):
        stale_path = OUTPUT_DIR / stale_name
        if stale_path.parent == OUTPUT_DIR and stale_path.suffix == ".json" and stale_path.exists():
            stale_path.unlink()
            print(f"Removed obsolete generated network: {stale_name}")

    MANIFEST_PATH.write_text(
        json.dumps(sorted(current_files), indent=2) + "\n", encoding="utf-8"
    )
    print(f"Generated {len(generated)} collaboration network(s).")


if __name__ == "__main__":
    main()
