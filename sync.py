#!/usr/bin/env python3
"""
Canvas Dashboard Sync
=====================
Pulls every course, assignment, quiz, discussion, page, and module item from
Canvas via the REST API, classifies each item into the dashboard's seven
content types, and writes dashboard/data.json.

Run locally:    CANVAS_TOKEN=xxx python3 sync.py
Run on Actions: token comes from the CANVAS_TOKEN secret automatically.

Designed to be re-run safely — fully idempotent. Writes data.json atomically
so the dashboard never sees a half-written file.
"""

from __future__ import annotations
import argparse
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo  # stdlib in Python 3.9+

# Naropa / Jennifer are in Boulder. All week math and day-of-week labels must
# be done in local time, NOT UTC. Canvas stores a "11:59 PM Sunday MDT"
# deadline as UTC ("2026-06-01T05:59:59Z") — naive .date() on that gives
# Monday, which puts the item in the wrong week.
LOCAL_TZ = ZoneInfo("America/Denver")
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse

import hashlib

import requests
from bs4 import BeautifulSoup, NavigableString, Tag

# ─────────────────────────────────────────────────────────────────────────────
# Config
# ─────────────────────────────────────────────────────────────────────────────

ROOT = Path(__file__).parent
CONFIG_PATH = ROOT / "config.json"
DATA_PATH = ROOT / "dashboard" / "data.json"
ARCHIVE_DIR = ROOT / "dashboard" / "archive"
UPCOMING_DIR = ROOT / "dashboard" / "upcoming"

# Course color palette — assigned in enrollment order.
PALETTE = [
    {"name": "indigo",     "bar": "#3D4A7C", "tag_bg": "#DDE0EB", "tag_fg": "#38426C"},
    {"name": "teal",       "bar": "#1A7F93", "tag_bg": "#D2E6EA", "tag_fg": "#0F5763"},
    {"name": "sage",       "bar": "#4F8045", "tag_bg": "#DCE9D5", "tag_fg": "#345A2E"},
    {"name": "ochre",      "bar": "#B0832C", "tag_bg": "#F1E5C9", "tag_fg": "#7A5A1C"},
    {"name": "rose",       "bar": "#CB3F77", "tag_bg": "#F4D7E3", "tag_fg": "#8A2A52"},
    {"name": "plum",       "bar": "#8366B4", "tag_bg": "#E2D8F0", "tag_fg": "#5A4683"},
    {"name": "rust",       "bar": "#A24E36", "tag_bg": "#F0DDD2", "tag_fg": "#7A3A28"},
    {"name": "slate",      "bar": "#626E7B", "tag_bg": "#DEE3E8", "tag_fg": "#3F4853"},
]

# Item-type classification keywords.
VIDEO_HINTS = [
    "video", "lecture video", "recorded lecture", "recording",
    "youtube", "vimeo", "zoom recording", "panopto", "kaltura",
    "watch", "screencast",
]
PAPER_HINTS = ["paper", "essay", "term paper", "reflection paper", "final paper"]
EXAM_HINTS = ["midterm", "final exam", "final assessment", "exam", "comprehensive"]

# Catches "DUE by 8/9/26", "DUE 08/09/2026", "Due: 8-9-26" inside item titles —
# professors sometimes bake the real deadline into the title when Canvas's
# due_at field is wrong (Movie Case Paper case in Summer 2026).
TITLE_DUE_RE = re.compile(
    r"\bdue\s*(?:by|on|:)?\s*(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})\b",
    re.IGNORECASE,
)

# Catches "Discussion #5", "Discussion 12", "Disc #3", "Discussion Question #1",
# "Discussion Topic 4". Allows one short word between "discussion" and the number.
# Used as a last-resort week fallback for graded discussions with no due_at.
# "Week 5", "Week 12 (11/7) Group Supervision Discussion", "WEEK 3 —". One of the
# most common Canvas titling conventions, and the professor's own statement of
# which week an item belongs to. Used when the due date is missing or untrustworthy.
WEEK_IN_TITLE_RE = re.compile(r"\bweek\s*#?\s*(\d{1,2})\b", re.IGNORECASE)


def week_from_title(title: str, total_weeks: int) -> int:
    """Return the week number named in a title, or 0 if none/out of range."""
    m = WEEK_IN_TITLE_RE.search(title or "")
    if not m:
        return 0
    n = int(m.group(1))
    return n if 1 <= n <= total_weeks else 0


def sanitize_due(due: datetime | None, semester_start: datetime,
                 total_weeks: int, label: str = "") -> datetime | None:
    """Drop due dates that cannot plausibly belong to this semester.

    Canvas carries due dates forward when a professor copies a course, so a
    Fall 2026 section can arrive stamped with Fall 2022 deadlines (observed:
    CMHC-622E Internship I, 14 discussions). Those are not deadlines — they are
    copy artifacts. Treating them as real is worse than having no date at all:
    week_number() buckets anything earlier than the semester into week 1, which
    silently stacked every week's discussion onto week 1.

    A 30-day margin on each side keeps genuinely-early ("due the Friday before
    classes") and genuinely-late ("final grades") items intact.
    """
    if not due:
        return None
    # Compare calendar dates in Naropa local time: config's start_date is naive
    # while Canvas timestamps are tz-aware, so raw datetime comparison raises.
    margin = timedelta(days=30)
    start_d = _local_date(semester_start)
    due_d = _local_date(due)
    window_start = start_d - margin
    window_end = start_d + timedelta(weeks=total_weeks) + margin
    if window_start <= due_d <= window_end:
        return due
    if label:
        print(f"     ↳ ignoring stale due date {due_d} on {label[:60]!r} "
              f"(outside {window_start}–{window_end})")
    return None


DISCUSSION_NUMBER_RE = re.compile(
    r"\bdiscussion(?:\s+(?:question|topic|prompt|post|thread))?\s*#?\s*(\d{1,2})\b",
    re.IGNORECASE,
)


def parse_due_from_title(title: str) -> datetime | None:
    """Return a datetime parsed from 'DUE by M/D/YY' patterns in a title, or None."""
    if not title:
        return None
    m = TITLE_DUE_RE.search(title)
    if not m:
        return None
    try:
        mo, dy, yr = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if yr < 100:
            yr += 2000
        # Professors mean 11:59 PM Mountain Time when they type "DUE 8/9/26".
        return datetime(yr, mo, dy, 23, 59, 0, tzinfo=LOCAL_TZ)
    except (ValueError, TypeError):
        return None


def reconcile_due(due_at: datetime | None, title: str) -> datetime | None:
    """If the title carries an explicit later deadline (DUE by M/D/YY), prefer it.
    This handles assignments where Canvas's due_at is wrong/default and the prof
    baked the real deadline into the title."""
    title_due = parse_due_from_title(title)
    if not title_due:
        return due_at
    if due_at is None:
        return title_due
    # Only override when the title date is meaningfully later (≥7 days) — that
    # signals a real mismatch rather than a one-day extension.
    if (title_due - due_at).days >= 7:
        return title_due
    return due_at

# Canvas pagination — pull everything.
PER_PAGE = 100

# Terms Canvas can see that we are NOT currently syncing. Populated by
# select_courses(); surfaced in data.json so the dashboard can flag a rollover.
OTHER_TERMS: list[str] = []

# name → {id, start_at, end_at, courses}. Diagnostic for automating rollover.
TERM_META: dict[str, dict] = {}

# A real academic term names a season AND a year ("Fall 2026 Semester").
# Canvas also hands back housekeeping buckets — "Default Term", "(no term)" —
# for library/orientation/permanent enrollments. Those are NOT a new semester;
# treating them as one would pin a false "roll over now" notice to the
# dashboard forever (observed: "Default Term", 2026-08-12).
_SEMESTER_TERM_RE = re.compile(
    r"\b(fall|spring|summer|winter|autumn)\b.*\b(19|20)\d{2}\b"
    r"|\b(19|20)\d{2}\b.*\b(fall|spring|summer|winter|autumn)\b",
    re.IGNORECASE,
)


def _looks_like_semester(term_name: str) -> bool:
    return bool(term_name) and bool(_SEMESTER_TERM_RE.search(term_name))


# ─────────────────────────────────────────────────────────────────────────────
# Data model
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class Item:
    week: int
    courseId: str
    type: str         # reading | video | lecture | discussion | paper | assignment | quiz | exam
    title: str
    detail: str = ""
    due: str = "—"    # short day-of-week e.g. "Thu"
    due_date: str | None = None  # ISO date for sorting
    link: str = ""
    points: float | None = None
    canvas_id: str = ""           # stable id from Canvas — used to preserve check-off state
    source: str = ""              # which Canvas object: assignment | quiz | discussion | page | module_item
    is_overview: bool = False     # weekly-summary page → pinned to top of its week column
    summary: str = ""             # short excerpt for overview rows (first ~180 chars of body text)
    submitted: bool = False       # Canvas reports a submission for this item — render as auto-done
    # Canvas target this item ACTUALLY points at, recorded at build time.
    # A module item's html_url is an opaque /modules/items/N redirect that does
    # not name its destination, so it can only be resolved while Canvas still
    # answers. Naropa will revoke access after graduation (~May 2027), and on
    # that day an unresolved redirect is unrecoverable. Recording it here makes
    # the board re-pointable at the Drive archive later, offline.
    # Shapes: "file:<course>:<id>" | "page:<course>:<slug>" |
    #         "assignment:<course>:<id>" | "discussion:<course>:<id>" | "external:<url>"
    canvas_target: str = ""


@dataclass
class Course:
    id: str           # internal id, "c<canvas id>"
    canvas_id: int
    code: str
    name: str
    instructor: str
    zoom_url: str = ""  # Naropa's "Online Events" tab URL (Zoom integration)
    palette: dict = field(default_factory=dict)
    canvas_url: str = ""


# ─────────────────────────────────────────────────────────────────────────────
# Canvas API client
# ─────────────────────────────────────────────────────────────────────────────

class Canvas:
    def __init__(self, base_url: str, token: str):
        self.base = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {token}",
            "Accept": "application/json+canvas-string-ids, application/json",
        })

    def _get(self, path: str, params: dict | None = None) -> Any:
        """Single GET, returns parsed Response. Retries on 429 + transient 5xx
        with exponential backoff. Honors Canvas's Retry-After hint if present."""
        url = path if path.startswith("http") else f"{self.base}/api/v1{path}"
        max_attempts = 4
        for attempt in range(max_attempts):
            try:
                r = self.session.get(url, params=params, timeout=30)
            except (requests.ConnectionError, requests.Timeout) as e:
                # Transient network glitch — retry
                if attempt == max_attempts - 1:
                    raise
                wait = 2 ** attempt
                print(f"  ↻ network error ({e.__class__.__name__}); retrying in {wait}s")
                time.sleep(wait)
                continue
            if r.status_code == 401:
                # Canvas puts the REAL expiry in the 401 body — surface it, since
                # config.json's token_expires is only as good as what was typed in.
                detail = ""
                try:
                    errs = (r.json() or {}).get("errors") or []
                    for e in errs:
                        if e.get("expired_at"):
                            detail = f"   Canvas says this token expired at: {e['expired_at']}\n"
                        elif e.get("message"):
                            detail = f"   Canvas says: {e['message']}\n"
                except Exception:
                    pass
                raise SystemExit(
                    "❌ Canvas rejected the token (401 Unauthorized).\n"
                    f"{detail}"
                    "   Regenerate: https://naropa.instructure.com/profile/settings\n"
                    "     → Approved Integrations → + New Access Token\n"
                    "   Then: (1) update the CANVAS_TOKEN secret in GitHub, and\n"
                    "         (2) copy the EXACT expiry Canvas displays into\n"
                    "             config.json → token_expires (do NOT estimate it —\n"
                    "             Naropa's actual cap has been ~60 days, not 120)."
                )
            # 429 Too Many Requests OR 5xx server hiccup → retry
            if r.status_code == 429 or 500 <= r.status_code < 600:
                if attempt == max_attempts - 1:
                    r.raise_for_status()
                # Canvas sometimes returns Retry-After in seconds; fall back to backoff
                retry_after = r.headers.get("Retry-After")
                try:
                    wait = int(retry_after) if retry_after else 2 ** attempt
                except ValueError:
                    wait = 2 ** attempt
                print(f"  ↻ HTTP {r.status_code}; retrying in {wait}s")
                time.sleep(wait)
                continue
            r.raise_for_status()
            return r
        return r

    def paginate(self, path: str, params: dict | None = None) -> Iterable[dict]:
        """Yield all items across paginated Canvas responses."""
        params = {**(params or {}), "per_page": PER_PAGE}
        url = f"{self.base}/api/v1{path}"
        while url:
            r = self._get(url, params=params)
            data = r.json()
            if isinstance(data, list):
                yield from data
            else:
                yield data
                return
            # Canvas uses Link headers for pagination
            next_url = None
            link = r.headers.get("Link", "")
            for part in link.split(","):
                if 'rel="next"' in part:
                    next_url = part.split(";")[0].strip(" <>")
            url = next_url
            params = None  # already in next_url


# ─────────────────────────────────────────────────────────────────────────────
# Classification
# ─────────────────────────────────────────────────────────────────────────────

def lower(s: str | None) -> str:
    return (s or "").lower()


def classify_assignment(a: dict) -> str:
    """Decide what an Assignment object represents.

    Precedence (most specific → least):
      1. discussion-typed submission        → discussion
      2. title says "discussion" + paper keyword IN TITLE + upload type → paper
         (rare: a paper assignment that happens to be titled "discussion …")
      3. title says "discussion"            → discussion
      4. exam hints / high-stakes final     → exam
      5. quiz submission                    → quiz
      6. paper hints in title or desc       → paper
      7. fallback                            → assignment
    """
    name = lower(a.get("name"))
    desc = lower(a.get("description") or "")
    points = a.get("points_possible") or 0
    submission_types = a.get("submission_types") or []
    title_has_discussion = "discussion" in name
    title_has_paper = any(h in name for h in PAPER_HINTS)

    # 1. Canvas-native graded discussion
    if "discussion_topic" in submission_types:
        return "discussion"

    # 2. Edge case: title says "discussion" but it's actually a paper upload
    if title_has_discussion and title_has_paper and (
        "online_upload" in submission_types or "online_text_entry" in submission_types
    ):
        return "paper"

    # 3. Title says "discussion" → trust the title
    if title_has_discussion:
        return "discussion"

    # 4. Exam check
    if any(h in name for h in EXAM_HINTS):
        return "exam"
    if points >= 100 and ("final" in name or "midterm" in name):
        return "exam"

    # 5. Quiz-as-assignment
    if "online_quiz" in submission_types:
        return "quiz"

    # 6. Paper check
    if "online_upload" in submission_types or "online_text_entry" in submission_types:
        if title_has_paper or any(h in desc for h in PAPER_HINTS[:3]):
            return "paper"

    return "assignment"


SECTION_DIVIDER_RE = re.compile(
    r"^(week|module|unit)\s*\d+\s*[:\-—]?\s*(assignments?|overview|index|home|materials?|resources?)?$",
    re.IGNORECASE,
)


def classify_module_item(item: dict, content: dict | None = None) -> str | None:
    """Decide what a ModuleItem (page/file/external_url) represents. Returns None to skip."""
    item_type = item.get("type", "")
    title = lower(item.get("title"))
    url = lower(item.get("external_url") or item.get("html_url") or "")

    if item_type in ("Assignment", "Quiz", "Discussion"):
        return None  # handled by their own endpoints, skip to avoid duplicates

    if item_type == "SubHeader":
        return None

    if SECTION_DIVIDER_RE.match((item.get("title") or "").strip()):
        return None

    # Video detection — strongest signal first
    if any(h in title for h in VIDEO_HINTS):
        return "video"
    if any(domain in url for domain in ["youtube.com", "youtu.be", "vimeo.com", "panopto", "kaltura", "zoom.us/rec"]):
        return "video"

    # Everything else that's content → reading
    if item_type in ("Page", "File", "ExternalUrl", "ExternalTool"):
        return "reading"

    return None


