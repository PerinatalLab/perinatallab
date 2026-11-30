
import json
import re
import unicodedata
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
AUTHORS_FILE = ROOT / "_data" / "authors.yml"
PEOPLE_DIR = ROOT / "_people"

GENERATED_MARKER = "<!-- AUTO-GENERATED FROM authors.yml -->"


def slugify(value):
    """Convert a name into a URL-friendly slug."""
    value = unicodedata.normalize("NFKD", str(value))
    value = value.encode("ascii", "ignore").decode("ascii")
    value = value.lower()
    value = re.sub(r"[^a-z0-9]+", "-", value)
    return value.strip("-")


def quote_yaml(value):
    """Produce a safely quoted YAML string."""
    return json.dumps(str(value), ensure_ascii=False)


def main():
    with AUTHORS_FILE.open(encoding="utf-8") as file:
        authors = yaml.safe_load(file) or {}

    PEOPLE_DIR.mkdir(parents=True, exist_ok=True)

    expected_files = set()
    used_slugs = set()

    for author_key, author_data in authors.items():

        if not isinstance(author_data, dict):
            continue

        name = author_data.get("name", author_key)

        # An optional custom slug can be set in authors.yml.
        slug = slugify(author_data.get("slug") or author_key)

        if not slug:
            raise ValueError(f"Invalid profile slug for {author_key}")

        if slug in used_slugs:
            raise ValueError(f"Duplicate profile slug: {slug}")

        used_slugs.add(slug)

        filename = f"{slug}.md"
        filepath = PEOPLE_DIR / filename

        expected_files.add(filepath)

        permalink = f"/people/{slug}/"

        openalex_id = str(author_data.get("openalex_id") or "").strip()
        if openalex_id and not re.fullmatch(
            r"(?:https?://openalex\.org/)?A\d+", openalex_id, flags=re.IGNORECASE
        ):
            raise ValueError(
                f"Invalid OpenAlex author ID for {author_key}: {openalex_id!r}"
            )
        extra_content = ""
        if openalex_id:
            # OpenAlex IDs are configured manually in authors.yml.
            safe_name = json.dumps(str(name), ensure_ascii=False)
            safe_slug = json.dumps(slug)
            safe_openalex_id = json.dumps(openalex_id)
            extra_content = (
                "{% include collaboration-network.html "
                "name=" + safe_name + " slug=" + safe_slug + " openalex_id=" + safe_openalex_id + " %}\n"
            )

        content = f"""---
title: {quote_yaml(name)}
collection: people
layout: person
author: {quote_yaml(author_key)}
permalink: {permalink}
author_profile: true
---
{GENERATED_MARKER}
{extra_content}"""

        filepath.write_text(content, encoding="utf-8")

        print(f"Generated: {filepath.relative_to(ROOT)}")

    # Remove obsolete generated profiles when an author is removed.
    for filepath in PEOPLE_DIR.glob("*.md"):

        if filepath in expected_files:
            continue

        existing = filepath.read_text(encoding="utf-8")

        if GENERATED_MARKER in existing:
            filepath.unlink()
            print(f"Removed obsolete profile: {filepath.name}")


if __name__ == "__main__":
    main()
