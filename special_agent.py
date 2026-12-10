import argparse
import io
import json
import os
import re
import time
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Literal

import feedparser
from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

try:
    from pypdf import PdfReader
except ImportError:
    PdfReader = None

load_dotenv()

FALLBACK_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.6-flash",
    "gemini-3.8-flash",
    "gemini-3.1-flash-lite",
]
EXHAUSTED_MODELS: set[str] = set()

FEEDS = {
    "PIB_HQ": "https://pib.gov.in/RssMain.aspx?ModId=6&Lang=1&Regid=3",
    "RBI_Press": "https://rbi.org.in/pressreleases_rss.xml",
    "RBI_Notif": "https://rbi.org.in/notifications_rss.xml",
    "Hindu_National": "https://www.thehindu.com/news/national/feeder/default.rss",
    "Hindu_Business": "https://www.thehindu.com/business/feeder/default.rss",
    "Hindu_Economy": "https://www.thehindu.com/business/Economy/feeder/default.rss",
    "Hindu_SciTech": "https://www.thehindu.com/sci-tech/feeder/default.rss",
}

MODE_CONFIG = {
    "budget": {
        "default_title": "Union Budget Special Edition",
        "keywords": [
            "union budget", "budget", "finance bill", "appropriation bill",
            "fiscal deficit", "capital expenditure", "capex", "nirmala sitharaman",
            "demands for grants", "tax slab", "customs duty",
        ],
        "preferred_cluster": "Union Budget & Fiscal Policy",
        "priority_domain": "Budget/Survey",
    },
    "survey": {
        "default_title": "Economic Survey Special Edition",
        "keywords": [
            "economic survey", "chief economic adviser", "cea", "macroeconomic",
            "gdp growth", "gross value added", "gva", "economic outlook",
            "inflation trajectory", "capital formation",
        ],
        "preferred_cluster": "Economic Survey Macroeconomic Themes",
        "priority_domain": "Budget/Survey",
    },
    "rbi_mpc": {
        "default_title": "RBI Monetary Policy Special Edition",
        "keywords": [
            "monetary policy", "mpc", "repo rate", "policy repo", "sdf",
            "msf", "stance", "inflation projection", "rbi governor", "liquidity",
        ],
        "preferred_cluster": "Monetary Policy, RBI & Banking",
        "priority_domain": "RBI",
    },
    "custom_urls": {
        "default_title": "UPSC Special Deep-Dive Edition",
        "keywords": [],
        "preferred_cluster": "",
        "priority_domain": "General",
    },
}

DEFAULT_CLUSTERS = [
    "Union Budget & Fiscal Policy",
    "Economic Survey Macroeconomic Themes",
    "Monetary Policy, RBI & Banking",
    "Agriculture, MSP & Food Security",
    "Artificial Intelligence & Tech Governance",
    "Space Tech & ISRO Missions",
    "Defence Indigenization & DRDO",
    "Constitutional Bodies & Federalism",
    "Judiciary & Fundamental Rights",
    "India Foreign Policy & Neighbourhood",
    "Climate Change, Energy & Biodiversity",
    "Infrastructure, Logistics & Urbanization",
    "Social Justice, Health & Education",
]

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml,application/pdf;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


# --- Pydantic Schemas ---

class DiscoveredTopic(BaseModel):
    title: str
    priority_domain: Literal["PIB", "RBI", "ISRO", "DRDO", "AGRI", "AI", "Budget/Survey", "General"]
    cluster: str = Field(description="Reuse an existing cluster name whenever possible.")
    why_upsc_relevant: str
    source_urls: list[str]


class SpecialTopicList(BaseModel):
    topics: list[DiscoveredTopic] = Field(min_length=2, max_length=10)


class MainsOutline(BaseModel):
    intro: str
    body_dimensions: list[str]
    way_forward: str


class MainsQuestionDraft(BaseModel):
    paper: Literal["GS1", "GS2", "GS3", "GS4"]
    word_limit: Literal[150, 250]
    directive: str
    angle: str
    question: str
    outline: MainsOutline