# ─────────────────────────────────────────────────────────────────────────────
# Page-body expansion (Story 3+5)
# ─────────────────────────────────────────────────────────────────────────────
#
# Canvas Page module items often contain a flat list of readings or a bulleted
# list of videos. We fetch the page body HTML and extract one Item per
# reading/video so they each get their own checkbox on the dashboard.

OVERVIEW_TITLE_RE = re.compile(
    r"(overview|this\s*week.?s?\s*(topics|practice)|introduction\s+to\s+(the\s+)?week|"
    r"week\s+\d+\s+(overview|intro|introduction)|home|welcome)",
    re.IGNORECASE,
)

def _extract_summary(html: str, limit: int = 180) -> str:
    """Strip tags and return the first ~limit chars of visible text."""
    if not html:
        return ""
    soup = BeautifulSoup(html, "html.parser")
    text = _normalize_text(soup.get_text(separator=" "))
    if not text:
        return ""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    # Trim back to last word boundary
    sp = cut.rfind(" ")
    if sp > 60:
        cut = cut[:sp]
    return cut + "…"


VIDEO_HOSTS = ("youtube.com", "youtu.be", "vimeo.com", "panopto", "kaltura", "zoom.us/rec")

# Cache resolved video titles for the run — many pages link the same video
_VIDEO_TITLE_CACHE: dict[str, str] = {}


def fetch_video_title(url: str) -> str | None:
    """For YouTube/Vimeo URLs, hit the free oEmbed endpoint to get the real
    video title. Returns None on failure. ~200ms per call, no auth required."""
    if not url:
        return None
    if url in _VIDEO_TITLE_CACHE:
        return _VIDEO_TITLE_CACHE[url] or None
    u = url.lower()
    try:
        if "youtube.com" in u or "youtu.be" in u:
            resp = requests.get(
                "https://www.youtube.com/oembed",
                params={"url": url, "format": "json"},
                timeout=10,
            )
        elif "vimeo.com" in u:
            resp = requests.get(
                "https://vimeo.com/api/oembed.json",
                params={"url": url},
                timeout=10,
            )
        else:
            return None
        if resp.status_code != 200:
            _VIDEO_TITLE_CACHE[url] = ""
            return None
        title = (resp.json() or {}).get("title")
        title = _normalize_text(title or "")
        _VIDEO_TITLE_CACHE[url] = title
        return title or None
    except Exception:
        _VIDEO_TITLE_CACHE[url] = ""
        return None

# Slide-deck / lecture-material hints — looked for in titles AND filenames.
LECTURE_HINTS_RE = re.compile(
    r"\b(slides?|powerpoint|ppt|pptx|keynote|deck|lecture\s+notes?)\b",
    re.IGNORECASE,
)

# Section headings that mean "what follows is a deliverable to track"
DELIVERABLE_SECTIONS = re.compile(
    r"^(readings?|required reading|assigned reading|recommended|videos?|"
    r"lectures?|resources?|files?|slides?|materials?)\b",
    re.IGNORECASE,
)
# Sections to drop — class discussion prompts, agenda, etc.
IGNORE_SECTIONS = re.compile(
    r"^(discussion (questions?|topics?|prompts?)|class topics?|agenda|schedule|notes?)\b",
    re.IGNORECASE,
)

# Page-title patterns that signal "container page" — the page exists only to
# list other deliverables. If parsing yields zero children, drop the page itself
# rather than emit it as a phantom reading row.
# Administrative / reference pages. Expanding these floods the board with
# contact details, policy links and bibliography entries — 38 of 231 items on
# the Fall 2026 board came from six such pages. They stay on the board as a
# single row each (still one click away) but are never exploded into tasks.
ADMIN_PAGE_TITLE_RE = re.compile(
    r"\b(instructor information|advisor contact|contact information|faculty information|"
    r"help and support|technical support|academic polic|program polic|exception to)\b",
    re.IGNORECASE,
)
# NOT administrative, despite sounding like it: "Online Sourcebook" is where
# several professors park the actual course readings (Jung PDFs, case
# conceptualization templates). Skipping it by title dropped 22 real items.

# Zoom join links found while expanding page bodies. They are rejected as
# ITEMS (a meeting room is not a task) but must not be discarded outright —
# they are exactly what adopt_zoom_from_items needs for the course card.
# Regression 2026-08-27: filtering them from items silently removed the Zoom
# button this same discovery had restored the day before.
ZOOM_CANDIDATES: dict[str, str] = {}   # course internal id → first join URL

# Stock-image and icon credits. These appear on "References" pages as
# attribution links and are never coursework — a far better signal than the
# page title, which can legitimately hold assigned citations.
CREDIT_DOMAINS = (
    "pixabay.com", "thenounproject.com", "unsplash.com", "pexels.com",
    "shutterstock.com", "flaticon.com", "freepik.com", "istockphoto.com",
)

# Link targets that are never an assignment, however they are labelled.
NON_TASK_LINK_RE = re.compile(r"^(mailto:|tel:|sms:|skype:)", re.IGNORECASE)
ZOOM_JOIN_RE = re.compile(r"zoom\.us/(?:j|my|meeting|s|wc)/", re.IGNORECASE)


CONTAINER_PAGE_TITLE_RE = re.compile(
    r"\b(resources?|materials?|optional learning|readings? and|"
    r"presentation for week|files|slides|assignments?)\b",
    re.IGNORECASE,
)

# Strip URLs out of a text fragment so we can use the surrounding words as title
URL_IN_TEXT_RE = re.compile(r"https?://\S+")


def _normalize_text(s: str) -> str:
    """Collapse whitespace, strip NBSP, trim."""
    return re.sub(r"\s+", " ", (s or "").replace(" ", " ")).strip()


def _looks_like_heading(p: Tag) -> bool:
    """A <p> ending in ':', short, with no <a>, behaves like a section heading."""
    if p.find("a"):
        return False
    text = _normalize_text(p.get_text())
    return bool(text) and len(text) <= 80 and text.endswith(":")


def _readable_title_from_url(href: str, page_title: str = "") -> str:
    """Build a human-readable title for a link whose visible text is unusable
    (a bare URL, or something like "Link"). Prefers the file name, then the
    page the link came from, then the domain."""
    # A Zoom recording link is a random token; "407mHU50Al47wq6aXHL…" told her nothing.
    if re.search(r"zoom\.us/rec(ording)?/", href or ""):
        return f"{page_title.strip()} — Zoom recording" if page_title.strip() else "Zoom recording"
    try:
        parsed = urlparse(href)
    except Exception:
        return ""
    last = (parsed.path.rstrip("/").rsplit("/", 1) or [""])[-1]
    last = re.sub(r"\.(pdf|docx?|pptx?|xlsx?|aspx?|html?)$", "", last, flags=re.IGNORECASE)
    last = re.sub(r"[-_+]+", " ", last).strip()
    if last and not last.isdigit() and len(last) >= 5:
        return _normalize_text(last).title() if last.islower() else _normalize_text(last)
    host = (parsed.netloc or "").replace("www.", "")
    if page_title:
        return f"{_normalize_text(page_title)} — link" + (f" ({host})" if host else "")
    return f"Link ({host})" if host else ""


def _trim_prose_title(text: str, limit: int = 70) -> str:
    """Reduce a sentence to a scannable label, keeping the leading clause."""
    t = _normalize_text(text).rstrip(".,;:")
    for sep in (" — ", " – ", ": ", ", which ", ", that ", ". "):
        if sep in t:
            t = t.split(sep)[0]
            break
    if len(t) > limit:
        t = t[:limit].rsplit(" ", 1)[0] + "…"
    return t


def _classify_link_type(href: str, title: str = "") -> str:
    h = (href or "").lower()
    if any(host in h for host in VIDEO_HOSTS):
        return "video"
    # Slide decks / PowerPoint files → lecture (check both filename and visible title)
    if LECTURE_HINTS_RE.search(h) or LECTURE_HINTS_RE.search(title or ""):
        return "lecture"
    return "reading"


def _title_from_li_with_link(li: Tag, a: Tag) -> str:
    """For an <li> like 'Thomas Szaz <a>https://youtu.be/...</a>',
    prefer the <li>'s text minus the URL; fall back to <a>'s text."""
    a_text = _normalize_text(a.get_text())
    li_text = _normalize_text(li.get_text())
    # If <a>'s visible text IS the URL, use the surrounding li text
    if a_text.startswith("http"):
        without_url = URL_IN_TEXT_RE.sub("", li_text).strip(" -–—:•")
        if without_url:
            return _normalize_text(without_url)
    return a_text or li_text or "Untitled link"


def fetch_page_body(canvas: Canvas, course_canvas_id: int, page_url: str) -> str | None:
    """Fetch a Canvas Page's HTML body. Returns None on 404/error."""
    try:
        resp = canvas._get(f"/courses/{course_canvas_id}/pages/{page_url}")
        return (resp.json() or {}).get("body")
    except requests.HTTPError as e:
        if getattr(e.response, "status_code", None) == 404:
            return None
        print(f"  ⚠ page fetch {page_url}: {e}")
        return None


def _looks_like_prose(text: str) -> bool:
    """A reading title is a noun phrase. Reject anything that looks like a
    sentence fragment, greeting, or instruction."""
    if not text:
        return True
    if len(text) < 4 or len(text) > 200:
        return True
    # Reading titles don't end with sentence punctuation
    if text[-1] in ".!?,;":
        return True
    # Greetings, instructions
    if re.match(
        r"^(hi|hello|hey|dear|welcome|please|note|reminder|important|"
        r"if you|when you|you (will|should|can|may)|in studio|"
        r"based on|why is|how (do|does|can|could)|what (is|are|do|does))\b",
        text,
        re.IGNORECASE,
    ):
        return True
    # Multiple sentences (mid-text period followed by space + capital) → prose
    if re.search(r"[a-z]\. [A-Z]", text):
        return True
    return False


def _dedupe_key(text: str) -> str:
    """Normalize a title for dedupe: lowercase, drop all non-alphanumerics."""
    return re.sub(r"[^a-z0-9]+", "", (text or "").lower())


def expand_page_body(html: str, page_title: str = "", course_key: str = "") -> list[tuple[str, str, str]]:
    """Parse a Canvas page body and return [(type, title, link), ...].

    Walks the DOM top-to-bottom, tracking the current section (most recent
    heading-like text). Plain-text items (no <a> link) only emit when we're
    inside a "deliverable" section heading (Readings, Videos, Resources, etc.)
    OR when the page title itself is deliverable (e.g. "Readings and
    Presentation for Week 1" — then the whole page is one big deliverable
    section). Linked items emit regardless of section context.
    """
    if not html or not html.strip():
        return []
    soup = BeautifulSoup(html, "html.parser")
    out: list[tuple[str, str, str]] = []
    # If the page title itself names a deliverable section, treat the whole
    # page as if it were under that heading (handles "Readings and Presentation
    # for Week 1" — no internal headings, just paragraphs of readings).
    page_title_is_deliverable = bool(
        page_title and DELIVERABLE_SECTIONS.search(page_title)
    )
    current_section = page_title if page_title_is_deliverable else ""

    def section_is_ignore() -> bool:
        return bool(current_section) and bool(IGNORE_SECTIONS.match(current_section))

    def section_is_deliverable() -> bool:
        return bool(current_section) and bool(DELIVERABLE_SECTIONS.search(current_section))

    def emit_link(a: Tag, fallback_title: str = "") -> None:
        href = a.get("href") or ""
        if not href or href.startswith("#"):
            return
        # An email address, phone number or Zoom room is contact information,
        # not something to check off. (Zoom rooms are surfaced on the course
        # card instead — see adopt_zoom_from_items.)
        if ZOOM_JOIN_RE.search(href):
            # Not an item — but route it to the course card.
            if course_key:
                ZOOM_CANDIDATES.setdefault(course_key, href)
            return
        if NON_TASK_LINK_RE.match(href):
            return
        if any(dom in href.lower() for dom in CREDIT_DOMAINS):
            return   # stock-photo / icon attribution, not coursework
        title = _normalize_text(a.get_text()) or fallback_title or href
        # Use the <a>'s "title" attribute for file links (Canvas puts the filename there)
        if a.get("title") and (not title or title.startswith("http")):
            title = _normalize_text(a["title"])
        if title.startswith("http"):
            # raw URL as text — try the surrounding <li> text
            li = a.find_parent("li")
            if li:
                surround = URL_IN_TEXT_RE.sub("", _normalize_text(li.get_text())).strip(" -–—:•")
                if surround:
                    title = surround
        # A title Jennifer can't read is not a usable task. For video hosts ask
        # oEmbed for the real title; otherwise derive one from the file name,
        # the page the link sits on, or the domain.
        if title.startswith("http") or len(title.strip()) < 5:
            resolved = fetch_video_title(href)
            title = resolved or _readable_title_from_url(href, page_title) or title
        # Prose caught in link text ("Watch the video below, which provides…")
        # is narration, not an item title. Trim it to something scannable.
        if _looks_like_prose(title):
            title = _trim_prose_title(title)
        out.append((_classify_link_type(href, title), title, href))

    # Iterate top-level children, but also recurse into <ul>/<ol>
    def walk(nodes: Iterable) -> None:
        nonlocal current_section
        for node in nodes:
            if isinstance(node, NavigableString):
                continue
            if not isinstance(node, Tag):
                continue
            name = node.name.lower()

            # Headings
            if name in ("h1", "h2", "h3", "h4"):
                # An <h2> can wrap a single file link — emit that link, treat heading as new section
                links = node.find_all("a")
                if links:
                    for a in links:
                        if not section_is_ignore():
                            emit_link(a)
                current_section = _normalize_text(node.get_text())
                continue

            if name == "p":
                if _looks_like_heading(node):
                    current_section = _normalize_text(node.get_text())
                    continue
                if section_is_ignore():
                    continue
                links = node.find_all("a")
                if links:
                    for a in links:
                        emit_link(a)
                else:
                    text = _normalize_text(node.get_text())
                    if section_is_deliverable() and not _looks_like_prose(text):
                        kind = "lecture" if LECTURE_HINTS_RE.search(text) else "reading"
                        out.append((kind, text, ""))
                continue

            if name in ("ul", "ol"):
                for li in node.find_all("li", recursive=False):
                    if section_is_ignore():
                        continue
                    links = li.find_all("a")
                    if links:
                        for a in links:
                            emit_link(a, fallback_title=_title_from_li_with_link(li, a))
                    else:
                        text = _normalize_text(li.get_text())
                        # Treat li ending in ':' as a sub-heading (skip, but don't reset section)
                        if not text or text.endswith(":"):
                            continue
                        if section_is_deliverable() and not _looks_like_prose(text):
                            kind = "lecture" if LECTURE_HINTS_RE.search(text) else "reading"
                            out.append((kind, text, ""))
                continue

            if name == "a":
                if not section_is_ignore():
                    emit_link(node)
                continue

            # Recurse for <div>, <span>, etc.
            if node.contents:
                walk(node.contents)

    walk(soup.children)

    # Drop blanks and obvious noise
    cleaned = []
    seen_in_page = set()
    for typ, title, link in out:
        t = _normalize_text(title)
        if not t or t in {" ", "•", "-"}:
            continue
        if t.endswith(":") and len(t) <= 80:  # leftover heading caught somewhere
            continue
        key = t.lower()
        if key in seen_in_page:
            continue
        seen_in_page.add(key)
        cleaned.append((typ, t, link))
    return cleaned


