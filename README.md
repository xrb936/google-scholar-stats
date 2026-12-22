# Academic Stats & Publications Crawler

Automated daily crawler for [rongbingxu.com](https://rongbingxu.com) and [yedongchen.com](https://yedongchen.com).
Fetches citation metrics and published papers (both English and Chinese) from multiple sources and publishes clean JSON files to the `google-scholar-stats` branch.

## Data Sources

1. **OpenAlex API** (primary structured source, no API key / no proxy required): queries by ORCID, configured `openalex_ids`, and automatic institution-verified author profile discovery. Provides complete author lists, corresponding author flags, DOIs, venues, volume/issue/pages, open-access PDF links, keywords, and backup citation metrics.
2. **ORCID Public API**: captures author-curated works (including theses and manually added Chinese papers).
3. **Crossref API**: enriches DOI records with authoritative venue, volume/issue, and pagination metadata.
4. **Google Scholar** (lightweight HTML parser, no `scholarly`/`bibtexparser` dependency): fetches authoritative citation counts (`citedby`, `hindex`, `i10index`, `cites_per_year`) and indexes Chinese-language papers (e.g., CNKI journals and Chinese conference proceedings).
   - **Graceful fallback**: if Google Scholar temporarily rate-limits a GitHub Actions runner IP, the crawler preserves the previous Google Scholar metrics and GS-only papers from the `google-scholar-stats` branch while still updating OpenAlex, ORCID, and Crossref daily.

## Configuration (`config.json`)

Each scholar entry supports:
- `id`: Google Scholar user ID (also used as output filename `{id}.json`)
- `orcid`: ORCID iD
- `openalex_ids`: known OpenAlex Author IDs (merged with automatic ORCID & institution discovery)
- `author_aliases`: name variants used for first-author detection and disambiguation
- `institution_keywords`: affiliation keywords used to verify split OpenAlex profiles
- `exclude_types` / `exclude_dois` / `exclude_gs_ids` / `exclude_titles`: filter out errata, datasets, or duplicate entries
- `title_aliases`: link bilingual duplicates (`{"中文标题": "English Title"}`) into one merged record with both `title` and `title_zh`
- `manual_papers`: optional manually specified papers (e.g., CNKI-only papers not yet indexed on Google Scholar or ORCID)

## Output (`google-scholar-stats` branch)

Published at:
`https://raw.githubusercontent.com/xrb936/google-scholar-stats/google-scholar-stats/{scholar_id}.json`

Each JSON remains backward-compatible with v1 (`citedby`, `hindex`, `i10index`, `cites_per_year`, `publications`) and adds a structured `papers` array consumed by the sister academic homepages.
