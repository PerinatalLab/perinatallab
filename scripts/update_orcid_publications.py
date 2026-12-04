#!/usr/bin/env python3
"""Refresh Jekyll publications from public ORCID and OpenAlex works.

Usage: python scripts/update_orcid_publications.py
Environment: ORCID_CLIENT_ID, ORCID_CLIENT_SECRET, OPENALEX_API_KEY

Deliberately fails before writing if even one API request fails. This prevents a
transient API outage from silently removing people or publications from the site.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from datetime import date
import re
import yaml
import sys
import time
from urllib import error, parse, request

if __package__:
    from .publication_topics import classify, load_rules
else:
    from publication_topics import classify, load_rules

ROOT = Path(__file__).resolve().parents[1]
AUTHORS_PATH = ROOT / "_data" / "authors.yml"
OUTPUT_PATH = ROOT / "_data" / "orcid_publications.json"
API_ROOT = "https://pub.orcid.org/v3.0"
TOKEN_URL = "https://orcid.org/oauth/token"
OPENALEX_FIELDS = "id,doi,display_name,publication_year,publication_date,type,primary_location,primary_topic,topics,keywords"
CLASSIFICATION_FIELDS = ("openalex_id", "primary_topic", "topics", "keywords")
ORCID_PATTERN = re.compile(r"^\d{4}-\d{4}-\d{4}-[\dX]{4}$")


def valid_orcid(value: str) -> bool:
    if not ORCID_PATTERN.fullmatch(value):
        return False
    digits = value.replace("-", "")
    total = 0
    for digit in digits[:15]:
        total = (total + int(digit)) * 2
    check = (12 - (total % 11)) % 11
    return ("X" if check == 10 else str(check)) == digits[15]


def normalize_orcid(value: str) -> str:
    value = str(value).strip().removeprefix("https://orcid.org/").upper()
    if not valid_orcid(value):
        raise ValueError(f"Invalid ORCID iD: {value!r}")
    return value


def request_json(url: str, headers: dict[str, str], data: bytes | None = None) -> dict:
    """Retry transient server/rate-limit failures; never retry invalid auth."""
    for attempt in range(4):
        req = request.Request(url, data=data, headers=headers)
        try:
            with request.urlopen(req, timeout=35) as response:
                return json.load(response)
        except error.HTTPError as exc:
            if exc.code not in (429, 500, 502, 503, 504) or attempt == 3:
                raise RuntimeError(f"API returned HTTP {exc.code} for {url}") from exc
        except (error.URLError, TimeoutError) as exc:
            if attempt == 3:
                raise RuntimeError(f"Could not reach API at {url}: {exc}") from exc
        time.sleep(2 ** attempt)
    raise AssertionError("Unreachable retry state")


def access_token() -> str:
    client_id = os.environ.get("ORCID_CLIENT_ID")
    client_secret = os.environ.get("ORCID_CLIENT_SECRET")
    if not client_id or not client_secret:
        raise RuntimeError("Set ORCID_CLIENT_ID and ORCID_CLIENT_SECRET as GitHub Actions secrets")
    payload = parse.urlencode({
        "client_id": client_id,
        "client_secret": client_secret,
        "grant_type": "client_credentials",
        "scope": "/read-public",
    }).encode("utf-8")
    result = request_json(TOKEN_URL, {"Accept": "application/json"}, payload)
    token = result.get("access_token")
    if not token:
        raise RuntimeError("ORCID did not return a public API access token")
    return token


def text_value(node) -> str:
    if isinstance(node, dict):
        return str(node.get("value") or "").strip()
    return str(node or "").strip()


def canonical_doi(value: str) -> str:
    value = parse.unquote(value.strip()).lower()
    value = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", value)
    return value.strip().rstrip(".,; ")


def normalized_title(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()


def extract_work(summary: dict, researcher: dict) -> dict | None:
    title = text_value((summary.get("title") or {}).get("title"))
    if not title:
        return None
    date = summary.get("publication-date") or {}
    year_text = text_value(date.get("year"))
    year = int(year_text) if year_text.isdigit() else None
    month_text = text_value(date.get("month"))
    day_text = text_value(date.get("day"))
    doi = ""
    external_ids = (summary.get("external-ids") or {}).get("external-id") or []
    for item in external_ids:
        if str(item.get("external-id-type", "")).lower() == "doi":
            candidate = canonical_doi(str(item.get("external-id-value") or ""))
            if candidate:
                doi = candidate
                if item.get("external-id-relationship") == "self":
                    break
    raw_url = text_value(summary.get("url"))
    if not raw_url.startswith(("https://", "http://")):
        raw_url = ""  # ORCID-supplied URLs must not become unsafe href schemes.
    journal = text_value(summary.get("journal-title"))
    kind = str(summary.get("type") or "other").strip()
    return {
        "title": title,
        "year": year,
        "month": int(month_text) if month_text.isdigit() else None,
        "day": int(day_text) if day_text.isdigit() else None,
        "type": kind,
        "journal": journal,
        "doi": doi,
        "url": f"https://doi.org/{doi}" if doi else (raw_url or f"https://orcid.org/{researcher['orcid']}"),
        "researchers": [{"name": researcher["name"], "orcid": researcher["orcid"]}],
    }


def extract_classification(work: dict) -> dict:
    def label(item):
        if not isinstance(item, dict) or not item.get("display_name"):
            return None
        return {key: item[key] for key in ("id", "display_name", "score") if key in item}

    return {
        "openalex_id": str(work.get("id") or ""),
        "primary_topic": label(work.get("primary_topic")),
        "topics": [value for item in (work.get("topics") or []) if (value := label(item))],
        "keywords": [value for item in (work.get("keywords") or []) if (value := label(item))],
    }


def merge_classification(existing: dict, incoming: dict) -> None:
    # Preserve ORCID bibliographic priority while retaining OpenAlex metadata.
    for field in CLASSIFICATION_FIELDS:
        if not existing.get(field) and incoming.get(field):
            existing[field] = incoming[field]


def enrich_missing_by_doi(publications: list[dict], api_key: str) -> None:
    """Only enrich existing works, never create works or change group membership."""
    pending = {p["doi"]: p for p in publications if p["doi"] and not p.get("openalex_id")}
    # A small batch avoids excessive URL lengths. Unusual DOI filter delimiters
    # are skipped rather than risk a malformed API request.
    dois = sorted(doi for doi in pending if not any(c in doi for c in ',|"+'))
    headers = {"Accept": "application/json", "Authorization": f"Bearer {api_key}"}
    for start in range(0, len(dois), 25):
        batch = dois[start:start + 25]
        params = parse.urlencode({"filter": "doi:" + "|".join("https://doi.org/" + d for d in batch),
                                  "per_page": 100, "select": OPENALEX_FIELDS})
        response = request_json(f"https://api.openalex.org/works?{params}", headers)
        results = response.get("results")
        if not isinstance(results, list):
            raise RuntimeError("Unexpected OpenAlex DOI lookup response")
        for work in results:
            doi = canonical_doi(str(work.get("doi") or ""))
            if doi in batch:
                merge_classification(pending[doi], extract_classification(work))


def extract_openalex_work(work: dict, researcher: dict) -> dict | None:
    title = str(work.get("display_name") or work.get("title") or "").strip()
    if not title:
        return None
    kind = str(work.get("type") or "other")
    # Align common type names with ORCID for title-based deduplication.
    kind = {"article": "journal-article", "review": "journal-article",
            "dissertation": "dissertation-thesis", "conference-paper": "conference-paper"}.get(kind, kind)
    doi = canonical_doi(str(work.get("doi") or ""))
    location = work.get("primary_location") or {}
    source = location.get("source") or {}
    year = work.get("publication_year")
    month = day = None
    try:
        published = date.fromisoformat(work.get("publication_date") or "")
        year, month, day = published.year, published.month, published.day
    except (ValueError, TypeError):
        pass
    url = location.get("landing_page_url") or work.get("id") or ""
    if not isinstance(url, str) or not url.startswith(("https://", "http://")):
        url = f"https://orcid.org/{researcher['orcid']}"
    return {
        "title": title, "year": year, "month": month, "day": day,
        "type": kind, "journal": str(source.get("display_name") or ""),
        "doi": doi, "url": f"https://doi.org/{doi}" if doi else url,
        "researchers": [{"name": researcher["name"], "orcid": researcher["orcid"]}],
        **extract_classification(work),
    }


def fetch_openalex_works(person: dict, api_key: str) -> list[dict]:
    # OpenAlex accepts an ORCID directly; no separate author-ID list is needed.
    author_filter = (f"authorships.author.id:{person['openalex']}" if person.get("openalex")
                     else f"authorships.author.orcid:{person['orcid']}")
    headers = {"Accept": "application/json", "Authorization": f"Bearer {api_key}"}
    cursor = "*"
    seen_cursors = set()
    works = []
    while cursor:
        if cursor in seen_cursors:
            raise RuntimeError(f"Repeated OpenAlex cursor for {person['name']}")
        seen_cursors.add(cursor)
        params = parse.urlencode({
            "filter": author_filter, "per_page": 100, "cursor": cursor,
            "select": OPENALEX_FIELDS,
        })
        response = request_json(f"https://api.openalex.org/works?{params}", headers)
        results = response.get("results")
        meta = response.get("meta")
        if not isinstance(results, list) or not isinstance(meta, dict) or "next_cursor" not in meta:
            raise RuntimeError(f"Unexpected OpenAlex response for {person['name']}")
        for item in results:
            work = extract_openalex_work(item, person)
            if work:
                works.append(work)
        cursor = meta["next_cursor"]
        if not results:
            break
    return works


def merge_publications(items: list[dict]) -> list[dict]:
    merged: list[dict] = []
    by_doi: dict[str, int] = {}
    by_title: dict[tuple, list[int]] = {}
    for item in items:
        doi = item["doi"]
        # Preprint and journal-article records with different DOIs stay separate.
        title_key = (normalized_title(item["title"]), item["year"], item["type"])
        idx = by_doi.get(doi) if doi else None
        if idx is None:
            # Only title-merge if at least one record lacks a DOI.
            for candidate in by_title.get(title_key, []):
                other_doi = merged[candidate]["doi"]
                if not doi or not other_doi or doi == other_doi:
                    idx = candidate
                    break
        if idx is None:
            idx = len(merged)
            merged.append(item.copy())
            merged[idx]["researchers"] = item["researchers"].copy()
            by_title.setdefault(title_key, []).append(idx)
        else:
            existing = merged[idx]
            merge_classification(existing, item)
            for person in item["researchers"]:
                if person["orcid"] not in {p["orcid"] for p in existing["researchers"]}:
                    existing["researchers"].append(person)
            for field in ("journal", "year", "month", "day"):
                if not existing[field] and item[field]:
                    existing[field] = item[field]
            if not existing["doi"] and doi:
                existing["doi"] = doi
                existing["url"] = f"https://doi.org/{doi}"
        if doi:
            by_doi[doi] = idx
    for item in merged:
        item["researchers"].sort(key=lambda p: p["name"].lower())
    merged.sort(key=lambda p: (
        p["year"] or 0, p["month"] or 0, p["day"] or 0,
        p["title"].lower()), reverse=True)
    return merged

def load_researchers() -> list[dict]:
    with AUTHORS_PATH.open(encoding="utf-8") as file:
        authors = yaml.safe_load(file)

    if not isinstance(authors, dict):
        raise ValueError("authors.yml must contain a mapping of authors")

    researchers = []
    seen = set()

    for key, author in authors.items():
        if not isinstance(author, dict):
            continue

        orcid = author.get("orcid")
        if not orcid:
            continue

        name = str(author.get("name") or key).strip()
        orcid = normalize_orcid(orcid)

        if not name or orcid in seen:
            raise ValueError(
                f"Missing name or duplicate ORCID for {key}"
            )

        seen.add(orcid)
        researcher = {"name": name, "orcid": orcid}
        if author.get("openalex"):
            openalex = str(author["openalex"]).strip().removeprefix("https://openalex.org/")
            if not re.fullmatch(r"A[0-9]+", openalex):
                raise ValueError(f"Invalid OpenAlex author ID for {key}")
            researcher["openalex"] = openalex
        researchers.append(researcher)

    if not researchers:
        raise ValueError("No researchers with ORCID IDs found")

    return researchers

def classify_publications(publications: list[dict]) -> None:
    topics, overrides = load_rules()
    for item in publications:
        for field in CLASSIFICATION_FIELDS:
            item.setdefault(field, [] if field in ("topics", "keywords") else None if field == "primary_topic" else "")
        item["research_topics"] = classify(item, topics, overrides)


def write_publications(final: list[dict]) -> None:
    rendered = json.dumps(final, indent=2, ensure_ascii=False) + "\n"
    if OUTPUT_PATH.exists() and OUTPUT_PATH.read_text(encoding="utf-8") == rendered:
        print(f"No publication changes ({len(final)} unique works)")
        return
    temporary = OUTPUT_PATH.with_suffix(".json.tmp")
    temporary.write_text(rendered, encoding="utf-8")
    temporary.replace(OUTPUT_PATH)
    print(f"Updated {OUTPUT_PATH.relative_to(ROOT)}: {len(final)} unique works; "
          f"{sum(bool(p['research_topics']) for p in final)} with lab topics")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--classify-existing", action="store_true", help="Reapply local rules to existing JSON without API calls")
    args = parser.parse_args()
    if args.classify_existing:
        final = json.loads(OUTPUT_PATH.read_text(encoding="utf-8"))
        classify_publications(final)
        write_publications(final)
        return
    researchers = load_researchers()

    openalex_key = os.environ.get("OPENALEX_API_KEY")
    if not openalex_key:
        raise RuntimeError("Set OPENALEX_API_KEY as a GitHub Actions secret")
    token = access_token()
    
    headers = {"Accept": "application/vnd.orcid+json", "Authorization": f"Bearer {token}"}
    works: list[dict] = []
    for person in researchers:
        offset = 0
        while True:
            url = (
                f"{API_ROOT}/{person['orcid']}/works"
                f"?start={offset}&rows=100"
            )

            response = request_json(url, headers)

            groups = response.get("group")
            if not isinstance(groups, list):
                raise RuntimeError(
                    f"Unexpected works response for {person['orcid']}"
                )
    
            count_before = len(works)
    
            for group in groups:
                for summary in group.get("work-summary") or []:
                    work = extract_work(summary, person)
                    if work:
                        works.append(work)
    
            returned = len(groups)

            print(
                f"{person['name']}: retrieved {returned} ORCID work groups "
                f"starting at {offset}"
            )
    
            if returned < 100:
                break
    
            offset += 100
        print(f"{person['name']}: {len(works) - count_before} public ORCID work records")

    # ORCID records are added first, so their metadata takes precedence.
    for person in researchers:
        extra = fetch_openalex_works(person, openalex_key)
        print(f"{person['name']}: {len(extra)} OpenAlex work records")
        works.extend(extra)

    final = merge_publications(works)
    enrich_missing_by_doi(final, openalex_key)
    classify_publications(final)
    write_publications(final)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
