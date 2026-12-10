import argparse
import json
import re
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

import feedparser
from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

load_dotenv()

FALLBACK_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.6-flash",
    "gemini-3.8-flash",
    "gemini-3.1-flash-lite",
]
EXHAUSTED_MODELS: set[str] = set()

FEEDS = {
    "PIB_HQ": ("https://pib.gov.in/RssMain.aspx?ModId=6&Lang=1&Regid=3", "samples/pib.xml"),
    "RBI_Press": ("https://rbi.org.in/pressreleases_rss.xml", "samples/rbi.xml"),
    "RBI_Notif": ("https://rbi.org.in/notifications_rss.xml", None),
    "IE_Explained": (
        "https://news.google.com/rss/search?q=site:indianexpress.com/section/explained+when:7d&hl=en-IN&gl=IN&ceid=IN:en",
        None,
    ),
    "IE_UPSC": (
        "https://news.google.com/rss/search?q=site:indianexpress.com/section/upsc-current-affairs+when:7d&hl=en-IN&gl=IN&ceid=IN:en",
        None,
    ),
    "Hindu_National": ("https://www.thehindu.com/news/national/feeder/default.rss", None),
    "Hindu_SciTech": ("https://www.thehindu.com/sci-tech/feeder/default.rss", None),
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
    "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


# --- Pydantic Schemas ---

class DiscoveredTopic(BaseModel):
    title: str
    priority_domain: Literal["PIB", "RBI", "ISRO", "DRDO", "AGRI", "AI", "Budget/Survey", "General"]
    cluster: str = Field(description="Reuse an existing cluster name whenever possible.")
    why_upsc_relevant: str
    source_urls: list[str]


class WeeklyTopicList(BaseModel):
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
            "Structured Markdown notes using ### subheadings: Why in News, Core Provisions & Data, "
            "and Static Syllabus Link. Do NOT include a Sources heading (appended automatically)."
        )
    )
    mains_depth_rationale: str = Field(
        description="Explain whether this merits 0 (Prelims-only), 1, or 2 distinct Mains questions."
    )
    mains_questions: list[MainsQuestionDraft] = Field(min_length=0, max_length=2)
    prelims_pointers: list[str] = Field(max_length=4)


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
    prelims_mcqs: list[PrelimsMCQ] = Field(min_length=2, max_length=5)
    rapid_fire_bullets: list[str] = Field(min_length=5, max_length=10)


# --- Helpers ---

def load_clusters(path: Path) -> list[str]:
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8")).get("clusters", DEFAULT_CLUSTERS)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"clusters": DEFAULT_CLUSTERS}, indent=2), encoding="utf-8")
    return list(DEFAULT_CLUSTERS)


def load_recent_topics(weeks_dir: Path, current_week_id: str, lookback: int = 3) -> list[str]:
    recent = []
    past_files = sorted(
        [p for p in weeks_dir.glob("*.json") if p.stem != current_week_id],
        reverse=True,
    )[:lookback]
    for path in past_files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            for t in data.get("topics", []):
                title = t.get("title")
                if title:
                    recent.append(f"[{path.stem}] {title}")
        except Exception:
            continue
    return recent


