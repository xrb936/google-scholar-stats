"""Multi-source academic stats & publication crawler.

Aggregates metrics and publications for configured scholars from:
  1. OpenAlex REST API (ORCID + configured IDs + institution-verified discovery)
  2. ORCID Public API (author-curated works, theses, Chinese papers with/without DOI)
  3. Crossref REST API (authoritative DOI bibliographic enrichment)
  4. Google Scholar public profile HTML (citation metrics + Chinese/non-DOI papers)

If Google Scholar is temporarily rate-limited or unavailable on a run, previously
cached Google Scholar metrics and GS-only papers (such as Chinese CNKI papers)
are preserved while OpenAlex/ORCID/Crossref continue updating normally.
"""

from __future__ import annotations

import html
import json
import os
import re
import sys
import time
import unicodedata
from datetime import datetime, timezone
from difflib import SequenceMatcher
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

import requests
from bs4 import BeautifulSoup

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(SCRIPT_DIR, "config.json")
RESULTS_DIR = os.path.join(SCRIPT_DIR, "results")

DEFAULT_EXCLUDE_TYPES = {
    "erratum",
    "dataset",
    "paratext",
    "retraction",
    "editorial",
}

VENUE_SHORT_MAP = {
    "international journal of applied earth observation and geoinformation": "Int. J. Appl. Earth Obs. Geoinf.",
    "human factors": "Human Factors",
    "human factors the journal of the human factors and ergonomics society": "Human Factors",
    "chemical engineering research and design": "Chem. Eng. Res. Des.",
    "ieee international conference on systems, man, and cybernetics": "IEEE SMC",
    "frontiers in neuroergonomics": "Front. Neuroergon.",
    "giscience & remote sensing": "GISci. Remote Sens.",
    "lecture notes in computer science": "LNCS",
    "ieee sensors journal": "IEEE Sens. J.",
    "sensors": "Sensors",
    "earth systems and environment": "Earth Syst. Environ.",
    "ieee international conference on acoustics, speech and signal processing": "ICASSP",
    "ieee international conference on acoustics speech and signal processing": "ICASSP",
    "ecological indicators": "Ecol. Indic.",
    "water research": "Water Res.",
    "methodsx": "MethodsX",
    "applied psychophysiology and biofeedback": "Appl. Psychophysiol. Biofeedback",
    "journal of aviation/aerospace education & research": "JAAER",
    "the journal of aviation/aerospace education and research": "JAAER",
    "proceedings of the human factors and ergonomics society annual meeting": "HFES",
    "environmental monitoring and assessment": "Environ. Monit. Assess.",
    "remote sensing": "Remote Sens.",
    "land": "Land",
    "ieee journal of selected topics in applied earth observations and remote sensing": "IEEE J-STARS",
    "international journal of environmental research and public health": "Int. J. Environ. Res. Public Health",
    "international journal of environmental sustainability and protection": "Int. J. Environ. Sustain. Prot.",
    "coal geology & exploration": "Coal Geol. Explor.",
}

CONFERENCE_KEYWORDS = (
    "proceedings of",
    "international conference",
    "annual meeting",
    "symposium",
    "workshop",
    "lecture notes in computer science",
    "icassp",
    "smc",
    "hci international",
    "论文集",
    "年会",
    "学术交流会",
    "学术会议",
)

THESIS_KEYWORDS = (
    "thesis",
    "dissertation",
    "uwspace",
    "学位论文",
    "硕士论文",
    "博士论文",
)

REPORT_KEYWORDS = (
    "technical report",
    "tech report",
    "wisa technical report",
    "研究报告",
    "技术报告",
)

ERRATUM_PREFIXES = (
    "correction to:",
    "erratum:",
    "erratum to:",
    "corrigendum:",
    "corrigendum to:",
    "retraction:",
)


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def has_cjk(text: str) -> bool:
    return bool(text and re.search(r"[\u4e00-\u9fff]", text))


def clean_text(text: str | None) -> str:
    if not text:
        return ""
    s = html.unescape(str(text))
    s = re.sub(r"<[^>]+>", "", s)
    s = s.replace("\u00a0", " ").replace("\u200b", "")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def normalize_doi(doi: str | None) -> str:
    if not doi:
        return ""
    d = clean_text(doi).lower()
    d = re.sub(r"^https?://(dx\.)?doi\.org/", "", d)
    d = re.sub(r"^doi:\s*", "", d)
    return d.strip().rstrip(".")


def normalize_title(title: str | None) -> str:
    if not title:
        return ""
    s = unicodedata.normalize("NFKC", clean_text(title)).lower()
    # Remove punctuation, dashes, quotes, whitespace; keep letters, digits, CJK
    s = re.sub(r"[^\w\u4e00-\u9fff]+", "", s)
    s = s.replace("_", "")
    return s


def normalize_name(name: str | None) -> str:
    if not name:
        return ""
    s = unicodedata.normalize("NFKC", clean_text(name)).lower()
    s = s.replace("*", "").replace(".", " ")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def titles_match(norm_a: str, norm_b: str) -> bool:
    if not norm_a or not norm_b:
        return False
    if norm_a == norm_b:
        return True
    shorter, longer = (norm_a, norm_b) if len(norm_a) <= len(norm_b) else (norm_b, norm_a)
    if len(shorter) >= 24 and longer.startswith(shorter):
        return True
    if min(len(norm_a), len(norm_b)) >= 20:
        ratio = SequenceMatcher(None, norm_a, norm_b).ratio()
        if ratio >= 0.93:
            return True
    return False


def clean_pages(pages: str | None) -> str:
    p = clean_text(pages)
    if not p or p.endswith("…") or p.endswith("..."):
        return ""
    # Reject 10+ digit publisher online-first article IDs (e.g. SAGE DOI suffixes)
    if re.fullmatch(r"\d{10,}", p):
        return ""
    return p.replace("-", "–")


def clean_venue(venue: str | None) -> str:
    v = clean_text(venue)
    if not v:
        return ""
    # OpenAlex sometimes prefixes IEEE proceedings with duplicate text
    v = re.sub(
        r"^Conference proceedings/Conference proceedings\s*-\s*",
        "",
        v,
        flags=re.IGNORECASE,
    )
    if v.lower() == "lecture notes in computer science":
        return "Lecture Notes in Computer Science"
    if v.lower() == "human factors the journal of the human factors and ergonomics society":
        return "Human Factors"
    if v.lower() == "ieee international conference on acoustics speech and signal processing":
        return "IEEE International Conference on Acoustics, Speech and Signal Processing (ICASSP)"
    if v.lower() == "the journal of aviation/aerospace education and research":
        return "Journal of Aviation/Aerospace Education & Research"
    # Clean dangling ellipsis from GS list view
    v = re.sub(r"[\s,]*(\.\.\.|…)+\s*$", "", v).strip(" ,;.")
    return v