class TopicPackage(BaseModel):
    topic_title: str
    gs_papers: list[Literal["GS1", "GS2", "GS3", "GS4"]]
    keywords: list[str]
    reading_notes_markdown: str = Field(
        description=(
            "Structured Markdown notes using ### subheadings: Overview & Context, "
            "Key Figures / Provisions / Schemes, and Static Syllabus & Significance. "
            "Do NOT include a Sources heading (appended automatically)."
        )
    )
    mains_depth_rationale: str = Field(
        description="Explain whether this merits 0 (Prelims-only), 1, or 2 distinct Mains questions."
    )
    mains_questions: list[MainsQuestionDraft] = Field(min_length=0, max_length=2)
    prelims_pointers: list[str] = Field(max_length=5)


class RankedMains(BaseModel):
    question_id: str
    rank: int = Field(ge=1)
    priority_tier: Literal["Must Write (Top 2)", "Good Practice", "Read Outline Only"]
    ranking_reason: str


class PrelimsMCQ(BaseModel):
    source_topic_id: str
    subject: Literal[
        "Polity", "Economy", "Environment", "SciTech",
        "Agriculture", "IR", "History", "Geography", "Art & Culture"
    ]
    question_type: Literal["Multi-Statement", "Pair-Matching", "Assertion-Reason", "Application"]
    question: str
    options: list[str] = Field(min_length=4, max_length=4)
    answer_index: int = Field(ge=0, le=3)
    explanation: str


class ChiefExaminerOutput(BaseModel):
    mains_rankings: list[RankedMains]
    prelims_mcqs: list[PrelimsMCQ] = Field(min_length=3, max_length=5)
    rapid_fire_bullets: list[str] = Field(min_length=6, max_length=14)


# --- HTML / PDF Text Extraction ---

class _TextExtractor(HTMLParser):
    SKIP_TAGS = {"script", "style", "noscript", "svg", "nav", "footer", "header"}

    def __init__(self):
        super().__init__()
        self._skip_depth = 0
        self._chunks: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() in self.SKIP_TAGS:
            self._skip_depth += 1

    def handle_endtag(self, tag):
        if tag.lower() in self.SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif tag.lower() in {"p", "div", "li", "tr", "h1", "h2", "h3", "h4", "br"}:
            self._chunks.append("\n")

    def handle_data(self, data):
        if self._skip_depth == 0:
            self._chunks.append(data)

    def get_text(self) -> str:
        raw = " ".join(self._chunks)
        raw = re.sub(r"[ \t]+", " ", raw)
        raw = re.sub(r"\n\s*\n+", "\n", raw)
        return raw.strip()


def extract_pdf_text(raw_bytes: bytes, max_pages: int = 40) -> str:
    if PdfReader is None:
        raise RuntimeError("pypdf is not installed. Run: pip install pypdf")
    reader = PdfReader(io.BytesIO(raw_bytes))
    pages = []
    for page in reader.pages[:max_pages]:
        txt = page.extract_text() or ""
        if txt.strip():
            pages.append(txt.strip())
    return "\n".join(pages)


def extract_html_text(raw_bytes: bytes, encoding: str = "utf-8") -> str:
    parser = _TextExtractor()
    parser.feed(raw_bytes.decode(encoding, errors="replace"))
    return parser.get_text()