def page_child_id(page_id: int | str, title: str) -> str:
    """Stable id for a page-derived item, based on page id + title hash."""
    h = hashlib.md5(_normalize_text(title).lower().encode("utf-8")).hexdigest()[:8]
    return f"page_child:{page_id}:{h}"


# ─────────────────────────────────────────────────────────────────────────────
# Week math
# ─────────────────────────────────────────────────────────────────────────────

def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        # Canvas returns Z-suffixed ISO 8601
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def _local_date(d: datetime):
    """Return d's calendar date in Naropa local time. Strips tz if present."""
    if d.tzinfo is not None:
        return d.astimezone(LOCAL_TZ).date()
    return d.date()


def week_number(due: datetime | None, semester_start: datetime, total_weeks: int) -> int:
    if not due:
        return 0  # "unscheduled" bucket
    days = (_local_date(due) - _local_date(semester_start)).days
    if days < 0:
        return 1  # pre-semester item — bucket into week 1
    wk = days // 7 + 1
    return min(max(wk, 1), total_weeks)


def due_day_short(due: datetime | None) -> str:
    if not due:
        return "—"
    if due.tzinfo is not None:
        return due.astimezone(LOCAL_TZ).strftime("%a")
    return due.strftime("%a")


# ─────────────────────────────────────────────────────────────────────────────
# Sync
# ─────────────────────────────────────────────────────────────────────────────

def load_config() -> dict:
    if not CONFIG_PATH.exists():
        raise SystemExit(f"❌ Missing {CONFIG_PATH}. Copy config.example.json to config.json and edit.")
    with CONFIG_PATH.open() as f:
        return json.load(f)


def get_token(cfg: dict) -> str:
    # Priority: env var (Actions secret), then config file (local dev convenience).
    token = os.environ.get("CANVAS_TOKEN") or cfg.get("canvas_token", "")
    if not token or token.startswith("<"):
        raise SystemExit(
            "❌ No Canvas token found.\n"
            "   Local dev: put it in config.json under 'canvas_token'\n"
            "   GitHub Actions: add it as the CANVAS_TOKEN repo secret"
        )
    return token


def _monday_of(d: datetime) -> str:
    """Snap a term start to the Monday of its week, in Naropa local time."""
    local = d.astimezone(LOCAL_TZ).date() if d.tzinfo else d.date()
    return (local - timedelta(days=local.weekday())).isoformat()


def derive_semester(term_name: str, meta: dict) -> dict | None:
    """Build a semester config block from Canvas's own term metadata.

    Everything the old manual checklist asked a human to type is already in the
    term object: the exact name, the start date, and the length. Returns None if
    Canvas didn't give us dates to work from.
    """
    start = parse_iso(meta.get("start_at"))
    if not start:
        return None
    end = parse_iso(meta.get("end_at"))
    if end:
        days = (end.astimezone(LOCAL_TZ).date() - start.astimezone(LOCAL_TZ).date()).days
        weeks = max(1, min(20, round(days / 7)))
    else:
        weeks = 16  # sane default for a term with no end date published
    # "Fall 2026 Semester" → "Fall 2026" for the dashboard headline
    display = re.sub(r"\s*\bsemester\b\s*$", "", term_name, flags=re.IGNORECASE).strip()
    return {
        "name": display or term_name,
        "start_date": _monday_of(start),
        "weeks": weeks,
        "canvas_term_name": term_name,
    }


def pick_active_term(cfg: dict) -> tuple[str, dict] | None:
    """Choose which term the board should show, from TERM_META.

    Three rules, each protecting against a specific failure:

    1. FORWARD ONLY. A candidate must start strictly later than the term we're
       already showing. Without this, a configured-but-not-yet-started term
       (e.g. pointing at Fall in mid-August) would be "corrected" back to the
       older term that has started — archiving and un-archiving on every run.

    2. EARLY ACCESS. A term that hasn't started yet still qualifies once the
       CURRENT term is finished or nearly finished (within `rollover_grace_days`,
       default 14). That lets Jennifer start on next semester's coursework as
       soon as professors publish it, without a Spring shell hijacking the board
       in the middle of Fall.

    3. Content is checked by the caller (`rollover_min_items`), so a published
       but empty term can never replace a working board.
    """
    now = datetime.now(timezone.utc)
    # rollover_grace_days is retained only to warn that it no longer widens the
    # window; silently ignoring a config key someone set is its own failure.
    grace_days = int(cfg.get("rollover_grace_days", 0))
    if grace_days:
        print(f"  ⚠ rollover_grace_days={grace_days} is no longer honoured: an "
              f"incoming term must have STARTED, or the current term must have ENDED.")

    # "What are we showing now?" comes from the last committed data.json, NOT
    # config.json. data.json is rewritten every run, so it always reflects
    # reality after a rollover; config.json's semester block is only a seed for
    # the very first run (or when auto_rollover is off). Reading config here
    # would re-fire the rollover on every subsequent run and archive the CURRENT
    # semester as though it were the outgoing one.
    current_name = (cfg.get("semester") or {}).get("canvas_term_name")
    if cfg.get("auto_rollover", True) and DATA_PATH.exists():
        try:
            prev = json.loads(DATA_PATH.read_text())
            prev_term = (prev.get("semester") or {}).get("canvas_term_name")
            if prev_term:
                current_name = prev_term
        except Exception:
            pass
    current_meta = TERM_META.get(current_name) or {}
    current_start = parse_iso(current_meta.get("start_at"))
    current_end = parse_iso(current_meta.get("end_at"))
    # Brooks's guardrail (1), restated at the rollover call site, is "only
    # switch once the new term has STARTED". An earlier "early access" window
    # weakened this to "or the current term is nearly finished", and on
    # 2026-12-07 that archived Fall 2026 — five active courses, finals a week
    # away — in favour of a Spring 2027 licensure companion whose first due date
    # was 2027-01-18. The board Jennifer actually uses went read-only during the
    # heaviest week of her term.
    #
    # The legitimate case the window was for is the GAP between semesters: the
    # old term is over, the new one has not opened yet, and she wants to get a
    # head start. That case needs the current term to have genuinely ENDED, not
    # to be nearly over. Looking ahead at a term that has not started is what
    # the semester picker is for; it must not cost her the current board.
    current_ended = (current_end is not None) and (now >= current_end)
    current_wrapping_up = current_ended

    candidates: list[tuple[datetime, str, dict]] = []
    for name, meta in TERM_META.items():
        if name == current_name or not _looks_like_semester(name) or not meta.get("courses"):
            continue
        start = parse_iso(meta.get("start_at"))
        if not start:
            continue
        if current_start and start <= current_start:
            continue                      # rule 1: never roll backward
        if start <= now or current_ended:   # rule 2 — STARTED, or current term over
            candidates.append((start, name, meta))

    if not candidates:
        return []
    candidates.sort(key=lambda t: t[0])
    # Return EVERY candidate in start order, not just the first.
    #
    # This used to return candidates[0] alone, and the caller dropped the whole
    # rollover if that one term was too thin. On 2026-12-22 that would have
    # bitten: Jennifer is in a "Winter 2026 Mini Semester" (starts 12-10, one
    # course, currently an empty shell) which sorts AHEAD of Spring 2027
    # (01-11). An empty Winter would have blocked Spring from ever being
    # considered, and a Winter that published 15 items would have handed the
    # board to a one-course intersession. "Too thin to be the board" is a
    # reason to try the next term, not to stop looking.
    out = []
    for _start, name, meta in candidates:
        derived = derive_semester(name, meta)
        if derived:
            out.append((name, derived))
    return out


def fetch_raw_courses(canvas: Canvas, cfg: dict,
                      states: tuple[str, ...] = ("active", "invited_or_pending")) -> list[dict]:
    """Fetch active courses once and record term metadata. Exclusions are applied
    here so admin pseudo-courses can't masquerade as 'a new semester started'."""
    print("→ Fetching courses…")
    # A next-semester course that Canvas already shows the student is NOT
    # returned by enrollment_state=active until the term opens — the enrollment
    # sits in invited/pending. Fetch both so an upcoming term becomes visible to
    # the rollover logic as soon as it's real. (Observed 2026-08-12: Fall 2026
    # courses were browsable in Canvas but absent from the active-only fetch.)
    raw: list[dict] = []
    seen_ids: set[str] = set()
    states_by_term: dict[str, set[str]] = {}
    for state in states:
        try:
            batch = list(canvas.paginate("/courses", {
                "enrollment_state": state,
                "include[]": ["term", "teachers"],
            }))
        except requests.HTTPError as e:
            print(f"  ⚠ course fetch ({state}): {e}")
            continue
        for c in batch:
            nm = (c.get("term") or {}).get("name")
            if nm:
                states_by_term.setdefault(nm, set()).add(state)
            cid = str(c.get("id"))
            if cid in seen_ids:
                continue
            seen_ids.add(cid)
            c["_enrollment_state"] = state
            raw.append(c)

    excluded_ids = set(cfg.get("excluded_course_ids", []))
    raw = [c for c in raw if c.get("id") not in excluded_ids and str(c.get("id")) not in excluded_ids]

    TERM_META.clear()
    for c in raw:
        t = c.get("term") or {}
        nm = t.get("name")
        if not nm:
            continue
        TERM_META.setdefault(nm, {
            "id": t.get("id"),
            "start_at": t.get("start_at"),
            "end_at": t.get("end_at"),
            "courses": 0,
            "enrollment_states": sorted(states_by_term.get(nm, [])),
        })
        TERM_META[nm]["courses"] += 1
    for nm in sorted(TERM_META):
        m = TERM_META[nm]
        print(f"  ℹ term: {nm}  courses={m['courses']}  "
              f"enrollment={'/'.join(m.get('enrollment_states') or ['?'])}  "
              f"start={m.get('start_at')}")
    return raw


def _stable_palettes(ids: list[int]) -> dict[int, dict]:
    """A colour per course that does not change when another course appears.

    Courses already on the published board keep their colour; new ones take the
    first colour not in use."""
    published: dict[int, str] = {}
    try:
        for c in json.loads(DATA_PATH.read_text()).get("courses") or []:
            if not c.get("unpublished"):
                published[int(c["canvas_id"])] = c.get("color_bar") or ""
    except Exception:
        pass
    by_bar = {p["bar"]: p for p in PALETTE}
    out = {i: by_bar[published[i]] for i in ids if published.get(i) in by_bar}
    used = {p["bar"] for p in out.values()}
    for i in ids:
        if i in out:
            continue
        free = [p for p in PALETTE if p["bar"] not in used]
        out[i] = free[0] if free else PALETTE[len(out) % len(PALETTE)]
        used.add(out[i]["bar"])
    return out


def select_courses(canvas: Canvas, cfg: dict, raw: list[dict] | None = None,
                   term_override: str | None = None) -> list[Course]:
    """Filter the fetched courses to one term and build Course objects."""
    if raw is None:
        raw = fetch_raw_courses(canvas, cfg)

    term_filter = term_override or cfg.get("semester", {}).get("canvas_term_name")

    OTHER_TERMS.clear()
    OTHER_TERMS.extend(t for t in sorted(TERM_META)
                       if t != term_filter and _looks_like_semester(t))
    if OTHER_TERMS:
        print(f"  ℹ other terms visible: {', '.join(OTHER_TERMS)}")

    if term_filter:
        raw = [c for c in raw if (c.get("term") or {}).get("name") == term_filter]

    # Optional manual override of which courses to include
    included_ids = cfg.get("included_course_ids")
    if included_ids:
        included_ids = {str(x) for x in included_ids}
        raw = [c for c in raw if str(c.get("id")) in included_ids]

    instructor_overrides = cfg.get("instructor_overrides", {})
    palettes = _stable_palettes([int(c["id"]) for c in raw])
    courses = []
    for c in raw:
        teachers = c.get("teachers") or []
        instructor = teachers[0].get("display_name") if teachers else ""
        # Allow config to override wrong/multiple-teacher courses
        course_code_base = c.get("course_code", "").split(".")[0]
        instructor = instructor_overrides.get(course_code_base, instructor)
        zoom_url = _find_zoom_tab_url(canvas, int(c["id"]))
        if not zoom_url:
            print(f"  ℹ no Zoom link found anywhere in {c.get('course_code','?').split('.')[0]} "
                  f"(checked nav tab, front page, syllabus, announcements, pages)")
        courses.append(Course(
            # Keyed on Canvas's own id, never on list position. "course2" meant a
            # different course as soon as one was added or dropped, which moved
            # her collapsed columns and her "Update Hours" check-offs with it.
            id=f"c{int(c['id'])}",
            canvas_id=int(c["id"]),
            code=c.get("course_code", "").split(".")[0],  # strip ".2026SU" suffix
            name=clean_course_name(c.get("name", "")),
            instructor=instructor,
            palette=palettes[int(c["id"])],
            canvas_url=f"{canvas.base}/courses/{c['id']}",
            zoom_url=zoom_url,
        ))
    print(f"  ✓ {len(courses)} active course(s): {', '.join(c.code for c in courses)}")
    return courses


def _find_zoom_tab_url(canvas: Canvas, course_id: int) -> str:
    """Find the Zoom/conferencing URL for a course.

    Three-pass search (fastest → most expensive):
      1. Canvas navigation tab labelled 'Online Events', 'Zoom', 'Conferences', etc.
      2. Course front page HTML — scan for zoom.us meeting links.
      3. Canvas Pages whose title contains 'instructor', 'contact', 'professor',
         'syllabus', or 'zoom' — scan each for a meeting link.
    """
    # ── 1. Navigation tab ────────────────────────────────────────────────────
    try:
        tabs = canvas._get(f"/courses/{course_id}/tabs").json() or []
    except requests.HTTPError:
        tabs = []
    tab_needles = ("online events", "zoom", "conferences", "meetings", "video conferencing")
    for tab in tabs:
        label = (tab.get("label") or "").lower()
        if any(n in label for n in tab_needles):
            url = tab.get("full_url") or tab.get("html_url") or ""
            if url and not url.startswith("http"):
                url = canvas.base + url
            # Only accept if it's a real Zoom meeting URL.
            # Canvas LTI tab URLs (naropa.instructure.com/…/external_tools/…)
            # open the Zoom scheduler inside Canvas — not a direct meeting link.
            if "zoom.us" in url:
                return url
            # Tab found but not a direct link — fall through to HTML passes.

    # ── 2. Course front page ──────────────────────────────────────────────────
    try:
        front = canvas._get(f"/courses/{course_id}/front_page").json()
        url = _extract_zoom_url_from_html(front.get("body", ""))
        if url:
            return url
    except requests.HTTPError:
        pass

    # ── 3. Syllabus body ──────────────────────────────────────────────────────
    # A distinct field from any Page — professors often paste the meeting link
    # straight into the Syllabus description.
    try:
        course = canvas._get(f"/courses/{course_id}",
                             params={"include[]": "syllabus_body"}).json() or {}
        url = _extract_zoom_url_from_html(course.get("syllabus_body") or "")
        if url:
            return url
    except requests.HTTPError:
        pass

    # ── 4. Announcements ──────────────────────────────────────────────────────
    # "Here's our Zoom room for the semester" is very often an announcement.
    try:
        anns = canvas._get(f"/courses/{course_id}/discussion_topics",
                           params={"only_announcements": "true", "per_page": 20}).json() or []
        for a in anns:
            url = _extract_zoom_url_from_html(a.get("message") or "")
            if url:
                return url
    except requests.HTTPError:
        pass

    # ── 5. Pages ──────────────────────────────────────────────────────────────
    # Title-matched pages first (cheap and usually right); then, only if nothing
    # was found, a bounded sweep of the rest — a link parked on a page called
    # "Week 1" or "Course Overview" is otherwise invisible to us.
    page_needles = ("instructor", "professor", "contact", "syllabus", "zoom", "faculty")
    try:
        pages = canvas._get(f"/courses/{course_id}/pages",
                            params={"per_page": 50, "sort": "title"}).json() or []
        likely = [p for p in pages if any(n in (p.get("title") or "").lower() for n in page_needles)]
        others = [p for p in pages if p not in likely][:25]
        for page in likely + others:
            body = fetch_page_body(canvas, course_id, page["url"])
            url = _extract_zoom_url_from_html(body or "")
            if url:
                return url
    except requests.HTTPError:
        pass

    return ""