def shorten_venue(venue: str, year: int | None = None) -> str:
    v = clean_venue(venue)
    if not v:
        return ""
    key = v.lower()
    if key in VENUE_SHORT_MAP:
        short = VENUE_SHORT_MAP[key]
        if short in {"ICASSP", "IEEE SMC", "HFES"} and year:
            return f"{short} {year}"
        return short
    if "international conference on human-computer interaction" in key:
        return f"HCI International {year}" if year else "HCI International"
    if "international symposium on aviation psychology" in key:
        return f"ISAP {year}" if year else "ISAP"
    if "ieee international conference on acoustics" in key:
        return f"ICASSP {year}" if year else "ICASSP"
    if "ieee international conference on systems, man, and cybernetics" in key:
        return f"IEEE SMC {year}" if year else "IEEE SMC"
    return v


def infer_pub_type(raw_type: str, venue: str, title: str) -> tuple[str, str]:
    """Return (type, status) matching website schema."""
    combined = f"{venue} {title}".lower()
    raw = (raw_type or "").lower()

    if raw in {"dissertation", "thesis", "supervised-student-publication"} or any(
        k in combined for k in THESIS_KEYWORDS
    ):
        return ("thesis", "other")
    if raw in {"report"} or any(k in combined for k in REPORT_KEYWORDS):
        return ("report", "other")
    if (
        raw in {"conference-paper", "proceedings-article", "book-chapter"}
        or any(k in combined for k in CONFERENCE_KEYWORDS)
    ):
        return ("conference", "published")
    if venue.lower().startswith("university of ") and not re.search(r"\d", venue):
        return ("thesis", "other")
    return ("journal", "published")


def format_english_authors(author_list: list[str]) -> str:
    cleaned = [clean_text(a) for a in author_list if clean_text(a)]
    if not cleaned:
        return ""
    if len(cleaned) == 1:
        return cleaned[0]
    if len(cleaned) == 2:
        return f"{cleaned[0]} and {cleaned[1]}"
    return ", ".join(cleaned[:-1]) + f", and {cleaned[-1]}"


def format_chinese_authors(authors_raw: str) -> str:
    s = clean_text(authors_raw)
    if not s:
        return ""
    parts = [p.strip() for p in re.split(r"[，,、]+", s) if p.strip()]
    return ", ".join(parts)


def is_author_match(name: str, aliases: list[str]) -> bool:
    norm = normalize_name(name)
    if not norm:
        return False
    alias_norms = [normalize_name(a) for a in aliases if a]
    if norm in alias_norms:
        return True
    # Check inverted Chinese-order English name (e.g. "Xu Rongbing" vs "Rongbing Xu")
    tokens = norm.split()
    if len(tokens) == 2 and f"{tokens[1]} {tokens[0]}" in alias_norms:
        return True
    return False


def detect_first_author(authors_str: str, aliases: list[str]) -> bool:
    if not authors_str:
        return False
    # Split first author before comma, ' and ', or Chinese punctuation
    first = re.split(r"\s*[,，、]\s*|\s+and\s+", authors_str.strip(), maxsplit=1)[0]
    return is_author_match(first, aliases)


def make_paper_id(doi: str, title: str, year: int | None, gs_id: str = "") -> str:
    if doi:
        return f"doi:{doi}"
    if gs_id:
        return f"gs:{gs_id}"
    norm = normalize_title(title)[:40]
    return f"auto:{year or 0}:{norm}"


def compute_h_and_i10(citation_counts: list[int]) -> tuple[int, int]:
    sorted_c = sorted((max(0, int(c)) for c in citation_counts), reverse=True)
    h = 0
    for idx, c in enumerate(sorted_c, start=1):
        if c >= idx:
            h = idx
        else:
            break
    i10 = sum(1 for c in sorted_c if c >= 10)
    return h, i10


def build_session(mailto: str) -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": f"AcademicHomepageBot/2.0 (mailto:{mailto})",
            "Accept": "application/json",
        }
    )
    return session


def build_gs_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/132.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8,zh;q=0.7",
        }
    )
    proxy_url = (os.environ.get("SOCKS5_PROXY") or "").strip()
    if proxy_url:
        session.proxies = {"http": proxy_url, "https": proxy_url}
        print("  [GS] Using configured SOCKS5_PROXY.")
    return session


def safe_get_json(
    session: requests.Session,
    url: str,
    headers: dict[str, str] | None = None,
    timeout: int = 20,
    retries: int = 2,
) -> dict[str, Any] | None:
    for attempt in range(retries + 1):
        try:
            resp = session.get(url, headers=headers, timeout=timeout)
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            return None
        except Exception:
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            return None
    return None


# ─────────────────────────────────────────────────────────────────────────────
# Previous snapshot loader (prevents data loss when Google Scholar rate-limits)
# ─────────────────────────────────────────────────────────────────────────────


