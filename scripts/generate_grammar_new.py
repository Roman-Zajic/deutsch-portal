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
THINKING_LEVEL = os.environ.get("THINKING_LEVEL", "MEDIUM")
MAX_PER_RUN = int(os.environ.get("MAX_LESSONS_PER_RUN", "25"))
PAUSE_SECONDS = float(os.environ.get("PAUSE_SECONDS", "3"))

BASE_DIR = pathlib.Path("data/grammar_new")
TOPICS_PATH = BASE_DIR / "topics.json"
EXAMPLE_PATH = BASE_DIR / "example_lesson.json"
LESSONS_DIR = BASE_DIR / "lessons"
MANIFEST_PATH = BASE_DIR / "manifest.json"

FORBIDDEN_TAG_RE = re.compile(r"<\s*(script|style|iframe|object|embed|svg|img|h1|h2)\b", re.I)
INLINE_STYLE_RE = re.compile(r"\bstyle\s*=", re.I)

SYSTEM_PROMPT = """You are an expert German grammar teacher and bilingual curriculum author (English + Polish) for an adult learner.

You generate ONE Grammar-only lesson as ONE valid JSON object matching the exact schema, quality, tone, HTML structure, and level progression of the gold-standard example provided.

CRITICAL RULES:
1. Output valid JSON ONLY — no markdown fences, no commentary, no listening or speaking sections.
2. Grammar complexity matches the topic's target level (A1, A2, B1, B2, or C1): one focused, accurate rule, no invented rules, note key exceptions.
3. Both grammar.html.en and grammar.html.pl MUST have the EXACT same number of HTML block strings, in the same order (intro <p>, <div class='box rule'>, 2-4 <h3> subtopics, 1-2 <table>s, <div class='box warn'>, <div class='box tip'>, <h3>Quick reference</h3> + <div class='tiles'>). Keep German examples unchanged in Polish; translate all explanations, headings, and table headers into natural Polish.
4. Allowed HTML tags ONLY: h3, h4, p, strong, em, ul, ol, li, table, thead, tbody, tr, th, td, div, span, br, small. Use single quotes on HTML attributes (class='box rule', class='box warn', class='box tip', class='tiles', class='tile', class='de'). NO inline styles, NO h1/h2, NO SVG/images/links.
5. EXAMPLES: EXACTLY 20 items, progressing simple to complex (levels spanning A1 to C2). Every `de` MUST wrap the words demonstrating today's grammar rule in **double asterisks**. No duplicates.
6. EXERCISES: EXACTLY 100 items with the EXACT level split:
   - 10 items with "level": "A2"
   - 20 items with "level": "B1"
   - 40 items with "level": "B2"
   - 20 items with "level": "C1"
   - 10 items with "level": "C2"
   NO `**` in exercises. Do NOT repeat any sentence from examples.
7. VOCABULARY & REGISTER SCALING (VERY IMPORTANT):
   - Every single example and exercise MUST drill ONLY today's grammar rule (even at C1/C2!).
   - The difficulty label (A1/A2/B1/B2/C1/C2) on examples and exercises rates VOCABULARY, SENTENCE LENGTH, AND REGISTER:
     * A1/A2: everyday life, travel, shopping, home, and basic workplace vocabulary; short sentences.
     * B1: varied everyday & office German (news, health, housing, travel, meetings, scheduling, emails).
     * B2: ~65% broad educated German (media, society, work, technology, contracts, environment) and ~35% corporate, business, finance & accounting (budgets, forecasts, invoices, audits, compliance).
     * C1/C2: ~65% formal analytical, editorial, legal & policy German and ~35% senior corporate, finance & regulatory reporting (financial statements, risk provisioning, governance, supervisory board decisions).
   - Do NOT make every B2–C2 sentence about finance; keep topics varied and natural.
   - Ensure `en` and `pl` point to ONE unambiguous `de` answer (never leave ambiguous English "you"—use I/he/she/we or mark `(formal)`/`(informal)`, and Polish `ty`/`Pan/Pani`).
"""


def strip_md(text: str) -> str:
    return re.sub(r"\*\*(.+?)\*\*", r"\1", str(text or "")).strip().lower()