def adopt_zoom_from_items(courses: list[Course], items: list[Item]) -> None:
    """Last-resort Zoom discovery: reuse what the page expansion already scraped.

    The five-pass search can miss a link (e.g. a page the Pages index doesn't
    return), yet the module-item expansion often captured that very URL while
    building the board — observed in CMHC-608E-LB, where
    https://naropa.zoom.us/j/7421025441 sat in an item from "Zoom Intensive
    Agenda" while the course card showed no Zoom link at all.

    Costs no extra API calls. Recording URLs excluded on purpose: /rec/ is a
    past recording, not the room to join.
    """
    JOIN_SEGMENTS = ("/j/", "/my/", "/meeting/", "/s/", "/wc/")
    by_course: dict[str, str] = {}
    for it in items:
        link = it.link or ""
        if "zoom.us" in link and any(seg in link for seg in JOIN_SEGMENTS):
            by_course.setdefault(it.courseId, link)
    for c in courses:
        if not c.zoom_url:
            found = by_course.get(c.id) or ZOOM_CANDIDATES.get(c.id)
            if found:
                c.zoom_url = found
                print(f"  ↳ {c.code}: adopted Zoom link found while scanning course content")


def _extract_zoom_url_from_html(html: str) -> str:
    """Return the first zoom.us meeting/webinar link found in HTML, or ''."""
    if not html:
        return ""
    soup = BeautifulSoup(html, "html.parser")
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if "zoom.us" in href and any(seg in href for seg in ("/j/", "/my/", "/meeting/", "/s/", "/wc/")):
            return href
    # Plain-text URL not wrapped in <a>
    m = re.search(r"https?://[a-z0-9.\-]*zoom\.us/(?:j|my|meeting|s|wc)/[^\s\"'<>]+", html)
    return m.group(0).rstrip(".,;)\"'") if m else ""


def clean_course_name(name: str) -> str:
    """Strip course code and term from Canvas's long name. e.g.
    'CMHC-607E-LB 2026SU Diag & Treatmnt Planning' → 'Diag & Treatmnt Planning'"""
    # Remove leading code-like token and term
    name = re.sub(r"^[A-Z]+-\d+[A-Z]?(-[A-Z]+)?\s+", "", name)
    name = re.sub(r"\b\d{4}(SP|SU|FA|WI)\b\s*", "", name)
    return name.strip()


def fetch_course_items(canvas: Canvas, course: Course, cfg: dict) -> list[Item]:
    """Pull all four content sources for one course in parallel."""
    semester_start = parse_iso(cfg["semester"]["start_date"]) or datetime.now(timezone.utc)
    total_weeks = cfg["semester"]["weeks"]
    cid = course.canvas_id

    items: list[Item] = []
    seen_assignment_ids: set[int] = set()

    # Pre-fetch Jennifer's submissions for this course so we can auto-mark
    # already-submitted assignments as done. State "submitted" or "graded"
    # → mark as submitted. The dashboard renders these with a strikethrough
    # whether or not she's manually checked them off.
    submitted_assignment_ids: set[int] = set()
    try:
        for sub in canvas.paginate(
            f"/courses/{cid}/students/submissions",
            {"student_ids[]": "self", "per_page": PER_PAGE},
        ):
            if sub.get("workflow_state") in ("submitted", "graded") and sub.get("attempt"):
                submitted_assignment_ids.add(int(sub["assignment_id"]))
    except requests.HTTPError as e:
        # Non-fatal — older Canvas versions may scope this differently
        if getattr(e.response, "status_code", None) != 404:
            print(f"  ⚠ {course.code} submissions probe: {e}")

    # Pre-fetch modules once — reused for (a) discussion week fallback and
    # (b) the full module-item pass below.  Avoids a double API round-trip.
    try:
        modules_data = list(canvas.paginate(f"/courses/{cid}/modules", {"include[]": "items"}))
    except requests.HTTPError:
        modules_data = []

    # Build discussion_id → module_week map so ungraded discussions with no
    # due_at can still be placed in the right week column.
    discussion_module_weeks: dict[str, int] = {}
    assignment_module_weeks: dict[str, int] = {}
    for _mod in modules_data:
        _mw = guess_week_from_module_name(_mod.get("name", ""), semester_start, total_weeks)
        for _it in _mod.get("items") or []:
            cid_str = str(_it.get("content_id") or "")
            if not cid_str:
                continue
            if _it.get("type") == "Discussion":
                discussion_module_weeks[cid_str] = _mw
            elif _it.get("type") == "Assignment":
                assignment_module_weeks[cid_str] = _mw

    # 1. Assignments
    try:
        for a in canvas.paginate(f"/courses/{cid}/assignments"):
            if not a.get("published", True):
                continue
            # Use due_at if set; fall back to unlock_at (when it becomes available).
            # lock_at is intentionally not used — it's the cutoff, not the deadline.
            due = parse_iso(a.get("due_at")) or parse_iso(a.get("unlock_at"))
            title = a.get("name", "Untitled")
            # If the title carries an explicit "DUE by M/D/YY", trust it over due_at.
            due = reconcile_due(due, title)
            # Drop dates left behind by a course copy (see sanitize_due).
            due = sanitize_due(due, semester_start, total_weeks, title)
            kind = classify_assignment(a)
            wk = week_number(due, semester_start, total_weeks)
            # No due_at? Try to recover a week from the assignment's module position.
            # Canvas often leaves due_at null for items that follow the module rhythm
            # rather than a specific calendar date (graded discussions, weekly check-ins).
            if wk == 0:
                # 1. If this assignment is itself a module item, use that module's week.
                if str(a.get("id")) in assignment_module_weeks:
                    wk = assignment_module_weeks[str(a.get("id"))]
                # 2. If this is a discussion-assignment, follow its discussion_topic into modules.
                if wk == 0 and kind == "discussion":
                    disc_id = a.get("discussion_topic", {}).get("id") if isinstance(a.get("discussion_topic"), dict) else None
                    if disc_id and str(disc_id) in discussion_module_weeks:
                        wk = discussion_module_weeks[str(disc_id)]
                # 3. The week named in the title — "Week 5 Reflection". Applies to
                #    every item type, not just discussions.
                if wk == 0:
                    wk = week_from_title(title, total_weeks)
                # 4. Last resort: parse "Discussion #N" from the title.
                if wk == 0 and kind == "discussion":
                    m = DISCUSSION_NUMBER_RE.search(title)
                    if m:
                        n = int(m.group(1))
                        if 1 <= n <= total_weeks:
                            wk = n
            items.append(Item(
                week=wk,
                courseId=course.id,
                type=kind,
                title=title,
                detail=points_detail(a),
                due=due_day_short(due),
                due_date=due.isoformat() if due else None,
                link=a.get("html_url", ""),
                points=a.get("points_possible"),
                canvas_id=f"assignment:{a.get('id')}",
                source="assignment",
                submitted=int(a["id"]) in submitted_assignment_ids,
            ))
            seen_assignment_ids.add(int(a["id"]))
    except requests.HTTPError as e:
        print(f"  ⚠ {course.code} assignments: {e}")

    # 2. Quizzes (only those NOT already represented as an assignment)
    try:
        for q in canvas.paginate(f"/courses/{cid}/quizzes"):
            if not q.get("published", True):
                continue
            # Quizzes that are graded show up as assignments too; skip duplicates
            if q.get("assignment_id") and int(q["assignment_id"]) in seen_assignment_ids:
                continue
            name = q.get("title", "Untitled quiz")
            due = sanitize_due(parse_iso(q.get("due_at")), semester_start, total_weeks, name)
            kind = "exam" if any(h in lower(name) for h in EXAM_HINTS) else "quiz"
            items.append(Item(
                week=week_number(due, semester_start, total_weeks),
                courseId=course.id,
                type=kind,
                title=name,
                detail=f"{q.get('points_possible') or 0:g} pts · {q.get('question_count', 0)} q",
                due=due_day_short(due),
                due_date=due.isoformat() if due else None,
                link=q.get("html_url", ""),
                points=q.get("points_possible"),
                canvas_id=f"quiz:{q.get('id')}",
                source="quiz",
            ))
    except requests.HTTPError as e:
        if getattr(e.response, "status_code", None) == 404:
            print(f"  ℹ {course.code}: quizzes endpoint disabled (404)")
        else:
            print(f"  ⚠ {course.code} quizzes: {e}")

    # 3. Discussions (only ungradeable ones — gradeable already counted as assignments)
    try:
        for d in canvas.paginate(f"/courses/{cid}/discussion_topics"):
            if not d.get("published", True):
                continue
            if d.get("assignment_id") and int(d["assignment_id"]) in seen_assignment_ids:
                continue
            d_title = d.get("title", "Untitled discussion")
            due = parse_iso((d.get("assignment") or {}).get("due_at") or d.get("delayed_post_at"))
            due = sanitize_due(due, semester_start, total_weeks, d_title)
            # Placement, most trustworthy first: a plausible due date, then the
            # module this discussion lives in, then the week named in its title.
            wk = week_number(due, semester_start, total_weeks) if due else 0
            if not wk:
                wk = discussion_module_weeks.get(str(d.get("id", "")), 0)
            if not wk:
                wk = week_from_title(d_title, total_weeks)
            d_title_lc = lower(d_title)
            video_hints = ("recording", "video", "zoom recording", "lecture video", "recorded session")
            d_type = "video" if any(h in d_title_lc for h in video_hints) else "discussion"
            items.append(Item(
                week=wk,
                courseId=course.id,
                type=d_type,
                title=d_title,
                detail="" if d_type == "video" else "Ungraded discussion",
                due=due_day_short(due),
                due_date=due.isoformat() if due else None,
                link=d.get("html_url", ""),
                canvas_id=f"discussion:{d.get('id')}",
                source="discussion",
            ))
    except requests.HTTPError as e:
        if getattr(e.response, "status_code", None) == 404:
            print(f"  ℹ {course.code}: discussions endpoint disabled (404)")
        else:
            print(f"  ⚠ {course.code} discussions: {e}")

    # 4. Module items (pages, files, external URLs — these become readings/videos)
    page_children_emitted = 0
    pages_expanded = 0
    admin_pages_kept: list[str] = []
    seen_module_page_urls: set[str] = set()  # track for coverage check
    try:
        modules = modules_data  # already fetched above; no second API call needed
        # Dedupe page-children across the whole course by normalized title
        seen_page_child_titles: set[str] = set()
        for module in modules:
            mod_week = guess_week_from_module_name(module.get("name", ""), semester_start, total_weeks)
            mod_items = module.get("items") or []
            for it in mod_items:
                kind = classify_module_item(it)
                if not kind:
                    continue

                base_link = it.get("html_url") or it.get("external_url") or ""
                title = it.get("title", "Untitled")
                target = module_item_target(course.canvas_id, it)

                # Story 4: detect weekly-overview pages — keep as single pinned row,
                # don't expand them into children.
                is_overview_page = (
                    it.get("type") == "Page"
                    and bool(OVERVIEW_TITLE_RE.search(title or ""))
                )

                # Administrative / reference pages keep their single row but are
                # never exploded — otherwise a contact list becomes 22 "readings".
                is_admin_page = (
                    it.get("type") == "Page"
                    and bool(ADMIN_PAGE_TITLE_RE.search(title or ""))
                )

                # Story 3+5: if this is a Page (and NOT an overview/admin page),
                # fetch body and expand
                children: list[tuple[str, str, str]] = []
                body_for_summary: str | None = None
                if it.get("type") == "Page" and it.get("page_url"):
                    seen_module_page_urls.add(it["page_url"])
                    body_for_summary = fetch_page_body(canvas, course.canvas_id, it["page_url"])
                    if not is_overview_page and not is_admin_page:
                        children = expand_page_body(body_for_summary or "", page_title=title, course_key=course.id)
                    elif is_admin_page:
                        admin_pages_kept.append(title)

                if children:
                    pages_expanded += 1
                    page_id = it.get("id")
                    for c_type, c_title, c_link in children:
                        key = _dedupe_key(c_title)
                        if not key or key in seen_page_child_titles:
                            continue
                        seen_page_child_titles.add(key)
                        items.append(Item(
                            week=mod_week,
                            courseId=course.id,
                            type=c_type,
                            title=c_title,
                            detail=f"from: {it.get('title', '')}".strip(),
                            due="—",
                            link=c_link or base_link,
                            canvas_id=page_child_id(page_id, c_title),
                            source="page_child",
                            canvas_target=target if target.startswith("page:") else "",
                        ))
                        page_children_emitted += 1
                else:
                    # A Page that yielded 0 children AND whose title looks like
                    # a container ("Optional Learning and Resources", "Week 1
                    # Resources", "Files", etc.) is just a directory — drop it
                    # entirely rather than emit it as a phantom reading row.
                    if (
                        it.get("type") == "Page"
                        and not is_overview_page
                        and CONTAINER_PAGE_TITLE_RE.search(title or "")
                    ):
                        continue
                    items.append(Item(
                        week=mod_week,
                        courseId=course.id,
                        type=kind,
                        title=title,
                        detail="",
                        due="—",
                        link=base_link,
                        canvas_id=f"module_item:{it.get('id')}",
                        source="module_item",
                        canvas_target=target,
                        is_overview=is_overview_page,
                        summary=_extract_summary(body_for_summary or "") if is_overview_page else "",
                    ))
        if pages_expanded:
            print(f"  ↳ {course.code}: expanded {pages_expanded} page(s) into {page_children_emitted} child items")
        if admin_pages_kept:
            print(f"  ↳ {course.code}: kept {len(admin_pages_kept)} admin/reference page(s) unexpanded: "
                  f"{', '.join(admin_pages_kept[:4])}{' …' if len(admin_pages_kept) > 4 else ''}")
    except requests.HTTPError as e:
        print(f"  ⚠ {course.code} module page expansion: {e}")

    print(f"  ✓ {course.code}: {len(items)} items")
    _coverage_check(canvas, course, items, seen_module_page_urls)
    return items


# Courses whose Pages index could not be read, so the orphan-page check below
# could not run. Keyed course.code -> HTTP status. Reported once per sync by
# report_pages_index_blindness() rather than 31 times inline.
_PAGES_INDEX_BLIND: dict[str, object] = {}


def report_pages_index_blindness() -> None:
    """Announce that the orphan-page coverage check never actually ran."""
    if not _PAGES_INDEX_BLIND:
        return
    n = len(_PAGES_INDEX_BLIND)
    statuses = sorted({str(v) for v in _PAGES_INDEX_BLIND.values()})
    print(
        f"  ⚠  orphan-page check UNAVAILABLE for {n} course(s) "
        f"(/pages returned {', '.join(statuses)}). Module traversal is the only "
        f"page source, so a published page outside every module is invisible to "
        f"this sync and will NOT be flagged. Embedded media on such pages was the "
        f"cause of the 2026-11 archive gap."
    )