def load_previous_snapshot(scholar_id: str, session: requests.Session) -> dict[str, Any] | None:
    local_path = os.path.join(RESULTS_DIR, f"{scholar_id}.json")
    if os.path.isfile(local_path):
        try:
            with open(local_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            print(f"  [Cache] Loaded local snapshot from results/{scholar_id}.json")
            return data
        except Exception as exc:
            print(f"  [Cache] Failed reading local snapshot: {exc}")

    repo = os.environ.get("GITHUB_REPOSITORY", "xrb936/google-scholar-stats")
    raw_url = f"https://raw.githubusercontent.com/{repo}/google-scholar-stats/{scholar_id}.json"
    data = safe_get_json(session, raw_url, timeout=12, retries=1)
    if data and isinstance(data, dict) and data.get("scholar_id") == scholar_id:
        print(f"  [Cache] Loaded remote snapshot from {repo}@google-scholar-stats")
        return data
    return None


# ─────────────────────────────────────────────────────────────────────────────
# Source 1: OpenAlex (primary structured source for international/DOI papers)
# ─────────────────────────────────────────────────────────────────────────────


def parse_openalex_work(
    w: dict[str, Any],
    scholar_cfg: dict[str, Any],
) -> dict[str, Any] | None:
    oa_type = (w.get("type") or "").lower()
    exclude_types = set(t.lower() for t in scholar_cfg.get("exclude_types", DEFAULT_EXCLUDE_TYPES))
    if oa_type in exclude_types:
        return None

    title = clean_text(w.get("title") or w.get("display_name") or "")
    if not title:
        return None
    if any(title.lower().startswith(p) for p in ERRATUM_PREFIXES):
        return None

    year = w.get("publication_year")
    try:
        year = int(year) if year else None
    except (TypeError, ValueError):
        year = None

    doi = normalize_doi(w.get("doi"))
    primary_loc = w.get("primary_location") or {}
    source = primary_loc.get("source") or {}
    venue_raw = source.get("display_name") or ""
    venue = clean_venue(venue_raw)
    venue_short = shorten_venue(venue, year)

    biblio = w.get("biblio") or {}
    vol = clean_text(biblio.get("volume"))
    issue = clean_text(biblio.get("issue"))
    if vol and issue:
        volume = f"{vol}({issue})"
    elif vol:
        volume = vol
    elif issue:
        volume = f"({issue})"
    else:
        volume = ""

    fp = clean_pages(biblio.get("first_page"))
    lp = clean_pages(biblio.get("last_page"))
    if fp and lp and fp != lp:
        pages = f"{fp}–{lp}"
    elif fp:
        pages = fp
    else:
        pages = ""

    aliases = scholar_cfg.get("author_aliases", [])
    orcid = (scholar_cfg.get("orcid") or "").strip().lower()
    oa_id_set = {x.upper() for x in scholar_cfg.get("openalex_ids", [])}

    authorships = w.get("authorships") or []
    author_names: list[str] = []
    first_author = False
    corresponding_author = False
    scholar_found_in_authors = False

    for idx, a in enumerate(authorships):
        au = a.get("author") or {}
        raw_name = clean_text(a.get("raw_author_name") or au.get("display_name") or "")
        if not raw_name:
            continue
        is_corr = bool(a.get("is_corresponding"))
        au_orcid = (au.get("orcid") or "").lower()
        au_oa_id = (au.get("id") or "").split("/")[-1].upper()

        is_self = (
            (orcid and orcid in au_orcid)
            or (au_oa_id and au_oa_id in oa_id_set)
            or is_author_match(raw_name, aliases)
            or is_author_match(au.get("display_name") or "", aliases)
        )
        if is_self:
            scholar_found_in_authors = True
            if idx == 0 or a.get("author_position") == "first":
                first_author = True
            if is_corr:
                corresponding_author = True

        author_names.append(f"{raw_name}*" if is_corr else raw_name)

    if not scholar_found_in_authors and authorships:
        return None

    lang = "zh" if has_cjk(title) else "en"
    authors_str = (
        ", ".join(author_names) if lang == "zh" else format_english_authors(author_names)
    )

    pub_type, status = infer_pub_type(oa_type, venue, title)

    # Extract up to 4 clean keywords
    tags: list[str] = []
    for kw in (w.get("keywords") or [])[:4]:
        dn = clean_text(kw.get("display_name") or "").lower()
        if dn and dn not in tags and len(dn) <= 40:
            tags.append(dn)

    url = f"https://doi.org/{doi}" if doi else clean_text(primary_loc.get("landing_page_url") or "")
    oa_info = w.get("open_access") or {}
    pdf_url = ""
    if oa_info.get("is_oa"):
        candidate_pdf = clean_text(primary_loc.get("pdf_url") or "")
        if candidate_pdf.startswith("http"):
            pdf_url = candidate_pdf

    oa_work_id = (w.get("id") or "").split("/")[-1]
    citations = int(w.get("cited_by_count") or 0)

    return {
        "id": make_paper_id(doi, title, year),
        "scholar_pub_id": "",
        "openalex_id": oa_work_id,
        "doi": doi,
        "title": title,
        "title_zh": title if lang == "zh" else "",
        "authors": authors_str,
        "authors_zh": authors_str if lang == "zh" else "",
        "year": year,
        "venue": venue,
        "venue_zh": venue if lang == "zh" else "",
        "venueShort": venue_short,
        "venueShort_zh": venue_short if lang == "zh" else "",
        "volume": volume,
        "pages": pages,
        "status": status,
        "type": pub_type,
        "firstAuthor": first_author,
        "correspondingAuthor": corresponding_author,
        "citations": citations,
        "url": url,
        "pdf": pdf_url,
        "tags": tags,
        "language": lang,
        "sources": ["openalex"],
    }


def discover_openalex_author_ids(
    session: requests.Session,
    scholar_cfg: dict[str, Any],
) -> set[str]:
    found_ids: set[str] = {aid.upper() for aid in scholar_cfg.get("openalex_ids", []) if aid}
    name = scholar_cfg.get("name", "")
    aliases = scholar_cfg.get("author_aliases", [name])
    inst_kws = [k.lower() for k in scholar_cfg.get("institution_keywords", []) if k]
    orcid = (scholar_cfg.get("orcid") or "").strip().lower()

    if not name:
        return found_ids

    url = f"https://api.openalex.org/authors?search={quote(name)}&per-page=25"
    data = safe_get_json(session, url)
    if not data:
        return found_ids

    for au in data.get("results") or []:
        aid = (au.get("id") or "").split("/")[-1].upper()
        if not aid:
            continue
        au_orcid = (au.get("orcid") or "").lower()
        if orcid and orcid in au_orcid:
            found_ids.add(aid)
            continue

        dn = au.get("display_name") or ""
        if not is_author_match(dn, aliases):
            continue

        aff_names: list[str] = []
        for inst in au.get("last_known_institutions") or []:
            if inst.get("display_name"):
                aff_names.append(inst["display_name"].lower())
        for aff in au.get("affiliations") or []:
            inst = aff.get("institution") or {}
            if inst.get("display_name"):
                aff_names.append(inst["display_name"].lower())

        if inst_kws and any(kw in aff for aff in aff_names for kw in inst_kws):
            found_ids.add(aid)

    return found_ids


def fetch_openalex(
    session: requests.Session,
    scholar_cfg: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any], bool]:
    """Return (papers, metrics, ok)."""
    raw_works: dict[str, dict[str, Any]] = {}
    any_ok = False

    orcid = (scholar_cfg.get("orcid") or "").strip()
    if orcid:
        url = (
            f"https://api.openalex.org/works?"
            f"filter=authorships.author.orcid:{orcid}&per-page=100&sort=publication_year:desc"
        )
        data = safe_get_json(session, url)
        if data is not None:
            any_ok = True
            for w in data.get("results") or []:
                wid = w.get("id")
                if wid:
                    raw_works[wid] = w

    author_ids = discover_openalex_author_ids(session, scholar_cfg)
    if author_ids:
        # Query in one combined pipe filter
        filter_ids = "|".join(sorted(author_ids))
        url = (
            f"https://api.openalex.org/works?"
            f"filter=authorships.author.id:{filter_ids}&per-page=100&sort=publication_year:desc"
        )
        data = safe_get_json(session, url)
        if data is not None:
            any_ok = True
            for w in data.get("results") or []:
                wid = w.get("id")
                if wid:
                    raw_works[wid] = w

    # Ensure discovered IDs are available for self-matching in parse_openalex_work
    enriched_cfg = dict(scholar_cfg)
    enriched_cfg["openalex_ids"] = sorted(author_ids)

    papers: list[dict[str, Any]] = []
    for w in raw_works.values():
        parsed = parse_openalex_work(w, enriched_cfg)
        if parsed:
            papers.append(parsed)

    cites_list = [p["citations"] for p in papers]
    h_idx, i10_idx = compute_h_and_i10(cites_list)
    metrics = {
        "citedby": sum(cites_list),
        "hindex": h_idx,
        "i10index": i10_idx,
        "works_count": len(papers),
        "author_ids": sorted(author_ids),
    }
    print(
        f"  [OpenAlex] ok={any_ok} | author_ids={len(author_ids)} | "
        f"papers={len(papers)} | cited={metrics['citedby']} h={h_idx} i10={i10_idx}"
    )
    return papers, metrics, any_ok


