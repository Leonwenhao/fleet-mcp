#!/usr/bin/env python3
"""fleet-sync: initialize, lint, scan, snapshot, upload, and revoke for fleet-mcp.

Python 3.9+ standard library only.
Subcommands: init, lint, snapshot, upload, run, loop, revoke.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
try:
    import msvcrt
except ImportError:
    msvcrt = None

SCHEMA = 1
FRONT_MATTER_KEYS = ("project", "title", "status", "as_of", "updated_by")
STATUSES = ("on_track", "at_risk", "blocked", "paused", "done")
STATE_MAX_CHARS = 6000
FUTURE_SLACK = dt.timedelta(minutes=5)
MAX_CHANGES_PER_PROJECT = 100
MAX_CHANGES = 500
DEFAULT_MAX_DOC_BYTES = 200000
DEFAULT_MAX_SNAPSHOT_BYTES = 3000000
DEFAULT_HEARTBEAT_MINUTES = 20
HEARTBEAT_GRACE = dt.timedelta(minutes=1)
DEFAULT_LOOP_SECONDS = 300
UPLOAD_STATE = "upload.json"
CHANGES_STATE = "changes.json"
IGNORED_FILES = (".DS_Store", ".gitkeep")
LOCAL_TIMEOUT = 30

TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
PROJECT_ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
DECISION_HEADING_RE = re.compile(r"^## (\d{4}-\d{2}-\d{2}): (\S.*)$")
RETIRED_RE = re.compile(r"^Status: retired on \d{4}-\d{2}-\d{2}, replaced by \S+")
# Strict CommonMark fence rules (aligned with server/src/sections.ts).
FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
FENCE_CLOSE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*$")
H1_RE = re.compile(r"^# +(\S.*?)\s*#*\s*$")
FM_LINE_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*)\s*:(.*)$")
LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+\S")


class SyncError(Exception):
    """Recoverable step failure."""


# --------------------------------------------------------------------------- time


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def fmt_time(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def epoch_time(seconds: float) -> str:
    return fmt_time(dt.datetime.fromtimestamp(int(seconds), dt.timezone.utc))


def parse_time(value: str):
    """Strict `YYYY-MM-DDTHH:MM:SSZ` parser; None when invalid."""
    if not isinstance(value, str) or not TIME_RE.match(value):
        return None
    try:
        return dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


# --------------------------------------------------------------------------- output


class Log:
    """One line per step on stdout, flushed."""

    def __init__(self, stream=None, stamp=True):
        self.stream = stream or sys.stdout
        self.stamp = stamp

    def line(self, step: str, message: str) -> None:
        prefix = f"{fmt_time(utc_now())} " if self.stamp else ""
        print(f"{prefix}{step}: {message}", file=self.stream, flush=True)


# --------------------------------------------------------------------------- config


class Fleet:
    """Validated fleet.json configuration and resolved paths."""

    def __init__(self, root: Path, config_path: Path | None = None):
        self.root = root
        self.config_path = config_path or (root / "fleet.json")
        try:
            self.cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise SyncError(f"cannot read {self.config_path}: {e}") from None
        if not isinstance(self.cfg, dict):
            raise SyncError("fleet.json must be a JSON object")
        self.name = str(self.cfg.get("name") or "fleet-mcp")
        cards_dir = self.cfg.get("cards_dir") or "cards"
        if not isinstance(cards_dir, str) or not cards_dir.strip():
            raise SyncError("fleet.json: cards_dir must be a non-empty string")
        cd = Path(cards_dir).expanduser()
        self.cards_dir = cd if cd.is_absolute() else (self.root / cd)
        self.cards_dir_display = cards_dir.rstrip("/")
        raw_asks = self.cfg.get("ask_sections")
        if raw_asks is None:
            raw_asks = {"me": "Open asks"}
        if not isinstance(raw_asks, dict) or not raw_asks:
            raise SyncError("fleet.json: ask_sections must be a non-empty object")
        self.ask_sections = {}
        for key, heading in raw_asks.items():
            if not isinstance(key, str) or not key.strip() or not isinstance(heading, str) or not heading.strip():
                raise SyncError("fleet.json: ask_sections keys and headings must be non-empty strings")
            self.ask_sections[key.strip()] = heading.strip()
        self.projects = self.cfg.get("projects") or {}
        if not isinstance(self.projects, dict) or not self.projects:
            raise SyncError("fleet.json has no projects")
        self.ids = list(self.projects)
        self.principals = self.cfg.get("principals") or {}
        if not isinstance(self.principals, dict) or not self.principals:
            raise SyncError("fleet.json has no principals")
        limits = self.cfg.get("limits") or {}
        self.max_doc_bytes = int(limits.get("max_doc_bytes", DEFAULT_MAX_DOC_BYTES))
        self.max_snapshot_bytes = int(limits.get("max_snapshot_bytes", DEFAULT_MAX_SNAPSHOT_BYTES))
        self.upload_heartbeat_minutes = int(limits.get("upload_heartbeat_minutes", DEFAULT_HEARTBEAT_MINUTES))
        self._validate()

    def _validate(self):
        for pid, p in self.projects.items():
            if not PROJECT_ID_RE.match(pid):
                raise SyncError(f"fleet.json project {pid!r}: id must be lowercase letters, digits, and hyphens")
            if not isinstance(p, dict) or not isinstance(p.get("title"), str) or not p["title"].strip():
                raise SyncError(f"fleet.json project {pid}: missing title")
            base_url = p.get("docs_base_url")
            if base_url is not None and (not isinstance(base_url, str) or not base_url.startswith("https://")):
                raise SyncError(f"fleet.json project {pid}: docs_base_url must be https://")
        for principal, policy in self.principals.items():
            if not isinstance(policy, dict) or not isinstance(policy.get("projects"), list):
                raise SyncError(f"fleet.json principal {principal}: missing projects list")
            for pid in policy["projects"]:
                if pid not in self.projects:
                    raise SyncError(f"fleet.json principal {principal}: unknown project {pid!r}")

    @property
    def state_dir(self) -> Path:
        return self.root / "sync" / "state"

    @property
    def required_sections(self) -> tuple[str, ...]:
        return ("Goal", "Status", *self.ask_sections.values(), "Next", "Key links")

    @property
    def ask_headings(self) -> tuple[str, ...]:
        return tuple(self.ask_sections.values())

    def project_card_dir(self, pid: str) -> Path:
        return self.cards_dir / pid

    def project_repo_dir(self, pid: str) -> Path | None:
        raw = self.projects[pid].get("repo_dir")
        if not isinstance(raw, str) or not raw.strip():
            return None
        p = Path(raw).expanduser()
        return p if p.is_absolute() else (self.root / p)

    def doc_url(self, pid: str, rel: str) -> str | None:
        base = self.projects[pid].get("docs_base_url")
        if not base:
            return None
        return base.rstrip("/") + "/" + urllib.parse.quote(rel, safe="/")

    def private_projects_relative_to(self, pid: str) -> list[str]:
        """Other project IDs that have strictly narrower principal visibility than `pid`."""
        viewers = {name for name, pol in self.principals.items() if pid in pol["projects"]}
        if len(viewers) <= 1:
            return []
        private = []
        for other in self.ids:
            if other == pid:
                continue
            other_viewers = {name for name, pol in self.principals.items() if other in pol["projects"]}
            if viewers - other_viewers:
                private.append(other)
        return private


# --------------------------------------------------------------------------- secret scan

_PLACEHOLDER_RE = re.compile(
    r"^(?:[xX.•…*-]{3,}|(?i:redacted|placeholder|example|none|null|unset|empty|tbd|todo|n/a)"
    r"|\$\{[^}]+\}|\$\([^)]+\)|\{\{[^}]+\}\}|<[^>]+>|\[[^\]]+\]"
    r"|(?:os\.environ|os\.getenv|process\.env|env\.|getenv)\S*)$"
)
_DATE_LIKE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")
_CALL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*\(")
_KEYWORD_RE = re.compile(
    r"(?i)(?<![A-Za-z])(?:api[_ -]?keys?|keys?|tokens?|secrets?|passwords?|passwd|passphrase|credentials?"
    r"|bearer|auth|private|seed|mnemonic|access[_ -]?keys?|access[_ -]?codes?|apikey)(?![A-Za-z])"
)
_HEX_BLOB_RE = re.compile(r"(?<![A-Za-z0-9])(?:0x)?[0-9a-fA-F]{32,}(?![A-Za-z0-9])")
_TOKEN_BLOB_RE = re.compile(r"(?<![A-Za-z0-9+/_-])[A-Za-z0-9+/_-]{24,}={0,2}(?![A-Za-z0-9+/_=-])")
_RAW_ETH_KEY_RE = re.compile(r"(?<![A-Za-z0-9])0x[0-9a-fA-F]{64}(?![A-Za-z0-9])")
_TX_CONTEXT_RE = re.compile(r"(?i)\b(?:tx|txid|transaction|commit|sha256|hash|digest|block)\b")
_SOLANA_KEYPAIR_RE = re.compile(r"\[\s*(?:\d{1,3}\s*,\s*){31,63}\d{1,3}\s*\]")
_URL_QUERY_SECRET_RE = re.compile(
    r"(?i)[?&](?:key|api[_-]?key|apikey|token|access[_-]?token|secret|auth|password|sig|signature)"
    r"=([A-Za-z0-9._~%+/-]{16,})"
)
_URL_PATH_KEY_RE = re.compile(
    r"https?://[^\s/]+/(?:v\d+|rpc|api)/([A-Za-z0-9_-]{24,})(?=[/?#\s\"']|$)"
)
_SEED_PREFIX_RE = re.compile(r"(?i)^(?:seed|mnemonic|recovery|backup|phrase|wallet)(?:\s+\w+){0,2}\s*:\s*")
_SEED_WORD_RE = re.compile(r"^[a-z]{3,8}$")
_SEED_SKIP_RE = re.compile(r"^(?:\d+[.):]?|[-*+>|•])$")
_SEED_STOPWORDS = frozenset(
    "the and for with was are has but from not its his her she him them their than been were "
    "which would should could does did can our your what why how who per via yes let this that "
    "these those into onto over under after before when where while then here there".split()
)
_SEED_LENGTHS = (12, 15, 18, 21, 24)


def _placeholder(value: str) -> bool:
    """True only for explicit placeholder syntax or function calls, never arbitrary `$` passwords."""
    v = value.strip().strip("\"'`")
    return not v or bool(_PLACEHOLDER_RE.match(v) or _CALL_RE.match(v))


def _has_digit_alpha(s: str) -> bool:
    return any(c.isdigit() for c in s) and any(c.isalpha() for c in s)


def _classes(s: str) -> int:
    return sum((any(c.isdigit() for c in s), any(c.islower() for c in s), any(c.isupper() for c in s)))


def _secretish(value: str) -> bool:
    v = value.strip().strip("\"'`")
    if _placeholder(v) or _DATE_LIKE_RE.match(v):
        return False
    return _has_digit_alpha(v) or (len(v) >= 16 and _classes(v) >= 2)


def _jwt_like(m) -> bool:
    return all(_has_digit_alpha(seg) for seg in m.group(0).split("."))


def _solana_keypair(m) -> bool:
    nums = [int(n) for n in re.findall(r"\d+", m.group(0))]
    return len(nums) in (32, 64) and all(0 <= n <= 255 for n in nums)


def _url_path_secret(m) -> bool:
    seg = m.group(1)
    return not _placeholder(seg) and (_classes(seg) == 3 or (len(seg) >= 30 and _has_digit_alpha(seg)))


SECRET_RULES = [
    ("private key block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"), None),
    ("API key (sk-...)", re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{20,}"),
     lambda m: _has_digit_alpha(m.group(0)[3:])),
    ("Stripe secret key", re.compile(r"(?<![A-Za-z0-9])(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}"), None),
    ("GitHub token", re.compile(r"(?<![A-Za-z0-9])(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}"), None),
    ("GitHub fine-grained token", re.compile(r"(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{30,}"), None),
    ("AWS access key id", re.compile(
        r"(?<![A-Z0-9])(?:AKIA|ASIA|ABIA|ACCA|AGPA|AIDA|AROA|AIPA|ANPA|ANVA)[A-Z0-9]{16}(?![A-Z0-9])"), None),
    ("AWS secret access key", re.compile(
        r"(?i)aws.{0,24}?(?:secret|access).{0,24}?[:=]\s*[\"']?[A-Za-z0-9/+]{40}(?![A-Za-z0-9/+])"), None),
    ("Slack token", re.compile(r"(?<![A-Za-z0-9])xox[abposr]-[A-Za-z0-9-]{10,}"), None),
    ("Slack app token", re.compile(r"(?<![A-Za-z0-9])xapp-\d-[A-Za-z0-9-]{10,}"), None),
    ("Slack webhook URL", re.compile(r"https://hooks\.slack\.com/services/T[A-Za-z0-9]+/B[A-Za-z0-9]+/[A-Za-z0-9]+"),
     None),
    ("Google API key", re.compile(r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{35}"), None),
    ("GitLab token", re.compile(r"(?<![A-Za-z0-9])glpat-[A-Za-z0-9_-]{20,}"), None),
    ("npm token", re.compile(r"(?<![A-Za-z0-9])npm_[A-Za-z0-9]{36}"), None),
    ("Hugging Face token", re.compile(r"(?<![A-Za-z0-9])hf_[A-Za-z0-9]{30,}"), None),
    ("Telegram bot token", re.compile(r"(?<![0-9])[0-9]{8,10}:AA[A-Za-z0-9_-]{33}(?![A-Za-z0-9_-])"), None),
    ("SendGrid API key", re.compile(r"(?<![A-Za-z0-9])SG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{24,}"), None),
    ("JWT", re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), None),
    ("JWT-like token", re.compile(
        r"(?<![A-Za-z0-9_.-])[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}(?![A-Za-z0-9_-])"),
     _jwt_like),
    ("credentials in URL", re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s/:@]+:([^\s/@]+)@"),
     lambda m: not _placeholder(m.group(1))),
    ("secret in URL query", _URL_QUERY_SECRET_RE, lambda m: _secretish(m.group(1))),
    ("secret in API URL path", _URL_PATH_KEY_RE, _url_path_secret),
    ("bearer token", re.compile(r"(?i)\bbearer\s+([A-Za-z0-9._~+/-]{20,}=*)"),
     lambda m: _has_digit_alpha(m.group(1))),
    ("password/secret assignment", re.compile(
        r"(?i)(?<![A-Za-z0-9])(?:password|passwd|pwd|passphrase|secret|client[_-]?secret|api[_-]?key|apikey"
        r"|access[_-]?token|auth[_-]?token|refresh[_-]?token|private[_-]?key|access[_-]?code|token)"
        r"\s*=\s*[\"']?([^\s\"'`,;]{4,})"),
     lambda m: not _placeholder(m.group(1))),
    ("password/secret value", re.compile(
        r"(?i)(?<![A-Za-z0-9])[\"'`]?(?:password|passwd|passphrase|secret|client[_-]?secret|api[_-]?key|apikey"
        r"|access[_-]?token|auth[_-]?token|refresh[_-]?token|private[_-]?key|access[_-]?code|token|code)"
        r"[\"'`]?\s*:\s*[\"'`]?([^\s\"'`,;}]{8,})"),
     lambda m: _secretish(m.group(1))),
    (".env secret assignment", re.compile(
        r"^\s*(?:export\s+)?[A-Z][A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|PASS|PWD|CREDENTIALS?)[A-Z0-9_]*"
        r"\s*=\s*[\"']?([^\s\"']{4,})"),
     lambda m: not _placeholder(m.group(1))),
    ("Solana keypair array", _SOLANA_KEYPAIR_RE, _solana_keypair),
]


def _seed_tokens(line: str) -> list[str] | None:
    """Lowercase candidate words from a line if the line could be part of a seed phrase."""
    cleaned = _SEED_PREFIX_RE.sub("", line.strip()).strip("`\"'")
    if not cleaned:
        return None
    tokens = [t for t in re.split(r"[\s,]+", cleaned) if t]
    words = [t for t in tokens if not _SEED_SKIP_RE.match(t)]
    if not words:
        return None
    low = [w.lower() for w in words]
    if all(_SEED_WORD_RE.match(w) for w in low) and not any(w in _SEED_STOPWORDS for w in low):
        return low
    return None


def _seed_phrase(line: str) -> bool:
    words = _seed_tokens(line)
    return words is not None and len(words) in _SEED_LENGTHS


def _keyword_blob(line: str) -> bool:
    if not _KEYWORD_RE.search(line):
        return False
    if _HEX_BLOB_RE.search(line):
        return True
    for m in _TOKEN_BLOB_RE.finditer(line):
        blob = m.group(0)
        if blob.count("/") < 3 and not _placeholder(blob) and _has_digit_alpha(blob) and (
            _classes(blob) == 3 or len(blob) >= 24
        ):
            return True
    return False


def scan_line(line: str):
    """Label of the first secret pattern on this line, or None."""
    for label, rx, check in SECRET_RULES:
        for m in rx.finditer(line):
            if check is None or check(m):
                return label
    if _RAW_ETH_KEY_RE.search(line) and not _TX_CONTEXT_RE.search(line):
        return "raw 64-hex private key"
    if _keyword_blob(line):
        return "long hex/token value next to a key-like word"
    if _seed_phrase(line):
        return "seed phrase"
    return None


def scan_secrets(text: str):
    """[(line_number, label)] for every line that looks like it holds a secret."""
    lines = text.split("\n")
    hits = []
    hit_lines = set()
    for i, line in enumerate(lines, 1):
        label = scan_line(line)
        if label:
            hits.append((i, label))
            hit_lines.add(i)
    # Multi-line seed phrase check: consecutive short-word-only lines totaling 12/15/18/21/24 words.
    run_start, run_words = None, 0
    for i, line in enumerate(lines, 1):
        words = _seed_tokens(line)
        if words and 1 <= len(words) <= 12:
            if run_start is None:
                run_start, run_words = i, len(words)
            else:
                run_words += len(words)
            if run_words in _SEED_LENGTHS and i > run_start and run_start not in hit_lines:
                hits.append((run_start, "multi-line seed phrase"))
                hit_lines.add(run_start)
                run_start, run_words = None, 0
        else:
            run_start, run_words = None, 0
    hits.sort(key=lambda pair: pair[0])
    return hits


def run_gitleaks(cards_dir: Path) -> dict[Path, list[tuple[int, str]]]:
    """Optional gitleaks scan when `gitleaks` is installed; returns {abs_path: [(line, rule)]}."""
    if os.environ.get("FLEET_DISABLE_GITLEAKS") == "1":
        return {}
    binary = shutil.which("gitleaks")
    if not binary or not cards_dir.is_dir():
        return {}
    try:
        proc = subprocess.run(
            [binary, "detect", "--no-git", "--source", str(cards_dir), "--report-format", "json",
             "--report-path", "-", "--no-banner", "--exit-code", "0"],
            capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if proc.returncode != 0 or not proc.stdout.strip():
        return {}
    try:
        items = json.loads(proc.stdout)
    except ValueError:
        return {}
    found: dict[Path, list[tuple[int, str]]] = {}
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_file = item.get("File")
            if not isinstance(raw_file, str):
                continue
            fp = Path(raw_file)
            if not fp.is_absolute():
                fp = (cards_dir / fp).resolve()
            else:
                fp = fp.resolve()
            line_no = int(item.get("StartLine") or 1)
            rule = str(item.get("RuleID") or "gitleaks")
            found.setdefault(fp, []).append((line_no, f"gitleaks:{rule}"))
    return found


# --------------------------------------------------------------------------- lint


class Finding:
    __slots__ = ("path", "line", "message", "secret")

    def __init__(self, path, line, message, secret=False):
        self.path, self.line, self.message, self.secret = path, line, message, secret

    def __str__(self):
        return f"{self.path}:{self.line}: {self.message}"


class CardFile:
    __slots__ = ("rel", "abs", "display", "kind", "doc_id", "data", "text", "secret_ok", "findings", "meta")

    def __init__(self, rel, abs_path, display):
        self.rel, self.abs, self.display = rel, abs_path, display
        self.kind = self.doc_id = self.data = self.text = None
        self.secret_ok = False
        self.findings = []
        self.meta = {}


class ProjectLint:
    def __init__(self, pid):
        self.pid = pid
        self.files: dict[str, CardFile] = {}
        self.findings: list[Finding] = []
        self.notes: list[str] = []

    @property
    def state(self):
        return self.files.get("STATE.md")

    @property
    def card_present(self):
        return self.state is not None

    @property
    def card_valid(self):
        return self.state is not None and self.state.secret_ok and not self.state.findings


def classify_card_path(pid: str, rel: str):
    """(kind, doc_id, None) for a card file, or (None, None, reason)."""
    if rel == "STATE.md":
        return "state", f"{pid}/STATE", None
    if rel == "DECISIONS.md":
        return "decisions", f"{pid}/DECISIONS", None
    parts = rel.split("/")
    if parts[0] == "docs":
        if len(parts) != 2:
            return None, None, "docs/ holds files only, no subfolders"
        name = parts[1]
        if not name.endswith(".md"):
            return None, None, "docs/ holds markdown files only (docs/<slug>.md)"
        if not SLUG_RE.match(name[:-3]):
            return None, None, "doc file name must be a lowercase slug of letters, digits and hyphens (docs/<slug>.md)"
        return "doc", f"{pid}/docs/{name[:-3]}", None
    return None, None, "unexpected file: a project folder holds only STATE.md, DECISIONS.md and docs/<slug>.md"


def _unquote(value: str) -> str:
    v = value.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        return v[1:-1]
    return v


def _markdown_lines(lines, start=0):
    """(index, line) for lines outside CommonMark fenced code blocks (aligned with server/src/sections.ts)."""
    fence = None
    for i in range(start, len(lines)):
        line = lines[i]
        if fence is not None:
            close = FENCE_CLOSE_RE.match(line)
            if close and close.group(1)[0] == fence[0] and len(close.group(1)) >= len(fence):
                fence = None
            continue
        opened = FENCE_OPEN_RE.match(line)
        if opened:
            fence = opened.group(1)
            continue
        yield i, line


def lint_state(text: str, pid: str, required_sections: tuple[str, ...], ask_headings: tuple[str, ...], now):
    """Returns (problems [(line, message)], meta)."""
    problems = []
    lines = [ln[:-1] if ln.endswith("\r") else ln for ln in text.split("\n")]
    meta = {"values": {}, "valid": {}, "fm_end": 0}
    if len(text) > STATE_MAX_CHARS:
        problems.append((1, f"STATE.md is {len(text):,} characters; the limit is {STATE_MAX_CHARS:,} "
                            "(move long material to docs/)"))
    body_start = 0
    fm = {}
    if not lines or lines[0].strip() != "---":
        problems.append((1, "front matter missing: line 1 must be ---"))
    else:
        end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
        if end is None:
            problems.append((1, "front matter is not closed with ---"))
            body_start = 1
        else:
            body_start = end + 1
            meta["fm_end"] = end + 1
            for i in range(1, end):
                raw = lines[i]
                if not raw.strip():
                    continue
                m = FM_LINE_RE.match(raw)
                if not m:
                    problems.append((i + 1, "front matter line is not 'key: value'"))
                    continue
                key, value = m.group(1), _unquote(m.group(2))
                if key not in FRONT_MATTER_KEYS:
                    problems.append((i + 1, f"unknown front matter key '{key}' (keys are exactly: "
                                            f"{', '.join(FRONT_MATTER_KEYS)})"))
                elif key in fm:
                    problems.append((i + 1, f"duplicate front matter key '{key}'"))
                else:
                    fm[key] = (value, i + 1)
            for key in FRONT_MATTER_KEYS:
                if key not in fm:
                    problems.append((1, f"front matter key '{key}' missing"))

    def check(key, ok, message):
        if key in fm:
            value, line = fm[key]
            meta["values"][key] = value
            if ok(value):
                meta["valid"][key] = True
            else:
                problems.append((line, message.format(value=value)))

    check("project", lambda v: v == pid, "project '{value}' does not match folder '%s'" % pid)
    check("title", bool, "title is empty")
    check("status", lambda v: v in STATUSES, "status '{value}' is not one of " + ", ".join(STATUSES))
    if "as_of" in fm:
        value, line = fm["as_of"]
        meta["values"]["as_of"] = value
        t = parse_time(value)
        if t is None:
            problems.append((line, f"as_of '{value}' is not a UTC time YYYY-MM-DDTHH:MM:SSZ "
                                   "(use date -u +%Y-%m-%dT%H:%M:%SZ)"))
        elif t > now + FUTURE_SLACK:
            problems.append((line, f"as_of {value} is more than 5 minutes in the future (times are UTC; "
                                   "use date -u +%Y-%m-%dT%H:%M:%SZ)"))
        else:
            meta["valid"]["as_of"] = True
    check("updated_by", bool, "updated_by is empty")

    headings = [(i + 1, line[3:].strip()) for i, line in _markdown_lines(lines, body_start)
                if line.startswith("## ") or line.rstrip() == "##"]
    seen = {}
    for line_no, name in headings:
        if name not in required_sections:
            problems.append((line_no, f"unexpected section '## {name}' (STATE.md has exactly: "
                                      + ", ".join("## " + s for s in required_sections) + ")"))
        elif name in seen:
            problems.append((line_no, f"section '## {name}' appears more than once (first at line {seen[name]})"))
        else:
            seen[name] = line_no
    for name in required_sections:
        if name not in seen:
            problems.append((1, f"section '## {name}' missing"))
    present = [n for n in required_sections if n in seen]
    by_line = sorted(present, key=lambda n: seen[n])
    if by_line != present:
        first_bad = next(n for n, e in zip(by_line, present) if n != e)
        problems.append((seen[first_bad], "sections out of order; the order is " + ", ".join(required_sections)))
    heading_lines = sorted(ln for ln, _ in headings)
    for name in ask_headings:
        if name not in seen:
            continue
        start = seen[name]
        end = next((ln for ln in heading_lines if ln > start), len(lines) + 1)
        body = [lines[i] for i in range(start, end - 1)]
        if not any(LIST_ITEM_RE.match(b) for b in body):
            problems.append((start, f"'## {name}' has no list item; write '- None' when nothing is open"))
    return problems, meta


def lint_decisions(text: str):
    problems = []
    lines = [ln[:-1] if ln.endswith("\r") else ln for ln in text.split("\n")]
    last = None
    for i, line in _markdown_lines(lines):
        if not (line.startswith("## ") or line.rstrip() == "##"):
            continue
        m = DECISION_HEADING_RE.match(line.rstrip())
        if not m:
            problems.append((i + 1, "decision heading must be '## YYYY-MM-DD: title'"))
            continue
        try:
            day = dt.date.fromisoformat(m.group(1))
        except ValueError:
            problems.append((i + 1, f"decision heading date {m.group(1)} is not a valid date"))
            continue
        if last is not None and day < last:
            problems.append((i + 1, f"entry dated {day} is below a newer entry dated {last}; "
                                    "append new entries at the bottom"))
        last = day if last is None or day > last else last
    return problems


def lint_doc(text: str):
    first = text.split("\n", 1)[0].rstrip("\r")
    if first.startswith("Status: retired") and not RETIRED_RE.match(first):
        return [(1, "retired marker must read 'Status: retired on YYYY-MM-DD, replaced by <id>'")]
    return []


def check_cross_project_leaks(text: str, private_ids: list[str]) -> list[tuple[int, str]]:
    """Warn if a shared project card explicitly references a private project's card/doc ID."""
    if not private_ids:
        return []
    rx = re.compile(r"(?i)(?<![A-Za-z0-9_-])(" + "|".join(re.escape(p) for p in private_ids)
                    + r")/(?:STATE|DECISIONS|docs/[a-z0-9-]+)")
    found = []
    for i, line in enumerate(text.split("\n"), 1):
        m = rx.search(line)
        if m:
            found.append((i, f"cross-project leak: references private project '{m.group(1)}' from a shared project"))
    return found


