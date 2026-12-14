#!/usr/bin/env python3
"""Batch-generate Grammar New lessons using gemini-4-hydrogen until quota is reached."""
import json
import os
import pathlib
import re
import sys
import time
from datetime import datetime, timezone

from google import genai
from google.genai import types

MODEL_ID = os.environ.get("HYDROGEN_MODEL", "gemini-4-hydrogen")
THINKING_LEVEL = os.environ.get("THINKING_LEVEL", "HIGH")
MAX_PER_RUN = int(os.environ.get("MAX_LESSONS_PER_RUN", "20"))
PAUSE_SECONDS = float(os.environ.get("PAUSE_SECONDS", "3"))

BASE_DIR = pathlib.Path("data/grammar_new")
TOPICS_PATH = BASE_DIR / "topics.json"
EXAMPLE_PATH = BASE_DIR / "example_lesson.json"
LESSONS_DIR = BASE_DIR / "lessons"
MANIFEST_PATH = BASE_DIR / "manifest.json"

FORBIDDEN_TAG_RE = re.compile(r"<\s*(script|style|iframe|object|embed|svg|img|h1|h2)\b", re.I)
INLINE_STYLE_RE = re.compile(r"\bstyle\s*=", re.I)
HTML_TAG_RE = re.compile(r"<[^>]+>")

LESSON_SCHEMA = types.Schema(
    type=types.Type.OBJECT,
    required=["lesson", "grammar", "examples", "exercises"],
    properties={
        "lesson": types.Schema(
            type=types.Type.OBJECT,
            required=["id", "code", "level", "vocabFocus", "title", "subtitle"],
            properties={
                "id": types.Schema(type=types.Type.STRING),
                "code": types.Schema(type=types.Type.STRING),
                "level": types.Schema(type=types.Type.STRING, enum=["A1", "A2", "B1", "B2", "C1"]),
                "vocabFocus": types.Schema(type=types.Type.STRING),
                "title": types.Schema(
                    type=types.Type.OBJECT,
                    required=["en", "pl"],
                    properties={
                        "en": types.Schema(type=types.Type.STRING),
                        "pl": types.Schema(type=types.Type.STRING),
                    },
                ),
                "subtitle": types.Schema(type=types.Type.STRING),
            },
        ),
        "grammar": types.Schema(
            type=types.Type.OBJECT,
            required=["html"],
            properties={
                "html": types.Schema(
                    type=types.Type.OBJECT,
                    required=["en", "pl"],
                    properties={
                        "en": types.Schema(type=types.Type.ARRAY, items=types.Schema(type=types.Type.STRING)),
                        "pl": types.Schema(type=types.Type.ARRAY, items=types.Schema(type=types.Type.STRING)),
                    },
                )
            },
        ),
        "examples": types.Schema(
            type=types.Type.ARRAY,
            items=types.Schema(
                type=types.Type.OBJECT,
                required=["de", "en", "pl", "level"],
                properties={
                    "de": types.Schema(type=types.Type.STRING),
                    "en": types.Schema(type=types.Type.STRING),
                    "pl": types.Schema(type=types.Type.STRING),
                    "level": types.Schema(type=types.Type.STRING, enum=["A1", "A2", "B1", "B2", "C1", "C2"]),
                },
            ),
        ),
        "exercises": types.Schema(
            type=types.Type.ARRAY,
            items=types.Schema(
                type=types.Type.OBJECT,
                required=["en", "pl", "de", "level"],
                properties={
                    "en": types.Schema(type=types.Type.STRING),
                    "pl": types.Schema(type=types.Type.STRING),
                    "de": types.Schema(type=types.Type.STRING),
                    "level": types.Schema(type=types.Type.STRING, enum=["A2", "B1", "B2", "C1", "C2"]),
                },
            ),
        ),
    },
)