def _coverage_check(
    canvas: Canvas,
    course: Course,
    items: list[Item],
    seen_module_page_urls: set[str],
) -> None:
    """Print a per-course coverage sanity check to the Actions log.

    Flags:
    - Graded assignments with no due date (will show in Undated section)
    - unlock_at as a fallback signal for undated items
    - Canvas pages that exist but are not referenced by any module
    """
    from collections import Counter
    cid = course.canvas_id
    by_source = Counter(it.source for it in items)

    undated_graded = [
        it for it in items
        if it.source == "assignment" and it.week == 0
    ]

    lines = [
        f"  📊 {course.code}: "
        f"assignments={by_source.get('assignment', 0)}, "
        f"quizzes={by_source.get('quiz', 0)}, "
        f"discussions={by_source.get('discussion', 0)}, "
        f"readings/videos={by_source.get('module_item', 0) + by_source.get('page_child', 0)}, "
        f"total={len(items)}"
    ]

    if undated_graded:
        titles = ", ".join(f'"{it.title}"' for it in undated_graded[:3])
        extra = f" +{len(undated_graded) - 3} more" if len(undated_graded) > 3 else ""
        lines.append(
            f"  ⚠  {course.code}: {len(undated_graded)} graded assignment(s) have no due date "
            f"(shown in Undated section): {titles}{extra}"
        )

    # Check for Canvas pages not referenced by any module.
    #
    # This instance has the Pages index DISABLED: /courses/:id/pages returns 404
    # "That page has been disabled for this course" for every course. The old
    # code swallowed that with `except requests.HTTPError: pass`, so this check
    # reported clean coverage on every run — not because no pages were orphaned,
    # but because it never saw a page at all. A check that cannot fail is not a
    # check. It now reports its own blindness instead of passing silently.
    try:
        all_pages = list(canvas.paginate(f"/courses/{cid}/pages", {"per_page": 50}))
    except requests.HTTPError as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        _PAGES_INDEX_BLIND[course.code] = status or "error"
        all_pages = None

    if all_pages is not None:
        orphan_pages = [
            p for p in all_pages
            if p.get("url") and p["url"] not in seen_module_page_urls
            and p.get("published", True)
        ]
        if orphan_pages:
            titles = ", ".join(f'"{p.get("title", "?")}"' for p in orphan_pages[:4])
            extra = f" +{len(orphan_pages) - 4} more" if len(orphan_pages) > 4 else ""
            lines.append(
                f"  ⚠  {course.code}: {len(orphan_pages)} published page(s) not in any module "
                f"(may be missed): {titles}{extra}"
            )

    for line in lines:
        print(line)


def points_detail(a: dict) -> str:
    parts = []
    pts = a.get("points_possible")
    if pts:
        parts.append(f"{pts:g} pts")
    sub_types = a.get("submission_types") or []
    pretty = {
        "online_upload": "file upload",
        "online_text_entry": "text entry",
        "online_url": "URL",
        "discussion_topic": "discussion",
        "online_quiz": "quiz",
        "media_recording": "media",
        "none": "no submission",
        "not_graded": "ungraded",
    }
    sub_str = ", ".join(pretty.get(s, s) for s in sub_types if s != "none")
    if sub_str:
        parts.append(sub_str)
    return " · ".join(parts)


def module_item_target(course_id: int, it: dict) -> str:
    """Record what a module item actually points AT, not the redirect that hides it.

    `html_url` for a module item is /courses/N/modules/items/N — opaque. It can
    only be dereferenced while Canvas answers. Capturing the destination now is
    what makes the archived boards re-pointable at Drive after access ends.
    """
    t = (it.get("type") or "").lower()
    if t == "file" and it.get("content_id"):
        return f"file:{course_id}:{it['content_id']}"
    if t in ("page", "wikipage") and it.get("page_url"):
        return f"page:{course_id}:{it['page_url']}"
    if t == "assignment" and it.get("content_id"):
        return f"assignment:{course_id}:{it['content_id']}"
    if t == "discussion" and it.get("content_id"):
        return f"discussion:{course_id}:{it['content_id']}"
    if t == "externalurl" and it.get("external_url"):
        return f"external:{it['external_url']}"
    return ""


def guess_week_from_module_name(name: str, semester_start: datetime, total_weeks: int) -> int:
    """Modules often named 'Week 3', 'Week 03 — Topic', 'Unit 2', 'Module 4 (Jun 8)', etc."""
    m = re.search(r"\b(?:week|wk|unit|module)\s*0*(\d+)", name, re.I)
    if m:
        n = int(m.group(1))
        return min(max(n, 1), total_weeks)
    # Try to find a date like "Jun 8" or "May 18"
    m = re.search(r"\b([A-Z][a-z]{2})\s+(\d{1,2})\b", name)
    if m:
        try:
            month = datetime.strptime(m.group(1), "%b").month
            day = int(m.group(2))
            year = semester_start.year
            d = datetime(year, month, day, tzinfo=timezone.utc)
            return week_number(d, semester_start, total_weeks)
        except ValueError:
            pass
    return 0  # unknown — bucketed as "unscheduled"


# ─────────────────────────────────────────────────────────────────────────────
# Output
# ─────────────────────────────────────────────────────────────────────────────

def assert_no_regression(items: list[Item], courses: list[Course], cfg: dict) -> dict | None:
    """Guard the board against silent degradation — without bricking on normal change.

    Two different things can shrink a board, and they need opposite responses:

      • A student drops a course, or a section is cancelled. Ordinary. Blocking
        on this stalls the sync indefinitely with no self-healing path — which is
        exactly what happened when CMHC-609E-LB was dropped on 2026-08-24: eight
        consecutive runs failed over two days and Jennifer's board went stale.
        These are ACCEPTED and reported, so a change nobody intended is still
        visible rather than silent.

      • The fetch/classification path breaks, or access is lost wholesale. Losing
        most of the board at once is never routine. These are REFUSED, keeping
        the last good data.json.

    Returns a roster-change record to publish, or None. Raises SystemExit only on
    catastrophic loss. SYNC_ALLOW_REGRESSION=1 bypasses everything.
    """
    if os.environ.get("SYNC_ALLOW_REGRESSION") == "1":
        print("  ℹ regression guard bypassed (SYNC_ALLOW_REGRESSION=1)")
        return None
    if not DATA_PATH.exists():
        return None
    try:
        prev = json.loads(DATA_PATH.read_text())
    except Exception:
        return None
    prev_sem = (prev.get("semester") or {}).get("name")
    cur_sem = (cfg.get("semester") or {}).get("name")
    if prev_sem != cur_sem:
        print(f"  ℹ semester changed ({prev_sem} → {cur_sem}); regression guard skipped")
        return None

    prev_items = len(prev.get("items") or [])
    # Placeholder cards for unpublished courses are not courses being synced.
    prev_course_list = [c for c in prev.get("courses") or [] if not c.get("unpublished")]
    prev_courses = len(prev_course_list)

    # ── Catastrophic loss → refuse ────────────────────────────────────────
    if prev_courses and not courses:
        raise SystemExit(
            f"❌ Every course vanished ({prev_courses} → 0) within '{cur_sem}'.\n"
            "   Refusing to overwrite the last good data.json. Check the Canvas\n"
            "   token's access and the term filter before re-running."
        )
    if prev_courses >= 3 and len(courses) < prev_courses * 0.6:
        raise SystemExit(
            f"❌ Course count dropped {prev_courses} → {len(courses)} (>40%) within\n"
            f"   '{cur_sem}'. That is too much to be a routine schedule change.\n"
            "   Refusing to overwrite the last good data.json.\n"
            "   Re-run with SYNC_ALLOW_REGRESSION=1 once you've confirmed it's real."
        )
    if prev_items >= 50 and len(items) < prev_items * 0.6:
        raise SystemExit(
            f"❌ Item count dropped {prev_items} → {len(items)} (>40%) within\n"
            f"   '{cur_sem}'. Something in the fetch/classification path likely broke.\n"
            "   Refusing to overwrite the last good data.json.\n"
            "   Re-run with SYNC_ALLOW_REGRESSION=1 if the drop is legitimate."
        )

    # ── Ordinary roster change → accept, but say so ───────────────────────
    prev_codes = {c.get("code") for c in prev_course_list if c.get("code")}
    now_codes = {c.code for c in courses}
    dropped = sorted(prev_codes - now_codes)
    added = sorted(now_codes - prev_codes)
    if not dropped and not added:
        return None
    if dropped:
        print(f"  ⚠ course(s) no longer in Canvas: {', '.join(dropped)}")
    if added:
        print(f"  ✓ new course(s) appeared: {', '.join(added)}")
    print("     Publishing the change. If it wasn't intentional, check Canvas enrollment.")
    return {
        "at": datetime.now(timezone.utc).isoformat(),
        "dropped": dropped,
        "added": added,
        "courses_before": prev_courses,
        "courses_after": len(courses),
    }


def audit_item_quality(items: list[Item]) -> dict:
    """Count items that look like noise rather than coursework.

    The coverage audit answers "is anything MISSING?" — it says nothing about
    what was ADDED that shouldn't be there. Reporting 43/43 assignments while a
    quarter of the board is contact details and bibliography entries is false
    confidence, so both numbers are published from here on.
    """
    checks = {
        "contact detail": lambda i: NON_TASK_LINK_RE.match(i.link or ""),
        "zoom room link": lambda i: bool(ZOOM_JOIN_RE.search(i.link or "")),
        "unusable title": lambda i: i.title.strip().startswith("http") or len(i.title.strip()) < 5,
        "prose fragment": lambda i: len(i.title) > 110 or bool(re.search(r"[a-z]\. [A-Z]", i.title)),
        "admin/reference": lambda i: bool(ADMIN_PAGE_TITLE_RE.search(i.detail or "")),
    }
    found: dict[str, list[str]] = {k: [] for k in checks}
    flagged: set[int] = set()
    for idx, it in enumerate(items):
        for name, test in checks.items():
            try:
                if test(it):
                    found[name].append(it.title[:60])
                    flagged.add(idx)
                    break
            except Exception:
                pass
    counts = {k: len(v) for k, v in found.items() if v}
    total = len(flagged)
    pct = (100 * total / len(items)) if items else 0.0
    if total:
        print(f"\n⚠ ITEM QUALITY: {total} of {len(items)} items ({pct:.1f}%) look like noise, not coursework")
        for k, v in sorted(counts.items(), key=lambda x: -x[1]):
            print(f"     {v:>3}  {k}   e.g. {found[k][0]!r}")
    else:
        print(f"\n✓ ITEM QUALITY: no noise detected across {len(items)} items")
    return {"suspect_total": total, "suspect_pct": round(pct, 1),
            "by_reason": counts, "items_checked": len(items)}


def verify_coverage(canvas: Canvas, courses: list[Course], items: list[Item]) -> dict:
    """Continuous coverage self-audit — runs inside every sync.

    Independently re-fetches the two gradeable sources (/assignments and
    /discussion_topics) per course and asserts every published item appears
    in the emitted set. The result is embedded in data.json so the DASHBOARD
    can attest "all graded Canvas work is on this board" — or show a loud
    warning if anything slipped through. This is the guard that makes
    "did we miss an assignment?" a continuously-verified property instead
    of a one-time manual audit.

    NOTE on overrides: Jennifer's token is student-scoped, so Canvas resolves
    due-date overrides server-side and hides assignments not assigned to her.
    No override handling is needed here (verified 2026-06-08).
    """
    emitted = {i.canvas_id for i in items}
    asn_total = asn_hit = dis_total = dis_hit = 0
    missing: list[str] = []

    for course in courses:
        cid = course.canvas_id
        try:
            for a in canvas.paginate(f"/courses/{cid}/assignments"):
                if not a.get("published", True):
                    continue
                asn_total += 1
                if f"assignment:{a.get('id')}" in emitted:
                    asn_hit += 1
                else:
                    missing.append(f"{course.code}: {a.get('name', '?')}")
        except requests.HTTPError as e:
            print(f"  ⚠ coverage probe {course.code} assignments: {e}")
        try:
            for d in canvas.paginate(f"/courses/{cid}/discussion_topics"):
                if not d.get("published", True):
                    continue
                # Graded discussions are emitted under their assignment id
                if d.get("assignment_id") and f"assignment:{d['assignment_id']}" in emitted:
                    dis_total += 1; dis_hit += 1
                    continue
                dis_total += 1
                if f"discussion:{d.get('id')}" in emitted:
                    dis_hit += 1
                else:
                    missing.append(f"{course.code}: {d.get('title', '?')} (discussion)")
        except requests.HTTPError as e:
            if getattr(e.response, "status_code", None) != 404:
                print(f"  ⚠ coverage probe {course.code} discussions: {e}")

    # ── Ungraded content recall ───────────────────────────────────────────
    # Readings and videos had NO ground-truth check until now — their
    # false-negative rate was simply unmeasured, and an unmeasured error rate
    # is how a quarter of the board turned out to be noise without anyone
    # noticing. Module items are the closest thing Canvas offers to a
    # definitive list of "content the professor put in this course", so every
    # one must be represented: either as its own row, or expanded into children
    # carrying that page's title.
    mod_total = mod_hit = 0
    mod_missing: list[str] = []
    parent_titles = {
        re.sub(r"^from:\s*", "", (i.detail or "")).strip().lower()
        for i in items if (i.detail or "").startswith("from:")
    }
    emitted_module_ids = {cid.split(":", 1)[1] for cid in emitted if cid.startswith("module_item:")}
    for course in courses:
        try:
            mods = list(canvas.paginate(f"/courses/{course.canvas_id}/modules",
                                        {"include[]": "items"}))
        except requests.HTTPError:
            continue
        for mod in mods:
            for it in (mod.get("items") or []):
                if it.get("type") not in ("Page", "File", "ExternalUrl", "ExternalTool"):
                    continue
                title = (it.get("title") or "").strip()
                mod_total += 1
                if (str(it.get("id")) in emitted_module_ids
                        or title.lower() in parent_titles):
                    mod_hit += 1
                else:
                    mod_missing.append(f"{course.code}: {title[:60]}")

    if mod_missing:
        print(f"⚠ CONTENT RECALL: {mod_hit}/{mod_total} module items represented — "
              f"{len(mod_missing)} not on the board:")
        for m in mod_missing[:10]:
            print(f"     UNREPRESENTED: {m}")
        if len(mod_missing) > 10:
            print(f"     … and {len(mod_missing) - 10} more")
    else:
        print(f"✓ CONTENT RECALL: {mod_hit}/{mod_total} module items represented")

    if missing:
        print(f"\n❌ COVERAGE GAP — {len(missing)} graded item(s) NOT on the dashboard:")
        for m in missing:
            print(f"     MISSING: {m}")
    else:
        print(f"\n✓ COVERAGE VERIFIED: {asn_hit}/{asn_total} assignments, "
              f"{dis_hit}/{dis_total} discussions — every graded Canvas item is on the board")

    # Qualify the line above: "verified" covers graded items reachable through
    # module traversal. If the Pages index was unreadable, pages outside every
    # module were never enumerated, so this is not a clean bill of health.
    report_pages_index_blindness()

    return {
        "verified_at": datetime.now(timezone.utc).isoformat(),
        "assignments": {"total": asn_total, "captured": asn_hit},
        "discussions": {"total": dis_total, "captured": dis_hit},
        "module_items": {"total": mod_total, "captured": mod_hit},
        "unrepresented": mod_missing,
        "missing": missing,
    }



def _upcoming_index() -> list[dict]:
    p = UPCOMING_DIR / "index.json"
    try:
        return json.loads(p.read_text()) if p.exists() else []
    except Exception:
        return []