def lookup_openalex_by_doi(
    session: requests.Session,
    doi: str,
    scholar_cfg: dict[str, Any],
) -> dict[str, Any] | None:
    norm_doi = normalize_doi(doi)
    if not norm_doi:
        return None
    url = f"https://api.openalex.org/works/https://doi.org/{quote(norm_doi, safe='/')}"
    w = safe_get_json(session, url)
    if not w or not w.get("id"):
        return None
    return parse_openalex_work(w, scholar_cfg)


def lookup_openalex_by_title(
    session: requests.Session,
    title: str,
    scholar_cfg: dict[str, Any],
) -> dict[str, Any] | None:
    if not title or has_cjk(title) or len(title) < 18:
        return None
    norm_target = normalize_title(title)
    url = f"https://api.openalex.org/works?search={quote(title)}&per-page=3"
    data = safe_get_json(session, url)
    if not data:
        return None
    for w in data.get("results") or []:
        w_title = clean_text(w.get("title") or "")
        if not titles_match(norm_target, normalize_title(w_title)):
            continue
        parsed = parse_openalex_work(w, scholar_cfg)
        if parsed:
            return parsed
    return None


# ─────────────────────────────────────────────────────────────────────────────
# Source 2: Crossref REST API (authoritative DOI bibliographic enrichment)
# ─────────────────────────────────────────────────────────────────────────────


def fetch_crossref_by_doi(
    session: requests.Session,
    doi: str,
) -> dict[str, Any] | None:
    norm_doi = normalize_doi(doi)
    if not norm_doi:
        return None
    url = f"https://api.crossref.org/works/{quote(norm_doi, safe='/')}"
    data = safe_get_json(session, url, timeout=15, retries=1)
    if not data or "message" not in data:
        return None
    return data["message"]


def enrich_with_crossref(
    session: requests.Session,
    paper: dict[str, Any],
    scholar_cfg: dict[str, Any],
) -> None:
    doi = paper.get("doi")
    if not doi:
        return
    needs_venue = not paper.get("venue") or paper.get("venue", "").lower() == "lecture notes in computer science"
    needs_biblio = not paper.get("volume") or not paper.get("pages")
    needs_authors = not paper.get("authors")
    if not (needs_venue or needs_biblio or needs_authors):
        return

    msg = fetch_crossref_by_doi(session, doi)
    if not msg:
        return

    # Venue
    containers = msg.get("container-title") or []
    event_name = clean_text((msg.get("event") or {}).get("name") or "")
    cr_venue = clean_venue(containers[0] if containers else "")
    if needs_venue:
        if event_name and (not cr_venue or cr_venue.lower() == "lecture notes in computer science"):
            paper["venue"] = event_name
            paper["venueShort"] = shorten_venue(event_name, paper.get("year"))
        elif cr_venue and cr_venue.lower() != "lecture notes in computer science":
            paper["venue"] = cr_venue
            paper["venueShort"] = shorten_venue(cr_venue, paper.get("year"))

    # Volume / Issue / Pages
    if not paper.get("volume"):
        vol = clean_text(msg.get("volume"))
        iss = clean_text(msg.get("issue"))
        if vol and iss:
            paper["volume"] = f"{vol}({iss})"
        elif vol:
            paper["volume"] = vol
    if not paper.get("pages"):
        pg = clean_pages(msg.get("page") or msg.get("article-number") or "")
        if pg:
            paper["pages"] = pg

    # Authors fallback if missing
    if needs_authors and msg.get("author"):
        names = []
        for a in msg["author"]:
            given = clean_text(a.get("given"))
            family = clean_text(a.get("family"))
            full = f"{given} {family}".strip() or clean_text(a.get("name"))
            if full:
                names.append(full)
        if names:
            paper["authors"] = format_english_authors(names)
            paper["firstAuthor"] = detect_first_author(
                paper["authors"], scholar_cfg.get("author_aliases", [])
            )

    if "crossref" not in paper["sources"]:
        paper["sources"].append("crossref")


# ─────────────────────────────────────────────────────────────────────────────
# Source 3: ORCID Public API (author-curated works, theses, Chinese papers)
# ─────────────────────────────────────────────────────────────────────────────


def fetch_orcid(
    session: requests.Session,
    scholar_cfg: dict[str, Any],
    existing_dois: set[str],
) -> tuple[list[dict[str, Any]], bool]:
    orcid = (scholar_cfg.get("orcid") or "").strip()
    if not orcid:
        return [], False

    url = f"https://pub.orcid.org/v3.0/{orcid}/works"
    data = safe_get_json(session, url, headers={"Accept": "application/json"})
    if not data:
        print("  [ORCID] Failed to fetch works.")
        return [], False

    papers: list[dict[str, Any]] = []
    aliases = scholar_cfg.get("author_aliases", [])

    for group in data.get("group") or []:
        summaries = group.get("work-summary") or []
        if not summaries:
            continue
        ws = summaries[0]
        title = clean_text(((ws.get("title") or {}).get("title") or {}).get("value") or "")
        if not title:
            continue
        if any(title.lower().startswith(p) for p in ERRATUM_PREFIXES):
            continue

        year_val = ((ws.get("publication-date") or {}).get("year") or {}).get("value")
        try:
            year = int(year_val) if year_val else None
        except (TypeError, ValueError):
            year = None

        venue = clean_venue((ws.get("journal-title") or {}).get("value") or "")
        wtype = (ws.get("type") or "").lower()
        work_url = clean_text((ws.get("url") or {}).get("value") or "")

        doi = ""
        for eid in ((ws.get("external-ids") or {}).get("external-id") or []):
            if (eid.get("external-id-type") or "").lower() == "doi":
                doi = normalize_doi(eid.get("external-id-value"))
                if doi:
                    break

        # If this DOI isn't in OpenAlex results yet, enrich via OpenAlex/Crossref
        if doi and doi not in existing_dois:
            enriched = lookup_openalex_by_doi(session, doi, scholar_cfg)
            if enriched:
                if "orcid" not in enriched["sources"]:
                    enriched["sources"].append("orcid")
                papers.append(enriched)
                continue

        pub_type, status = infer_pub_type(wtype, venue, title)
        lang = "zh" if has_cjk(title) else "en"
        default_author = scholar_cfg.get("name_zh") if (lang == "zh" and scholar_cfg.get("name_zh")) else scholar_cfg.get("name", "")
        paper = {
            "id": make_paper_id(doi, title, year),
            "scholar_pub_id": "",
            "openalex_id": "",
            "doi": doi,
            "title": title,
            "title_zh": title if lang == "zh" else "",
            "authors": default_author if pub_type == "thesis" else "",
            "authors_zh": default_author if (lang == "zh" and pub_type == "thesis") else "",
            "year": year,
            "venue": venue,
            "venue_zh": venue if lang == "zh" else "",
            "venueShort": shorten_venue(venue, year),
            "venueShort_zh": venue if lang == "zh" else "",
            "volume": "",
            "pages": "",
            "status": status,
            "type": pub_type,
            "firstAuthor": pub_type == "thesis" or detect_first_author(default_author, aliases),
            "correspondingAuthor": False,
            "citations": 0,
            "url": f"https://doi.org/{doi}" if doi else work_url,
            "pdf": "",
            "tags": [],
            "language": lang,
            "sources": ["orcid"],
        }
        if doi:
            enrich_with_crossref(session, paper, scholar_cfg)
        papers.append(paper)

    print(f"  [ORCID] ok=True | works={len(papers)}")
    return papers, True