SYSTEM_PROMPT = """You are an expert German grammar teacher and bilingual curriculum author (English + Polish) for an adult learner.

You generate ONE Grammar-only lesson as ONE valid JSON object matching the exact schema, narrative depth, tone, HTML structure, and level progression of the gold-standard example provided.

CRITICAL RULES:
1. Output valid JSON ONLY matching the provided response schema.
2. GRAMMAR NARRATIVE DEPTH (VERY IMPORTANT):
   - Write a thorough, clear, textbook-quality explanation of **600 to 850 words per language** (never brief bullet stubs!).
   - Explain *why* the rule works, how German logic compares with English/Polish learners' instincts, edge cases, and practical word-order consequences.
   - Structure in order: rich intro <p> -> <div class='box rule'> -> 3 to 4 detailed <h3> sub-topics (each with full narrative paragraphs + annotated <ul> examples) -> 2 clear comparison <table>s -> <div class='box warn'> (2-3 concrete mistakes with ✗ and ✓ + explanation) -> <div class='box tip'> (mental checklist) -> <h3>Quick reference</h3> + <div class='tiles'> (4 tiles).
   - Both grammar.html.en and grammar.html.pl MUST have the EXACT same number of HTML block strings and structure. Translate all prose, headings, and table headers into natural Polish; keep German examples unchanged.
   - Allowed HTML tags ONLY: h3, h4, p, strong, em, ul, ol, li, table, thead, tbody, tr, th, td, div, span, br, small. Single quotes on attributes (class='box rule', class='box warn', class='box tip', class='tiles', class='tile', class='de'). NO inline styles, NO h1/h2, NO SVG/images/links.
3. EXAMPLES: EXACTLY 20 items, progressing simple to complex (A1 to C2). Every `de` MUST wrap the words demonstrating today's grammar rule in **double asterisks**. Every field (de, en, pl, level) must be non-empty.
4. EXERCISES: EXACTLY 100 items with the level split:
   - 10 items "A2"
   - 20 items "B1"
   - 40 items "B2"
   - 20 items "C1"
   - 10 items "C2"
   NO `**` in exercises. Do NOT repeat any sentence from examples. Every field (en, pl, de, level) must be non-empty.
5. VOCABULARY & REGISTER SCALING:
   - Every single example and exercise MUST drill ONLY today's grammar rule (even at C1/C2).
   - Difficulty labels (A1–C2) rate VOCABULARY, SENTENCE LENGTH, AND REGISTER:
     * A1/A2: everyday life, travel, shopping, home, basic workplace; short sentences.
     * B1: varied everyday & office German (news, health, housing, travel, meetings, emails).
     * B2: ~65% broad educated German (media, society, work, technology, contracts, environment) and ~35% corporate, business, finance & accounting.
     * C1/C2: ~65% formal analytical, editorial, legal & policy German and ~35% senior corporate, finance & regulatory reporting.
   - Ensure `en` and `pl` point to ONE unambiguous `de` answer (avoid ambiguous English "you"—use I/he/she/we or mark `(formal)`/`(informal)`, and Polish `ty`/`Pan/Pani`).
"""


def log(msg: str) -> None:
    print(msg, flush=True)


def strip_md(text: str) -> str:
    return re.sub(r"\*\*(.+?)\*\*", r"\1", str(text or "")).strip().lower()


def word_count(blocks: list[str]) -> int:
    plain = HTML_TAG_RE.sub(" ", " ".join(str(b) for b in blocks))
    return len(plain.split())