def unpublished_courses_for_term(canvas: Canvas, term_name: str,
                                 known_ids: set[str]) -> list[dict]:
    """Courses she is ENROLLED in for this term that Canvas has not published.

    The ordinary course query returns published courses only, so an unpublished
    one is invisible even though her enrolment is active. On 2026-12-19 that
    made a Spring 2027 preview show ONE course when she is in four: Research &
    Program Evaluation, Capstone I & II and Internship II were all still
    unpublished, and the board gave no hint they existed.

    Their CONTENT is genuinely unreachable — assignments, modules and
    syllabus_body all return 403 to a student until the instructor publishes —
    so there is nothing to fetch. But "nothing to fetch" and "nothing there"
    are different facts, and only one of them is true. Listing them as
    placeholders tells her what her term actually holds and makes the waiting
    visible instead of silent.
    """
    out: list[dict] = []
    try:
        raw = list(canvas.paginate("/courses", {
            "include[]": ["term"], "state[]": ["unpublished"], "per_page": 100,
        }))
    except requests.HTTPError as e:
        print(f"  ⚠ unpublished-course probe: {e}")
        return out
    for c in raw:
        if ((c.get("term") or {}).get("name") or "") != term_name:
            continue
        cid = str(c.get("id"))
        if cid in known_ids:
            continue
        code = (c.get("course_code") or "").split(".")[0] or c.get("name") or cid
        out.append({
            "id": f"unpub-{cid}", "canvas_id": cid,
            "code": code, "name": clean_course_name(c.get("name") or ""),
            "instructor": "", "color_bar": "#9aa4b2",
            "color_tag_bg": "#eef1f5", "color_tag_fg": "#5b6672",
            "canvas_url": "", "zoom_url": "",
            # The UI greys these and says why; there is no link because the
            # course page 403s for her too.
            "unpublished": True,
        })
    return out


def build_preview_boards(canvas: Canvas, cfg: dict, raw: list[dict],
                         current_term: str) -> list[dict]:
    """Build a read-only board for every term that is not yet the current one.

    WHY THIS EXISTS
        Until now, seeing a semester and the board ROLLING OVER to it were the
        same event. That coupling caused both of this month's failures: an
        early rollover handed Jennifer's board to Spring 2027 during Fall
        finals, and the fix that stopped it left Spring invisible for 24 days
        while she wanted to plan against it. Neither is really about rollover —
        they are about visibility, and visibility should not cost her the board
        she is working from.

        A preview board decouples them. Spring 2027 is readable today; Fall
        2026 stays current until its Canvas term actually ends on 12-22.

    REBUILT EVERY SYNC, deliberately. The whole point is "as soon as it is
    available": an upcoming term is an empty shell until professors publish,
    and a board built once in December would still show that empty shell in
    January. Each sync rewrites it, so new assignments appear on the next run
    after they are posted.

    Writes dashboard/upcoming/, NOT dashboard/archive/. The archive tools
    (build_archive_urls.py, repoint_external_links.py) discover boards from
    the archive directory, and a future term has no Drive copies to map; it
    would be noise in their reports at best.

    Never raises. A preview is a convenience, and failing to build one must
    not cost the sync its real work.
    """
    previews: list[dict] = []
    for name, meta in sorted(TERM_META.items(),
                             key=lambda kv: kv[1].get("start_at") or ""):
        if name == current_term or not _looks_like_semester(name):
            continue
        if not meta.get("courses"):
            continue
        start = parse_iso(meta.get("start_at"))
        end = parse_iso(meta.get("end_at"))
        now = datetime.now(timezone.utc)
        # Only terms that have not finished. A finished term belongs in the
        # archive, which is a different thing with different rendering.
        if end and now >= end:
            continue
        # And only terms at or after the current one, so a preview can never
        # resurrect a concluded semester as "upcoming".
        cur_start = parse_iso((TERM_META.get(current_term) or {}).get("start_at"))
        if start and cur_start and start <= cur_start:
            continue
        try:
            semester = derive_semester(name, meta)
            if not semester:
                continue
            sem_cfg = {**cfg, "semester": semester}
            courses = select_courses(canvas, sem_cfg, raw=raw, term_override=name)
            items = build_items(canvas, courses, sem_cfg) if courses else []
            cards = [course_dict(c) for c in courses]
            pending = unpublished_courses_for_term(
                canvas, name, {str(c.canvas_id) for c in courses})
            if not cards and not pending:
                continue
            cards += pending
            slug = re.sub(r"[^a-z0-9]+", "-", semester["name"].lower()).strip("-")
            payload = {
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "semester": semester,
                "courses": cards,
                "items": [asdict(i) for i in items],
                "totals": summarize(items),
                "coverage": None,
                "unpublished_courses": len(pending),
                "other_terms": [], "term_meta": {}, "rollover": None,
                "roster_change": None, "archives": [],
                # NOT named "upcoming": data.json already uses that key for the
                # LIST of upcoming terms the picker renders, and loadSemester
                # copies that list onto whichever board is loaded. A board-level
                # flag of the same name gets clobbered by the array, which made
                # the preview render as a live board with tickable checkboxes.
                "is_upcoming": True,
                "starts_on": semester["start_date"],
            }
            UPCOMING_DIR.mkdir(parents=True, exist_ok=True)
            (UPCOMING_DIR / f"{slug}.json").write_text(
                json.dumps(payload, indent=2, ensure_ascii=False))
            previews.append({
                "slug": slug, "name": semester["name"],
                "file": f"upcoming/{slug}.json",
                "items": len(items), "courses": len(cards),
                "unpublished_courses": len(pending),
                "start_date": semester["start_date"],
                "generated_at": payload["generated_at"],
                "upcoming": True,
            })
            print(f"  ▸ preview: {semester['name']} — {len(courses)} published "
                  f"course(s) + {len(pending)} awaiting publication, "
                  f"{len(items)} item(s), starts {semester['start_date']}")
        except Exception as exc:
            print(f"  ⚠ preview for {name!r} failed ({type(exc).__name__}: {exc}); "
                  f"continuing")

    UPCOMING_DIR.mkdir(parents=True, exist_ok=True)
    (UPCOMING_DIR / "index.json").write_text(
        json.dumps(previews, indent=2, ensure_ascii=False))
    # Remove stale preview files for terms that are no longer upcoming — a term
    # that has since become current must not linger as a ghost in the picker.
    keep = {e["slug"] for e in previews}
    for f in UPCOMING_DIR.glob("*.json"):
        if f.stem != "index" and f.stem not in keep:
            f.unlink()
            print(f"  ▸ preview retired: {f.stem} (now current or concluded)")
    return previews


def _carried_archive_urls() -> dict[str, str]:
    """canvas_id -> Drive link already published on the current board.

    build_archive_urls.py adds these after each content capture. Rebuilding the
    board from Canvas would drop them, so they are carried forward by item id
    (ids are unique across terms). The page ignores them while the board is
    live. They matter the day it stops being live: the last semester then opens
    from Drive without needing Canvas for anything.
    """
    try:
        return {i["canvas_id"]: i["archive_url"]
                for i in json.loads(DATA_PATH.read_text()).get("items") or []
                if i.get("archive_url")}
    except Exception:
        return {}


def stage_previews_for_commit() -> None:
    """sync.yml commits data.json and archive/ only, so preview boards built in
    CI were listed in the picker and never published. Staging them here gets
    them into that same commit without editing the workflow file."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    r = subprocess.run(["git", "add", "-A", "dashboard/upcoming"], cwd=ROOT,
                       capture_output=True, text=True)
    if r.returncode:
        print(f"  ⚠ could not stage dashboard/upcoming: {r.stderr.strip()[:200]}")


def write_data(courses: list[Course], items: list[Item], cfg: dict,
               coverage: dict | None = None, rollover: dict | None = None,
               roster_change: dict | None = None,
               unpublished: list[dict] | None = None) -> None:
    carried = _carried_archive_urls()
    rows = [asdict(i) for i in items]
    for row in rows:
        if row["canvas_id"] in carried:
            row["archive_url"] = carried[row["canvas_id"]]
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "semester": cfg["semester"],
        # Measured, not the hand-typed config value: the deployed health check
        # reads this field and was failing on a date the renewal had passed.
        "token_expires": TOKEN_EXPIRES_LIVE or cfg.get("token_expires"),
        "token_expires_live": TOKEN_EXPIRES_LIVE,
        "courses": [course_dict(c) for c in courses] + (unpublished or []),
        "items": rows,
        "totals": summarize(items),
        "coverage": coverage,
        "other_terms": list(OTHER_TERMS),
        "term_meta": dict(TERM_META),
        "rollover": rollover,
        "roster_change": roster_change,
        "archives": _archive_index(),
        "upcoming": _upcoming_index(),
        "frozen": bool(cfg.get("frozen")),
        "access_ends": cfg.get("access_ends") or ACCESS_ENDS_DEFAULT,
    }
    DATA_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = DATA_PATH.with_suffix(".json.tmp")
    with tmp.open("w") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    tmp.replace(DATA_PATH)
    print(f"\n✓ Wrote {DATA_PATH.relative_to(ROOT)} ({len(items)} items, {len(courses)} courses)")
    for k, v in payload["totals"].items():
        print(f"    {k:12} {v}")
    # Story 2: how many assignment-source items ended up as discussion
    reclassified = sum(1 for i in items if i.source == "assignment" and i.type == "discussion")
    print(f"    (reclassified to discussion from assignment source: {reclassified})")


def course_dict(c: Course) -> dict:
    return {
        "id": c.id,
        "canvas_id": c.canvas_id,
        "code": c.code,
        "name": c.name,
        "instructor": c.instructor,
        "color_bar": c.palette["bar"],
        "color_tag_bg": c.palette["tag_bg"],
        "color_tag_fg": c.palette["tag_fg"],
        "canvas_url": c.canvas_url,
        "zoom_url": c.zoom_url,
    }


def summarize(items: list[Item]) -> dict:
    out = {t: 0 for t in ["reading", "video", "discussion", "paper", "assignment", "quiz", "exam"]}
    for i in items:
        out[i.type] = out.get(i.type, 0) + 1
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Canvas Planner API — reconciliation pass
# ─────────────────────────────────────────────────────────────────────────────
#
# GET /api/v1/planner/items returns *exactly* what Canvas shows in a student's
# To-Do sidebar — graded assignments, quizzes, discussions, announcements with
# deadlines, calendar events, and dated wiki pages — regardless of whether the
# professor used Modules, the Assignments tab, or just the Calendar.
#
# We use this as a safety net: after the per-course passes collect everything
# they can find, the Planner pass finds anything they missed and adds it.
# Items already captured (matched by canvas_id) are silently skipped.

# Maps Canvas plannable_type → our canvas_id prefix (must match fetch_course_items)
_PLANNER_ID_PREFIX: dict[str, str] = {
    "assignment":      "assignment",
    "sub_assignment":  "assignment",
    "quiz":            "quiz",
    "discussion_topic":"discussion",
    "announcement":    "discussion",  # announcements are a discussion subtype in Canvas
    "wiki_page":       "module_item", # pages already keyed as module_item when in a module
    "calendar_event":  "calendar_event",
    "assessment_request": "assignment",
}

# Canvas types to skip in the planner — peer-review requests aren't deliverables,
# and announcements ("Welcome…", "Greetings & Course Update", "Intro Video is UP!")
# are professor notices, not student work — they were showing up as discussion
# rows in Week 1 and cluttering the UI.
_PLANNER_SKIP_TYPES: set[str] = {"assessment_request", "announcement"}

# Calendar event subtypes that are sessions/office hours, not deliverables.
# We include everything else (reservation, event created by a teacher as a deadline).
_SKIP_CALENDAR_CONTEXT = ("course_section",)


def _planner_item_type(p_type: str, plannable: dict) -> str:
    """Map a planner plannable_type to our 7-type taxonomy."""
    name = lower(plannable.get("title") or plannable.get("name") or "")
    if p_type in ("assignment", "sub_assignment", "assessment_request"):
        return classify_assignment(plannable)
    if p_type == "quiz":
        return "exam" if any(h in name for h in EXAM_HINTS) else "quiz"
    if p_type in ("discussion_topic", "announcement"):
        return "discussion"
    if p_type == "wiki_page":
        return "reading"
    if p_type == "calendar_event":
        # Treat calendar events as assignment (deadline reminder) unless title
        # strongly suggests it's a video/recording.
        return "video" if any(h in name for h in VIDEO_HINTS) else "assignment"
    return "assignment"


def fetch_planner_reconciliation(
    canvas: Canvas,
    courses: list[Course],
    cfg: dict,
    existing_ids: set[str],
) -> list[Item]:
    """Call /planner/items and return any items not already in existing_ids.

    Covers: calendar events, announcements with deadlines, dated wiki pages,
    and any assignment/quiz/discussion the per-course passes may have missed.
    """
    semester = cfg["semester"]
    start_date = semester["start_date"]
    semester_start = parse_iso(start_date) or datetime.now(timezone.utc)
    total_weeks = semester["weeks"]
    end_date = (semester_start + timedelta(days=total_weeks * 7)).strftime("%Y-%m-%d")

    course_map: dict[int, Course] = {c.canvas_id: c for c in courses}

    print(f"\n→ Planner API reconciliation ({start_date} → {end_date})…")
    try:
        raw = list(canvas.paginate("/planner/items", {
            "start_date": start_date,
            "end_date": end_date,
            "per_page": 50,  # Planner API caps at 50
        }))
    except requests.HTTPError as e:
        print(f"  ⚠ Planner API unavailable: {e}")
        return []

    new_items: list[Item] = []
    skipped_known = 0
    skipped_other_course = 0

    for p in raw:
        p_type = p.get("plannable_type", "")
        if p_type in _PLANNER_SKIP_TYPES:
            continue

        course_id = p.get("course_id")
        if not course_id or int(course_id) not in course_map:
            skipped_other_course += 1
            continue
        course = course_map[int(course_id)]

        plannable = p.get("plannable") or {}
        p_id = p.get("plannable_id") or plannable.get("id")
        if not p_id:
            continue

        # Build the canvas_id we'd use for this item
        prefix = _PLANNER_ID_PREFIX.get(p_type, p_type)
        canvas_id = f"{prefix}:{p_id}"

        # Also check the wiki_page case: when a page IS in a module it gets
        # canvas_id = "module_item:{module_item_id}" not "module_item:{page_id}".
        # So for wiki_pages, do a secondary check by scanning existing_ids.
        if p_type == "wiki_page":
            page_title = lower(plannable.get("title") or "")
            already = any(
                "module_item" in eid and page_title in eid.lower()
                for eid in existing_ids
            ) or canvas_id in existing_ids
            if already:
                skipped_known += 1
                continue
        elif canvas_id in existing_ids:
            skipped_known += 1
            continue
        # Graded discussions are emitted by the assignments pass as
        # "assignment:<assignment_id>" — the planner sees the same item as
        # "discussion:<topic_id>". Walk the plannable to find the linked
        # assignment_id and dedupe against it. Without this, the dashboard
        # shows two rows for every graded discussion (one checked, one not).
        if p_type in ("discussion_topic", "announcement"):
            linked_assignment = plannable.get("assignment_id")
            if linked_assignment and f"assignment:{linked_assignment}" in existing_ids:
                skipped_known += 1
                continue

        due_str = p.get("plannable_date") or plannable.get("due_at") or plannable.get("start_at")
        due = parse_iso(due_str)
        title = plannable.get("title") or plannable.get("name") or "Untitled"
        due = reconcile_due(due, title)
        due = sanitize_due(due, semester_start, total_weeks, title)
        link = plannable.get("html_url") or ""
        kind = _planner_item_type(p_type, plannable)

        # Calendar events: skip obvious "class session" entries (no deliverable)
        if p_type == "calendar_event":
            ctx = (plannable.get("context_code") or "")
            if any(s in ctx for s in _SKIP_CALENDAR_CONTEXT):
                continue
            # Also skip all-day events with no specific time (likely a holiday marker)
            if plannable.get("all_day") and not plannable.get("start_at"):
                continue

        detail_prefix = {
            "announcement": "Announcement",
            "calendar_event": "Calendar event",
            "wiki_page": "Page (not in module)",
        }.get(p_type, "")

        new_items.append(Item(
            week=week_number(due, semester_start, total_weeks) or week_from_title(title, total_weeks),
            courseId=course.id,
            type=kind,
            title=title,
            detail=detail_prefix,
            due=due_day_short(due),
            due_date=due.isoformat() if due else None,
            link=link,
            points=plannable.get("points_possible"),
            canvas_id=canvas_id,
            source="planner",
        ))

    print(f"  ✓ Planner: {len(raw)} total items scanned, "
          f"{skipped_known} already captured, "
          f"{skipped_other_course} other courses, "
          f"{len(new_items)} new item(s) added")
    if new_items:
        for it in new_items:
            c = next((c for c in courses if c.id == it.courseId), None)
            code = c.code if c else it.courseId
            print(f"  + [{code}] {it.type}: {it.title}"
                  + (f" (due {it.due})" if it.due != '—' else " (no due date)"))
    return new_items


# ─────────────────────────────────────────────────────────────────────────────
# Entry
# ─────────────────────────────────────────────────────────────────────────────

# ─────────────────────────────────────────────────────────────────────────────
# Token self-renewal
# ─────────────────────────────────────────────────────────────────────────────

# Instructure capped user access tokens in 2026 after a security incident.
# Student-only accounts get the strictest tier: 30 days, enforced on the API as
# well as the web UI ("Expiration date cannot be more than 30 days in the
# future", HTTP 400). Verified 2026-11-01.
#
# Rotation would mean a new secret every month and a GitHub-secret update every
# month, and a missed one freezes the board SILENTLY — the board keeps serving
# the last good data.json and looks fine. That failure already cost three weeks
# in July 2026.
#
# The way out, also verified 2026-11-01:
#   PUT /users/self/tokens/:id  token[regenerate]=1  -> new secret, SAME expiry (useless)
#   PUT /users/self/tokens/:id  token[expires_at]=…  -> SAME secret, NEW expiry (what we want)
# So the token extends its own life in place. The secret never changes, which
# means CANVAS_TOKEN never has to be touched again.
#
# One token can extend every user-generated token on the same Canvas account,
# so this also keeps the sibling archive project's token alive.
#
# Failure here is never fatal: a board that syncs is worth more than a tidy
# token, and the next run tries again. There are ~4 weekly runs inside every
# 30-day window, so a single failure has plenty of slack.

TOKEN_RENEW_BELOW_DAYS = 20      # extend once under this many days remain
TOKEN_RENEW_TO_DAYS    = 29      # never 30: Canvas rejects >30 and clocks drift


# The REAL expiry, read from Canvas, as opposed to config.json's token_expires,
# which is a hand-typed string that extend_tokens() then silently moves. On
# 2026-11-19 the config said 2026-12-01 while Canvas said 2026-12-11 — a health
# check reading the string was one day from emailing a false alarm about a
# perfectly healthy token. Published as token_expires_live for that check to use.
# Conservative by construction: the MINIMUM across tokens whose expiry is still
# in the future. extend_tokens() lifts every live token under
# TOKEN_RENEW_BELOW_DAYS up to TOKEN_RENEW_TO_DAYS, so after a successful run
# this is a safe lower bound on the runway of whichever token is authenticating.
TOKEN_EXPIRES_LIVE: str | None = None


def extend_tokens(canvas: Canvas, cfg: dict) -> None:
    """Push every live user-generated token's expiry forward. Never raises."""
    global TOKEN_EXPIRES_LIVE
    try:
        r = canvas.session.get(f"{canvas.base}/api/v1/users/self/user_generated_tokens",
                               timeout=30)
        if r.status_code != 200:
            print(f"  ⚠ token renewal: cannot list tokens (HTTP {r.status_code}) — skipping")
            return
        tokens = r.json()
    except Exception as e:
        print(f"  ⚠ token renewal: {e} — skipping")
        return

    now = datetime.now(timezone.utc)
    target = (now + timedelta(days=TOKEN_RENEW_TO_DAYS)).replace(microsecond=0)
    want = target.strftime("%Y-%m-%dT%H:%M:%SZ")

    for t in tokens:
        exp = parse_iso(t.get("expires_at"))
        if not exp:
            continue                                  # no expiry: nothing to renew
        days = (exp - now).days
        if days < 0:
            continue                                  # already dead; a human must replace it
        if days >= TOKEN_RENEW_BELOW_DAYS:
            continue                                  # plenty of runway
        try:
            pr = canvas.session.put(
                f"{canvas.base}/api/v1/users/self/tokens/{t['id']}",
                data={"token[expires_at]": want}, timeout=30)
            if pr.status_code == 200:
                print(f"  🔑 token renewed: {t.get('purpose')!r} "
                      f"{t.get('expires_at')} → {pr.json().get('expires_at')}")
            else:
                print(f"  ⚠ token renewal failed for {t.get('purpose')!r}: "
                      f"HTTP {pr.status_code} {pr.text[:120]}")
        except Exception as e:
            print(f"  ⚠ token renewal failed for {t.get('purpose')!r}: {e}")

    # Re-read: the PUTs above moved the expiries, so anything computed before
    # them is already out of date.
    try:
        r2 = canvas.session.get(f"{canvas.base}/api/v1/users/self/user_generated_tokens",
                                timeout=30)
        live = r2.json() if r2.status_code == 200 else tokens
    except Exception:
        live = tokens
    future = []
    for t in live:
        exp = parse_iso(t.get("expires_at"))
        if exp and (exp - now).days >= 0:
            future.append(exp)
    if future:
        TOKEN_EXPIRES_LIVE = min(future).date().isoformat()
        cfg_str = cfg.get("token_expires")
        print(f"  🔑 live token runway: {TOKEN_EXPIRES_LIVE} "
              f"({(min(future) - now).days}d)"
              + (f"   [config.json says {cfg_str} — stale]"
                 if cfg_str and cfg_str != TOKEN_EXPIRES_LIVE else ""))
    else:
        print("  ⚠ no live token with a future expiry — a human must make a new one")