# ─────────────────────────────────────────────────────────────────────────────
# Source 4: Google Scholar public profile HTML (metrics + Chinese/non-DOI papers)
# ─────────────────────────────────────────────────────────────────────────────


def parse_gs_venue_line(venue_raw: str, year: int | None) -> tuple[str, str, str]:
    """Parse Google Scholar venue line into (venue, volume, pages)."""
    s = clean_text(venue_raw)
    if not s:
        return ("", "", "")

    # Strip trailing ", YYYY"
    if year:
        s = re.sub(rf",?\s*{year}\s*$", "", s).strip()
    else:
        s = re.sub(r",?\s*(19|20)\d{2}\s*$", "", s).strip()

    # Clean Chinese thesis citations like "硕士学位论文]. 济南: 山东建筑大学"
    if "学位论文" in s:
        cleaned = re.sub(r"^[\[\s]*", "", s).replace("].", " ·").replace("]", "").strip()
        return (cleaned, "", "")

    # Pattern 1: "Journal Name 19 (23), 16100" or "城市建筑 17 (5), 155-157, 185"
    m = re.match(r"^(.*?)\s+(\d+)\s*\(([^)]+)\)\s*(?:,\s*(.+))?$", s)
    if m:
        venue = clean_venue(m.group(1))
        volume = f"{m.group(2)}({m.group(3).strip()})"
        pages = clean_pages(m.group(4) or "")
        return (venue, volume, pages)

    # Pattern 2: "Journal Name 191, 115401" or "收藏 15"
    m = re.match(r"^(.*?)\s+(\d+)\s*,\s*([A-Za-z0-9\-–,\s]+)$", s)
    if m and not re.search(r"^(19|20)\d{2}$", m.group(2)):
        venue = clean_venue(m.group(1))
        volume = m.group(2)
        pages = clean_pages(m.group(3))
        return (venue, volume, pages)

    # Pattern 3: "中国名城, 55-60" or "Earth Systems and Environment, 1-23"
    m = re.match(r"^(.*?),\s*([0-9]+(?:[-–][0-9]+)?(?:\s*,\s*[0-9]+)?)$", s)
    if m:
        venue = clean_venue(m.group(1))
        pages = clean_pages(m.group(2))
        return (venue, "", pages)

    return (clean_venue(s), "", "")


def fetch_google_scholar(
    gs_session: requests.Session,
    scholar_cfg: dict[str, Any],
) -> dict[str, Any] | None:
    """Fetch public Google Scholar profile without bypassing any anti-bot gate."""
    scholar_id = scholar_cfg["id"]
    aliases = scholar_cfg.get("author_aliases", [])
    cstart = 0
    pagesize = 100

    profile_name = scholar_cfg.get("name", "")
    affiliation = ""
    citedby: int | None = None
    hindex: int | None = None
    i10index: int | None = None
    cites_per_year: dict[str, int] = {}
    rows_out: list[dict[str, Any]] = []

    while True:
        url = (
            f"https://scholar.google.com/citations?"
            f"user={quote(scholar_id)}&hl=en&cstart={cstart}&pagesize={pagesize}"
        )
        try:
            resp = gs_session.get(url, timeout=20)
        except Exception as exc:
            print(f"  [GS] Request error: {exc}")
            return None

        if resp.status_code != 200:
            print(f"  [GS] HTTP {resp.status_code} (rate-limited or blocked); preserving cache.")
            return None

        body = resp.text
        lower_body = body.lower()
        if (
            "not a robot" in lower_body
            or "gs_captcha" in lower_body
            or "sorry/index" in lower_body
            or 'id="gsc_a_b"' not in body
        ):
            print("  [GS] Anti-bot challenge or unexpected page; preserving cache.")
            return None

        soup = BeautifulSoup(body, "html.parser")

        if cstart == 0:
            name_el = soup.select_one("#gsc_prf_in")
            if name_el:
                profile_name = clean_text(name_el.get_text())
            aff_el = soup.select_one(".gsc_prf_il")
            if aff_el:
                affiliation = clean_text(aff_el.get_text())

            stats_cells = [clean_text(td.get_text()) for td in soup.select("td.gsc_rsb_std")]
            if len(stats_cells) >= 5:
                try:
                    citedby = int(stats_cells[0].replace(",", ""))
                    hindex = int(stats_cells[2].replace(",", ""))
                    i10index = int(stats_cells[4].replace(",", ""))
                except ValueError:
                    pass

            years = [clean_text(el.get_text()) for el in soup.select(".gsc_g_t")]
            vals = [clean_text(el.get_text()) for el in soup.select(".gsc_g_al")]
            if len(years) == len(vals):
                for y, v in zip(years, vals):
                    if y.isdigit() and v.replace(",", "").isdigit():
                        cites_per_year[y] = int(v.replace(",", ""))

        tr_list = soup.select("tr.gsc_a_tr")
        if not tr_list:
            break

        for tr in tr_list:
            title_el = tr.select_one("a.gsc_a_at")
            if not title_el:
                continue
            title = clean_text(title_el.get_text())
            if not title:
                continue

            href = title_el.get("href") or ""
            q = parse_qs(urlparse(href).query)
            pub_id = (q.get("citation_for_view") or [""])[0]

            grays = tr.select("div.gs_gray")
            authors_raw = clean_text(grays[0].get_text()) if len(grays) > 0 else ""
            venue_raw = clean_text(grays[1].get_text()) if len(grays) > 1 else ""

            cite_el = tr.select_one("a.gsc_a_ac")
            cite_txt = clean_text(cite_el.get_text()) if cite_el else ""
            num_cites = int(cite_txt.replace(",", "")) if cite_txt.replace(",", "").isdigit() else 0

            year_el = tr.select_one("span.gsc_a_h")
            year_txt = clean_text(year_el.get_text()) if year_el else ""
            year = int(year_txt) if year_txt.isdigit() else None

            lang = "zh" if has_cjk(title) else "en"
            authors_fmt = (
                format_chinese_authors(authors_raw) if lang == "zh" else authors_raw
            )
            venue, volume, pages = parse_gs_venue_line(venue_raw, year)
            pub_type, status = infer_pub_type("", venue, title)

            rows_out.append(
                {
                    "id": make_paper_id("", title, year, pub_id),
                    "scholar_pub_id": pub_id,
                    "openalex_id": "",
                    "doi": "",
                    "title": title,
                    "title_zh": title if lang == "zh" else "",
                    "authors": authors_fmt,
                    "authors_zh": authors_fmt if lang == "zh" else "",
                    "year": year,
                    "venue": venue,
                    "venue_zh": venue if lang == "zh" else "",
                    "venueShort": shorten_venue(venue, year),
                    "venueShort_zh": venue if lang == "zh" else "",
                    "volume": volume,
                    "pages": pages,
                    "status": status,
                    "type": pub_type,
                    "firstAuthor": detect_first_author(authors_fmt, aliases),
                    "correspondingAuthor": False,
                    "citations": num_cites,
                    "url": (
                        f"https://scholar.google.com/citations?view_op=view_citation&hl=en&user={scholar_id}&citation_for_view={pub_id}"
                        if pub_id
                        else ""
                    ),
                    "pdf": "",
                    "tags": [],
                    "language": lang,
                    "sources": ["google_scholar"],
                }
            )

        more_btn = soup.select_one("#gsc_bpf_more")
        if len(tr_list) < pagesize or (more_btn and more_btn.has_attr("disabled")):
            break
        cstart += pagesize
        time.sleep(2)

    print(
        f"  [GS] ok=True | cited={citedby} h={hindex} i10={i10index} | rows={len(rows_out)}"
    )
    return {
        "name": profile_name,
        "affiliation": affiliation,
        "citedby": citedby,
        "hindex": hindex,
        "i10index": i10index,
        "cites_per_year": cites_per_year,
        "papers": rows_out,
        "gs_updated": now_iso(),
    }


