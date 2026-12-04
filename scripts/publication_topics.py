"""Configurable, conservative publication classification; no external dependencies beyond PyYAML."""
from pathlib import Path
import re
import unicodedata
import yaml

ROOT = Path(__file__).resolve().parents[1]


def normalized(value):
    value = unicodedata.normalize('NFKD', str(value)).casefold()
    value = ''.join(c for c in value if not unicodedata.combining(c))
    return ' '.join(re.findall(r'[^\W_]+', value, flags=re.UNICODE))


def load_rules(root=ROOT):
    topics = yaml.safe_load((root / '_data/research_topics.yml').read_text(encoding='utf-8'))
    overrides = yaml.safe_load((root / '_data/publication_tag_overrides.yml').read_text(encoding='utf-8')) or {}
    if not isinstance(topics, dict) or not topics or not isinstance(overrides, dict):
        raise ValueError('Expected mappings in research_topics.yml and publication_tag_overrides.yml')
    for slug, rule in topics.items():
        if (not isinstance(slug, str) or not re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*', slug)
                or slug == 'unclassified' or not isinstance(rule, dict) or not isinstance(rule.get('name'), str)
                or not isinstance(rule.get('keywords'), list) or not all(isinstance(k, str) and normalized(k) for k in rule['keywords'])):
            raise ValueError(f'Invalid topic definition: {slug!r}')
    for key, rule in overrides.items():
        if not isinstance(key, str) or not isinstance(rule, dict) or set(rule) - {'add', 'remove', 'replace'}:
            raise ValueError(f'Invalid publication override: {key!r}')
        for action, slugs in rule.items():
            if not isinstance(slugs, list) or any(not isinstance(s, str) or s not in topics for s in slugs):
                raise ValueError(f'Unknown topic or invalid list in override {key!r}: {action}')
    return topics, {key.strip().lower().removeprefix('https://doi.org/').removeprefix('https://openalex.org/'): rule for key, rule in overrides.items()}


def classify(publication, topics, overrides):
    # Match each label independently, so phrases cannot span unrelated labels.
    fields = [publication['title']]
    for key in ('keywords', 'topics'):
        fields.extend(item['display_name'] for item in publication.get(key, []) if item.get('display_name'))
    primary = publication.get('primary_topic') or {}
    if primary.get('display_name'):
        fields.append(primary['display_name'])
    fields = [' ' + normalized(field) + ' ' for field in fields]
    tags = {slug for slug, rule in topics.items()
            if any(' ' + normalized(phrase) + ' ' in field for phrase in rule['keywords'] for field in fields)}
    # OpenAlex override first, DOI override last (higher priority).
    for key in (publication.get('openalex_id', '').lower().removeprefix('https://openalex.org/'), publication.get('doi', '').lower()):
        rule = overrides.get(key, {})
        if 'replace' in rule:
            tags = set(rule['replace'])
        tags.update(rule.get('add', []))
        tags.difference_update(rule.get('remove', []))
    return [slug for slug in topics if slug in tags]