# ── end of life ───────────────────────────────────────────────────────────────
#
# Naropa withdraws Canvas access after graduation (~May 2027). On that day every
# Canvas call starts returning 401, and without this the platform degrades into a
# nuisance: sync.yml fails every Monday, health.yml fails every Tuesday, and
# GitHub emails the owner about it forever. The board itself is still perfectly
# good — by then its links point at Google Drive — so the correct end state is
# not "broken", it is FROZEN: stop syncing, stop alerting, keep serving.
#
# Two ways in, deliberately:
#   explicit  — `sync.py --freeze`, or "frozen": true in config.json. Authoritative.
#   automatic — a 401/403 from Canvas ON OR AFTER config's `access_ends` date.
#
# The date guard is the whole point of the automatic path. A 401 BEFORE
# graduation is a real emergency (the token died and the archive still needs
# capturing), and must keep failing loudly. A 401 after graduation is simply the
# expected end. The same signal means opposite things on either side of a date,
# so the date is not optional.
#
# Transient failures never freeze: only an explicit 401/403 does. A timeout, a
# DNS failure or a 500 falls through to the normal error path.

ACCESS_ENDS_DEFAULT = "2027-05-15"   # ~graduation; override in config.json


def _access_ended(cfg: dict) -> tuple[bool, str]:
    raw = (cfg.get("access_ends") or ACCESS_ENDS_DEFAULT).strip()
    try:
        d = datetime.fromisoformat(raw).date()
    except ValueError:
        print(f"  ⚠  config access_ends={raw!r} is not an ISO date; using "
              f"{ACCESS_ENDS_DEFAULT}")
        d = datetime.fromisoformat(ACCESS_ENDS_DEFAULT).date()
    # A summer term moves the end of access by itself. While any semester she is
    # enrolled in is still running, a refusal from Canvas is a broken token, not
    # graduation, whatever date is typed in config.
    try:
        meta = json.loads(DATA_PATH.read_text()).get("term_meta") or {}
    except Exception:
        meta = {}
    for name, m in meta.items():
        end = parse_iso((m or {}).get("end_at"))
        if end and _looks_like_semester(name) and _local_date(end) > d:
            d, raw = _local_date(end), f"{_local_date(end)} ({name} ends)"
    return datetime.now(LOCAL_TZ).date() >= d, raw


def freeze_state(cfg: dict, canvas: "Canvas") -> tuple[bool, str]:
    """(frozen, reason). Only an explicit flag or a post-graduation 401 freezes."""
    if cfg.get("frozen"):
        return True, "config.json has \"frozen\": true"

    try:
        r = canvas.session.get(f"{canvas.base}/api/v1/users/self", timeout=20)
    except Exception as exc:                      # transient: never freeze on this
        print(f"  ⚠  access probe failed ({type(exc).__name__}); continuing")
        return False, ""

    if r.status_code in (401, 403):
        ended, when = _access_ended(cfg)
        if ended:
            return True, f"Canvas returned {r.status_code} on or after access_ends={when}"
        print(f"  ⚠  Canvas returned {r.status_code}, but access_ends={when} has NOT "
              f"passed — this is a live token problem, not the end of access.")
        return False, ""
    return False, ""


def announce_frozen(reason: str) -> None:
    print("\n" + "=" * 72)
    print("  FROZEN — this board is a completed archive; no sync was attempted.")
    print("=" * 72)
    print(f"  reason: {reason}")
    print("  Canvas access has ended. data.json and dashboard/archive/ are left")
    print("  exactly as they are. Everything captured to Google Drive opens from")
    print("  there.")
    print("\n  Exiting 0 ON PURPOSE. A non-zero exit here would make GitHub email")
    print("  a failure notice every week for a board that is working correctly.")
    print("  To resume (e.g. Naropa restores access): sync.py --unfreeze")
    print("=" * 72)


def mark_board_frozen(frozen: bool, reason: str = "") -> None:
    """Patch ONLY the freeze fields of data.json, so the UI can render a banner.

    Deliberately does not go through write_data(): there is no fresh Canvas data
    to write, and regenerating the board from nothing would destroy it.
    """
    if not DATA_PATH.exists():
        print(f"  ⚠  {DATA_PATH} absent; nothing to mark")
        return
    with DATA_PATH.open() as f:
        payload = json.load(f)
    if frozen:
        payload["frozen"] = True
        payload["frozen_at"] = datetime.now(timezone.utc).isoformat()
        payload["frozen_reason"] = reason
        # A finished board is title and link only, like every archived one.
        payload["items"] = [strip_archived_content(i) for i in payload.get("items") or []]
        left = [i for i in payload["items"]
                if "instructure.com" in (i.get("link") or "") and not i.get("archive_url")]
        if left:
            print(f"  ⚠  {len(left)} item(s) have no Drive copy and will stop opening:")
            for i in left[:10]:
                print(f"       {i.get('title')}")
    else:
        for k in ("frozen", "frozen_at", "frozen_reason"):
            payload.pop(k, None)
    tmp = DATA_PATH.with_suffix(".json.tmp")
    with tmp.open("w") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    tmp.replace(DATA_PATH)
    print(f"  ✓ data.json marked frozen={frozen}")


def set_config_frozen(frozen: bool) -> None:
    with CONFIG_PATH.open() as f:
        cfg = json.load(f)
    cfg["frozen"] = frozen
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    with tmp.open("w") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
    tmp.replace(CONFIG_PATH)
    print(f"  ✓ config.json frozen={frozen}")


