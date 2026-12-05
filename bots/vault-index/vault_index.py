#!/usr/bin/env python3
"""Hybrid (semantic + keyword) search over an Obsidian vault, served to AI agents over MCP.

Subcommands:
  sync [--full]    incremental index (re-embeds only notes whose content hash changed)
  serve            initial sync, vault watcher, hourly sweep and the MCP server (one process)
  search "query"   hybrid search from the shell; --alt "text" is the same query in the other language
  related "note"   notes linked to or similar to one note (wikilinks and markdown links)
  stats            what is in the index

Environment (nothing else is read):
  VAULT_DIR        vault root, never written to
  VAULT_INDEX_DB   SQLite file; the parent directory is created
  VAULT_EMBED_URL  llama.cpp server with POST /v1/embeddings (bge-m3, 1024 dims); default http://127.0.0.1:8091
  VAULT_MCP_HOST / VAULT_MCP_PORT   where `serve` listens, MCP at /mcp; default 127.0.0.1:8092
  VAULT_MCP_ALLOWED_HOSTS           optional, comma-separated extra Host header patterns when
                                    listening on loopback behind a proxy (e.g. "box.example.ts.net:*")
  VAULT_EMBED_FAKE=1                hidden: deterministic fake vectors, for tests without the server

Index: notes -> chunks (split by heading) -> FTS5 (bm25) + sqlite-vec (cosine). A search fuses three ranked lists
with RRF: keyword (the terms of the query and of its translation), vector(query) and vector(translation).
"""
import argparse
import array
import hashlib
import json
import math
import os
import posixpath
import re
import sqlite3
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import sqlite_vec

SCHEMA_VERSION = 1  # bump when parsing/chunking changes: the next sync rebuilds the index
DIM = 1024
CHUNK_MAX = 1800  # characters; sections longer than this are split on paragraphs
CHUNK_MIN = 250  # sections shorter than this are merged into the next one
EMBED_TEXT_MAX = 6000  # characters sent to the embedder (server context is 8192 tokens)
EMBED_BATCH = 8  # the server is slow (~200 tokens/s): short requests keep a search query from waiting long
WAVE_CHUNKS = 8  # notes are embedded and committed in groups of about this many chunks (resume granularity)
PROGRESS_NOTES = 50  # log progress of a long sync every this many notes (or every PROGRESS_S seconds)
PROGRESS_S = 120
QUERY_TIMEOUT_S = 45
RRF_K = 60
CANDIDATES = 50  # per ranking (keyword, vector) before fusion
ARCHIVE = "05-archive/"
ARCHIVE_WEIGHT = 0.5
TITLE_BONUS = 0.6  # added to the normalised score when every content term of the query is in the note's title or name
TITLE_EXACT_BONUS = 1.0  # ... when the whole query is the note's title or name
SIM_FLOOR = 0.47  # best cosine similarity below which a query with no keyword evidence is treated as absent (see search())
DEBOUNCE_S = 30  # re-sync a note this long after its last file event
SWEEP_S = 3600  # full incremental sweep
RETRY_S = 300  # retry after a failed sync (embedding server down)
READ_NOTE_MAX = 200_000
# Function words, pronouns and generic verbs/adverbs: they must not drive keyword matches (compared without accents).
_STOP_RAW = (
    "a o as os um uma uns umas de da do das dos em no na nos nas e ou que com para por pra pro se ao aos à "
    "num numa nuns numas dum duma pelo pela pelos pelas até entre sem sob mas nem já só mais menos muito muita muitos "
    "muitas pouco pouca bem mal aqui ali lá aí cá então porque porquê pois como onde quando quanto quanta quantos "
    "quantas qual quais quem sobre isso isto aquilo essa esse essas esses esta este estas estes aquele aquela "
    "aqueles aquelas outro outra outros outras mesmo mesma cada toda todos todas algum alguma alguns algumas "
    "ainda também tambem sempre nunca agora hoje ontem depois antes assim eu tu ele ela nós nos vocês eles "
    "elas me te lhe lhes meu minha meus minhas seu sua seus suas nosso nossa é são sou foi foram era eram ser sido "
    "sendo seja sejam está estão estou estava estive esteve estar tem têm tinha tive teve ter tido há havia haver "
    "faz fazem fez fazer feito deve devem devia dever pode podem poderia poder vai vão ir vem vêm ver "
    "responder preciso quero queria gostaria "
    "the an of to in on and or is are for with was were be been being am do does did have has had having "
    "how what when where which who whom whose why that this these those it its as at by from into onto about "
    "after before over under can could should would will shall may might must not no nor but if then than so we "
    "you they he she i me my our your their his her them us there here also just only very more most some any all "
    "each other such out again still too now today up"
)
ATTACHMENT_EXT = (
    ".png .jpg .jpeg .gif .svg .webp .pdf .canvas .excalidraw .mp3 .mp4 .wav .m4a .webm .csv .json".split()
)


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


def fold(s):
    """Casefolded text without accents: how queries, titles and stopwords are compared."""
    s = unicodedata.normalize("NFKD", s.casefold())
    return "".join(c for c in s if not unicodedata.combining(c))


STOPWORDS = {fold(w) for w in _STOP_RAW.split()}


def die(msg):
    print(f"vault_index: {msg}", file=sys.stderr)
    sys.exit(1)


# ---------- config ----------


@dataclass
class Config:
    vault: Path
    db: Path
    embed_url: str
    mcp_host: str
    mcp_port: int
    fake: bool


def load_config():
    for name in ("VAULT_DIR", "VAULT_INDEX_DB"):
        if not os.environ.get(name):
            die(f"{name} is not set")
    return Config(
        vault=Path(os.environ["VAULT_DIR"]).expanduser().resolve(),
        db=Path(os.environ["VAULT_INDEX_DB"]).expanduser(),
        embed_url=os.environ.get("VAULT_EMBED_URL", "http://127.0.0.1:8091").rstrip("/"),
        mcp_host=os.environ.get("VAULT_MCP_HOST", "127.0.0.1"),
        mcp_port=int(os.environ.get("VAULT_MCP_PORT", "8092")),
        fake=os.environ.get("VAULT_EMBED_FAKE") == "1",
    )


# ---------- database ----------

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS notes(path TEXT PRIMARY KEY, title TEXT, tags TEXT, status TEXT, type TEXT,
                                 hash TEXT, mtime REAL, links TEXT);