def fetch_url_content(url: str, max_chars: int = 14000, timeout: int = 20) -> dict | None:
    req = urllib.request.Request(url, headers=BROWSER_HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            content_type = (resp.headers.get("Content-Type") or "").lower()
            raw = resp.read()
    except Exception as e:
        print(f"  [WARN] Could not fetch {url}: {e}", flush=True)
        return None

    is_pdf = "application/pdf" in content_type or url.lower().split("?")[0].endswith(".pdf")
    try:
        if is_pdf:
            text = extract_pdf_text(raw)
        else:
            text = extract_html_text(raw)
    except Exception as e:
        print(f"  [WARN] Could not parse {url}: {e}", flush=True)
        return None

    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        print(f"  [WARN] Empty text extracted from {url} (content-type: {content_type})", flush=True)
        return None
    if len(text) < 200:
        print(f"  [WARN] Very short text ({len(text)} chars) from {url}; page may require JavaScript.", flush=True)
    return {"source": url, "text": text[:max_chars]}


def read_local_file(path: Path, max_chars: int = 18000) -> dict | None:
    if not path.exists():
        print(f"  [WARN] Local file not found: {path}", flush=True)
        return None
    if path.suffix.lower() == ".pdf":
        text = extract_pdf_text(path.read_bytes())
    else:
        text = path.read_text(encoding="utf-8", errors="replace")
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return None
    return {"source": path.name, "text": text[:max_chars]}


def discover_mode_urls(mode: str, max_urls: int = 6) -> list[str]:
    keywords = MODE_CONFIG[mode]["keywords"]
    if not keywords:
        return []

    scored_urls: list[tuple[int, str]] = []
    seen: set[str] = set()

    for name, feed_url in FEEDS.items():
        req = urllib.request.Request(feed_url, headers=BROWSER_HEADERS)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                feed = feedparser.parse(resp.read())
        except Exception as e:
            print(f"  [WARN] Feed {name} unreachable: {e}", flush=True)
            continue

        for entry in feed.entries[:50]:
            title = (entry.get("title") or "").strip()
            summary = (entry.get("summary") or "").strip()
            link = (entry.get("link") or "").strip()
            if not link or link in seen:
                continue

            haystack = f"{title} {summary}".lower()
            score = sum(1 for kw in keywords if kw in haystack)
            if score > 0:
                seen.add(link)
                scored_urls.append((score, link))

    scored_urls.sort(key=lambda x: x[0], reverse=True)
    return [url for _, url in scored_urls[:max_urls]]


# --- Helpers ---

def load_clusters(path: Path) -> list[str]:
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8")).get("clusters", DEFAULT_CLUSTERS)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"clusters": DEFAULT_CLUSTERS}, indent=2), encoding="utf-8")
    return list(DEFAULT_CLUSTERS)


def ask_structured(client: genai.Client, prompt: str, schema_cls: type[BaseModel]):
    last_err = None
    for round_num in range(1, 4):
        available = [m for m in FALLBACK_MODELS if m not in EXHAUSTED_MODELS]
        if not available:
            raise RuntimeError("All fallback models have hit their daily Free Tier quota.")

        for model_name in available:
            try:
                res = client.interactions.create(
                    model=model_name,
                    input=prompt,
                    generation_config={"thinking_level": "low"},
                    response_format={
                        "type": "text",
                        "mime_type": "application/json",
                        "schema": schema_cls.model_json_schema(),
                    },
                    timeout=75,
                )
                raw = getattr(res, "output_text", None) or res.outputs[-1].text
                return schema_cls.model_validate_json(raw), model_name
            except Exception as e:
                err_str = str(e)
                print(f"  [WARN] round {round_num} | {model_name} failed: {err_str[:160]}", flush=True)
                if "429" in err_str and "per day" in err_str.lower():
                    EXHAUSTED_MODELS.add(model_name)
                last_err = e

        if round_num < 3:
            wait = 10 * round_num
            print(f"  [INFO] All models busy; waiting {wait}s before retry round {round_num + 1}...", flush=True)
            time.sleep(wait)

    if last_err is not None:
        raise last_err
    raise RuntimeError("Request failed across all fallback models.")


def resolve_edition_id(mode: str, custom_id: str, today: datetime) -> str:
    if custom_id.strip():
        cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", custom_id.strip()).strip("-")
        return cleaned.upper()
    if mode == "budget":
        return f"{today.year}-BUDGET"
    if mode == "survey":
        return f"{today.year}-SURVEY"
    if mode == "rbi_mpc":
        return f"{today.year}-MPC-{today.strftime('%b').upper()}"
    return f"{today.year}-SPECIAL-{today.strftime('%m%d')}"


def parse_list_arg(raw_value: str) -> list[str]:
    if not raw_value:
        return []
    parts = re.split(r"[\s,]+", raw_value.strip())
    return [p.strip() for p in parts if p.strip()]


# --- Main Pipeline ---

def run(
    mode: str,
    edition_id: str = "",
    edition_title: str = "",
    urls_raw: str = "",
    files_raw: str = "",
    quick_test: bool = False,
    force: bool = False,
):
    today = datetime.now(timezone.utc)
    today_str = today.strftime("%B %d, %Y")
    resolved_id = resolve_edition_id(mode, edition_id, today)
    resolved_title = edition_title.strip() or MODE_CONFIG[mode]["default_title"]

    data_dir = Path("docs/data")
    special_dir = data_dir / "special"
    special_dir.mkdir(parents=True, exist_ok=True)

    target_json = special_dir / f"{resolved_id}.json"
    if target_json.exists() and not force:
        print(f"Special Edition {resolved_id} already exists at {target_json}. Pass --force to overwrite.", flush=True)
        return

    clusters_path = data_dir / "clusters.json"
    clusters = load_clusters(clusters_path)

    # Gather source documents
    print(f"[1/4] Gathering sources for {resolved_id} (mode={mode})...", flush=True)
    docs: list[dict] = []

    for fpath in parse_list_arg(files_raw):
        item = read_local_file(Path(fpath))
        if item:
            docs.append(item)
            print(f"      - Local file: {item['source']} ({len(item['text'])} chars)", flush=True)

    url_list = parse_list_arg(urls_raw)
    print(f"      Parsed {len(url_list)} explicit URL(s) from input.", flush=True)

    if not url_list and mode == "custom_urls" and not docs:
        raise SystemExit(
            "No URLs or local files were provided for mode='custom_urls'. "
            "Paste one or more http(s) URLs into the workflow 'urls' field (or pass --urls / --files), "
            "or choose 'budget', 'survey', or 'rbi_mpc' to auto-scan RSS feeds."
        )

    if not url_list and mode != "custom_urls":
        print(f"      No explicit URLs provided; scanning RSS feeds for '{mode}' releases...", flush=True)
        url_list = discover_mode_urls(mode)
        print(f"      Auto-discovered {len(url_list)} matching RSS URL(s).", flush=True)

    for url in url_list:
        item = fetch_url_content(url)
        if item:
            docs.append(item)
            print(f"      - URL: {url} ({len(item['text'])} chars)", flush=True)

    if not docs:
        raise SystemExit(
            f"Attempted {len(url_list)} URL(s) for mode='{mode}', but none returned readable text. "
            f"Check the [WARN] lines above for HTTP blocks or parse errors."
        )

    source_bundle = ""
    for d in docs:
        block = f"\n--- SOURCE: {d['source']} ---\n{d['text']}\n"
        if len(source_bundle) + len(block) > 48000:
            remaining = max(0, 48000 - len(source_bundle))
            source_bundle += block[:remaining]
            break
        source_bundle += block

    client = genai.Client(
        http_options=types.HttpOptions(
            retry_options=types.HttpRetryOptions(
                attempts=2,
                initial_delay=1.0,
                max_delay=5.0,
            )
        )
    )

    # Stage 1: Thematic Breakdown
    print("[2/4] Stage 1: Structuring anchor themes...", flush=True)
    mode_hint = (
        f"Preferred cluster when applicable: {MODE_CONFIG[mode]['preferred_cluster']}\n"
        if MODE_CONFIG[mode]["preferred_cluster"]
        else ""
    )
    scout, used_model = ask_structured(
        client,
        f"Today is {today_str}. You are a senior UPSC CSE editor creating a Special Edition: '{resolved_title}'.\n"
        f"Break the source material below into 4 to 9 distinct, non-overlapping UPSC-worthy themes "
        f"(or fewer only if the input covers a single focused topic).\n"
        f"Rules:\n"
        f"- Focus on structural policy shifts, macro data, schemes, statutory/regulatory changes, and institutional mandates.\n"
        f"- Include exact source URLs/filenames from SOURCE headers in source_urls.\n"
        f"- {mode_hint}"
        f"- Reuse existing clusters from this list whenever possible:\n{json.dumps(clusters)}\n\n"
        f"SOURCE MATERIAL:\n{source_bundle}",
        SpecialTopicList,
    )
    selected_topics = scout.topics[:2] if quick_test else scout.topics
    print(f"      Structured {len(scout.topics)} themes (processing {len(selected_topics)}) via {used_model}.", flush=True)

    # Stage 2: Deep Dive per Theme
    topics_out, all_mains, all_pointers, md_sections = [], [], [], []
    for idx, topic in enumerate(selected_topics, start=1):
        time.sleep(3)
        tid = f"{resolved_id}-T{idx}"
        print(f"[3/4] Stage 2 ({idx}/{len(selected_topics)}): {topic.title}", flush=True)
        pkg, _ = ask_structured(
            client,
            f"Today is {today_str}. Create a comprehensive UPSC Special Edition study note for:\n"
            f"Edition: {resolved_title}\n"
            f"Theme: {topic.title}\n"
            f"Domain: {topic.priority_domain} | Cluster: {topic.cluster}\n"
            f"Context: {topic.why_upsc_relevant}\n"
            f"Sources: {topic.source_urls}\n\n"
            f"Use concrete facts, figures, targets, and provisions grounded strictly in this SOURCE MATERIAL:\n"
            f"{source_bundle[:32000]}\n\n"
            f"Instructions:\n"
            f"- Write crisp Markdown using ### Overview & Context, ### Key Figures, Provisions & Schemes, and ### Static Syllabus & Significance.\n"
            f"- Do NOT include a Sources section in reading_notes_markdown (appended automatically).\n"
            f"- Generate 0, 1, or 2 Mains questions depending on GS depth.\n"
            f"- CRITICAL MAINS FRAMING RULES:\n"
            f"  * Frame each question around the underlying structural issue, economic mechanism, or named policy instrument—do NOT write 'in the Union Budget 2026-27', 'in the Economic Survey', or 'recently in news' inside the question text.\n"
            f"  * Write prompts where the latest Budget/news data belongs in the candidate's answer (outline), not spoon-fed in the question.\n"
            f"  * Vary directives across questions (Discuss, Critically evaluate, Comment, Analyse, How far, Distinguish, Suggest measures) and include 2 distinct sub-demands for 250-word questions.",
            TopicPackage,
        )

        if topic.cluster not in clusters:
            clusters.append(topic.cluster)

        topics_out.append({
            "topic_id": tid,
            "title": pkg.topic_title,
            "cluster": topic.cluster,
            "priority_domain": topic.priority_domain,
            "gs_papers": pkg.gs_papers,
            "keywords": pkg.keywords,
            "mains_depth_rationale": pkg.mains_depth_rationale,
            "sources": topic.source_urls,
        })

        sources_md = "\n".join(
            f"- <{u}>" if u.startswith("http") else f"- {u}"
            for u in topic.source_urls
        ) if topic.source_urls else "- Official Source Document"

        md_sections.append(
            f"## {idx}. {pkg.topic_title}\n"
            f"**Cluster:** {topic.cluster} | **Domain:** {topic.priority_domain} | **GS:** {', '.join(pkg.gs_papers)}\n\n"
            f"{pkg.reading_notes_markdown.strip()}\n\n"
            f"### Sources\n{sources_md}"
        )
        all_pointers.extend(pkg.prelims_pointers)

        for m_idx, mq in enumerate(pkg.mains_questions, start=1):
            all_mains.append({
                "id": f"{tid}-M{m_idx}",
                "generation_context": {
                    "week_id": resolved_id,
                    "topic_id": tid,
                    "cluster": topic.cluster,
                    "priority_domain": topic.priority_domain,
                },
                **mq.model_dump(),
                "exam_audit": {"matched_exam_year": None, "actual_question_id": None, "similarity_score": None},
            })

    # Stage 3: Chief Examiner
    time.sleep(3)
    print("[4/4] Stage 3: Ranking Mains & crafting Prelims MCQs...", flush=True)
    board, _ = ask_structured(
        client,
        f"Today is {today_str}. You are the UPSC Chief Examiner reviewing the Special Edition: '{resolved_title}'.\n"
        f"1. MAINS RANKING: Rank EVERY Mains question below from 1..N (Top 2 = 'Must Write (Top 2)'). Re-order genuinely by exam probability; match exact question_id values. If empty, return [].\n"
        f"2. PRELIMS MCQs: Write 3 to 5 (maximum 5) high-difficulty UPSC Prelims MCQs testing exact data, schemes, fiscal/statutory definitions, or institutional mandates from these themes.\n"
        f"   - Use 3-statement ('How many of the statements given above are correct?') or pair-matching/application formats.\n"
        f"   - VARY the correct answer pattern across questions (mix 'Only one', 'Only two', 'All three').\n"
        f"   - NEVER write trivial giveaway statements.\n"
        f"3. RAPID-FIRE POINTERS: Compile 6 to 14 crisp high-yield Prelims bullets (exact targets, committees, rates, allocations, new missions).\n\n"
        f"TOPICS:\n{json.dumps(topics_out, indent=2)}\n\n"
        f"MAINS QUESTIONS:\n{json.dumps(all_mains, indent=2)}\n\n"
        f"RAW POINTERS:\n{json.dumps(all_pointers, indent=2)}",
        ChiefExaminerOutput,
    )

    rank_map = {r.question_id: r for r in board.mains_rankings}
    for mq in all_mains:
        ranked = rank_map.get(mq["id"])
        if ranked:
            mq["rank"] = ranked.rank
            mq["priority_tier"] = ranked.priority_tier
            mq["ranking_reason"] = ranked.ranking_reason
        else:
            mq["rank"] = 99
            mq["priority_tier"] = "Read Outline Only"
            mq["ranking_reason"] = ""
    all_mains.sort(key=lambda x: x["rank"])

    prelims_out = [
        {
            "id": f"{resolved_id}-PRE-{i:02d}",
            **mcq.model_dump(),
            "exam_audit": {"matched_exam_year": None, "actual_question_id": None, "similarity_score": None},
        }
        for i, mcq in enumerate(board.prelims_mcqs, start=1)
    ]

    # Stage 4: Save .md, .json, clusters.json, and index.json
    md_content = (
        f"# {resolved_title} — {resolved_id}\n\n"
        + "\n\n---\n\n".join(md_sections)
        + "\n\n---\n\n## Prelims Rapid-Fire Pointers\n"
        + "\n".join(f"- {b}" for b in board.rapid_fire_bullets)
        + "\n"
    )
    (special_dir / f"{resolved_id}.md").write_text(md_content, encoding="utf-8")

    archive = {
        "archive_id": resolved_id,
        "kind": "special",
        "mode": mode,
        "edition_title": resolved_title,
        "generated_at": today.isoformat(),
        "model": used_model,
        "source_inputs": [d["source"] for d in docs],
        "stats": {
            "topic_count": len(topics_out),
            "mains_count": len(all_mains),
            "prelims_count": len(prelims_out),
        },
        "topics": topics_out,
        "mains_questions": all_mains,
        "prelims_mcqs": prelims_out,
        "prelims_rapid_fire": board.rapid_fire_bullets,
    }
    target_json.write_text(json.dumps(archive, indent=2), encoding="utf-8")
    clusters_path.write_text(json.dumps({"clusters": clusters}, indent=2), encoding="utf-8")

    index_path = data_dir / "index.json"
    existing = json.loads(index_path.read_text(encoding="utf-8")) if index_path.exists() else []
    existing = [w for w in existing if w.get("archive_id") != resolved_id]
    existing.insert(0, {
        "archive_id": resolved_id,
        "kind": "special",
        "edition_title": resolved_title,
        "generated_at": today.isoformat(),
        **archive["stats"],
    })
    index_path.write_text(json.dumps(existing, indent=2), encoding="utf-8")

    print(f"\nDone! Saved docs/data/special/{resolved_id}.md and {resolved_id}.json", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=list(MODE_CONFIG.keys()), default="custom_urls")
    parser.add_argument("--edition-id", default="", help="Optional ID, e.g. 2027-BUDGET")
    parser.add_argument("--title", default="", help="Optional edition title")
    parser.add_argument("--urls", default="", help="Comma, space, or newline separated URLs (HTML or PDF)")
    parser.add_argument("--files", default="", help="Comma or newline separated local file paths")
    parser.add_argument("--quick-test", action="store_true", help="Limit Stage 2 to 2 themes")
    parser.add_argument("--force", action="store_true", help="Overwrite if edition_id already exists")
    args = parser.parse_args()

    run(
        mode=args.mode,
        edition_id=args.edition_id or os.getenv("SPECIAL_EDITION_ID", ""),
        edition_title=args.title or os.getenv("SPECIAL_TITLE", ""),
        urls_raw=args.urls or os.getenv("SPECIAL_URLS", ""),
        files_raw=args.files or os.getenv("SPECIAL_FILES", ""),
        quick_test=args.quick_test,
        force=args.force,
    )