# ─────────────────────────────────────────────────────────────────────────────
# Deduplication, bilingual alias linking & multi-source merging
# ─────────────────────────────────────────────────────────────────────────────


SOURCE_PRIORITY = {
    "manual": 5,
    "openalex": 4,
    "crossref": 3,
    "orcid": 2,
    "google_scholar": 1,
    "google_scholar_cached": 0,
}


def source_rank(paper: dict[str, Any]) -> int:
    return max((SOURCE_PRIORITY.get(s, 0) for s in paper.get("sources") or []), default=0)


def canonical_title_key(title: str, alias_map: dict[str, str]) -> str:
    norm = normalize_title(title)
    if norm in alias_map:
        return alias_map[norm]
    return norm


def is_excluded(paper: dict[str, Any], scholar_cfg: dict[str, Any]) -> bool:
    doi = normalize_doi(paper.get("doi"))
    ex_dois = {normalize_doi(d) for d in scholar_cfg.get("exclude_dois", [])}
    if doi and doi in ex_dois:
        return True

    gs_id = paper.get("scholar_pub_id") or ""
    if gs_id and gs_id in set(scholar_cfg.get("exclude_gs_ids", [])):
        return True

    norm_t = normalize_title(paper.get("title"))
    ex_titles = {normalize_title(t) for t in scholar_cfg.get("exclude_titles", [])}
    if norm_t and norm_t in ex_titles:
        return True

    if any((paper.get("title") or "").lower().startswith(p) for p in ERRATUM_PREFIXES):
        return True
    return False