def lint_project(fleet: Fleet, pid: str, now=None, gitleaks_hits=None) -> ProjectLint:
    now = now or utc_now()
    pl = ProjectLint(pid)
    card_dir = fleet.project_card_dir(pid)
    display_prefix = f"{fleet.cards_dir_display}/{pid}"
    if not card_dir.is_dir():
        pl.notes.append(f"{display_prefix}: project card folder does not exist yet")
        return pl
    private_ids = fleet.private_projects_relative_to(pid)
    paths = []
    for dirpath, dirnames, filenames in os.walk(card_dir):
        dirnames[:] = sorted(d for d in dirnames if d != ".git")
        for name in sorted(filenames):
            if name in IGNORED_FILES:
                continue
            full = Path(dirpath) / name
            paths.append((full.relative_to(card_dir).as_posix(), full))
    for rel, full in paths:
        cf = CardFile(rel, full, f"{display_prefix}/{rel}")
        pl.files[rel] = cf
        kind, doc_id, reason = classify_card_path(pid, rel)
        cf.kind, cf.doc_id = kind, doc_id

        def add(line, message, secret=False, _cf=cf):
            f = Finding(_cf.display, line, message, secret)
            _cf.findings.append(f)
            pl.findings.append(f)

        if reason:
            add(1, reason)
        st = os.lstat(full)
        if not os.path.isfile(full) or os.path.islink(full):
            add(1, "not a regular file (symlinks are not scanned or uploaded)", secret=True)
            continue
        if st.st_size > fleet.max_doc_bytes:
            add(1, f"{st.st_size:,} bytes exceeds max_doc_bytes {fleet.max_doc_bytes:,}; not scanned or uploaded",
                secret=True)
            continue
        data = full.read_bytes()
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            add(1, "not UTF-8 text; cannot be scanned for secrets, so it is never uploaded", secret=True)
            continue
        cf.data, cf.text = data, text
        hits = list(scan_secrets(text))
        if gitleaks_hits:
            for gl_line, gl_rule in gitleaks_hits.get(full.resolve(), []):
                hits.append((gl_line, gl_rule))
        if hits:
            for line_no, label in sorted(set(hits)):
                add(line_no, f"secret: looks like a {label} (value not shown); file excluded", secret=True)
            # Never run structural lint on a secret-bearing file, so raw values are never echoed into lint_errors.
            cf.secret_ok = False
            continue
        cf.secret_ok = True
        if kind == "state":
            problems, cf.meta = lint_state(text, pid, fleet.required_sections, fleet.ask_headings, now)
        elif kind == "decisions":
            problems = lint_decisions(text)
        elif kind == "doc":
            problems = lint_doc(text)
        else:
            problems = []
        problems = list(problems) + check_cross_project_leaks(text, private_ids)
        for line_no, message in sorted(problems, key=lambda p: p[0]):
            add(line_no, message)
    return pl