def main() -> int:
    ap = argparse.ArgumentParser(description="Canvas → dashboard/data.json")
    ap.add_argument("--backfill", metavar="TERM",
                    help='Build a historical board for a CONCLUDED term '
                         '(e.g. --backfill "Spring 2025 Semester"). Writes only '
                         'dashboard/archive/, never data.json.')
    ap.add_argument("--list-terms", action="store_true",
                    help="List every term Canvas knows about, then exit.")
    ap.add_argument("--set-semester", metavar="TERM",
                    help='Force the board onto a specific Canvas term and skip the '
                         'rollover check for this run (e.g. --set-semester "Fall 2026 '
                         'Semester"). The only way back from a rollover that fired '
                         'early, because rule 1 forbids rolling backward.')
    ap.add_argument("--freeze", action="store_true",
                    help="Mark the board a completed archive: stop syncing and stop "
                         "alerting, keep serving. Use after Canvas access ends.")
    ap.add_argument("--unfreeze", action="store_true",
                    help="Resume syncing (e.g. Naropa restored access).")
    args = ap.parse_args()

    if args.freeze or args.unfreeze:
        set_config_frozen(bool(args.freeze))
        mark_board_frozen(bool(args.freeze),
                          "set by hand with sync.py --freeze" if args.freeze else "")
        return 0

    cfg = load_config()
    token = get_token(cfg)
    base_url = cfg["canvas_url"]
    canvas = Canvas(base_url, token)

    # Before anything else: has access ended? Renewing a token against a Canvas
    # that no longer answers, then failing, is the behaviour this prevents.
    frozen, why = freeze_state(cfg, canvas)
    if frozen:
        announce_frozen(why)
        mark_board_frozen(True, why)
        return 0

    # Keep the token alive before doing anything else. If this is the run that
    # would otherwise have been the last one, renewing first is what saves it.
    extend_tokens(canvas, cfg)

    if args.list_terms:
        fetch_raw_courses(canvas, cfg, states=("completed", "active", "invited_or_pending"))
        print("\n  Terms above; pass one verbatim to --backfill.")
        return 0

    if args.backfill:
        return backfill_term(canvas, cfg, args.backfill)

    # "completed" is included deliberately. Canvas concludes an enrolment the
    # moment a course wraps, which can happen WEEKS before the term ends — on
    # 2026-12-18 CMHC-520E "Semester 5" flipped to completed while the Fall
    # 2026 term still ran to 12-22 and the course was still workflow_state
    # "available". The active-only fetch dropped it, and 24 items disappeared
    # from the board with no error.
    #
    # The real danger was downstream: archive_current_semester() builds the
    # archive from these same courses, so the Fall 2026 archive written at
    # rollover would have omitted that course PERMANENTLY, after Canvas access
    # ends. A course that concluded mid-term is still part of that semester.
    #
    # Safe to widen: select_courses() filters by term name, so completed
    # courses from earlier terms cannot leak onto the current board. It only
    # restores the ones that belong to the term being built.
    raw_courses = fetch_raw_courses(
        canvas, cfg, states=("active", "invited_or_pending", "completed"))

    # ── Automatic semester rollover ────────────────────────────────────────
    # Everything the old manual checklist asked for is derivable from Canvas's
    # own term metadata. Two guardrails, per Brooks's requirements:
    #   (1) only switch once the new term has STARTED, and
    #   (2) only once its courses actually yield content ("available to build")
    #       — switching to an empty shell of a term would look, to Jennifer,
    #       exactly like the board had been wiped.
    #
    # The semester currently on the board lives in data.json, not config.json.
    # config.json's semester block is only a seed for the first run (or when
    # auto_rollover is off), so we adopt data.json's block here. Skipping this
    # would rebuild the previous semester's board on the very next run.
    forced_term = getattr(args, "set_semester", None)
    if forced_term:
        meta = TERM_META.get(forced_term)
        if not meta:
            print(f'❌ --set-semester "{forced_term}" is not a term Canvas returned.')
            print(f"   Terms seen this run: {', '.join(sorted(TERM_META)) or '(none)'}")
            return 1
        derived = derive_semester(forced_term, meta)
        if not derived:
            print(f'❌ could not derive a semester block for "{forced_term}".')
            return 1
        cfg = {**cfg, "semester": derived}
        print(f'  ▸ --set-semester: forcing the board onto "{forced_term}" '
              f"and skipping the rollover check for this run")
    elif cfg.get("auto_rollover", True) and DATA_PATH.exists():
        try:
            prev_sem = (json.loads(DATA_PATH.read_text()).get("semester") or {})
            if prev_sem.get("canvas_term_name"):
                cfg = {**cfg, "semester": prev_sem}
        except Exception as e:
            print(f"  ⚠ could not read current semester from data.json: {e}")

    configured_term = cfg.get("semester", {}).get("canvas_term_name")
    print(f"  ▸ board currently showing: {configured_term}")
    rollover_info: dict | None = None
    if cfg.get("auto_rollover", True) and not forced_term:
        threshold = int(cfg.get("rollover_min_items", 15))
        thin: list[tuple[str, dict, int]] = []
        chosen: tuple[str, dict, int] | None = None
        for cand_name, cand_semester in pick_active_term(cfg):
            if cand_name == configured_term:
                continue
            print(f'\n→ Candidate new term detected: "{cand_name}"')
            cand_courses = select_courses(canvas, cfg, raw=raw_courses, term_override=cand_name)
            n = len(build_items(canvas, cand_courses, {**cfg, "semester": cand_semester}))
            if n >= threshold:
                chosen = (cand_name, cand_semester, n)
                break
            print(f"  ⏸ {cand_name}: only {n} item(s) so far "
                  f"(need {threshold}) — professors haven't published content yet. "
                  f"Trying the next candidate.")
            if n:
                thin.append((cand_name, cand_semester, n))
        if not chosen:
            # A continuing internship over the summer may be one course with a
            # dozen items and never reach the threshold. Once the current term
            # is over AND the thin one has started, it is simply her term. The
            # winter "Mini" stays excluded: a one-course intersession must not
            # take the board from the semester either side of it.
            now = datetime.now(timezone.utc)
            cur_end = parse_iso((TERM_META.get(configured_term) or {}).get("end_at"))
            if cur_end and now >= cur_end:
                for name, sem, n in thin:
                    start = parse_iso((TERM_META.get(name) or {}).get("start_at"))
                    if start and start <= now and "mini" not in name.lower():
                        chosen = (name, sem, n)
                        break
        if chosen:
            cand_name, cand_semester, n = chosen
            print(f"  ✓ {cand_name}: {n} items — rolling over")
            rollover_info = {
                "from": cfg.get("semester", {}).get("name"),
                "to": cand_semester["name"],
                "at": datetime.now(timezone.utc).isoformat(),
            }
            archive_current_semester(cfg)
            cfg = {**cfg, "semester": cand_semester}
            configured_term = cand_name
        else:
            print(f'     Staying on "{configured_term}". Will re-check next sync.')

    courses = select_courses(canvas, cfg, raw=raw_courses, term_override=configured_term)
    if not courses:
        # Access can also end quietly: Canvas still answers but lists nothing.
        ended, when = _access_ended(cfg)
        if ended:
            why = f"Canvas lists no courses for {configured_term} after access_ends={when}"
            announce_frozen(why)
            mark_board_frozen(True, why)
            return 0
        # Show the term names Canvas ACTUALLY returns. At semester rollover this
        # is the one fact needed to fix config.json; guessing at it is how you
        # get another week of failed syncs.
        def _terms(state: str) -> list[str]:
            try:
                raw = list(canvas.paginate("/courses", {
                    "enrollment_state": state, "include[]": "term",
                }))
                return sorted({(c.get("term") or {}).get("name") or "(no term)" for c in raw})
            except Exception:
                return []

        active = _terms("active")
        pending = [t for t in _terms("invited_or_pending") if t not in active]
        want = cfg.get("semester", {}).get("canvas_term_name")

        msg = [f'❌ No ACTIVE courses matched canvas_term_name = "{want}".']
        msg.append("   Terms with active enrollments right now:")
        msg += [f'     • "{t}"' for t in active] or ["     (none)"]
        if pending:
            # Distinguishes "typo in the term name" from "next term hasn't opened yet"
            msg.append("   Terms you're enrolled in but NOT yet active")
            msg.append("   (course unpublished or term hasn't started — wait, don't edit config):")
            msg += [f'     • "{t}"' for t in pending]
        msg.append("   Fix: copy an ACTIVE term name EXACTLY into")
        msg.append("        config.json → semester.canvas_term_name")
        raise SystemExit("\n".join(msg))

    all_items = build_items(canvas, courses, cfg)

    # Continuous coverage self-audit — re-verifies every graded item landed
    coverage = verify_coverage(canvas, courses, all_items)
    coverage["quality"] = audit_item_quality(all_items)

    # Regression guard: never silently replace a healthy board with a degraded
    # one. Within the SAME semester, a large drop in items or courses means
    # something broke (an endpoint, a classification rule, a permissions change)
    # — fail loudly and keep the last good data.json. Across a semester change
    # the drop is expected, so the guard stands down.
    # Promote any Zoom link the content scan already found onto the course card
    adopt_zoom_from_items(courses, all_items)

    roster_change = assert_no_regression(all_items, courses, cfg)

    # Preview boards BEFORE write_data, so data.json's "upcoming" list reflects
    # what was just built rather than the previous run's.
    if not forced_term:
        build_preview_boards(canvas, cfg, raw_courses, configured_term)

    stage_previews_for_commit()

    # Enrolled but not yet opened by the instructor. Preview boards already
    # showed these; the live board dropped them, so a course simply vanished
    # from view the day its term became current.
    pending = unpublished_courses_for_term(
        canvas, configured_term, {str(c.canvas_id) for c in courses})
    for c in pending:
        print(f"  ▸ enrolled, not published yet: {c['code']}")

    write_data(courses, all_items, cfg, coverage, rollover_info, roster_change, pending)
    return 0


def build_items(canvas: Canvas, courses: list[Course], cfg: dict) -> list[Item]:
    """All four per-course passes + planner reconciliation + synthetic items."""
    ZOOM_CANDIDATES.clear()   # candidate-term builds must not leak into the real one
    if not courses:
        return []
    all_items: list[Item] = []
    with ThreadPoolExecutor(max_workers=min(8, len(courses))) as pool:
        futures = {pool.submit(fetch_course_items, canvas, c, cfg): c for c in courses}
        for fut in as_completed(futures):
            try:
                all_items.extend(fut.result())
            except Exception as e:
                course = futures[fut]
                print(f"  ⚠ {course.code} failed: {e}", file=sys.stderr)

    existing_ids = {it.canvas_id for it in all_items}
    all_items.extend(fetch_planner_reconciliation(canvas, courses, cfg, existing_ids))
    all_items.extend(generate_synthetic_items(courses, cfg))
    all_items.sort(key=lambda i: (i.week or 99, i.due_date or "9999", i.courseId, i.title.lower()))
    return all_items


def _archive_index() -> list[dict]:
    """Read the archive index so the dashboard can offer past semesters."""
    p = ARCHIVE_DIR / "index.json"
    try:
        return json.loads(p.read_text()) if p.exists() else []
    except Exception:
        return []


def strip_archived_content(d: dict) -> dict:
    """Title + link only. Removes body text lifted from Canvas pages before it is
    written into a publicly-served archive file. `detail` is kept: it is a
    provenance breadcrumb ("from: Week 3 Readings"), never content."""
    d = dict(d)
    d["summary"] = ""
    return d


def backfill_term(canvas: Canvas, cfg: dict, term_name: str) -> int:
    """Build a HISTORICAL board for a concluded term and write it straight to
    dashboard/archive/<slug>.json.

    Deliberately never touches data.json, the rollover logic, or the regression
    guard. A backfill is a read of the past; it must not be able to disturb the
    board Jennifer uses today. That isolation is the whole safety story here —
    if this function is wrong, the worst case is a bad archive file, not a wiped
    current semester.

    Concluded enrollments are invisible to enrollment_state=active, so we ask
    for "completed" too (verified 2026-08-27: 24 concluded courses across 5
    terms, all with term start_at/end_at intact).
    """
    raw = fetch_raw_courses(canvas, cfg, states=("completed", "active", "invited_or_pending"))
    if term_name not in TERM_META:
        print(f'\n❌ No term named "{term_name}" in your enrollments. Canvas returned:')
        for nm in sorted(TERM_META):
            m = TERM_META[nm]
            print(f'     • "{nm}"  courses={m["courses"]}  start={m.get("start_at")}')
        return 1

    semester = derive_semester(term_name, TERM_META[term_name])
    if not semester:
        print(f'❌ "{term_name}" has no start_at in Canvas — cannot place items into weeks.')
        return 1

    sem_cfg = {**cfg, "semester": semester}
    print(f'\n→ Backfilling "{semester["name"]}" '
          f'({semester["start_date"]}, {semester["weeks"]} weeks)')

    courses = select_courses(canvas, sem_cfg, raw=raw, term_override=term_name)
    if not courses:
        print(f'❌ No courses matched "{term_name}" after exclusions.')
        return 1
    items = build_items(canvas, courses, sem_cfg)
    adopt_zoom_from_items(courses, items)

    coverage = verify_coverage(canvas, courses, items)
    coverage["quality"] = audit_item_quality(items)

    slug = re.sub(r"[^a-z0-9]+", "-", semester["name"].lower()).strip("-") or "unknown"
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "semester": semester,
        "token_expires": cfg.get("token_expires"),
        "courses": [course_dict(c) for c in courses],
        # Title + link only on archived boards (Brooks, 2026-08-28). The `summary`
        # field carries ~180 chars lifted from Canvas overview pages. On the live
        # board that is useful context; on an archived board it is course content
        # sitting in a PUBLICLY fetchable JSON file on GitHub Pages, and prior-term
        # material includes publisher-licensed readings. Hiding it in the UI would
        # not be enough — dashboard/archive/*.json is served to anyone. Strip it.
        "items": [strip_archived_content(asdict(i)) for i in items],
        "totals": summarize(items),
        "coverage": coverage,
        "other_terms": [],
        "term_meta": {term_name: TERM_META[term_name]},
        "rollover": None,
        "roster_change": None,
        "archives": [],
        # Read-only marker. A concluded semester is a RECORD, not a to-do list:
        # the board hides checkboxes and progress counts for these so four
        # finished terms don't render as "0/949 done".
        "archived": True,
        "backfilled_at": datetime.now(timezone.utc).isoformat(),
    }

    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    out = ARCHIVE_DIR / f"{slug}.json"
    out.write_text(json.dumps(payload, indent=2, ensure_ascii=False))

    index_path = ARCHIVE_DIR / "index.json"
    try:
        index = json.loads(index_path.read_text()) if index_path.exists() else []
    except Exception:
        index = []
    index = [e for e in index if e.get("slug") != slug]
    index.append({
        "slug": slug,
        "name": semester["name"],
        "file": f"archive/{slug}.json",
        "archived_at": datetime.now(timezone.utc).isoformat(),
        "generated_at": payload["generated_at"],
        "items": len(items),
        "courses": len(courses),
        "start_date": semester["start_date"],
        "backfilled": True,
    })
    index.sort(key=lambda e: e.get("start_date") or "", reverse=True)
    index_path.write_text(json.dumps(index, indent=2, ensure_ascii=False))

    print(f'\n✓ Wrote dashboard/archive/{slug}.json '
          f'({len(items)} items, {len(courses)} courses) — data.json untouched')
    return 0


def archive_current_semester(cfg: dict) -> None:
    """Retire the outgoing semester but RETAIN it: copy the live data.json into
    dashboard/archive/<slug>.json and update an index the dashboard can browse.
    Check-offs need no archiving — KV already namespaces them by semester name."""
    if not DATA_PATH.exists():
        return
    try:
        prev = json.loads(DATA_PATH.read_text())
    except Exception as e:
        print(f"  ⚠ could not read data.json to archive: {e}")
        return
    name = (prev.get("semester") or {}).get("name") or "unknown"
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "unknown"

    # Retired semesters render like backfilled ones: read-only, no checkboxes.
    # Her check-offs are NOT lost — they live in KV namespaced by semester name,
    # and the board still shows a tick for anything she completed. Only the
    # tickable control goes away, which is right for a semester that is over.
    prev["archived"] = True
    prev["retired_at"] = datetime.now(timezone.utc).isoformat()
    # Same rule as backfill: an archived board is title + link only.
    prev["items"] = [strip_archived_content(i) for i in (prev.get("items") or [])]
    # Signals that the CONTENT (files, pages, submissions) still needs pulling
    # into the Drive archive. Canvas access ends after graduation; a retired
    # semester whose content was never captured is the failure case this flags.
    prev.setdefault("content_archive", "pending")

    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    (ARCHIVE_DIR / f"{slug}.json").write_text(json.dumps(prev, indent=2, ensure_ascii=False))

    index_path = ARCHIVE_DIR / "index.json"
    try:
        index = json.loads(index_path.read_text()) if index_path.exists() else []
    except Exception:
        index = []
    index = [e for e in index if e.get("slug") != slug]
    index.append({
        "slug": slug,
        "name": name,
        "file": f"archive/{slug}.json",
        "archived_at": datetime.now(timezone.utc).isoformat(),
        "generated_at": prev.get("generated_at"),
        "items": len(prev.get("items") or []),
        "courses": len(prev.get("courses") or []),
        "start_date": (prev.get("semester") or {}).get("start_date"),
        "content_archive": prev.get("content_archive", "pending"),
    })
    index.sort(key=lambda e: e.get("start_date") or "", reverse=True)
    index_path.write_text(json.dumps(index, indent=2, ensure_ascii=False))
    print(f"  📦 archived '{name}' → dashboard/archive/{slug}.json "
          f"({len(prev.get('items') or [])} items retained)")
    # Loud on purpose. This is the moment the content grab must happen: Canvas
    # keeps concluded courses only while she is enrolled, and after graduation
    # this window closes for good.
    print(f"\n  {'=' * 68}")
    print(f"  ⚠ ACTION REQUIRED — '{name}' is retired. Capture its CONTENT now:")
    print(f"      cd ~/'Naropa Archive'")
    print(f"      python3 capture_term.py \"{(prev.get('semester') or {}).get('canvas_term_name') or name}\"")
    print(f"    Board links for this semester point at Canvas. Canvas access ends")
    print(f"    after graduation; the Drive copy is what survives.")
    print(f"  {'=' * 68}\n")


# ─────────────────────────────────────────────────────────────────────────────
# Synthetic items — recurring weekly tasks that don't exist as Canvas items
# but Jennifer needs to track anyway.
# ─────────────────────────────────────────────────────────────────────────────

# Course-name patterns that trigger the "Update Hours in Supervision Assist"
# weekly to-do. Matched case-insensitively against the course name.
SUPERVISION_HOURS_COURSE_PATTERNS = re.compile(r"\b(practicum|internship)\b", re.IGNORECASE)
SUPERVISION_ASSIST_URL = "https://app.supervisionassist.com/"


def generate_synthetic_items(courses: list[Course], cfg: dict) -> list[Item]:
    """Generate recurring weekly to-dos for courses that don't surface them in Canvas.

    Currently: one 'Update Hours in Supervision Assist' item per week for each
    course whose name contains 'Practicum' or 'Internship'. Stable canvas_id
    (`synthetic:supervision_assist:{canvas course id}:wk{n}`) so check-offs persist
    across syncs."""
    semester = cfg["semester"]
    semester_start = parse_iso(semester["start_date"]) or datetime.now(timezone.utc)
    total_weeks = int(semester["weeks"])

    out: list[Item] = []
    for course in courses:
        haystack = f"{course.name} {course.code}"
        if not SUPERVISION_HOURS_COURSE_PATTERNS.search(haystack):
            continue
        for wk in range(1, total_weeks + 1):
            # Due Sunday end-of-day for that week
            week_start = semester_start + timedelta(days=(wk - 1) * 7)
            due = week_start + timedelta(days=6, hours=23, minutes=59)
            out.append(Item(
                week=wk,
                courseId=course.id,
                type="assignment",
                title="Update Hours in Supervision Assist",
                detail="Weekly hours log",
                due=due_day_short(due),
                due_date=due.isoformat(),
                link=SUPERVISION_ASSIST_URL,
                points=None,
                canvas_id=f"synthetic:supervision_assist:{course.canvas_id}:wk{wk}",
                source="synthetic",
            ))
        print(f"  ↳ {course.code}: added {total_weeks} weekly 'Supervision Assist' to-dos")
    return out


if __name__ == "__main__":
    sys.exit(main())