def merge_two_papers(base: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    """Merge two records representing the same publication."""
    base_lang = base.get("language", "en")
    inc_lang = incoming.get("language", "en")

    # Bilingual merge (e.g., Chinese + English entries linked by title_aliases)
    if base_lang != inc_lang:
        en_p, zh_p = (base, incoming) if base_lang == "en" else (incoming, base)
        merged = dict(en_p)
        merged["title_zh"] = zh_p.get("title_zh") or zh_p.get("title") or merged.get("title_zh", "")
        merged["authors_zh"] = zh_p.get("authors_zh") or zh_p.get("authors") or merged.get("authors_zh", "")
        merged["venue_zh"] = zh_p.get("venue_zh") or zh_p.get("venue") or merged.get("venue_zh", "")
        merged["venueShort_zh"] = (
            zh_p.get("venueShort_zh") or zh_p.get("venueShort") or zh_p.get("venue") or merged.get("venueShort_zh", "")
        )
        merged["citations"] = max(int(en_p.get("citations") or 0), int(zh_p.get("citations") or 0))
        merged["scholar_pub_id"] = en_p.get("scholar_pub_id") or zh_p.get("scholar_pub_id") or ""
        merged["openalex_id"] = en_p.get("openalex_id") or zh_p.get("openalex_id") or ""
        merged["doi"] = en_p.get("doi") or zh_p.get("doi") or ""
        merged["volume"] = en_p.get("volume") or zh_p.get("volume") or ""
        merged["pages"] = en_p.get("pages") or zh_p.get("pages") or ""
        merged["year"] = en_p.get("year") or zh_p.get("year")
        merged["firstAuthor"] = bool(en_p.get("firstAuthor") or zh_p.get("firstAuthor"))
        merged["correspondingAuthor"] = bool(en_p.get("correspondingAuthor") or zh_p.get("correspondingAuthor"))
        merged["sources"] = sorted(set((en_p.get("sources") or []) + (zh_p.get("sources") or [])))
        if merged["doi"]:
            merged["id"] = make_paper_id(merged["doi"], merged["title"], merged["year"])
            merged["url"] = f"https://doi.org/{merged['doi']}"
        return merged

    # Same-language merge: higher-priority structured source wins core fields
    primary, secondary = (
        (base, incoming) if source_rank(base) >= source_rank(incoming) else (incoming, base)
    )
    merged = dict(primary)

    # Fill missing fields from secondary
    for field in (
        "doi",
        "openalex_id",
        "scholar_pub_id",
        "title",
        "title_zh",
        "authors",
        "authors_zh",
        "venue",
        "venue_zh",
        "venueShort",
        "venueShort_zh",
        "volume",
        "pages",
        "pdf",
        "url",
    ):
        if not merged.get(field) and secondary.get(field):
            merged[field] = secondary[field]

    # Prefer specific conference name over generic "Lecture Notes in Computer Science"
    if (
        (merged.get("venue") or "").lower() == "lecture notes in computer science"
        and secondary.get("venue")
        and secondary["venue"].lower() != "lecture notes in computer science"
    ):
        merged["venue"] = secondary["venue"]
        merged["venueShort"] = shorten_venue(secondary["venue"], merged.get("year") or secondary.get("year"))

    # Prefer untruncated authors (Google Scholar list view truncates with "...")
    if "..." in (merged.get("authors") or "") and secondary.get("authors") and "..." not in secondary["authors"]:
        merged["authors"] = secondary["authors"]

    # Prefer DOI URL over Google Scholar view_citation URL
    if merged.get("doi"):
        merged["url"] = f"https://doi.org/{merged['doi']}"
        merged["id"] = make_paper_id(merged["doi"], merged["title"], merged.get("year"))

    # Prefer more specific type (conference/thesis/report over generic journal)
    if merged.get("type") == "journal" and secondary.get("type") in {"conference", "thesis", "report"}:
        merged["type"] = secondary["type"]
        if secondary["type"] in {"thesis", "report"}:
            merged["status"] = "other"

    if not merged.get("year") and secondary.get("year"):
        merged["year"] = secondary["year"]

    merged["citations"] = max(int(primary.get("citations") or 0), int(secondary.get("citations") or 0))
    merged["firstAuthor"] = bool(primary.get("firstAuthor") or secondary.get("firstAuthor"))
    merged["correspondingAuthor"] = bool(
        primary.get("correspondingAuthor") or secondary.get("correspondingAuthor")
    )
    merged["tags"] = merged.get("tags") or secondary.get("tags") or []
    merged["sources"] = sorted(set((primary.get("sources") or []) + (secondary.get("sources") or [])))
    return merged


def merge_paper_lists(
    lists_in_order: list[list[dict[str, Any]]],
    scholar_cfg: dict[str, Any],
) -> list[dict[str, Any]]:
    raw_aliases = scholar_cfg.get("title_aliases") or {}
    alias_map: dict[str, str] = {}
    for k, v in raw_aliases.items():
        nk, nv = normalize_title(k), normalize_title(v)
        if nk and nv:
            alias_map[nk] = nv

    merged_list: list[dict[str, Any]] = []

    for paper_list in lists_in_order:
        for raw_p in paper_list:
            p = dict(raw_p)
            if is_excluded(p, scholar_cfg):
                continue

            p_doi = normalize_doi(p.get("doi"))
            p_key = canonical_title_key(p.get("title") or "", alias_map)
            p_key_zh = canonical_title_key(p.get("title_zh") or "", alias_map)
            p_gs_id = p.get("scholar_pub_id") or ""

            match_idx: int | None = None
            for idx, existing in enumerate(merged_list):
                e_doi = normalize_doi(existing.get("doi"))
                if p_doi and e_doi and p_doi == e_doi:
                    match_idx = idx
                    break
                if p_gs_id and existing.get("scholar_pub_id") and p_gs_id == existing["scholar_pub_id"]:
                    match_idx = idx
                    break
                e_key = canonical_title_key(existing.get("title") or "", alias_map)
                e_key_zh = canonical_title_key(existing.get("title_zh") or "", alias_map)
                if (
                    titles_match(p_key, e_key)
                    or (p_key_zh and titles_match(p_key_zh, e_key))
                    or (e_key_zh and titles_match(p_key, e_key_zh))
                    or (p_key_zh and e_key_zh and titles_match(p_key_zh, e_key_zh))
                ):
                    match_idx = idx
                    break

            if match_idx is not None:
                merged_list[match_idx] = merge_two_papers(merged_list[match_idx], p)
            else:
                merged_list.append(p)

    # Sort newest first, then most cited, then alphabetical
    merged_list.sort(
        key=lambda x: (
            -(int(x["year"]) if x.get("year") else 0),
            -int(x.get("citations") or 0),
            (x.get("title") or "").lower(),
        )
    )
    return merged_list


def extract_cached_gs_papers(prev: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not prev:
        return []
    cached: list[dict[str, Any]] = []
    if isinstance(prev.get("papers"), list):
        for p in prev["papers"]:
            srcs = p.get("sources") or []
            if "google_scholar" in srcs or "google_scholar_cached" in srcs:
                cp = dict(p)
                cp["sources"] = [
                    "google_scholar_cached" if s == "google_scholar" else s for s in srcs
                ]
                cached.append(cp)
        return cached

    # Backwards-compat with v1 snapshot (which only had `publications` dict)
    pubs = prev.get("publications")
    if isinstance(pubs, dict):
        for pub_id, item in pubs.items():
            title = clean_text(item.get("title") or "")
            if not title:
                continue
            yr_str = str(item.get("pub_year") or "").strip()
            yr = int(yr_str) if yr_str.isdigit() else None
            lang = "zh" if has_cjk(title) else "en"
            cached.append(
                {
                    "id": make_paper_id("", title, yr, pub_id),
                    "scholar_pub_id": pub_id,
                    "openalex_id": "",
                    "doi": "",
                    "title": title,
                    "title_zh": title if lang == "zh" else "",
                    "authors": "",
                    "authors_zh": "",
                    "year": yr,
                    "venue": "",
                    "venue_zh": "",
                    "venueShort": "",
                    "venueShort_zh": "",
                    "volume": "",
                    "pages": "",
                    "status": "published",
                    "type": "journal",
                    "firstAuthor": False,
                    "correspondingAuthor": False,
                    "citations": int(item.get("num_citations") or 0),
                    "url": "",
                    "pdf": "",
                    "tags": [],
                    "language": lang,
                    "sources": ["google_scholar_cached"],
                }
            )
    return cached


def normalize_manual_papers(scholar_cfg: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    aliases = scholar_cfg.get("author_aliases", [])
    for mp in scholar_cfg.get("manual_papers") or []:
        title = clean_text(mp.get("title") or "")
        if not title:
            continue
        doi = normalize_doi(mp.get("doi"))
        year = int(mp["year"]) if mp.get("year") else None
        lang = mp.get("language") or ("zh" if has_cjk(title) else "en")
        venue = clean_venue(mp.get("venue") or "")
        authors = clean_text(mp.get("authors") or "")
        out.append(
            {
                "id": mp.get("id") or make_paper_id(doi, title, year),
                "scholar_pub_id": mp.get("scholar_pub_id", ""),
                "openalex_id": mp.get("openalex_id", ""),
                "doi": doi,
                "title": title,
                "title_zh": clean_text(mp.get("title_zh") or (title if lang == "zh" else "")),
                "authors": authors,
                "authors_zh": clean_text(mp.get("authors_zh") or (authors if lang == "zh" else "")),
                "year": year,
                "venue": venue,
                "venue_zh": clean_text(mp.get("venue_zh") or (venue if lang == "zh" else "")),
                "venueShort": clean_text(mp.get("venueShort") or shorten_venue(venue, year)),
                "venueShort_zh": clean_text(mp.get("venueShort_zh") or mp.get("venue_zh") or (venue if lang == "zh" else "")),
                "volume": clean_text(mp.get("volume") or ""),
                "pages": clean_text(mp.get("pages") or ""),
                "status": mp.get("status", "published"),
                "type": mp.get("type", "journal"),
                "firstAuthor": bool(
                    mp["firstAuthor"]
                    if "firstAuthor" in mp
                    else detect_first_author(authors, aliases)
                ),
                "correspondingAuthor": bool(mp.get("correspondingAuthor", False)),
                "citations": int(mp.get("citations") or 0),
                "url": clean_text(mp.get("url") or (f"https://doi.org/{doi}" if doi else "")),
                "pdf": clean_text(mp.get("pdf") or ""),
                "tags": mp.get("tags") or [],
                "language": lang,
                "sources": ["manual"],
            }
        )
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Scholar pipeline orchestrator
# ─────────────────────────────────────────────────────────────────────────────


def process_scholar(
    scholar_cfg: dict[str, Any],
    api_session: requests.Session,
    gs_session: requests.Session,
) -> dict[str, Any] | None:
    scholar_id = scholar_cfg["id"]
    name = scholar_cfg.get("name", scholar_id)
    print(f"\n[{name} ({scholar_id})] Starting multi-source sync...")

    prev = load_previous_snapshot(scholar_id, api_session)

    # 1. OpenAlex (primary structured source)
    oa_papers, oa_metrics, oa_ok = fetch_openalex(api_session, scholar_cfg)
    existing_dois = {p["doi"] for p in oa_papers if p.get("doi")}

    # 2. ORCID
    orcid_papers, orcid_ok = fetch_orcid(api_session, scholar_cfg, existing_dois)

    # 3. Google Scholar (best-effort; preserves cache if rate-limited)
    gs_data = fetch_google_scholar(gs_session, scholar_cfg)
    gs_status = "ok"
    if gs_data is not None:
        gs_papers = gs_data["papers"]
    else:
        gs_papers = extract_cached_gs_papers(prev)
        gs_status = "cached" if (prev and prev.get("citedby") is not None) else "failed"

    if not oa_ok and not orcid_ok and gs_data is None:
        if prev:
            print(f"  WARNING: All live sources failed for {scholar_id}; keeping previous snapshot.")
            return prev
        print(f"  ERROR: All sources failed for {scholar_id} and no cached snapshot exists.")
        return None

    # Enrich unmatched non-CJK Google Scholar journal/conference rows via OpenAlex title search
    oa_norm_titles = [normalize_title(p["title"]) for p in oa_papers]
    enriched_gs_papers: list[dict[str, Any]] = []
    for gp in gs_papers:
        if is_excluded(gp, scholar_cfg):
            continue
        gp_norm = normalize_title(gp["title"])
        already_in_oa = any(titles_match(gp_norm, t) for t in oa_norm_titles)
        if (
            not already_in_oa
            and not gp.get("doi")
            and gp.get("language") == "en"
            and gp.get("type") in {"journal", "conference"}
            and oa_ok
        ):
            found = lookup_openalex_by_title(api_session, gp["title"], scholar_cfg)
            if found:
                enriched_gs_papers.append(merge_two_papers(found, gp))
                continue
        enriched_gs_papers.append(gp)

    # 4. Manual papers (optional overrides/additions in config.json)
    manual_papers = normalize_manual_papers(scholar_cfg)

    # 5. Merge & deduplicate across all sources
    merged_papers = merge_paper_lists(
        [manual_papers, oa_papers, orcid_papers, enriched_gs_papers],
        scholar_cfg,
    )

    # 6. Crossref bibliographic enrichment for DOI papers missing venue/volume/pages
    for p in merged_papers:
        if p.get("doi"):
            enrich_with_crossref(api_session, p, scholar_cfg)

    # 7. Select top-level metrics (Google Scholar live > Google Scholar cached > OpenAlex)
    if gs_data is not None and gs_data.get("citedby") is not None:
        citedby = gs_data["citedby"]
        hindex = gs_data["hindex"]
        i10index = gs_data["i10index"]
        cites_per_year = gs_data["cites_per_year"]
        affiliation = gs_data["affiliation"] or (prev.get("affiliation", "") if prev else "")
        metrics_source = "google_scholar"
        gs_updated = gs_data["gs_updated"]
    elif prev and prev.get("citedby") is not None and (prev.get("metrics_source", "google_scholar").startswith("google_scholar")):
        citedby = max(int(prev.get("citedby") or 0), oa_metrics["citedby"])
        hindex = max(int(prev.get("hindex") or 0), oa_metrics["hindex"])
        i10index = max(int(prev.get("i10index") or 0), oa_metrics["i10index"])
        cites_per_year = prev.get("cites_per_year", {})
        affiliation = prev.get("affiliation", "")
        metrics_source = "google_scholar_cached"
        gs_updated = prev.get("gs_updated") or prev.get("updated") or ""
    else:
        citedby = oa_metrics["citedby"]
        hindex = oa_metrics["hindex"]
        i10index = oa_metrics["i10index"]
        cites_per_year = {}
        affiliation = prev.get("affiliation", "") if prev else ""
        metrics_source = "openalex"
        gs_updated = ""

    # 8. Build backward-compatible legacy `publications` dict keyed by `scholar_pub_id`
    legacy_pubs: dict[str, dict[str, Any]] = {}
    for p in merged_papers:
        pub_id = p.get("scholar_pub_id") or p["id"]
        legacy_pubs[pub_id] = {
            "title": p["title"],
            "num_citations": p["citations"],
            "pub_year": str(p["year"]) if p.get("year") else "",
        }

    result = {
        "schema_version": 2,
        "scholar_id": scholar_id,
        "orcid": scholar_cfg.get("orcid", ""),
        "name": (gs_data.get("name") if gs_data else "") or name,
        "affiliation": affiliation,
        "citedby": citedby,
        "hindex": hindex,
        "i10index": i10index,
        "cites_per_year": cites_per_year,
        "metrics_source": metrics_source,
        "openalex_metrics": oa_metrics,
        "sources_status": {
            "openalex": "ok" if oa_ok else "failed",
            "orcid": "ok" if orcid_ok else "failed",
            "google_scholar": gs_status,
        },
        "papers": merged_papers,
        "publications": legacy_pubs,
        "gs_updated": gs_updated,
        "updated": now_iso(),
    }

    zh_count = sum(1 for p in merged_papers if p.get("language") == "zh" or p.get("title_zh"))
    print(
        f"  [Merged] Total papers={len(merged_papers)} (with Chinese={zh_count}) | "
        f"Citations={citedby} ({metrics_source}), h={hindex}, i10={i10index}"
    )
    return result


def load_config() -> dict[str, Any]:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def main() -> int:
    config = load_config()
    scholars = config.get("scholars", [])
    if not scholars:
        print("No scholars configured in config.json")
        return 1

    mailto = config.get("mailto", "academic-bot@example.com")
    api_session = build_session(mailto)
    gs_session = build_gs_session()

    os.makedirs(RESULTS_DIR, exist_ok=True)
    failures = 0

    for i, entry in enumerate(scholars):
        if i > 0:
            delay = int(os.environ.get("SCHOLAR_DELAY_SECONDS", "10"))
            if delay > 0:
                print(f"\nWaiting {delay}s before next scholar...")
                time.sleep(delay)

        scholar_id = entry["id"]
        try:
            data = process_scholar(entry, api_session, gs_session)
            if data is None:
                failures += 1
                continue

            out_path = os.path.join(RESULTS_DIR, f"{scholar_id}.json")
            with open(out_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
                f.write("\n")
            print(f"  Saved to results/{scholar_id}.json")
        except Exception as exc:
            print(f"  ERROR processing {scholar_id}: {exc}")
            failures += 1

    print("\nDone.")
    return 1 if failures == len(scholars) else 0


if __name__ == "__main__":
    sys.exit(main())