def _fetch_feed_xml(url: str, timeout: int = 15) -> bytes | None:
    req = urllib.request.Request(url, headers=BROWSER_HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except Exception as e:
        print(f"      [WARN] Failed to fetch {url}: {e}", flush=True)
        return None


def fetch_rss_items(offline: bool = False, days: int = 7, per_feed_limit: int = 20) -> str:
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    lines = []

    for name, (url, local_path) in FEEDS.items():
        if offline:
            if not (local_path and Path(local_path).exists()):
                continue
            feed = feedparser.parse(local_path)
        else:
            raw_xml = _fetch_feed_xml(url)
            if not raw_xml:
                print(f"      - {name}: 0 items (download failed)", flush=True)
                continue
            feed = feedparser.parse(raw_xml)

        added = 0
        for entry in feed.entries[:60]:
            if added >= per_feed_limit:
                break
            published = entry.get("published_parsed")
            if published:
                dt = datetime(*published[:6], tzinfo=timezone.utc)
                if dt < cutoff and added >= 8:
                    continue
            title = entry.get("title", "").strip()
            link = entry.get("link", "").strip()
            raw_summary = re.sub(r"<[^>]+>", " ", entry.get("summary", ""))
            summary = re.sub(r"\s+", " ", raw_summary).strip()[:220]
            if title:
                lines.append(f"[{name}] {title} | {summary} | {link}")
                added += 1

        bozo_note = (
            f" (XML warning: {type(feed.bozo_exception).__name__})"
            if getattr(feed, "bozo", False) and added == 0
            else ""
        )
        print(f"      - {name}: {added} items{bozo_note}", flush=True)

    return "\n".join(lines[:150])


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
                    timeout=60,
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


# --- Main Pipeline ---

def run(offline_rss: bool = False, quick_test: bool = False, force: bool = False):
    today = datetime.now(timezone.utc)
    today_str = today.strftime("%B %d, %Y")
    week_id = today.strftime("%Y-W%V")
    data_dir = Path("docs/data")
    weeks_dir = data_dir / "weeks"
    weeks_dir.mkdir(parents=True, exist_ok=True)

    target_json = weeks_dir / f"{week_id}.json"
    if target_json.exists() and not force:
        print(f"Digest for {week_id} already exists at {target_json}. Pass --force to regenerate.", flush=True)
        return

    clusters_path = data_dir / "clusters.json"
    clusters = load_clusters(clusters_path)
    recent_topics = load_recent_topics(weeks_dir, week_id, lookback=3)

    print(f"[1/4] Fetching RSS feeds (offline={offline_rss})...", flush=True)
    raw_news = fetch_rss_items(offline=offline_rss)
    if not raw_news:
        raise SystemExit("No RSS items found. Run curl to save samples/*.xml or check your internet.")
    print(f"      Loaded {len(raw_news.splitlines())} total feed items.", flush=True)

    client = genai.Client(
        http_options=types.HttpOptions(
            retry_options=types.HttpRetryOptions(
                attempts=2,
                initial_delay=1.0,
                max_delay=5.0,
            )
        )
    )

    # Stage 1: Topic Scout
    print("[2/4] Stage 1: Scouting UPSC topics...", flush=True)
    dedup_block = (
        f"RECENTLY COVERED TOPICS (do NOT repeat unless a major new policy milestone occurred):\n"
        f"{json.dumps(recent_topics, indent=2)}\n\n"
        if recent_topics
        else ""
    )
    scout, used_model = ask_structured(
        client,
        f"Today is {today_str}. You are a senior UPSC CSE editor reviewing the past 7 days of Indian feeds.\n"
        f"Select ALL genuinely UPSC-worthy developments (typically 4 to 8 topics on a normal week; fewer only if truly quiet). "
        f"Prioritize PIB policy, RBI/Economy, ISRO, DRDO, Agriculture, AI/Tech Governance, Supreme Court/Polity, Environment, and IR.\n"
        f"Rules:\n"
        f"- Merge duplicate stories about the same event into one topic and include all relevant URLs.\n"
        f"- Skip routine inaugurations, transfers, drug/police seizures, corporate media awards, sports, and partisan speeches.\n"
        f"- Assign priority_domain strictly by subject/source:\n"
        f"    * 'AI' for any Artificial Intelligence, deepfake, or digital/tech regulation topic\n"
        f"    * 'RBI' for RBI policy, banking regulation, monetary/forex rules\n"
        f"    * 'ISRO' for space missions/satellites; 'DRDO' for defence tech/missiles\n"
        f"    * 'AGRI' for farming, MSP, ICAR, APEDA, food security\n"
        f"    * 'Budget/Survey' for Union Budget or Economic Survey policies\n"
        f"    * 'PIB' ONLY if sourced from pib.gov.in or a Union Ministry press release not fitting the above\n"
        f"    * 'General' for everything else (e.g., PSU investments reported in newspapers, Judiciary, IR, Environment).\n"
        f"- Reuse an existing cluster from this list whenever possible:\n{json.dumps(clusters)}\n\n"
        f"{dedup_block}"
        f"FEEDS:\n{raw_news}",
        WeeklyTopicList,
    )
    selected_topics = scout.topics[:2] if quick_test else scout.topics
    print(f"      Found {len(scout.topics)} topics (processing {len(selected_topics)}) via {used_model}.", flush=True)

    # Stage 2: Per-Topic Deep Dive
    topics_out, all_mains, all_pointers, md_sections = [], [], [], []
    for idx, topic in enumerate(selected_topics, start=1):
        time.sleep(3)
        tid = f"{week_id}-T{idx}"
        print(f"[3/4] Stage 2 ({idx}/{len(selected_topics)}): {topic.title}", flush=True)
        pkg, _ = ask_structured(
            client,
            f"Today is {today_str}. Create a thorough, up-to-date UPSC CSE study package for:\n"
            f"Title: {topic.title}\n"
            f"Domain: {topic.priority_domain} | Cluster: {topic.cluster}\n"
            f"Context: {topic.why_upsc_relevant}\n"
            f"Sources: {topic.source_urls}\n\n"
            f"Instructions:\n"
            f"- Write crisp Markdown notes with ### Why in News, ### Core Provisions & Data, and ### Static Syllabus Link.\n"
            f"- Keep all statutory/institutional facts current as of {today_str} (e.g., include recent expansions like PM-JAY 70+ universal senior coverage, enacted laws like ANRF Act 2023, etc.).\n"
            f"- Do NOT include a Sources section in reading_notes_markdown (it is appended automatically).\n"
            f"- Generate 0 Mains questions if purely Prelims factual, 1 for focused policy topics, or 2 if it genuinely spans two distinct GS angles."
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

        sources_md = "\n".join(f"- <{u}>" for u in topic.source_urls) if topic.source_urls else "- Official RSS feed"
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
                    "week_id": week_id,
                    "topic_id": tid,
                    "cluster": topic.cluster,
                    "priority_domain": topic.priority_domain,
                },
                **mq.model_dump(),
                "exam_audit": {"matched_exam_year": None, "actual_question_id": None, "similarity_score": None},
            })

    # Stage 3: Chief Examiner
    time.sleep(3)
    print("[4/4] Stage 3: Ranking Mains & generating Prelims MCQs (max 5)...", flush=True)
    headline_digest = "\n".join(raw_news.splitlines()[:60])
    board, _ = ask_structured(
        client,
        f"Today is {today_str}. You are the UPSC Chief Examiner.\n"
        f"1. MAINS RANKING: Rank EVERY Mains question below from 1..N (Top 2 = 'Must Write (Top 2)').\n"
        f"   - Do NOT rubber-stamp the input order! Re-order genuinely by UPSC Mains probability: nationwide legislative debates, flagship social/economic structural themes, and multi-dimensional topics should outrank narrow draft circulars.\n"
        f"   - Match exact question_id values. If MAINS QUESTIONS is empty, return [].\n"
        f"2. PRELIMS MCQs: Write 3 to 5 (NEVER more than 5; minimum 2 if fewer than 3 topics) difficult UPSC Prelims MCQs across diverse subjects:\n"
        f"   - Use 3-statement ('How many of the statements given above are correct?') or pair-matching/application formats.\n"
        f"   - VARY the correct answer across questions! Do NOT make every question 'Only two' with statements 1 & 2 true and 3 false. Mix 'Only one', 'Only two', 'All three', and vary which statement(s) contain the factual trap.\n"
        f"   - NEVER write obvious giveaway statements like 'X aims to streamline/harmonize guidelines'.\n"
        f"   - Verify all statutory/institutional facts as of {today_str}.\n"
        f"3. RAPID-FIRE POINTERS: Compile 5 to 10 crisp UPSC Prelims bullets from the deep-dive topics AND high-yield factual nuggets from ADDITIONAL WEEKLY FEED HEADLINES (e.g., international bodies like Kimberley Process, APEDA/GI exports, ISRO/DRDO tests, species, indices, treaties).\n"
        f"   - STRICTLY EXCLUDE drug busts, police/crime seizures, private media/corporate awards, and routine ceremonial events.\n\n"
        f"TOPICS:\n{json.dumps(topics_out, indent=2)}\n\n"
        f"MAINS QUESTIONS:\n{json.dumps(all_mains, indent=2)}\n\n"
        f"RAW POINTERS:\n{json.dumps(all_pointers, indent=2)}\n\n"
        f"ADDITIONAL WEEKLY FEED HEADLINES:\n{headline_digest}",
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
            "id": f"{week_id}-PRE-{i:02d}",
            **mcq.model_dump(),
            "exam_audit": {"matched_exam_year": None, "actual_question_id": None, "similarity_score": None},
        }
        for i, mcq in enumerate(board.prelims_mcqs, start=1)
    ]

    # Stage 4: Save .md, .json, clusters.json, and index.json
    md_content = (
        f"# UPSC Weekly Digest — {week_id}\n\n"
        + "\n\n---\n\n".join(md_sections)
        + "\n\n---\n\n## Prelims Rapid-Fire Pointers\n"
        + "\n".join(f"- {b}" for b in board.rapid_fire_bullets)
        + "\n"
    )
    (weeks_dir / f"{week_id}.md").write_text(md_content, encoding="utf-8")

    archive = {
        "archive_id": week_id,
        "generated_at": today.isoformat(),
        "model": used_model,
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
    existing = [w for w in existing if w.get("archive_id") != week_id]
    existing.insert(0, {"archive_id": week_id, "generated_at": today.isoformat(), **archive["stats"]})
    index_path.write_text(json.dumps(existing, indent=2), encoding="utf-8")

    print(f"\nDone! Saved docs/data/weeks/{week_id}.md and {week_id}.json", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--offline-rss", action="store_true", help="Read RSS from samples/*.xml")
    parser.add_argument("--quick-test", action="store_true", help="Limit Stage 2 to 2 topics for fast testing")
    parser.add_argument("--force", action="store_true", help="Overwrite if this week's digest already exists")
    args = parser.parse_args()
    run(offline_rss=args.offline_rss, quick_test=args.quick_test, force=args.force)