CREATE TABLE IF NOT EXISTS chunks(id INTEGER PRIMARY KEY, path TEXT NOT NULL, heading TEXT, text TEXT);
CREATE INDEX IF NOT EXISTS chunks_path ON chunks(path);
CREATE TABLE IF NOT EXISTS links(src TEXT NOT NULL, dst TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS links_src ON links(src);
CREATE INDEX IF NOT EXISTS links_dst ON links(dst);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(text, title, heading,
                                                         tokenize='unicode61 remove_diacritics 2');
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_vec USING vec0(embedding float[1024] distance_metric=cosine);
"""
TABLES = ("chunks_vec", "chunks_fts", "chunks", "links", "notes")

_tls = threading.local()


def get_conn(cfg):
    """One SQLite connection per thread (WAL: readers never block the indexer)."""
    conns = _tls.__dict__.setdefault("conns", {})
    conn = conns.get(str(cfg.db))
    if conn is None:
        cfg.db.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(cfg.db), timeout=30, isolation_level=None)
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.enable_load_extension(False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conns[str(cfg.db)] = conn
    return conn


def init_db(cfg):
    conn = get_conn(cfg)
    if conn.execute("PRAGMA user_version").fetchone()[0] not in (0, SCHEMA_VERSION):
        log("schema changed, rebuilding the index")
        for t in (*TABLES, "meta"):
            conn.execute(f"DROP TABLE IF EXISTS {t}")
    conn.executescript(SCHEMA)
    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    return conn


def open_index(cfg):
    """Connection for read-only commands; exits if there is no usable index."""
    if not cfg.db.exists():
        die(f"no index at {cfg.db}; run `sync` first")
    conn = get_conn(cfg)
    if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
        die("index has an old schema; run `sync --full`")
    return conn


def meta_get(conn, key):
    row = conn.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
    return row[0] if row else None


def meta_set(conn, key, value):
    conn.execute("INSERT OR REPLACE INTO meta(k, v) VALUES (?, ?)", (key, str(value)))


# ---------- parsing ----------

COMMENT_RE = re.compile(r"^%%[ \t]*\n.*?^%%[ \t]*$|%%[^\n%]+%%", re.S | re.M)  # Obsidian %% comments %%
FENCED_RE = re.compile(r"^(`{3,}|~{3,})[^\n]*\n.*?(?:^\1[^\n]*$|\Z)", re.S | re.M)
INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
WIKILINK_RE = re.compile(r"!?\[\[([^\[\]|#^]+?)(?:#[^\[\]|]*)?(?:\|[^\[\]]*)?\]\]")
# [text](target.md), [text](<target with spaces.md>), optional "title"; images (![...]) are not links to notes
MDLINK_RE = re.compile(r'(?<!!)\[[^\]\n]*\]\(\s*(?:<([^>\n]+)>|((?:[^()\s]|\([^()\s]*\))+))(?:\s+"[^"\n]*")?\s*\)')
TAG_RE = re.compile(r"(?<![\w/&#(\[])#([^\W\d][\w/-]*)")
HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")
FENCE_LINE_RE = re.compile(r"^\s*(`{3,}|~{3,})")


def norm_key(s):
    """Key used to compare note names and link targets."""
    s = re.sub(r"^(\./|/)+", "", unicodedata.normalize("NFC", s).strip().casefold().replace("\\", "/"))
    return s[:-3] if s.endswith(".md") else s


def as_list(v):
    return v if isinstance(v, list) else ([v] if v else [])


def as_str(v):
    return ", ".join(v) if isinstance(v, list) else (v or "")


def unquote(s):
    s = s.strip()
    return s[1:-1] if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'" else s


def split_inline_list(s):
    return [unquote(x) for x in re.findall(r"\"[^\"]*\"|'[^']*'|[^,]+", s) if unquote(x)]


def parse_frontmatter(lines):
    """Lenient YAML subset: `key: value`, `key: [a, b]`, and `key:` followed by `- item` lines."""
    fm, key, i = {}, None, 0
    while i < len(lines):
        line = lines[i].rstrip()
        i += 1
        m = re.match(r"^([\w.-]+)\s*:\s*(.*)$", line)
        if m:
            key, val = m.group(1).lower(), m.group(2).strip()
            while val.startswith("[") and "]" not in val and i < len(lines):  # list spanning lines
                val += " " + lines[i].strip()
                i += 1
            if val.startswith("[") and val.endswith("]"):
                fm[key] = split_inline_list(val[1:-1])
            else:
                fm[key] = unquote(val) if val else []
        elif key and line.strip().startswith("- "):
            if not isinstance(fm[key], list):
                fm[key] = [fm[key]]
            fm[key].append(unquote(line.strip()[2:]))
    return fm


def split_frontmatter(raw):
    """-> (frontmatter dict, body, frontmatter raw text)."""
    lines = raw.split("\n")
    if lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() in ("---", "..."):
                return parse_frontmatter(lines[1:i]), "\n".join(lines[i + 1 :]), "\n".join(lines[1:i])
    return {}, raw, ""


def strip_code(text):
    return INLINE_CODE_RE.sub("", FENCED_RE.sub("", text))


def md_link_keys(text, src):
    """Keys (norm_key form, no .md) of the notes that `text`, the body of note `src`, links to with markdown links.
    A relative target is resolved against the folder of `src`; a target with a folder is also kept as written
    (a path from the vault root), because Obsidian can write links either way. URL-encoded characters (%20),
    anchors and queries are handled; web links, attachments and other file types are ignored."""
    out, src_dir = [], posixpath.dirname(src)
    for m in MDLINK_RE.finditer(text):
        raw = (m.group(1) or m.group(2)).strip()
        if raw.startswith("#") or re.match(r"[a-zA-Z][a-zA-Z0-9+.-]*:", raw):  # anchor only, http:, mailto:, ...
            continue
        target = urllib.parse.unquote(re.split(r"[#?]", raw, maxsplit=1)[0]).strip().replace("\\", "/")
        if not target or target.casefold().endswith(tuple(ATTACHMENT_EXT)):
            continue
        if "." in posixpath.basename(target) and not target.casefold().endswith(".md"):
            continue
        cands = [target.lstrip("/")] if target.startswith("/") else [posixpath.join(src_dir, target)]
        if src_dir and "/" in target and not target.startswith((".", "/")):
            cands.append(target)
        for cand in cands:
            path = posixpath.normpath(cand)
            key = "" if path.startswith("..") or path == "." else norm_key(path)
            if key and key not in out:
                out.append(key)
    return out


def extract_links(text, src=None):
    """Link targets of a note: [[wikilink]] names (norm_key form) and, when `src` is given, markdown links."""
    out = []
    for key in [norm_key(t) for t in WIKILINK_RE.findall(text)] + (md_link_keys(text, src) if src else []):
        if key and not key.endswith(tuple(ATTACHMENT_EXT)) and key not in out:
            out.append(key)
    return out


def extract_tags(fm, text):
    raw = []
    for v in as_list(fm.get("tags")) + as_list(fm.get("tag")):
        raw += re.split(r"[,\s]+", v)
    raw += TAG_RE.findall(text)
    tags = []
    for t in raw:
        t = t.strip().strip("[]\"'#").casefold()
        if t and t not in tags:
            tags.append(t)
    return tags


def unwrap_wikilinks(text):
    text = re.sub(r"!?\[\[[^\[\]|]*\|([^\[\]]*)\]\]", r"\1", text)
    return re.sub(r"!?\[\[([^\[\]]*)\]\]", r"\1", text)


@dataclass
class Section:
    path: list  # heading path, e.g. ["Title", "H2"]
    level: int
    title: str
    text: str


def parse_sections(body):
    """Split a markdown body on headings (ignoring '#' lines inside code fences). -> (first H1, sections)."""
    sections, stack, buf, fence, h1 = [], [], [], None, None
    head = ([], 0, "")

    def close():
        text = "\n".join(buf).strip()
        if text:
            sections.append(Section(head[0], head[1], head[2], text))
        buf.clear()

    for line in body.split("\n"):
        f = FENCE_LINE_RE.match(line)
        if f:
            fence = f.group(1)[0] if fence is None else (None if f.group(1)[0] == fence else fence)
            buf.append(line)
            continue
        h = None if fence else HEADING_RE.match(line)
        if not h:
            buf.append(line)
            continue
        close()
        level, title = len(h.group(1)), h.group(2).strip()
        h1 = h1 or (title if level == 1 else None)
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, title))
        head = ([t for _, t in stack], level, title)
    close()
    return h1, sections


def split_block(block, limit):
    """Split one paragraph (or table, or code block) that is longer than `limit` on line breaks."""
    if len(block) <= limit:
        return [block]
    out, cur = [], ""
    for line in block.split("\n"):
        while len(line) > limit:  # one giant line: cut at a space if there is one
            cut = line.rfind(" ", 0, limit)
            cut = cut if cut > limit // 2 else limit
            if cur:
                out.append(cur)
                cur = ""
            out.append(line[:cut])
            line = line[cut:].lstrip()
        if cur and len(cur) + len(line) + 1 > limit:
            out.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    return out + [cur] if cur else out


def split_text(text):
    """Split text longer than CHUNK_MAX on paragraph boundaries; the last short paragraph is repeated."""
    if len(text) <= CHUNK_MAX:
        return [text]
    units = []
    for para in re.split(r"\n\s*\n", text):
        if para.strip():
            units += split_block(para.strip(), CHUNK_MAX)
    pieces, cur, size = [], [], 0
    for u in units:
        if cur and size + len(u) + 2 > CHUNK_MAX:
            pieces.append("\n\n".join(cur))
            tail = cur[-1] if len(cur[-1]) <= 300 else ""
            cur, size = ([tail] if tail else []), len(tail)
        cur.append(u)
        size += len(u) + 2
    return pieces + ["\n\n".join(cur)] if cur else pieces


def make_chunks(title, sections):
    """-> [[heading path label, text], ...]. Tiny sections ride along with the next one."""
    out, carry, last = [], [], len(sections) - 1
    for i, s in enumerate(sections):
        parts = s.path[1:] if s.path and s.path[0].casefold() == title.casefold() else s.path
        label = " > ".join(parts)
        head_line = "#" * s.level + " " + s.title if s.title and s.title.casefold() != title.casefold() else ""
        own = f"{head_line}\n{s.text}".strip()
        if len(s.text) + sum(map(len, carry)) < CHUNK_MIN and i < last:
            carry.append(own)
            continue
        if i == last and not carry and out and len(s.text) < CHUNK_MIN and len(out[-1][1]) + len(own) + 2 <= CHUNK_MAX:
            out[-1][1] += "\n\n" + own  # tiny last section: append to the previous chunk
            continue
        for piece in split_text("\n\n".join([*carry, s.text])):
            out.append([label, piece])
        carry = []
    return out


@dataclass
class Parsed:
    path: str
    title: str
    tags: list
    status: str
    type: str
    hash: str
    mtime: float
    links: list
    chunks: list  # [(heading, text)]

    def embed_texts(self):
        return [
            (f"{self.title} > {h}\n{t}" if h else f"{self.title}\n{t}")[:EMBED_TEXT_MAX] for h, t in self.chunks
        ]


def parse_note(rel, data, digest, mtime):
    raw = data.decode("utf-8-sig", errors="replace").replace("\r\n", "\n")
    fm, body, fm_raw = split_frontmatter(raw)
    body = COMMENT_RE.sub("", body)
    scan = strip_code(body)
    links = extract_links(fm_raw + "\n" + scan, rel)
    tags = extract_tags(fm, scan)
    body = unwrap_wikilinks(body)
    h1, sections = parse_sections(body)
    stem = rel.rsplit("/", 1)[-1][:-3]
    title = h1 or as_str(fm.get("title")) or stem
    chunks = [tuple(c) for c in make_chunks(title, sections)]
    if not chunks:  # empty note or headings only: keep it findable by title
        chunks = [("", "; ".join(s.title for s in sections) or title)]
    return Parsed(rel, title, tags, as_str(fm.get("status")), as_str(fm.get("type")),
                  digest, mtime, links, chunks)


# ---------- embeddings ----------


class EmbedError(Exception):
    """transient=True: the server is unreachable or misconfigured, stop and retry later.
    transient=False: the server rejected this input; split the batch or skip the note."""

    def __init__(self, msg, transient):
        super().__init__(msg)
        self.transient = transient


def normalize(vec):
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    return array.array("f", (x / norm for x in vec)).tobytes()


def fake_vector(text):
    """Hashed bag of words: deterministic and roughly 'similar texts are close', enough to test the pipeline."""
    v = [0.0] * DIM
    text = unicodedata.normalize("NFKD", text.casefold())
    for tok in re.findall(r"\w+", "".join(c for c in text if not unicodedata.combining(c))):
        h = hashlib.blake2b(tok.encode(), digest_size=8).digest()
        v[int.from_bytes(h[:4], "little") % DIM] += 1 if h[4] & 1 else -1
    v[0] = v[0] or 1e-3
    return normalize(v)


class Embedder:
    def __init__(self, cfg):
        self.url = cfg.embed_url + "/v1/embeddings"
        self.fake = cfg.fake
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def embed(self, texts, query=False):
        """-> one packed float32 L2-normalised vector (bytes) per text. query=True: one short try, no retries."""
        if self.fake:
            return [fake_vector(t) for t in texts]
        out = []
        for i in range(0, len(texts), EMBED_BATCH):
            out += self._batch(texts[i : i + EMBED_BATCH], query)
        return out

    def _batch(self, batch, query):
        try:
            return self._request(batch, query)
        except EmbedError as e:
            if e.transient:
                raise
            if len(batch) > 1:  # find the input the server does not like
                mid = len(batch) // 2
                return self._batch(batch[:mid], query) + self._batch(batch[mid:], query)
            if len(batch[0]) > 1500:
                return self._batch([batch[0][: len(batch[0]) // 2]], query)
            raise

    def _request(self, batch, query):
        req = urllib.request.Request(
            self.url, data=json.dumps({"input": batch}).encode(), headers={"Content-Type": "application/json"}
        )
        attempts = 1 if query else 3
        for attempt in range(attempts):
            try:
                with self.opener.open(req, timeout=QUERY_TIMEOUT_S if query else 180) as r:
                    data = json.load(r)["data"]
                break
            except urllib.error.HTTPError as e:
                if e.code < 500 or attempt >= min(attempts, 2) - 1:  # one retry for 5xx
                    raise EmbedError(f"embedding server answered HTTP {e.code}", False) from e
            except (OSError, ValueError, KeyError) as e:  # refused, timeout, bad JSON
                if attempt == attempts - 1:
                    raise EmbedError(f"embedding server unreachable: {e}", True) from e
            time.sleep(1 + 2 * attempt)
        data = sorted(data, key=lambda d: d.get("index", 0))
        if len(data) != len(batch) or any(len(d["embedding"]) != DIM for d in data):
            raise EmbedError(f"embedding server returned the wrong shape (expected {DIM} dims)", True)
        return [normalize(d["embedding"]) for d in data]


# ---------- indexing ----------


def is_indexable(rel):
    """rel is a posix path relative to the vault root."""
    parts = rel.split("/")
    name = parts[-1]
    return (
        name.endswith(".md")
        and not any(p.startswith(".") for p in parts)  # .obsidian, .stversions, .trash, .syncthing.*.tmp
        and "_templates" not in parts[:-1]
        and not name.startswith("~syncthing~")
        and ".sync-conflict-" not in name
    )


def scan_vault(vault):
    found = []
    for root, dirs, files in os.walk(vault):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for f in files:
            rel = os.path.relpath(os.path.join(root, f), vault).replace(os.sep, "/")
            if is_indexable(rel):
                found.append(rel)
    return sorted(found)


def delete_rows(conn, path):
    for (cid,) in conn.execute("SELECT id FROM chunks WHERE path=?", (path,)).fetchall():
        conn.execute("DELETE FROM chunks_fts WHERE rowid=?", (cid,))
        conn.execute("DELETE FROM chunks_vec WHERE rowid=?", (cid,))
    conn.execute("DELETE FROM chunks WHERE path=?", (path,))
    conn.execute("DELETE FROM links WHERE src=?", (path,))
    conn.execute("DELETE FROM notes WHERE path=?", (path,))


def in_txn(conn, fn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        fn()
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def write_note(conn, p, vecs):
    def go():
        delete_rows(conn, p.path)
        conn.execute("INSERT INTO notes VALUES (?,?,?,?,?,?,?,?)",
                     (p.path, p.title, json.dumps(p.tags, ensure_ascii=False), p.status, p.type, p.hash,
                      p.mtime, json.dumps(p.links, ensure_ascii=False)))
        for (heading, text), vec in zip(p.chunks, vecs):
            cid = conn.execute("INSERT INTO chunks(path, heading, text) VALUES (?,?,?)",
                               (p.path, heading, text)).lastrowid
            conn.execute("INSERT INTO chunks_fts(rowid, text, title, heading) VALUES (?,?,?,?)",
                         (cid, text, p.title, heading))
            conn.execute("INSERT INTO chunks_vec(rowid, embedding) VALUES (?,?)", (cid, vec))
        conn.executemany("INSERT INTO links VALUES (?,?)", [(p.path, d) for d in p.links])

    in_txn(conn, go)


@dataclass
class Stats:
    indexed: int = 0
    unchanged: int = 0
    removed: int = 0
    failed: int = 0
    chunks: int = 0
    error: str = ""

    def line(self):
        s = (f"{self.indexed} indexed ({self.chunks} chunks), {self.unchanged} unchanged, "
             f"{self.removed} removed, {self.failed} failed")
        return s + (f"; stopped: {self.error}" if self.error else "")


def index_paths(cfg, conn, emb, rels, stats):
    """Index the given notes (relative paths). Files that vanished or are not indexable are removed.
    Each note is committed as soon as it is embedded, so an interrupted sync resumes where it stopped."""
    todo = []  # changed notes, parsed
    for rel in rels:
        full = cfg.vault / rel
        try:
            if not is_indexable(rel) or not full.is_file():
                if conn.execute("SELECT 1 FROM notes WHERE path=?", (rel,)).fetchone():
                    in_txn(conn, lambda: delete_rows(conn, rel))
                    stats.removed += 1
                continue
            data = full.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            row = conn.execute("SELECT hash FROM notes WHERE path=?", (rel,)).fetchone()
            if row and row[0] == digest:
                stats.unchanged += 1
                continue
            todo.append(parse_note(rel, data, digest, full.stat().st_mtime))
        except Exception as e:  # a bad note must never stop the sync
            log(f"skip {rel}: {type(e).__name__}: {e}")
            stats.failed += 1

    total_chars = sum(len(t) for p in todo for t in p.embed_texts())
    t0, last_log, done_chars, done_notes, logged_notes = time.time(), time.time(), 0, 0, 0

    def progress(p):
        nonlocal last_log, done_chars, done_notes, logged_notes
        done_notes += 1
        done_chars += sum(len(t) for t in p.embed_texts())
        now = time.time()
        if len(todo) >= 20 and done_notes < len(todo) and now - last_log >= 10 and (
            done_notes - logged_notes >= PROGRESS_NOTES or now - last_log >= PROGRESS_S
        ):
            eta = (now - t0) * (total_chars - done_chars) / max(done_chars, 1)
            log(f"sync: {done_notes}/{len(todo)} notes, ETA {eta / 60:.0f} min")
            last_log, logged_notes = now, done_notes

    def flush(batch):
        if not batch:
            return
        try:
            vecs = emb.embed([t for p in batch for t in p.embed_texts()])
            groups, i = [], 0
            for p in batch:
                groups.append((p, vecs[i : i + len(p.chunks)]))
                i += len(p.chunks)
        except EmbedError as e:
            if e.transient:
                raise
            groups = []  # the server rejected something in this wave: go one note at a time
            for p in batch:
                try:
                    groups.append((p, emb.embed(p.embed_texts())))
                except EmbedError as e2:
                    if e2.transient:
                        raise
                    log(f"skip {p.path}: {e2}")
                    stats.failed += 1
        for p, vs in groups:
            write_note(conn, p, vs)
            stats.indexed += 1
            stats.chunks += len(p.chunks)
            progress(p)

    wave, size = [], 0
    for p in todo:
        wave.append(p)
        size += len(p.chunks)
        if size >= WAVE_CHUNKS:
            flush(wave)
            wave, size = [], 0
    flush(wave)


def run_sync(cfg, emb, full=False, paths=None):
    """Full sweep (paths=None) or just the given notes. Never raises: problems end up in Stats.error."""
    t0, stats = time.time(), Stats()
    try:
        conn = init_db(cfg)
        mode = "fake" if cfg.fake else "http"
        if full or meta_get(conn, "embedder") not in (None, mode):
            for t in TABLES:
                conn.execute(f"DELETE FROM {t}")
        meta_set(conn, "embedder", mode)
        if paths is None:
            rels = sorted(scan_vault(cfg.vault), key=lambda r: r.startswith(ARCHIVE))  # live notes first
            gone = {r[0] for r in conn.execute("SELECT path FROM notes")} - set(rels)
            rels += sorted(gone)  # index_paths deletes these
        else:
            rels = sorted(paths)
        index_paths(cfg, conn, emb, rels, stats)
        meta_set(conn, "last_sync", time.time())
    except EmbedError as e:
        stats.error = str(e)
    except Exception as e:
        stats.error = f"{type(e).__name__}: {e}"
    if paths is None or stats.indexed or stats.removed or stats.failed or stats.error:
        log(f"sync: {stats.line()} in {time.time() - t0:.1f}s")
    return stats


# ---------- search ----------


def word_tokens(s):
    return re.findall(r"\w+", fold(s))


def content_tokens(q):
    """Distinct words of a query that are not stopwords (accents and case ignored)."""
    return [t for t in dict.fromkeys(word_tokens(q)) if t not in STOPWORDS]


def is_stopword(term):
    return fold(re.sub(r"^\W+|\W+$", "", term)) in STOPWORDS


def fts_query(*queries):
    """Every term becomes a quoted phrase, so user text can never be FTS5 syntax. The terms of all the queries are
    OR-ed and ranked by bm25. Stopwords are dropped unless the queries have nothing else."""
    terms = []
    for q in queries:
        for m in re.finditer(r'"([^"]*)"|(\S+)', q or ""):
            t = (m.group(1) or m.group(2) or "").replace('"', " ").strip()
            if re.search(r"\w", t) and t.casefold() not in terms:
                terms.append(t.casefold())
    content = [t for t in terms if not is_stopword(t)]
    return " OR ".join(f'"{t}"' for t in (content or terms)[:40])


def snippet(text, terms, width=200):
    text = re.sub(r"\s+", " ", text).strip()
    start = 0
    for t in terms:
        m = re.search(re.escape(t), text, re.I) if len(t) >= 3 else None
        if m:
            start = max(0, m.start() - 60)
            break
    start = text.rfind(" ", 0, start) + 1 if start else 0
    s = text[start : start + width]
    return ("…" if start else "") + s + ("…" if start + width < len(text) else "")


def knn(conn, vec, k):
    return conn.execute("SELECT rowid, distance FROM chunks_vec WHERE embedding MATCH ? AND k=?", (vec, k)).fetchall()


def note_updated(cfg, rel, mtime):
    """YYYY-MM-DD: the note's frontmatter `updated`, else the modification time of the file."""
    full = cfg.vault / rel
    try:
        with open(full, "rb") as f:
            head = f.read(16384).decode("utf-8-sig", errors="replace").replace("\r\n", "\n")
        m = re.search(r"\d{4}-\d{2}-\d{2}", as_str(split_frontmatter(head)[0].get("updated")))
        if m:
            return m.group(0)
        mtime = full.stat().st_mtime
    except OSError:
        pass
    return time.strftime("%Y-%m-%d", time.localtime(mtime or 0))


def title_bonus(conn, queries, keep):
    """path -> bonus for notes whose title or file name is the query (exact) or contains all its content words."""
    full = {" ".join(word_tokens(q)) for q in queries}
    content = [c for c in map(content_tokens, queries) if c and max(map(len, c)) >= 3]
    out = {}
    for path, title in conn.execute("SELECT path, title FROM notes"):
        if not keep(path):
            continue
        bonus = 0.0
        for name in (title or "", path.rsplit("/", 1)[-1][:-3]):
            toks = word_tokens(name)
            if " ".join(toks) in full:
                bonus = TITLE_EXACT_BONUS
            elif bonus < TITLE_BONUS and any(set(c) <= set(toks) for c in content):
                bonus = TITLE_BONUS
        if bonus:
            out[path] = bonus * (ARCHIVE_WEIGHT if path.startswith(ARCHIVE) else 1.0)
    return out


def rank_notes(cfg, emb, query, limit=8, archive=True, prefix=None, alt=None):
    """-> (results, keyword_support, has_similarity). Three ranked lists are fused with RRF: keyword (FTS over the
    terms of `query` and `alt`), semantic (vector of `query`) and semantic_alt (vector of `alt`, the same query in
    the other language). keyword_support: some result matched by keyword on enough of the query's content words
    (all of them when there are one or two, else at least two) to count as evidence that the topic is in the vault."""
    conn = get_conn(cfg)
    prefix = (prefix or "").strip().lstrip("/")
    if prefix.startswith("./"):
        prefix = prefix[2:]
    query, alt = query.strip(), (alt or "").strip()
    if not query:
        query, alt = alt, ""
    if fold(alt) == fold(query):
        alt = ""
    queries = [q for q in (query, alt) if q]
    if not queries:
        return [], False, False

    def keep(path):
        return path.startswith(prefix) and (archive or not path.startswith(ARCHIVE))

    def paths_of(ids):
        out = {}
        for i in range(0, len(ids), 500):
            part = ids[i : i + 500]
            out.update(conn.execute(f"SELECT id, path FROM chunks WHERE id IN ({','.join('?' * len(part))})", part))
        return out

    lists = {}  # name -> chunk ids, best first
    match = fts_query(*queries)
    if match:
        conds, args = "", []
        if prefix:
            conds += " AND substr(c.path, 1, ?) = ?"
            args += [len(prefix), prefix]
        if not archive:
            conds += " AND substr(c.path, 1, ?) != ?"
            args += [len(ARCHIVE), ARCHIVE]
        try:
            rows = conn.execute(
                "SELECT chunks_fts.rowid FROM chunks_fts JOIN chunks c ON c.id = chunks_fts.rowid "
                "WHERE chunks_fts MATCH ?" + conds + " ORDER BY bm25(chunks_fts, 1.0, 2.0, 2.0) LIMIT ?", [match, *args, CANDIDATES]).fetchall()
            lists["keyword"] = [r[0] for r in rows]
        except sqlite3.OperationalError as e:
            log(f"keyword search failed: {e}")
    qvecs = []  # (list name, query vector)
    try:
        vecs = emb.embed([q[:1000] for q in queries], query=True)
        qvecs = list(zip(("semantic", "semantic_alt"), vecs))
        for name, qv in qvecs:
            ids = [r[0] for r in knn(conn, qv, 400 if prefix or not archive else CANDIDATES)]  # filters apply after the KNN
            paths = paths_of(ids)
            lists[name] = [i for i in ids if i in paths and keep(paths[i])][:CANDIDATES]
    except EmbedError as e:
        log(f"semantic search unavailable, keyword only: {e}")

    ids = list(dict.fromkeys(i for ranking in lists.values() for i in ranking))
    owner = paths_of(ids)
    chunk_score, note_rank = {}, {}  # chunk id -> fused score; list name -> {path: rank among the notes of that list}
    for name, ranking in lists.items():
        note_rank[name] = {}
        for rank, cid in enumerate(ranking, 1):
            chunk_score[cid] = chunk_score.get(cid, 0.0) + 1.0 / (RRF_K + rank)
            note_rank[name].setdefault(owner[cid], len(note_rank[name]) + 1)
    base = {}  # path -> RRF over the lists, each list ranking notes (not chunks)
    for ranks in note_rank.values():
        for path, rank in ranks.items():
            base[path] = base.get(path, 0.0) + 1.0 / (RRF_K + rank)
    bonus = title_bonus(conn, queries, keep)
    for path in bonus:
        base.setdefault(path, 0.0)
    if not base:
        return [], False, bool(qvecs)
    top_score = max(len(lists), 1) / (RRF_K + 1)  # first in every list = 1.0
    final = {p: s / top_score * (ARCHIVE_WEIGHT if p.startswith(ARCHIVE) else 1.0) + bonus.get(p, 0.0)
             for p, s in base.items()}
    top = sorted(final, key=lambda p: (-final[p], len(p), p))[:limit]

    marks = ",".join("?" * len(top))
    notes = {r[0]: r[1:] for r in conn.execute(
        f"SELECT path, title, tags, status, mtime FROM notes WHERE path IN ({marks})", top)}
    chunks = {}  # path -> [(chunk id, heading, text)] of the notes that are shown
    for cid, path, heading, text in conn.execute(
            f"SELECT id, path, heading, text FROM chunks WHERE path IN ({marks}) ORDER BY id", top):
        chunks.setdefault(path, []).append((cid, heading, text))
    sims = {}  # path -> best cosine similarity of any chunk of the note to the query (or its translation)
    if qvecs:
        by_chunk = {cid: path for path, cs in chunks.items() for cid, _, _ in cs}
        cids = list(by_chunk)
        for _, qv in qvecs:
            for i in range(0, len(cids), 500):
                part = cids[i : i + 500]
                for cid, dist in conn.execute(
                        f"SELECT rowid, vec_distance_cosine(embedding, ?) FROM chunks_vec "
                        f"WHERE rowid IN ({','.join('?' * len(part))})", [qv, *part]):
                    sims[by_chunk[cid]] = max(sims.get(by_chunk[cid], 0.0), 1.0 - dist)
    need = [1 if len(c) <= 2 else 2 for c in map(content_tokens, queries)]  # a short query needs one term
    in_kw = set(lists.get("keyword", ()))
    terms = [t for t in re.findall(r"\w+", " ".join(queries)) if fold(t) not in STOPWORDS]
    results, supported = [], False
    for path in top:
        title, tags, status, mtime = notes[path]
        cs = chunks[path]
        matched = [n for n in ("keyword", "semantic", "semantic_alt") if path in note_rank.get(n, ())]
        if path in bonus and "keyword" not in matched:
            matched.insert(0, "keyword")  # found by its title
        best = max(cs, key=lambda c: (chunk_score.get(c[0], 0.0), -c[0]))
        if "keyword" in matched:  # a keyword match counts as evidence when it covers enough of the query
            words = set(word_tokens(title))
            for cid, heading, text in cs:
                if cid in in_kw:
                    words.update(word_tokens(f"{heading} {text}"))
            supported = supported or any(len(c) and sum(t in words for t in c) >= n
                                         for c, n in zip(map(content_tokens, queries), need))
        results.append({
            "path": path, "title": title, "heading": best[1], "score": round(min(final[path], 1.0), 4),
            "similarity": round(max(sims[path], 0.0), 4) if path in sims else None,
            "matched": matched, "updated": note_updated(cfg, path, mtime), "archived": path.startswith(ARCHIVE),
            "area": "/".join(path.split("/")[:-1][:2]), "snippet": snippet(best[2], terms),
            "tags": json.loads(tags or "[]"), "status": status})
    return results, supported, bool(qvecs)


ID_ONLY_RE = re.compile(r"(?:[A-Za-z]{1,10}[-_ ]?)?\d+(?:[-_.:/]\d+)*")  # ENG-31156, INF-76, 27640, 2026-11-12


def search(cfg, emb, query, limit=8, archive=True, prefix=None, alt=None):
    """Hybrid search (see rank_notes). Returns [] when nothing is relevant: no result matched by keyword on enough of
    the query, and either the query is just an identifier or date (its embedding says nothing: the neighbours are
    noise) or no result has a similarity of SIM_FLOOR. Without the embedding server nothing is dropped."""
    results, supported, has_sim = rank_notes(cfg, emb, query, limit, archive, prefix, alt)
    if has_sim and not supported:
        ident = all(ID_ONLY_RE.fullmatch(q.strip()) for q in (query, alt) if q and q.strip())
        if ident or all((r["similarity"] or 0.0) < SIM_FLOOR for r in results):
            return []
    return results


def link_index(conn):
    """name/path key -> note paths, to resolve wikilinks the way Obsidian does (shortest path wins)."""
    by_key = {}
    for (path,) in conn.execute("SELECT path FROM notes ORDER BY length(path), path"):
        stem = norm_key(path)
        by_key.setdefault(stem, []).append(path)
        by_key.setdefault(stem.rsplit("/", 1)[-1], []).append(path)
    return by_key


def resolve_link(by_key, dst):
    if dst in by_key:
        return by_key[dst][0]
    if "/" in dst:  # partial path such as [[Nexus/Factory]]
        for key, paths in by_key.items():
            if key.endswith("/" + dst):
                return paths[0]
    return None


class AmbiguousNote(LookupError):
    """The reference fits several notes; the message lists them."""


def resolve_note(conn, ref):
    """Note name or path (with or without .md) -> path, or None. Raises AmbiguousNote when several notes fit."""
    key = norm_key(re.sub(r"^\[\[|\]\]$", "", ref.strip()))
    rows = conn.execute("SELECT path, title FROM notes ORDER BY length(path), path").fetchall()
    for match in (
        lambda p, t: norm_key(p) == key,
        lambda p, t: norm_key(p).endswith("/" + key),
        lambda p, t: norm_key(p).rsplit("/", 1)[-1] == key,
        lambda p, t: norm_key(t) == key,
        lambda p, t: key in norm_key(p),
    ):
        hits = [p for p, t in rows if match(p, t)]
        if len(hits) == 1:
            return hits[0]
        if hits:
            more = f" (and {len(hits) - 10} more)" if len(hits) > 10 else ""
            raise AmbiguousNote(f"{ref!r} is ambiguous, {len(hits)} notes fit; call again with one of these paths: "
                                + "; ".join(hits[:10]) + more)
    return None


def note_md_keys(cfg, rel):
    """Markdown links of one note, read from the file (the index only has them for notes indexed since they were supported)."""
    try:
        raw = (cfg.vault / rel).read_text(encoding="utf-8-sig", errors="replace").replace("\r\n", "\n")
    except OSError:
        return []
    _, body, fm_raw = split_frontmatter(raw)
    return md_link_keys(fm_raw + "\n" + strip_code(COMMENT_RE.sub("", body)), rel)


def related(cfg, ref, limit=8):
    conn = get_conn(cfg)
    path = resolve_note(conn, ref)
    if not path:
        raise LookupError(f"note not found: {ref!r}")
    by_key = link_index(conn)

    def md_target(k):  # a markdown link names its target exactly: no partial-path or name guessing
        return (by_key.get(k) or [None])[0]

    stored = json.loads(conn.execute("SELECT links FROM notes WHERE path=?", (path,)).fetchone()[0] or "[]")
    outgoing = [resolve_link(by_key, d) for d in stored] + [md_target(k) for k in note_md_keys(cfg, path)]
    outgoing = list(dict.fromkeys(p for p in outgoing if p and p != path))
    key = norm_key(path)
    back = [r[0] for r in conn.execute(
        "SELECT DISTINCT src FROM links WHERE src != ? AND (dst = ? OR dst = ? OR "
        "(instr(dst, '/') > 0 AND substr(?, -(length(dst) + 1)) = '/' || dst)) ORDER BY src",
        (path, key, key.rsplit("/", 1)[-1], key))]
    for (src,) in conn.execute("SELECT path FROM notes WHERE path != ? ORDER BY path", (path,)).fetchall():
        if src not in back and any(md_target(k) == path for k in note_md_keys(cfg, src)):
            back.append(src)  # a markdown link from a note that was indexed before they were
    why = {}
    for p in outgoing:
        why.setdefault(p, []).append("link")
    for p in back:
        why.setdefault(p, []).append("backlink")
    graph = sorted(why, key=lambda p: -len(why[p]))  # mutual links first

    similar = []
    ids = [r[0] for r in conn.execute("SELECT id FROM chunks WHERE path=?", (path,))]
    if ids:
        mean = array.array("f", [0.0] * DIM)
        for (blob,) in conn.execute(
                f"SELECT embedding FROM chunks_vec WHERE rowid IN ({','.join('?' * len(ids))})", ids):
            v = array.array("f")
            v.frombytes(blob)
            for j, x in enumerate(v):
                mean[j] += x
        rows = knn(conn, normalize(mean), 120)
        owner = {}
        for i in range(0, len(rows), 500):
            part = [r[0] for r in rows[i : i + 500]]
            owner.update(conn.execute(f"SELECT id, path FROM chunks WHERE id IN ({','.join('?' * len(part))})",
                                      part).fetchall())
        for cid, _ in rows:  # nearest chunk first
            p = owner.get(cid)
            if p and p != path and p not in similar:
                similar.append(p)
        similar = similar[:30]
    scores = {}
    for ranking in (graph, similar):
        for rank, p in enumerate(ranking, 1):
            scores[p] = scores.get(p, 0.0) + 1.0 / (RRF_K + rank)
            if ranking is similar:
                why.setdefault(p, []).append("similar")
    if not path.startswith(ARCHIVE):
        scores = {p: s * (ARCHIVE_WEIGHT if p.startswith(ARCHIVE) else 1.0) for p, s in scores.items()}
    out = []
    for p, s in sorted(scores.items(), key=lambda kv: -kv[1])[:limit]:
        title, tags, status = conn.execute("SELECT title, tags, status FROM notes WHERE path=?", (p,)).fetchone()
        out.append({"path": p, "title": title, "score": round(s / (2.0 / (RRF_K + 1)), 4),
                    "via": list(dict.fromkeys(why[p])), "tags": json.loads(tags or "[]"), "status": status})
    return out


def read_vault_note(cfg, path):
    full = (cfg.vault / path).resolve()
    if not full.is_relative_to(cfg.vault):
        raise ValueError("path is outside the vault")
    rel = full.relative_to(cfg.vault).as_posix()
    if not rel.endswith(".md") or any(p.startswith(".") for p in rel.split("/")):
        raise ValueError("only .md notes inside the vault can be read")
    if not full.is_file():
        raise ValueError(f"no such note: {rel}")
    text = full.read_text(encoding="utf-8", errors="replace")
    if len(text) > READ_NOTE_MAX:
        text = text[:READ_NOTE_MAX] + "\n\n[truncated]"
    return text


# ---------- serve: worker, watcher, MCP ----------


class Worker(threading.Thread):
    """Does all indexing for `serve`: debounced per-note syncs and the periodic full sweep."""

    def __init__(self, cfg, emb):
        super().__init__(name="indexer", daemon=True)
        self.cfg, self.emb = cfg, emb
        self.cv = threading.Condition()
        self.due = {}  # note path -> time to sync it
        self.sweep_at = 0.0  # first sweep right away
        self.stopping = False

    def touch(self, rel):
        with self.cv:
            self.due[rel] = time.time() + DEBOUNCE_S  # every new event pushes it back
            self.cv.notify()

    def touch_sweep(self):
        with self.cv:
            self.sweep_at = min(self.sweep_at, time.time() + DEBOUNCE_S)
            self.cv.notify()

    def stop(self):
        with self.cv:
            self.stopping = True
            self.cv.notify()

    def run(self):
        while True:
            with self.cv:
                while not self.stopping:
                    now = time.time()
                    ready = [p for p, t in self.due.items() if t <= now]
                    if ready or self.sweep_at <= now:
                        break
                    self.cv.wait(max(0.1, min([*self.due.values(), self.sweep_at]) - now))
                if self.stopping:
                    return
                sweep = self.sweep_at <= time.time()
                for p in ready:
                    del self.due[p]
                if sweep:
                    self.sweep_at = float("inf")  # a folder event during the sweep schedules the next one
            stats = run_sync(self.cfg, self.emb, paths=None if sweep else ready)
            retry = bool(stats.error or stats.failed)
            with self.cv:
                if sweep:
                    self.sweep_at = min(self.sweep_at, time.time() + (RETRY_S if retry else SWEEP_S))
                elif retry:
                    for p in ready:
                        self.due.setdefault(p, time.time() + RETRY_S)


def start_watcher(cfg, worker):
    from watchdog.events import FileSystemEventHandler
    from watchdog.observers import Observer

    class Handler(FileSystemEventHandler):
        def _seen(self, src, is_dir):
            try:
                rel = Path(src).relative_to(cfg.vault).as_posix()
            except ValueError:
                return
            if any(p.startswith(".") for p in rel.split("/")):  # .stversions, .syncthing.*.tmp, ...
                return
            if is_dir:
                worker.touch_sweep()  # a moved/deleted folder changes many notes
            elif is_indexable(rel):
                worker.touch(rel)

        def on_created(self, e):
            self._seen(e.src_path, e.is_directory)

        def on_deleted(self, e):
            self._seen(e.src_path, e.is_directory)

        def on_modified(self, e):
            if not e.is_directory:
                self._seen(e.src_path, False)

        def on_moved(self, e):
            self._seen(e.src_path, e.is_directory)
            self._seen(e.dest_path, e.is_directory)

    observer = Observer()
    observer.schedule(Handler(), str(cfg.vault), recursive=True)
    try:
        observer.start()
    except OSError as e:  # e.g. inotify watch limit: the hourly sweep still keeps the index fresh
        log(f"watcher disabled ({e}); hourly sweep only")
        return None
    return observer


def build_mcp(cfg, emb):
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError  # its message reaches the model; other errors are masked

    mcp = MCPServer("vault", log_level="WARNING", instructions=(
        "Search and read Samuel's Obsidian vault (Portuguese and English notes). Workflow: search_vault, then "
        "read_note on the top 1-3 results only.\n"
        "- Always pass query_alt: the same query translated to the other language (Portuguese <-> English). "
        "The vault mixes both, and a note in the other language is otherwise easy to miss.\n"
        "- Pass path_prefix when the area is obvious: 01-areas/Nexus, 01-areas/Orion or 01-areas/IDP.\n"
        "- For dates and issue ids, prefer filenames: read_note on the obvious path, or search with the id "
        "(e.g. \"ENG-27640\").\n"
        "- Before trusting a fact about the current state, check `updated` and `archived` on the result: old and "
        "05-archive notes describe the past.\n"
        "- `matched` with a single list and a low `similarity` (under about 0.5) is a weak hit: confirm it in the "
        "note. [] means nothing relevant was found; say so instead of guessing.\n"
        "- related_notes follows links (wikilinks and markdown links) and similarity from one note; an ambiguous "
        "name returns the candidate paths: call again with a full path."))

    @mcp.tool()
    def search_vault(query: str, query_alt: str | None = None, limit: int = 8, include_archive: bool = True,
                     path_prefix: str | None = None) -> list[dict]:
        """Hybrid (keyword + semantic) search over Samuel's Obsidian vault.

        ALWAYS pass query_alt: the same query translated to the other language (Portuguese <-> English). The
        vault mixes Portuguese and English notes, and the server searches with both versions. Accents are
        ignored. Pass path_prefix when the area is obvious ("01-areas/Nexus", "01-areas/Orion", "01-areas/IDP");
        otherwise results spill over from other areas. To find a note by date or issue id, search the id
        itself or read_note the obvious path.

        Returns up to `limit` notes, best first, each with: path (relative to the vault root; pass it to
        read_note), title, heading (the best matching section), snippet, score (rank fusion, 1.0 = top of every
        list; not a confidence), similarity (0-1 cosine closeness of the best chunk to the query: 0.6 or more is
        a strong match, under about 0.5 is weak), matched (which lists found it: keyword, semantic,
        semantic_alt; only one list plus low similarity is a weak hit), updated (YYYY-MM-DD, frontmatter or
        file date), archived (true under 05-archive/: history, ranked lower; include_archive=false leaves it
        out), area (first two folders), tags and status. Read only the top 1-3 and check `updated` and `archived`
        before trusting a fact about the current state. Returns [] when nothing relevant is found: then say
        so. path_prefix restricts to a folder.
        """
        return search(cfg, emb, query, max(1, min(limit, 50)), include_archive, path_prefix, query_alt)

    @mcp.tool()
    def related_notes(note: str, limit: int = 8) -> list[dict]:
        """Notes related to one note in Samuel's Obsidian vault: links in both directions ([[wikilinks]] and
        markdown links) plus the most semantically similar notes. `note` is a note name ("Factory") or a path
        relative to the vault root. If the name fits several notes (e.g. "AI-CONTEXT") this fails and lists the
        candidate paths: call again with a full path. Each result has path, title, score, via (link, backlink
        and/or similar), tags and status.
        """
        try:
            return related(cfg, note, max(1, min(limit, 50)))
        except LookupError as e:  # also AmbiguousNote
            raise ToolError(str(e)) from e

    @mcp.tool()
    def read_note(path: str) -> str:
        """Return the full text of one note of Samuel's Obsidian vault. `path` is relative to the vault
        root, as returned by search_vault (e.g. "01-areas/Nexus/factory-arch.md"). Only .md files inside
        the vault can be read.
        """
        try:
            return read_vault_note(cfg, path)
        except ValueError as e:
            raise ToolError(str(e)) from e

    return mcp


def cmd_serve(cfg, emb):
    init_db(cfg)
    worker = Worker(cfg, emb)
    worker.start()
    observer = start_watcher(cfg, worker)
    mcp = build_mcp(cfg, emb)
    kwargs = {}
    extra = [h.strip() for h in os.environ.get("VAULT_MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
    if extra:
        from mcp.server.transport_security import TransportSecuritySettings

        kwargs["transport_security"] = TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*", *extra])
    log(f"serving MCP on {cfg.mcp_host}:{cfg.mcp_port}/mcp, watching {cfg.vault}")
    try:
        mcp.run("streamable-http", host=cfg.mcp_host, port=cfg.mcp_port, stateless_http=True,
                json_response=True, **kwargs)
    finally:
        if observer:
            observer.stop()
        worker.stop()
        worker.join(5)


# ---------- CLI ----------


def print_results(rows, fields):
    for i, r in enumerate(rows, 1):
        print(f"{i:>2}. {r['score']:.3f}  {r['path']}")
        print(f"    {r['title']}" + (f" > {r['heading']}" if r.get("heading") else ""))
        if "snippet" in fields:
            sim = r.get("similarity")
            print(f"    similarity {'-' if sim is None else format(sim, '.2f')}, matched {'+'.join(r['matched']) or '-'}, "
                  f"updated {r['updated']}" + (", archived" if r["archived"] else ""))
            print(f"    {r['snippet']}")
        if "via" in fields:
            print(f"    via {', '.join(r['via'])}")
    if not rows:
        print("no results")


def cmd_stats(cfg):
    conn = open_index(cfg)
    n, = conn.execute("SELECT count(*) FROM notes").fetchone()
    c, = conn.execute("SELECT count(*) FROM chunks").fetchone()
    lk, = conn.execute("SELECT count(*) FROM links").fetchone()
    arch, = conn.execute("SELECT count(*) FROM notes WHERE path LIKE '05-archive/%'").fetchone()
    last = meta_get(conn, "last_sync")
    size = sum(f.stat().st_size for f in cfg.db.parent.glob(cfg.db.name + "*") if f.is_file())
    print(f"notes: {n} ({arch} in 05-archive)\nchunks: {c}\nlinks: {lk}")
    print("last sync: " + (f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(float(last)))} "
                           f"({int(time.time() - float(last))}s ago)" if last else "never"))
    print(f"db size: {size / 1e6:.1f} MB\nembedder: {meta_get(conn, 'embedder')}")


def main():
    ap = argparse.ArgumentParser(prog="vault_index", description="Hybrid search over an Obsidian vault.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("sync", help="incremental index").add_argument("--full", action="store_true", help="rebuild")
    sub.add_parser("serve", help="sync, watch the vault and serve MCP")
    s = sub.add_parser("search", help="hybrid search")
    s.add_argument("query")
    s.add_argument("--alt", help="the same query in the other language (Portuguese <-> English)")
    s.add_argument("-n", type=int, default=8)
    s.add_argument("--json", action="store_true")
    s.add_argument("--no-archive", action="store_true")
    s.add_argument("--path-prefix")
    r = sub.add_parser("related", help="notes related to one note")
    r.add_argument("note")
    r.add_argument("-n", type=int, default=8)
    r.add_argument("--json", action="store_true")
    sub.add_parser("stats", help="index statistics")
    args = ap.parse_args()

    cfg = load_config()
    emb = Embedder(cfg)
    if args.cmd == "sync":
        sys.exit(1 if run_sync(cfg, emb, full=args.full).error else 0)
    elif args.cmd == "serve":
        cmd_serve(cfg, emb)
    elif args.cmd == "stats":
        cmd_stats(cfg)
    elif args.cmd == "search":
        open_index(cfg)
        rows = search(cfg, emb, args.query, args.n, not args.no_archive, args.path_prefix, args.alt)
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        else:
            print_results(rows, {"snippet"})
    elif args.cmd == "related":
        open_index(cfg)
        try:
            rows = related(cfg, args.note, args.n)
        except LookupError as e:
            die(str(e))
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        else:
            print_results(rows, {"via"})


if __name__ == "__main__":
    main()