def clean_and_validate(obj: dict, topic: dict) -> list[str]:
    errs = []
    if not isinstance(obj, dict):
        return ["Top-level output is not a JSON object."]
    for k in ("lesson", "grammar", "examples", "exercises"):
        if k not in obj:
            errs.append(f"Missing top-level key '{k}'.")
    if errs:
        return errs

    l = obj["lesson"]
    l["id"] = topic["code"]
    l["code"] = topic["code"]
    l["level"] = topic["level"]
    if not isinstance(l.get("title"), dict) or not str(l["title"].get("en", "")).strip() or not str(l["title"].get("pl", "")).strip():
        errs.append("lesson.title must have non-empty 'en' and 'pl'.")

    html = obj["grammar"].get("html", {})
    en_b, pl_b = html.get("en"), html.get("pl")
    if not isinstance(en_b, list) or not isinstance(pl_b, list):
        errs.append("grammar.html.en and grammar.html.pl must be arrays.")
    else:
        if len(en_b) != len(pl_b):
            errs.append(f"grammar.html block count mismatch: en={len(en_b)} vs pl={len(pl_b)}.")
        if word_count(en_b) < 420:
            errs.append(f"grammar.html.en is too brief ({word_count(en_b)} words; need 600-850 words of narrative).")
        if word_count(pl_b) < 380:
            errs.append(f"grammar.html.pl is too brief ({word_count(pl_b)} words; must translate en fully).")
        for side, blocks in (("en", en_b), ("pl", pl_b)):
            joined = "\n".join(str(b) for b in blocks)
            if FORBIDDEN_TAG_RE.search(joined):
                errs.append(f"grammar.html.{side} contains forbidden HTML tags.")
            if INLINE_STYLE_RE.search(joined):
                errs.append(f"grammar.html.{side} contains inline style attribute.")

    # Clean valid examples and avoid discarding a full lesson over 1 duplicate/blank
    raw_exs = obj.get("examples") if isinstance(obj.get("examples"), list) else []
    clean_exs = []
    seen_ex = set()
    for item in raw_exs:
        if not isinstance(item, dict):
            continue
        if not all(isinstance(item.get(f), str) and item.get(f).strip() for f in ("de", "en", "pl", "level")):
            continue
        if "**" not in item["de"]:
            continue
        key = strip_md(item["de"])
        if key in seen_ex:
            continue
        seen_ex.add(key)
        clean_exs.append(item)
    obj["examples"] = clean_exs[:20]
    if len(obj["examples"]) < 18:
        errs.append(f"Need ~20 valid examples with **highlights** (got {len(obj['examples'])}).")

    # Clean valid exercises; keep target distribution without wasting quota over 1-2 blanks
    raw_qs = obj.get("exercises") if isinstance(obj.get("exercises"), list) else []
    clean_qs = []
    seen_q = set()
    counts = {"A2": 0, "B1": 0, "B2": 0, "C1": 0, "C2": 0}
    for item in raw_qs:
        if not isinstance(item, dict):
            continue
        if not all(isinstance(item.get(f), str) and item.get(f).strip() for f in ("en", "pl", "de", "level")):
            continue
        item["de"] = item["de"].replace("**", "")
        lv = item["level"]
        if lv not in counts:
            continue
        key = strip_md(item["de"])
        if key in seen_ex or key in seen_q:
            continue
        seen_q.add(key)
        counts[lv] += 1
        clean_qs.append(item)

    obj["exercises"] = clean_qs[:100]
    if len(obj["exercises"]) < 92:
        errs.append(f"Need ~100 valid exercises (got {len(obj['exercises'])}, counts={counts}).")
    elif counts["B2"] < 30 or counts["C1"] < 14 or counts["B1"] < 14:
        errs.append(f"Exercise level spread too skewed: {counts} (target A2:10, B1:20, B2:40, C1:20, C2:10).")

    return errs


def is_quota_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(tok in msg for tok in ("429", "resource_exhausted", "quota", "rate limit", "too many requests"))


def is_transient_server_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(tok in msg for tok in ("503", "500", "502", "504", "unavailable", "high demand", "overloaded", "timed out"))


def call_model(client: genai.Client, contents: str) -> dict:
    cfg = types.GenerateContentConfig(
        system_instruction=SYSTEM_PROMPT,
        response_mime_type="application/json",
        response_schema=LESSON_SCHEMA,
        max_output_tokens=65536,
        temperature=0.3,
        thinking_config=types.ThinkingConfig(thinking_level=THINKING_LEVEL),
    )
    resp = client.models.generate_content(model=MODEL_ID, contents=contents, config=cfg)
    raw = (resp.text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.S).strip()
    return json.loads(raw)