def validate_lesson(obj: dict, topic: dict) -> list[str]:
    errs = []
    if not isinstance(obj, dict):
        return ["Top-level output is not a JSON object."]
    for k in ("lesson", "grammar", "examples", "exercises"):
        if k not in obj:
            errs.append(f"Missing top-level key '{k}'.")
    if "listening" in obj or "speaking" in obj:
        errs.append("Must not include 'listening' or 'speaking' keys.")
    if errs:
        return errs

    l = obj["lesson"]
    if str(l.get("code", "")) != topic["code"]:
        errs.append(f"lesson.code must be '{topic['code']}'.")
    if str(l.get("id", "")) != topic["code"]:
        errs.append(f"lesson.id must be '{topic['code']}'.")
    if l.get("level") != topic["level"]:
        errs.append(f"lesson.level must be '{topic['level']}'.")
    if not isinstance(l.get("title"), dict) or not l["title"].get("en") or not l["title"].get("pl"):
        errs.append("lesson.title must have non-empty 'en' and 'pl'.")

    html = obj["grammar"].get("html", {})
    en_b, pl_b = html.get("en"), html.get("pl")
    if not isinstance(en_b, list) or not isinstance(pl_b, list):
        errs.append("grammar.html.en and grammar.html.pl must be arrays.")
    else:
        if len(en_b) != len(pl_b):
            errs.append(f"grammar.html block count mismatch: en={len(en_b)} vs pl={len(pl_b)}.")
        if len(en_b) < 5:
            errs.append("grammar.html needs at least 5 blocks.")
        for side, blocks in (("en", en_b), ("pl", pl_b)):
            joined = "\n".join(str(b) for b in blocks)
            if FORBIDDEN_TAG_RE.search(joined):
                errs.append(f"grammar.html.{side} contains forbidden HTML tags.")
            if INLINE_STYLE_RE.search(joined):
                errs.append(f"grammar.html.{side} contains inline style attribute.")

    exs = obj["examples"]
    seen_ex = set()
    if not isinstance(exs, list) or len(exs) != 20:
        errs.append(f"examples must have exactly 20 items (got {len(exs) if isinstance(exs, list) else 'non-list'}).")
    else:
        for i, item in enumerate(exs):
            if not all(isinstance(item.get(f), str) and item.get(f).strip() for f in ("de", "en", "pl", "level")):
                errs.append(f"examples[{i}] missing required string field.")
            elif "**" not in item["de"]:
                errs.append(f"examples[{i}].de must wrap rule words in **double asterisks**.")
            seen_ex.add(strip_md(item.get("de", "")))

    qs = obj["exercises"]
    counts = {"A2": 0, "B1": 0, "B2": 0, "C1": 0, "C2": 0}
    if not isinstance(qs, list) or len(qs) != 100:
        errs.append(f"exercises must have exactly 100 items (got {len(qs) if isinstance(qs, list) else 'non-list'}).")
    else:
        for i, item in enumerate(qs):
            if not all(isinstance(item.get(f), str) and item.get(f).strip() for f in ("en", "pl", "de", "level")):
                errs.append(f"exercises[{i}] missing required string field.")
                continue
            if "**" in item["de"]:
                errs.append(f"exercises[{i}].de must not contain **.")
            lv = item["level"]
            if lv not in counts:
                errs.append(f"exercises[{i}].level '{lv}' must be A2/B1/B2/C1/C2.")
            else:
                counts[lv] += 1
            if strip_md(item["de"]) in seen_ex:
                errs.append(f"exercises[{i}] repeats an example sentence.")
        expected = {"A2": 10, "B1": 20, "B2": 40, "C1": 20, "C2": 10}
        if counts != expected:
            errs.append(f"exercises level split mismatch: got {counts}, expected {expected}.")
    return errs


def is_quota_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(tok in msg for tok in ("429", "resource_exhausted", "quota", "rate limit", "too many requests"))


def call_model(client: genai.Client, contents: str) -> dict:
    cfg = types.GenerateContentConfig(
        system_instruction=SYSTEM_PROMPT,
        response_mime_type="application/json",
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
        print("ERROR: HYDROGEN_API_KEY environment variable is not set.", file=sys.stderr)
        return 1

    topics = json.loads(TOPICS_PATH.read_text(encoding="utf-8"))
    example_text = EXAMPLE_PATH.read_text(encoding="utf-8")
    LESSONS_DIR.mkdir(parents=True, exist_ok=True)

    pending = [t for t in topics if not (LESSONS_DIR / f"{t['code']}.json").exists()]
    if not pending:
        print("All 300 lessons are already generated!")
        rebuild_manifest()
        return 0

    client = genai.Client(api_key=api_key)
    generated_now = 0

    for topic in pending[:MAX_PER_RUN]:
        code = topic["code"]
        out_file = LESSONS_DIR / f"{code}.json"
        print(f"=== Generating Lesson {code} ({topic['level']}): {topic['topic_en']} ===")

        user_prompt = (
            f"GOLD-STANDARD REFERENCE LESSON (match this exact JSON schema, tone, HTML formatting, "
            f"and balanced A2-C2 general + business/finance vocabulary mix):\n{example_text}\n\n"
            f"NOW GENERATE A NEW LESSON FOR THIS TOPIC:\n"
            f"- code / id: \"{code}\"\n"
            f"- level: \"{topic['level']}\"\n"
            f"- topic_en: \"{topic['topic_en']}\"\n"
            f"- subtitle (German): \"{topic['term_de']}\"\n"
            f"- vocabFocus: \"General Professional German with Business & Finance Mix (A2–C2)\"\n\n"
            f"Remember: NO listening, NO speaking, exact 20 examples with **highlights**, "
            f"exact 100 exercises (10 A2, 20 B1, 40 B2, 20 C1, 10 C2), mixing ~65% varied everyday/news/work German and ~35% business/finance at B2-C2."
        )

        prompt = user_prompt
        saved = False
        for attempt in range(1, 4):
            try:
                lesson_obj = call_model(client, prompt)
            except Exception as exc:
                if is_quota_error(exc):
                    if attempt == 1:
                        print(f"[!] Rate limit / quota hit on {code} ({exc}). Waiting 15s once...")
                        time.sleep(15)
                        continue
                    print(f"[!] Quota exhausted ({exc}). Stopping cleanly after {generated_now} new lesson(s).")
                    rebuild_manifest()
                    return 0
                print(f"[!] API/JSON error on {code} attempt {attempt}: {exc}")
                time.sleep(5)
                continue

            errs = validate_lesson(lesson_obj, topic)
            if not errs:
                out_file.write_text(json.dumps(lesson_obj, ensure_ascii=False, indent=2), encoding="utf-8")
                generated_now += 1
                saved = True
                print(f"-> Saved {out_file} (total generated this run: {generated_now})")
                break

            print(f"[!] Validation failed on {code} attempt {attempt}: {errs}")
            prompt = (
                user_prompt + "\n\nYour previous JSON failed validation with these errors:\n- "
                + "\n- ".join(errs)
                + "\nFix ALL of them and return ONE valid JSON object."
            )

        if not saved:
            print(f"[!] Skipping {code} after 3 attempts; will retry on next run.")

        time.sleep(PAUSE_SECONDS)

    codes = rebuild_manifest()
    print(f"=== Done. Total lessons available: {len(codes)}/300 ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