def lint_all(fleet: Fleet, now=None, only=None, use_gitleaks=True):
    gl = run_gitleaks(fleet.cards_dir) if use_gitleaks else {}
    results = {}
    for pid in fleet.ids:
        if only and pid != only:
            continue
        results[pid] = lint_project(fleet, pid, now, gl)
    return results


# --------------------------------------------------------------------------- read-only git facts


def _git_ro(cwd: Path, *args) -> subprocess.CompletedProcess | None:
    env = dict(os.environ)
    env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"})
    try:
        return subprocess.run(
            ["git", "-C", str(cwd), "-c", "core.quotepath=off", *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, timeout=LOCAL_TIMEOUT, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _redact_summary(subject: str) -> str:
    return "(summary withheld: matched a secret pattern)" if scan_line(subject) else subject


def read_git_summary(repo_dir: Path | None) -> dict | None:
    """Read-only git summary for a project's repo_dir, or None when unavailable."""
    if repo_dir is None or not repo_dir.is_dir():
        return None
    top = _git_ro(repo_dir, "rev-parse", "--is-inside-work-tree")
    if not top or top.returncode != 0 or top.stdout.strip() != "true":
        return None
    branch_proc = _git_ro(repo_dir, "symbolic-ref", "--short", "-q", "HEAD")
    branch = branch_proc.stdout.strip() if branch_proc and branch_proc.returncode == 0 else "detached"
    log_proc = _git_ro(repo_dir, "log", "-1", "--format=%ct%x1f%s")
    last_at, last_subject = None, None
    if log_proc and log_proc.returncode == 0 and log_proc.stdout.strip():
        parts = log_proc.stdout.strip().split("\x1f", 1)
        if parts[0].isdigit():
            last_at = epoch_time(int(parts[0]))
        if len(parts) > 1 and parts[1].strip():
            last_subject = _redact_summary(parts[1].strip())
    status_proc = _git_ro(repo_dir, "status", "--porcelain=v1")
    dirty_count = len([ln for ln in status_proc.stdout.splitlines() if ln.strip()]) if (
        status_proc and status_proc.returncode == 0
    ) else 0
    return {
        "branch": branch,
        "last_commit_at": last_at,
        "last_commit_subject": last_subject,
        "dirty_count": dirty_count,
    }


# --------------------------------------------------------------------------- snapshot & changes


def first_h1(text: str):
    for _i, line in _markdown_lines(text.split("\n")):
        m = H1_RE.match(line)
        if m:
            return m.group(1).strip()
    return None


def write_private(path: Path, data: bytes):
    """Atomic write, mode 600 (state and secret files may hold sensitive text)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


def sort_changes(changes: list[dict]) -> list[dict]:
    seen, unique = set(), []
    for c in changes:
        key = (c["at"], c["doc_id"], c["summary"])
        if key not in seen:
            seen.add(key)
            unique.append(c)
    unique.sort(key=lambda c: c["doc_id"])
    unique.sort(key=lambda c: c["at"], reverse=True)
    per_project, kept = {}, []
    for c in unique:
        count = per_project.get(c["project"], 0)
        if count < MAX_CHANGES_PER_PROJECT:
            per_project[c["project"]] = count + 1
            kept.append(c)
    return kept[:MAX_CHANGES]


def update_change_history(fleet: Fleet, docs: list[dict]) -> list[dict]:
    """Track card/doc updates across runs without requiring git on the cards folder."""
    state_path = fleet.state_dir / CHANGES_STATE
    prev_hashes, history = {}, []
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            if isinstance(raw.get("hashes"), dict):
                prev_hashes = {k: v for k, v in raw["hashes"].items() if isinstance(k, str) and isinstance(v, str)}
            if isinstance(raw.get("changes"), list):
                keys = ("at", "doc_id", "project", "summary")
                history = [
                    {k: c[k] for k in keys} for c in raw["changes"]
                    if isinstance(c, dict) and all(isinstance(c.get(k), str) for k in keys)
                    and c["project"] in fleet.projects and parse_time(c["at"])
                ]
    except (OSError, ValueError):
        pass
    new_hashes = {}
    new_changes = []
    for d in docs:
        digest = hashlib.sha256(d["text"].encode("utf-8")).hexdigest()
        new_hashes[d["id"]] = digest
        if prev_hashes.get(d["id"]) != digest:
            action = "Added" if d["id"] not in prev_hashes else "Updated"
            new_changes.append({
                "at": d["as_of"],
                "doc_id": d["id"],
                "project": d["project"],
                "summary": f"{action} {d['id']}",
            })
    merged = sort_changes(new_changes + history)
    try:
        payload = json.dumps({"hashes": new_hashes, "changes": merged}, ensure_ascii=False).encode("utf-8")
        write_private(state_path, payload)
    except OSError:
        pass
    return merged


def project_docs(fleet: Fleet, pid: str, pl: ProjectLint) -> list[dict]:
    p = fleet.projects[pid]
    docs = []
    order = {"state": 0, "decisions": 1, "doc": 2}
    for cf in sorted((f for f in pl.files.values() if f.doc_id), key=lambda f: (order[f.kind], f.rel)):
        if cf.text is None or not cf.secret_ok:
            continue
        mtime = epoch_time(os.stat(cf.abs).st_mtime)
        if cf.kind == "state":
            title = cf.meta.get("values", {}).get("title") or f"{p['title']} state"
            as_of = cf.meta["values"]["as_of"] if cf.meta.get("valid", {}).get("as_of") else mtime
        elif cf.kind == "decisions":
            title, as_of = f"{p['title']} decisions", mtime
        else:
            title, as_of = first_h1(cf.text) or cf.doc_id.rsplit("/", 1)[-1], mtime
        docs.append({
            "id": cf.doc_id,
            "project": pid,
            "kind": cf.kind,
            "title": title,
            "as_of": as_of,
            "path": cf.display,
            "url": fleet.doc_url(pid, cf.rel),
            "text": cf.text,
        })
    return docs


def project_entry(fleet: Fleet, pid: str, pl: ProjectLint, git_info: dict | None, extra_errors: list[str]) -> dict:
    entry = {
        "id": pid,
        "title": fleet.projects[pid]["title"],
        "card_present": pl.card_present,
        "card_valid": pl.card_valid,
        "status": None,
        "as_of": None,
        "updated_by": None,
        "lint_errors": [str(f) for f in pl.findings] + extra_errors,
        "git": git_info,
    }
    st = pl.state
    if st is not None and st.secret_ok and st.meta:
        values, valid = st.meta.get("values", {}), st.meta.get("valid", {})
        for key in ("status", "as_of", "updated_by"):
            if valid.get(key):
                entry[key] = values[key]
    return entry


def host_name() -> str:
    name = socket.gethostname().lower()
    return name[:-6] if name.endswith(".local") else name


def encode_snapshot(snap) -> bytes:
    return json.dumps(snap, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def build_snapshot(fleet: Fleet, lints=None, use_gitleaks=True) -> dict:
    lints = lints if lints is not None else lint_all(fleet, use_gitleaks=use_gitleaks)
    docs = []
    projects = []
    for pid in fleet.ids:
        pl = lints.get(pid) or ProjectLint(pid)
        extra = []
        try:
            docs += project_docs(fleet, pid, pl)
        except OSError as e:
            extra.append(f"{fleet.cards_dir_display}/{pid}:0: sync error: {e}")
        git_info = read_git_summary(fleet.project_repo_dir(pid))
        projects.append(project_entry(fleet, pid, pl, git_info, extra))
    changes = update_change_history(fleet, docs)
    snap = {
        "schema": SCHEMA,
        "generated_at": fmt_time(utc_now()),
        "host": host_name(),
        "projects": projects,
        "docs": docs,
        "changes": changes,
    }
    size = len(encode_snapshot(snap))
    if size > fleet.max_snapshot_bytes:
        raise SyncError(f"snapshot is {size:,} bytes; exceeds max_snapshot_bytes {fleet.max_snapshot_bytes:,}")
    return snap


# --------------------------------------------------------------------------- upload & revoke


def parse_env_file(path: Path) -> dict[str, str]:
    values = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = _unquote(value.strip())
    return values


def upload_config(fleet: Fleet):
    url = os.environ.get("FLEET_SERVER_URL", "").strip()
    token = os.environ.get("FLEET_SYNC_TOKEN", "").strip()
    notes = []
    env_file = fleet.root / "secrets" / "sync.env"
    if (not url or not token) and env_file.is_file():
        if os.name != "nt" and (env_file.stat().st_mode & 0o077):
            notes.append("secrets/sync.env should be mode 600")
        values = parse_env_file(env_file)
        url = url or values.get("FLEET_SERVER_URL", "").strip()
        token = token or values.get("FLEET_SYNC_TOKEN", "").strip()
    return url, token, notes


def _validate_server_url(url: str) -> str | None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1")
    ):
        return "FLEET_SERVER_URL must be https"
    return None


def content_hash(body: bytes) -> str:
    """sha256 of snapshot content excluding generated_at."""
    try:
        snap = json.loads(body)
    except ValueError:
        snap = None
    if not isinstance(snap, dict):
        return hashlib.sha256(body).hexdigest()
    stable = {k: v for k, v in snap.items() if k != "generated_at"}
    return hashlib.sha256(json.dumps(stable, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()


def _upload_target(endpoint: str) -> str:
    return hashlib.sha256(endpoint.encode("utf-8")).hexdigest()


def _policy_payload(fleet: Fleet) -> bytes:
    """Only the server-relevant policy fields (never local repo_dir paths)."""
    policy = {
        "name": fleet.name,
        "ask_sections": fleet.ask_sections,
        "projects": {
            pid: {k: v for k, v in p.items() if k in ("title", "docs_base_url")}
            for pid, p in fleet.projects.items()
        },
        "principals": fleet.principals,
        "limits": {
            "max_doc_bytes": fleet.max_doc_bytes,
            "max_snapshot_bytes": fleet.max_snapshot_bytes,
            "stale_after_minutes": int((fleet.cfg.get("limits") or {}).get("stale_after_minutes", 45)),
            "upload_heartbeat_minutes": fleet.upload_heartbeat_minutes,
        },
    }
    return json.dumps(policy, sort_keys=True, separators=(",", ":")).encode("utf-8")


def last_upload(fleet: Fleet, target: str):
    try:
        data = json.loads((fleet.state_dir / UPLOAD_STATE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, None, None
    if not isinstance(data, dict) or data.get("target") != target or not isinstance(data.get("content_sha256"), str):
        return None, None, None
    at = parse_time(data.get("uploaded_at"))
    if at is None or at > utc_now() + HEARTBEAT_GRACE:
        return None, None, None
    return data["content_sha256"], at, data.get("policy_sha256")


def record_upload(fleet: Fleet, target: str, digest: str, at: dt.datetime, policy_digest: str):
    state = {
        "target": target,
        "content_sha256": digest,
        "policy_sha256": policy_digest,
        "uploaded_at": fmt_time(at),
    }
    write_private(fleet.state_dir / UPLOAD_STATE, (json.dumps(state, indent=2) + "\n").encode("utf-8"))


def _put_json(endpoint: str, token: str, body: bytes):
    req = urllib.request.Request(endpoint, data=body, method="PUT", headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json", "User-Agent": "fleet-mcp-sync/1"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, resp.read(), None
    except urllib.error.HTTPError as e:
        return e.code, e.read(), None
    except (urllib.error.URLError, OSError) as e:
        cause = getattr(e, "reason", e)
        return None, b"", str(cause).replace(token, "***")


def upload(fleet: Fleet, path: Path, force=False):
    """(outcome, message); outcome is 'ok', 'skipped', or 'failed'. Never prints the token."""
    url, token, notes = upload_config(fleet)
    suffix = f" ({'; '.join(notes)})" if notes else ""
    if not url or not token:
        return "skipped", "upload skipped: FLEET_SERVER_URL/FLEET_SYNC_TOKEN not set (env or secrets/sync.env)" + suffix
    bad_url = _validate_server_url(url)
    if bad_url:
        return "failed", f"upload refused: {bad_url}" + suffix
    try:
        body = path.read_bytes()
    except OSError as e:
        return "failed", f"upload failed: cannot read {path}: {e.strerror}"
    base = url.rstrip("/")
    endpoint = base + "/admin/snapshot"
    policy_body = _policy_payload(fleet)
    policy_digest = hashlib.sha256(policy_body).hexdigest()
    target, digest, now = _upload_target(endpoint), content_hash(body), utc_now()
    last_digest, last_at, last_policy = last_upload(fleet, target)
    heartbeat = dt.timedelta(minutes=fleet.upload_heartbeat_minutes)
    policy_changed = policy_digest != last_policy
    if force:
        reason = "forced"
    elif last_digest is None:
        reason = "no earlier upload recorded"
    elif policy_changed:
        reason = "config changed"
    elif digest != last_digest:
        reason = "content changed"
    elif now - last_at >= heartbeat - HEARTBEAT_GRACE:
        reason = "heartbeat"
    else:
        minutes = math.ceil((last_at + heartbeat - now).total_seconds() / 60)
        return "skipped", f"skipped (unchanged, next heartbeat in {minutes} min)" + suffix
    if force or policy_changed:
        c_status, c_payload, c_err = _put_json(base + "/admin/config", token, policy_body)
        if c_err:
            return "failed", f"config upload failed: {c_err}" + suffix
        if c_status not in (200, 409):  # 409 means pinned via FLEET_CONFIG env var
            err_msg = c_payload[:200].decode("utf-8", "replace").replace(token, "***")
            return "failed", f"config upload failed: HTTP {c_status}: {err_msg}" + suffix
    status, payload, err = _put_json(endpoint, token, body)
    if err:
        return "failed", f"upload failed: {err}" + suffix
    try:
        data = json.loads(payload.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    if status == 200:
        saved = ""
        try:
            record_upload(fleet, target, digest, now, policy_digest)
        except OSError as e:
            saved = f"; upload state not saved ({e.strerror}), so the next run uploads again"
        return "ok", (f"uploaded {len(body):,} bytes ({reason}): docs={data.get('docs')} "
                      f"generated_at={data.get('generated_at')}{saved}" + suffix)
    if status == 409:
        return "ok", "upload not stored: server already holds a newer snapshot (409)" + suffix
    error = str(data.get("error") or payload[:200].decode("utf-8", "replace")).replace(token, "***")
    return "failed", f"upload failed: HTTP {status}: {error}" + suffix


def revoke_principal(fleet: Fleet, principal: str):
    """Call POST /admin/revoke to invalidate all active grants/tokens for `principal`."""
    url, token, notes = upload_config(fleet)
    suffix = f" ({'; '.join(notes)})" if notes else ""
    if not url or not token:
        return "failed", "revoke failed: FLEET_SERVER_URL/FLEET_SYNC_TOKEN not set" + suffix
    bad_url = _validate_server_url(url)
    if bad_url:
        return "failed", f"revoke refused: {bad_url}" + suffix
    endpoint = url.rstrip("/") + "/admin/revoke"
    body = json.dumps({"principal": principal}).encode("utf-8")
    req = urllib.request.Request(endpoint, data=body, method="POST", headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json", "User-Agent": "fleet-mcp-sync/1"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            status, payload = resp.status, resp.read()
    except urllib.error.HTTPError as e:
        status, payload = e.code, e.read()
    except (urllib.error.URLError, OSError) as e:
        cause = getattr(e, "reason", e)
        return "failed", f"revoke failed: {str(cause).replace(token, '***')}" + suffix
    try:
        data = json.loads(payload.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        data = {}
    if status == 200:
        return "ok", (f"revoked {principal}: deleted={data.get('deleted', 0)} "
                      f"revoked_before={data.get('revoked_before')}" + suffix)
    error = str(data.get("error") or payload[:200].decode("utf-8", "replace")).replace(token, "***")
    return "failed", f"revoke failed: HTTP {status}: {error}" + suffix


# --------------------------------------------------------------------------- lock & commands


class RunLock:
    """Single-instance lock (POSIX flock, Windows msvcrt fallback)."""

    def __init__(self, path: Path):
        self.path = path
        self.fh = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.path, "a+")
        try:
            if fcntl is not None:
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            elif msvcrt is not None:
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            self.fh.close()
            self.fh = None
            return False
        self.fh.seek(0)
        self.fh.truncate()
        self.fh.write(f"{os.getpid()}\n")
        self.fh.flush()
        return True

    def release(self):
        if self.fh:
            try:
                if fcntl is not None:
                    fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
                elif msvcrt is not None:
                    self.fh.seek(0)
                    msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            self.fh.close()
            self.fh = None


def starter_card(pid: str, title: str, ask_headings: tuple[str, ...]) -> str:
    now_str = fmt_time(utc_now())
    asks = "\n\n".join(f"## {h}\n- None" for h in ask_headings)
    return (
        f"---\n"
        f"project: {pid}\n"
        f"title: {title}\n"
        f"status: on_track\n"
        f"as_of: {now_str}\n"
        f"updated_by: fleet-sync init\n"
        f"---\n\n"
        f"## Goal\n"
        f"Describe what {title} is trying to ship and by when.\n\n"
        f"## Status\n"
        f"- Initial card created on {now_str[:10]}. Update this section from your coding session.\n\n"
        f"{asks}\n\n"
        f"## Next\n"
        f"1. Replace this starter card with current project state.\n\n"
        f"## Key links\n"
        f"- Add docs (`{pid}/docs/<slug>`), PRs, or dashboards here.\n"
    )


def cmd_init(root: Path, args) -> int:
    projects_arg = args.project or ["main-project"]
    repos_arg = args.repo or []
    projects = {}
    for i, raw_id in enumerate(projects_arg):
        pid = raw_id.strip().lower()
        if not PROJECT_ID_RE.match(pid):
            print(f"error: project id {pid!r} must be lowercase letters, digits, and hyphens", file=sys.stderr)
            return 2
        title = pid.replace("-", " ").title()
        entry = {"title": title}
        if i < len(repos_arg) and repos_arg[i].strip():
            entry["repo_dir"] = repos_arg[i].strip()
        projects[pid] = entry

    cfg_path = root / "fleet.json"
    if cfg_path.exists() and not args.force:
        print(f"kept existing {cfg_path} (use --force to overwrite)", file=sys.stderr)
    else:
        cfg = {
            "name": args.name or "my-fleet",
            "cards_dir": "cards",
            "ask_sections": {"me": "Open asks"},
            "projects": projects,
            "principals": {"owner": {"projects": list(projects)}},
            "limits": {
                "max_doc_bytes": DEFAULT_MAX_DOC_BYTES,
                "max_snapshot_bytes": DEFAULT_MAX_SNAPSHOT_BYTES,
                "stale_after_minutes": 45,
                "upload_heartbeat_minutes": DEFAULT_HEARTBEAT_MINUTES,
            },
        }
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {cfg_path}")

    fleet = Fleet(root, cfg_path)
    for pid, p in fleet.projects.items():
        state_file = fleet.project_card_dir(pid) / "STATE.md"
        if not state_file.exists():
            state_file.parent.mkdir(parents=True, exist_ok=True)
            state_file.write_text(starter_card(pid, p["title"], fleet.ask_headings), encoding="utf-8")
            print(f"wrote {state_file}")

    wrangler_dst = root / "server" / "wrangler.jsonc"
    wrangler_src = root / "server" / "wrangler.example.jsonc"
    if not wrangler_dst.exists() and wrangler_src.exists():
        wrangler_dst.write_text(wrangler_src.read_text(encoding="utf-8"), encoding="utf-8")
        print(f"copied {wrangler_src} -> {wrangler_dst} (fill in account_id, PUBLIC_ORIGIN, and KV IDs)")

    sync_env = root / "secrets" / "sync.env"
    if not sync_env.exists() or args.force:
        token = secrets.token_urlsafe(32)
        server_url = (args.server_url or "https://REPLACE-WITH-YOUR-WORKER.workers.dev").rstrip("/")
        env_body = f"FLEET_SERVER_URL={server_url}\nFLEET_SYNC_TOKEN={token}\n"
        write_private(sync_env, env_body.encode("utf-8"))
        print(f"wrote {sync_env} (mode 600; sync token generated)")

    if not args.no_codes:
        codes_path = root / "secrets" / "access-codes.json"
        if not codes_path.exists() or args.force:
            mapping = {}
            plaintext = {}
            for principal in fleet.principals:
                code = secrets.token_urlsafe(32)
                mapping[hashlib.sha256(code.encode("utf-8")).hexdigest()] = principal
                plaintext[principal] = code
            write_private(codes_path, (json.dumps(mapping, indent=2) + "\n").encode("utf-8"))
            print(f"wrote {codes_path} (SHA-256 hash map only, mode 600)")
            print("Save these one-time personal access codes in your password manager:", file=sys.stderr)
            for principal, code in plaintext.items():
                print(f"  {principal}: {code}", file=sys.stderr)
    return 0


def _print_lint(lints, out=None, err=None):
    out, err = out or sys.stdout, err or sys.stderr
    count = 0
    for pl in lints.values():
        for note in pl.notes:
            print(f"note: {note}", file=err)
        for f in sorted(pl.findings, key=lambda f: (f.path, f.line)):
            print(str(f), file=out)
            count += 1
    return count


def cmd_lint(fleet: Fleet, args) -> int:
    if args.project and args.project not in fleet.projects:
        print(f"error: unknown project {args.project!r} (one of {', '.join(fleet.ids)})", file=sys.stderr)
        return 2
    lints = lint_all(fleet, only=args.project, use_gitleaks=not args.no_gitleaks)
    count = _print_lint(lints)
    print(f"lint: {count} finding(s)" if count else "lint: clean", file=sys.stderr)
    return 1 if count else 0


def snapshot_summary(snap, out: Path) -> str:
    cards = sum(1 for p in snap["projects"] if p["card_present"])
    return (f"{cards}/{len(snap['projects'])} cards, {len(snap['docs'])} docs, {len(snap['changes'])} changes, "
            f"{len(encode_snapshot(snap)):,} bytes -> {out}")


def cmd_snapshot(fleet: Fleet, args) -> int:
    log = Log(stamp=False)
    out = Path(args.out).expanduser() if args.out else fleet.state_dir / "snapshot.json"
    try:
        snap = build_snapshot(fleet, use_gitleaks=not args.no_gitleaks)
        write_private(out, encode_snapshot(snap))
    except (SyncError, OSError) as e:
        log.line("snapshot", f"failed: {e}")
        return 1
    log.line("snapshot", snapshot_summary(snap, out))
    return 0


def cmd_upload(fleet: Fleet, args) -> int:
    log = Log(stamp=False)
    lock = RunLock(fleet.state_dir / "run.lock")
    if not lock.acquire():
        log.line("upload", "another run holds the lock; skipped")
        return 1
    try:
        path = Path(args.file).expanduser() if args.file else fleet.state_dir / "snapshot.json"
        outcome, message = upload(fleet, path, force=args.force)
        log.line("upload", message)
        return 1 if outcome == "failed" else 0
    finally:
        lock.release()


def cmd_revoke(fleet: Fleet, args) -> int:
    log = Log(stamp=False)
    outcome, message = revoke_principal(fleet, args.principal)
    log.line("revoke", message)
    return 0 if outcome == "ok" else 1


def _run_steps(fleet: Fleet, log: Log, use_gitleaks=True) -> int:
    now = utc_now()
    gl = run_gitleaks(fleet.cards_dir) if use_gitleaks else {}
    lints = {}
    for pid in fleet.ids:
        try:
            lints[pid] = lint_project(fleet, pid, now, gl)
        except Exception as e:  # noqa: BLE001
            log.line(f"lint {pid}", f"failed: {type(e).__name__}: {e}")
    summary = ", ".join(f"{pid} {len(pl.findings)}" + ("" if pl.card_present else " (no card)")
                        for pid, pl in lints.items())
    log.line("lint", f"{sum(len(pl.findings) for pl in lints.values())} finding(s): {summary}")
    out = fleet.state_dir / "snapshot.json"
    try:
        snap = build_snapshot(fleet, lints, use_gitleaks=use_gitleaks)
        write_private(out, encode_snapshot(snap))
        log.line("snapshot", snapshot_summary(snap, out))
    except Exception as e:  # noqa: BLE001
        log.line("snapshot", f"failed: {type(e).__name__}: {e}")
        return 1
    outcome, message = upload(fleet, out)
    log.line("upload", message)
    return 1 if outcome == "failed" else 0


def cmd_run(fleet: Fleet, args) -> int:
    log = Log()
    lock = RunLock(fleet.state_dir / "run.lock")
    if not lock.acquire():
        log.line("run", "another run holds the lock; skipped")
        return 0
    try:
        return _run_steps(fleet, log, use_gitleaks=not args.no_gitleaks)
    finally:
        lock.release()


class _Stop(BaseException):
    """Signal handler stop."""


def cmd_loop(fleet: Fleet, args) -> int:
    log = Log()
    lock = RunLock(fleet.state_dir / "run.lock")
    if not lock.acquire():
        log.line("loop", "another run or loop holds the lock; exiting")
        return 1
    try:
        return run_loop(fleet, args.interval, log, use_gitleaks=not args.no_gitleaks)
    finally:
        lock.release()


def run_loop(fleet: Fleet, interval: float, log: Log, use_gitleaks=True) -> int:
    state = {"signal": None, "sleeping": False, "closing": False}

    def on_signal(signum, _frame):
        repeat = state["signal"] is not None
        state["signal"] = signal.Signals(signum).name
        if not state["closing"] and (state["sleeping"] or repeat):
            raise _Stop

    handlers = {sig: signal.signal(sig, on_signal) for sig in (signal.SIGINT, signal.SIGTERM)}
    log.line("loop", f"started: run every {interval:g} s, pid {os.getpid()}; Ctrl-C or SIGTERM stops it")
    try:
        next_start = time.monotonic()
        while state["signal"] is None:
            next_start += interval
            try:
                reloaded = Fleet(fleet.root, fleet.config_path)
                outcome = f"run exit {_run_steps(reloaded, log, use_gitleaks=use_gitleaks)}"
            except Exception as e:  # noqa: BLE001
                outcome = f"run failed: {type(e).__name__}: {e}"
            if state["signal"] is not None:
                log.line("loop", outcome)
                break
            now = time.monotonic()
            next_start = max(next_start, now)
            delay = next_start - now
            log.line("loop", f"{outcome}; next run at {fmt_time(utc_now() + dt.timedelta(seconds=delay))}")
            try:
                state["sleeping"] = True
                if state["signal"] is None:
                    time.sleep(delay)
            finally:
                state["sleeping"] = False
    except _Stop:
        pass
    finally:
        state["closing"] = True
        for sig, handler in handlers.items():
            if handler is not None:
                signal.signal(sig, handler)
    log.line("loop", f"stopped ({state['signal']})")
    return 0


def _positive_seconds(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {value!r}") from None
    if not seconds > 0 or math.isinf(seconds):
        raise argparse.ArgumentTypeError("must be a positive number of seconds")
    return seconds


def default_root() -> Path:
    env = os.environ.get("FLEET_ROOT")
    if env:
        return Path(env).expanduser()
    return Path(__file__).resolve().parent.parent


def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--root", default=argparse.SUPPRESS,
                        help="fleet-mcp root folder (default $FLEET_ROOT or repo root)")
    common.add_argument("--no-gitleaks", action="store_true", default=False,
                        help="skip optional gitleaks scan even if installed")
    parser = argparse.ArgumentParser(prog="fleet_sync.py", parents=[common],
                                     description="Initialize, lint, snapshot, upload, and revoke for fleet-mcp.")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", parents=[common], help="create starter fleet.json, cards, sync.env, and access codes")
    p.add_argument("--name", default="my-fleet", help="fleet display name")
    p.add_argument("--project", action="append", help="project id (repeatable, e.g. --project web-app)")
    p.add_argument("--repo", action="append", help="optional local repo_dir matching each --project in order")
    p.add_argument("--server-url", help="Worker HTTPS URL for secrets/sync.env")
    p.add_argument("--no-codes", action="store_true", help="skip generating secrets/access-codes.json")
    p.add_argument("--force", action="store_true", help="overwrite existing fleet.json and secrets files")
    p.set_defaults(func=None)

    p = sub.add_parser("lint", parents=[common], help="check cards against CARD-SPEC.md and scan for secrets")
    p.add_argument("--project", help="only this project id")
    p.set_defaults(func=cmd_lint)

    p = sub.add_parser("snapshot", parents=[common], help="build the snapshot JSON")
    p.add_argument("--out", help="output path (default sync/state/snapshot.json)")
    p.set_defaults(func=cmd_snapshot)

    p = sub.add_parser("upload", parents=[common], help="PUT the snapshot to the Worker")
    p.add_argument("--file", help="snapshot path (default sync/state/snapshot.json)")
    p.add_argument("--force", action="store_true", help="upload even if unchanged and heartbeat is not due")
    p.set_defaults(func=cmd_upload)

    p = sub.add_parser("run", parents=[common], help="lint, snapshot, and upload once")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("loop", parents=[common], help="run every --interval seconds until Ctrl-C or SIGTERM")
    p.add_argument("--interval", type=_positive_seconds, default=DEFAULT_LOOP_SECONDS,
                   help=f"seconds between runs (default {DEFAULT_LOOP_SECONDS})")
    p.set_defaults(func=cmd_loop)

    p = sub.add_parser("revoke", parents=[common], help="revoke all active OAuth tokens for a principal")
    p.add_argument("principal", help="principal name from fleet.json")
    p.set_defaults(func=cmd_revoke)

    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    root = Path(getattr(args, "root", None) or default_root()).expanduser().resolve()
    if args.command == "init":
        try:
            return cmd_init(root, args)
        except SyncError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
    try:
        fleet = Fleet(root)
    except SyncError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    return args.func(fleet, args)


if __name__ == "__main__":
    sys.exit(main())