def rebuild_manifest() -> list[str]:
    LESSONS_DIR.mkdir(parents=True, exist_ok=True)
    codes = sorted(p.stem for p in LESSONS_DIR.glob("*.json") if re.fullmatch(r"\d{3}", p.stem))
    MANIFEST_PATH.write_text(
        json.dumps({
            "total": 300,
            "generated": codes,
            "updatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return codes


def main() -> int:
    api_key = os.environ.get("HYDROGEN_API_KEY")
    if not api_key:
        log("ERROR: HYDROGEN_API_KEY environment variable is not set.")
        return 1

    topics = json.loads(TOPICS_PATH.read_text(encoding="utf-8"))
    example_text = EXAMPLE_PATH.read_text(encoding="utf-8")
    LESSONS_DIR.mkdir(parents=True, exist_ok=True)

    pending = [t for t in topics if not (LESSONS_DIR / f"{t['code']}.json").exists()]
    if not pending:
        log("All 300 lessons are already generated!")
        rebuild_manifest()
        return 0

    client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=180_000))
    generated_now = 0

    for topic in pending[:MAX_PER_RUN]:
        code = topic["code"]
        out_file = LESSONS_DIR / f"{code}.json"
        log(f"=== Generating Lesson {code} ({topic['level']}): {topic['topic_en']} ===")

        user_prompt = (
            f"GOLD-STANDARD REFERENCE LESSON (match this narrative depth, structure, tone, "
            f"and balanced A2-C2 general + business/finance vocabulary mix):\n{example_text}\n\n"
            f"NOW GENERATE A NEW LESSON FOR THIS TOPIC:\n"
            f"- code / id: \"{code}\"\n"
            f"- level: \"{topic['level']}\"\n"
            f"- topic_en: \"{topic['topic_en']}\"\n"
            f"- subtitle (German): \"{topic['term_de']}\"\n"
            f"- vocabFocus: \"General Professional German with Business & Finance Mix (A2–C2)\"\n\n"
            f"Requirements:\n"
            f"- Grammar section: thorough 600-850 words of narrative per language (EN and PL).\n"
            f"- Exactly 20 examples with **highlights**.\n"
            f"- Exactly 100 exercises (10 A2, 20 B1, 40 B2, 20 C1, 10 C2) mixing ~65% varied everyday/news/work German and ~35% business/finance at B2-C2."
        )

        prompt = user_prompt
        saved = False
        val_attempts = 0
        srv_attempts = 0
        rpm_retried = False

        while val_attempts < 3:
            try:
                lesson_obj = call_model(client, prompt)
            except Exception as exc:
                if is_quota_error(exc):
                    if not rpm_retried:
                        rpm_retried = True
                        log(f"[!] Rate/quota signal on {code} ({exc}). Waiting 20s once...")
                        time.sleep(20)
                        continue
                    log(f"[!] Daily quota exhausted. Stopping cleanly after {generated_now} new lesson(s).")
                    rebuild_manifest()
                    return 0

                if is_transient_server_error(exc):
                    srv_attempts += 1
                    if srv_attempts <= 3:
                        wait = [20, 40, 60][srv_attempts - 1]
                        log(f"[!] Transient 503/server spike on {code} (wait {wait}s): {exc}")
                        time.sleep(wait)
                        continue
                    log(f"[!] Server still unavailable on {code}. Stopping cleanly so sequence stays in order (saved {generated_now}).")
                    rebuild_manifest()
                    return 0

                val_attempts += 1
                log(f"[!] Unexpected API/JSON error on {code} attempt {val_attempts}: {exc}")
                time.sleep(5)
                continue

            val_attempts += 1
            errs = clean_and_validate(lesson_obj, topic)
            if not errs:
                out_file.write_text(json.dumps(lesson_obj, ensure_ascii=False, indent=2), encoding="utf-8")
                generated_now += 1
                saved = True
                log(f"-> Saved {out_file} (en words={word_count(lesson_obj['grammar']['html']['en'])}, ex={len(lesson_obj['examples'])}, q={len(lesson_obj['exercises'])}, total={generated_now})")
                break

            log(f"[!] Validation failed on {code} attempt {val_attempts}: {errs}")
            prompt = (
                user_prompt + "\n\nYour previous response failed validation:\n- "
                + "\n- ".join(errs)
                + "\nFix ALL of them now."
            )

        if not saved:
            log(f"[!] Skipping {code} after 3 validation attempts; will retry on next run.")

        time.sleep(PAUSE_SECONDS)

    codes = rebuild_manifest()
    log(f"=== Done. Total lessons available: {len(codes)}/300 ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
