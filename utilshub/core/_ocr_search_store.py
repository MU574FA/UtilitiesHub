"""Persistent SQLite OCR text store, file collection, and change classification helpers."""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from .ocr import OcrConfig
from .readers import DocInfo, ReadOptions, SCAN_IMAGE_EXTS, file_hash, read_document, supported_extensions
from .settings import data_dir
from .textutil import normalise_name

_log = logging.getLogger(__name__)

STORE_SCHEMA_VERSION = 1
_SKIP_DIRS = {"_duplicates", "$RECYCLE.BIN", "System Volume Information", "__pycache__", "node_modules", ".git"}
_JUNK_FILES = {".ds_store", "thumbs.db", "desktop.ini"}

FILE_TYPE_GROUPS: dict[str, set[str] | None] = {
    "all": None,
    "pdf": {".pdf"},
    "images": set(SCAN_IMAGE_EXTS),
    "office": {".docx", ".pptx", ".doc", ".ppt", ".rtf", ".odt", ".odp"},
    "text": {".txt", ".md", ".csv", ".log"},
}

CHANGE_POLICIES: list[tuple[str, str]] = [
    ("ask", "Ask before re-OCRing changed files"),
    ("auto", "Automatically re-OCR changed files"),
    ("keep", "Keep cached OCR text (manual re-OCR only)"),
]


def norm_path(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def ocr_config_signature(cfg: OcrConfig) -> str:
    """Deterministic fingerprint of OCR settings that affect extracted text."""
    ai_tag = cfg.ai_mode if cfg.ai_active else "rules"
    return (
        f"v{STORE_SCHEMA_VERSION}|lang={cfg.languages}|dpi={cfg.dpi}|"
        f"en={int(cfg.enabled)}|rot={int(cfg.autorotate)}|deskew={int(cfg.deskew)}|"
        f"maxp={cfg.max_pages}|minc={cfg.min_chars}|ai={ai_tag}"
    )


def normalize_for_search(text: str, ocr_tolerant: bool = True) -> str:
    """Normalise text for search (optionally repairs hyphenated line breaks first)."""
    if not text:
        return ""
    if ocr_tolerant:
        text = re.sub(r"(\w)-\s*\n\s*(\w)", r"\1\2", text)
    return normalise_name(text)


def ocr_confusion_fold(norm_text: str) -> str:
    """Fold frequent OCR character confusions (used only as a discounted secondary signal)."""
    if not norm_text:
        return ""
    return (
        norm_text.replace("rn", "m")
        .replace("vv", "w")
        .replace("0", "o")
        .replace("1", "l")
        .replace("5", "s")
    )


def band_of(score: float) -> str:
    if score >= 0.97:
        return "Exact"
    if score >= 0.85:
        return "High"
    if score >= 0.70:
        return "Medium"
    return "Low"


@dataclass
class CachedDoc:
    path: str
    norm_path: str
    size: int = 0
    mtime_ns: int = 0
    sha1: str = ""
    ocr_sig: str = ""
    kind: str = "other"
    pages: int = 1
    used_ocr: bool = False
    text: str = ""
    page_texts: list[str] = field(default_factory=list)
    norm_text: str = ""
    word_count: int = 0
    char_count: int = 0
    error: str = ""
    updated_at: float = 0.0
    origin: str = "cached"          # cached | reused | fresh | pasted

    @property
    def is_virtual(self) -> bool:
        return self.origin == "pasted"

    @property
    def name(self) -> str:
        return self.path if self.is_virtual else Path(self.path).name

    @property
    def folder(self) -> str:
        return "" if self.is_virtual else str(Path(self.path).parent)

    @property
    def source_label(self) -> str:
        if self.origin == "pasted":
            return "Pasted text"
        base = "OCR" if self.used_ocr else "Text layer"
        if self.origin in ("cached", "reused", "fresh"):
            return f"{base} ({self.origin})"
        return base


def make_pasted_doc(title: str, text: str, key: str | None = None) -> CachedDoc:
    """Create an in-memory virtual CachedDoc for pasted text snippets."""
    clean_title = (title or "Pasted text").strip() or "Pasted text"
    vkey = key or f"pasted://{clean_title}"
    nt = normalize_for_search(text, ocr_tolerant=True)
    return CachedDoc(
        path=clean_title,
        norm_path=vkey,
        kind="text",
        pages=1,
        used_ocr=False,
        text=text,
        page_texts=[text],
        norm_text=nt,
        word_count=len(nt.split()),
        char_count=len(text.strip()),
        updated_at=time.time(),
        origin="pasted",
    )


@dataclass
class ChangedFile:
    path: str
    norm_path: str
    reason: str                     # modified | ocr_settings
    old_size: int
    new_size: int
    old_mtime: float
    new_mtime: float
    old_sha1: str
    new_sha1: str
    cached_doc: CachedDoc


@dataclass
class FilePlan:
    cached: list[CachedDoc] = field(default_factory=list)
    new_files: list[str] = field(default_factory=list)
    changed: list[ChangedFile] = field(default_factory=list)
    reused_count: int = 0
    missing: list[str] = field(default_factory=list)


class OcrTextStore:
    """Persistent thread-safe SQLite store for extracted/OCR document text."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self._is_memory = str(db_path) == ":memory:"
        self.db_path = Path(db_path) if (db_path is not None and not self._is_memory) else (
            Path(":memory:") if self._is_memory else (data_dir() / "ocr_cache.sqlite")
        )
        self._lock = threading.RLock()
        if not self._is_memory:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn_target = ":memory:" if self._is_memory else str(self.db_path)
        self._conn = sqlite3.connect(conn_target, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_db()

    def _init_db(self) -> None:
        with self._lock:
            if not self._is_memory:
                try:
                    self._conn.execute("PRAGMA journal_mode=WAL;")
                except sqlite3.DatabaseError:
                    _log.debug("Could not enable WAL mode on %s", self.db_path, exc_info=True)
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ocr_docs (
                    norm_path TEXT PRIMARY KEY,
                    path TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    mtime_ns INTEGER NOT NULL,
                    sha1 TEXT NOT NULL,
                    ocr_sig TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    pages INTEGER NOT NULL,
                    used_ocr INTEGER NOT NULL,
                    text TEXT NOT NULL,
                    page_texts_json TEXT NOT NULL,
                    norm_text TEXT NOT NULL,
                    word_count INTEGER NOT NULL,
                    char_count INTEGER NOT NULL,
                    error TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_ocr_docs_sha1 ON ocr_docs(sha1)")
            self._conn.commit()

    @staticmethod
    def _row_to_doc(row: sqlite3.Row, origin: str = "cached") -> CachedDoc:
        try:
            page_texts = json.loads(row["page_texts_json"])
            if not isinstance(page_texts, list):
                page_texts = [row["text"]]
        except (ValueError, TypeError):
            page_texts = [row["text"]] if row["text"] else []
        return CachedDoc(
            path=row["path"],
            norm_path=row["norm_path"],
            size=int(row["size"]),
            mtime_ns=int(row["mtime_ns"]),
            sha1=row["sha1"],
            ocr_sig=row["ocr_sig"],
            kind=row["kind"],
            pages=int(row["pages"]),
            used_ocr=bool(row["used_ocr"]),
            text=row["text"],
            page_texts=[str(p) for p in page_texts],
            norm_text=row["norm_text"],
            word_count=int(row["word_count"]),
            char_count=int(row["char_count"]),
            error=row["error"],
            updated_at=float(row["updated_at"]),
            origin=origin,
        )

    def get_by_path(self, path: str | Path) -> CachedDoc | None:
        np = norm_path(path)
        with self._lock:
            row = self._conn.execute("SELECT * FROM ocr_docs WHERE norm_path = ?", (np,)).fetchone()
            return self._row_to_doc(row) if row is not None else None

    def get_by_sha1(self, sha1: str, ocr_sig: str | None = None) -> CachedDoc | None:
        if not sha1:
            return None
        with self._lock:
            if ocr_sig:
                row = self._conn.execute(
                    "SELECT * FROM ocr_docs WHERE sha1 = ? AND error = '' AND ocr_sig = ? ORDER BY updated_at DESC LIMIT 1",
                    (sha1, ocr_sig),
                ).fetchone()
                if row is not None:
                    return self._row_to_doc(row, origin="reused")
            row = self._conn.execute(
                "SELECT * FROM ocr_docs WHERE sha1 = ? AND error = '' ORDER BY updated_at DESC LIMIT 1",
                (sha1,),
            ).fetchone()
            return self._row_to_doc(row, origin="reused") if row is not None else None

    def put(self, doc: CachedDoc) -> None:
        pages_json = json.dumps(doc.page_texts if doc.page_texts else ([doc.text] if doc.text else []), ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO ocr_docs (
                    norm_path, path, size, mtime_ns, sha1, ocr_sig, kind, pages, used_ocr,
                    text, page_texts_json, norm_text, word_count, char_count, error, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(norm_path) DO UPDATE SET
                    path=excluded.path,
                    size=excluded.size,
                    mtime_ns=excluded.mtime_ns,
                    sha1=excluded.sha1,
                    ocr_sig=excluded.ocr_sig,
                    kind=excluded.kind,
                    pages=excluded.pages,
                    used_ocr=excluded.used_ocr,
                    text=excluded.text,
                    page_texts_json=excluded.page_texts_json,
                    norm_text=excluded.norm_text,
                    word_count=excluded.word_count,
                    char_count=excluded.char_count,
                    error=excluded.error,
                    updated_at=excluded.updated_at
                """,
                (
                    doc.norm_path,
                    doc.path,
                    int(doc.size),
                    int(doc.mtime_ns),
                    doc.sha1,
                    doc.ocr_sig,
                    doc.kind,
                    int(doc.pages),
                    1 if doc.used_ocr else 0,
                    doc.text,
                    pages_json,
                    doc.norm_text,
                    int(doc.word_count),
                    int(doc.char_count),
                    doc.error,
                    float(doc.updated_at or time.time()),
                ),
            )
            self._conn.commit()

    def touch_stat(self, norm_p: str, path: str, size: int, mtime_ns: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE ocr_docs SET path = ?, size = ?, mtime_ns = ?, updated_at = ? WHERE norm_path = ?",
                (str(path), int(size), int(mtime_ns), time.time(), norm_p),
            )
            self._conn.commit()

    def delete(self, paths: Iterable[str | Path]) -> int:
        keys = []
        for p in paths:
            s = str(p)
            keys.append(s)
            keys.append(norm_path(s))
        keys = list(dict.fromkeys(keys))
        if not keys:
            return 0
        with self._lock:
            cur = self._conn.executemany("DELETE FROM ocr_docs WHERE norm_path = ?", [(k,) for k in keys])
            self._conn.commit()
            return cur.rowcount or 0

    def all_docs(self, existing_only: bool = False) -> list[CachedDoc]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM ocr_docs ORDER BY updated_at DESC").fetchall()
        docs = [self._row_to_doc(r) for r in rows]
        if existing_only:
            docs = [d for d in docs if Path(d.path).is_file()]
        return docs

    def list_summaries(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT norm_path, path, size, mtime_ns, sha1, ocr_sig, kind, pages,
                       used_ocr, word_count, char_count, error, updated_at
                FROM ocr_docs
                ORDER BY updated_at DESC
                """
            ).fetchall()
        out: list[dict] = []
        for r in rows:
            p = r["path"]
            out.append(
                {
                    "norm_path": r["norm_path"],
                    "path": p,
                    "name": Path(p).name,
                    "folder": str(Path(p).parent),
                    "size": int(r["size"]),
                    "mtime_ns": int(r["mtime_ns"]),
                    "sha1": r["sha1"],
                    "ocr_sig": r["ocr_sig"],
                    "kind": r["kind"],
                    "pages": int(r["pages"]),
                    "used_ocr": bool(r["used_ocr"]),
                    "word_count": int(r["word_count"]),
                    "char_count": int(r["char_count"]),
                    "error": r["error"],
                    "updated_at": float(r["updated_at"]),
                    "exists": Path(p).is_file(),
                }
            )
        return out

    def prune_missing(self) -> int:
        with self._lock:
            rows = self._conn.execute("SELECT norm_path, path FROM ocr_docs").fetchall()
            gone = [r["norm_path"] for r in rows if not Path(r["path"]).is_file()]
            if not gone:
                return 0
            self._conn.executemany("DELETE FROM ocr_docs WHERE norm_path = ?", [(k,) for k in gone])
            self._conn.commit()
            return len(gone)

    def clear(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM ocr_docs")
            self._conn.commit()
            if not self._is_memory:
                try:
                    self._conn.execute("VACUUM")
                except sqlite3.DatabaseError:
                    _log.debug("VACUUM skipped on %s", self.db_path, exc_info=True)

    def stats(self) -> dict:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS docs, COALESCE(SUM(pages), 0) AS pages, COALESCE(SUM(char_count), 0) AS chars FROM ocr_docs"
            ).fetchone()
        db_bytes = 0
        if not self._is_memory and self.db_path.exists():
            try:
                db_bytes = self.db_path.stat().st_size
            except OSError:
                db_bytes = 0
        return {
            "docs": int(row["docs"] if row else 0),
            "pages": int(row["pages"] if row else 0),
            "chars": int(row["chars"] if row else 0),
            "db_bytes": db_bytes,
            "db_path": ":memory:" if self._is_memory else str(self.db_path),
        }

    def export_to_txt(self, dest: Path | str) -> int:
        docs = self.all_docs()
        dest_p = Path(dest)
        dest_p.parent.mkdir(parents=True, exist_ok=True)
        chunks: list[str] = []
        for d in docs:
            chunks.append(f"=== {d.path} ({d.pages} page(s), {'OCR' if d.used_ocr else 'text'}) ===")
            chunks.append(d.text.strip())
            chunks.append("")
        dest_p.write_text("\n".join(chunks), encoding="utf-8")
        return len(docs)

    def export_to_json(self, dest: Path | str) -> int:
        docs = self.all_docs()
        dest_p = Path(dest)
        dest_p.parent.mkdir(parents=True, exist_ok=True)
        payload = [
            {
                "path": d.path,
                "kind": d.kind,
                "pages": d.pages,
                "used_ocr": d.used_ocr,
                "sha1": d.sha1,
                "size": d.size,
                "char_count": d.char_count,
                "word_count": d.word_count,
                "updated_at": d.updated_at,
                "text": d.text,
                "page_texts": d.page_texts,
            }
            for d in docs
        ]
        dest_p.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        return len(docs)

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.DatabaseError:
                _log.debug("Ignoring close error on %s", self.db_path, exc_info=True)


def collect_search_files(
    sources: Iterable[str | Path],
    recursive: bool = True,
    extensions: set[str] | None = None,
    file_type: str = "all",
) -> list[Path]:
    """Collect supported, deduplicated files from folders/files respecting filters."""
    allowed = set(supported_extensions())
    group = FILE_TYPE_GROUPS.get(file_type)
    if group is not None:
        allowed &= group
    if extensions:
        norm_exts = {e.lower() if e.startswith(".") else f".{e.lower()}" for e in extensions if e.strip()}
        if norm_exts:
            allowed &= norm_exts

    seen: set[str] = set()
    out: list[Path] = []

    def take(p: Path) -> None:
        lname = p.name.lower()
        if p.name.startswith("~$") or lname in _JUNK_FILES:
            return
        if p.suffix.lower() not in allowed:
            return
        key = norm_path(p)
        if key in seen:
            return
        try:
            if not p.is_file():
                return
        except OSError:
            return
        seen.add(key)
        out.append(p)

    for src in sources:
        if not src:
            continue
        p = Path(src)
        if p.is_file():
            take(p)
        elif p.is_dir():
            for root, dirs, files in os.walk(p):
                dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS and not d.startswith("."))
                for name in sorted(files):
                    take(Path(root) / name)
                if not recursive:
                    break
    return out


def _make_changed_file(
    p: Path,
    np: str,
    reason: str,
    st: os.stat_result,
    new_sha1: str,
    existing: CachedDoc,
) -> ChangedFile:
    return ChangedFile(
        path=str(p),
        norm_path=np,
        reason=reason,
        old_size=existing.size,
        new_size=st.st_size,
        old_mtime=existing.mtime_ns / 1e9,
        new_mtime=st.st_mtime_ns / 1e9,
        old_sha1=existing.sha1,
        new_sha1=new_sha1,
        cached_doc=existing,
    )


def _classify_existing_entry(
    p: Path,
    st: os.stat_result,
    np: str,
    existing: CachedDoc,
    store: OcrTextStore,
    ocr_sig: str,
    check_ocr_sig: bool,
    plan: FilePlan,
) -> None:
    sig_mismatch = bool(check_ocr_sig and ocr_sig and existing.ocr_sig != ocr_sig)
    if not existing.error and existing.size == st.st_size and existing.mtime_ns == st.st_mtime_ns:
        if sig_mismatch:
            plan.changed.append(_make_changed_file(p, np, "ocr_settings", st, existing.sha1, existing))
        else:
            existing.origin = "cached"
            plan.cached.append(existing)
        return

    sha1 = file_hash(p)
    if sha1 and existing.sha1 == sha1 and not existing.error:
        if sig_mismatch:
            plan.changed.append(_make_changed_file(p, np, "ocr_settings", st, sha1, existing))
        else:
            store.touch_stat(np, str(p), st.st_size, st.st_mtime_ns)
            existing.path = str(p)
            existing.size = st.st_size
            existing.mtime_ns = st.st_mtime_ns
            existing.origin = "reused"
            plan.cached.append(existing)
            plan.reused_count += 1
    else:
        plan.changed.append(_make_changed_file(p, np, "modified", st, sha1, existing))


def _reuse_by_sha1(
    p: Path,
    st: os.stat_result,
    np: str,
    store: OcrTextStore,
    ocr_sig: str,
    plan: FilePlan,
) -> bool:
    sha1 = file_hash(p)
    dup = store.get_by_sha1(sha1, ocr_sig or None) if sha1 else None
    if dup is None or dup.error:
        return False
    cloned = CachedDoc(
        path=str(p),
        norm_path=np,
        size=st.st_size,
        mtime_ns=st.st_mtime_ns,
        sha1=sha1,
        ocr_sig=dup.ocr_sig,
        kind=dup.kind,
        pages=dup.pages,
        used_ocr=dup.used_ocr,
        text=dup.text,
        page_texts=list(dup.page_texts),
        norm_text=dup.norm_text,
        word_count=dup.word_count,
        char_count=dup.char_count,
        error="",
        updated_at=time.time(),
        origin="reused",
    )
    store.put(cloned)
    plan.cached.append(cloned)
    plan.reused_count += 1
    return True


def classify_files(
    paths: Iterable[str | Path],
    store: OcrTextStore,
    ocr_sig: str = "",
    check_ocr_sig: bool = False,
) -> FilePlan:
    """Compare candidate files against `store` using stat fast-path + SHA-1 verification."""
    plan = FilePlan()
    for raw in paths:
        p = Path(raw)
        try:
            st = p.stat()
            if not p.is_file():
                plan.missing.append(str(p))
                continue
        except OSError:
            plan.missing.append(str(p))
            continue

        np = norm_path(p)
        existing = store.get_by_path(p)
        if existing is not None:
            _classify_existing_entry(p, st, np, existing, store, ocr_sig, check_ocr_sig, plan)
        elif not _reuse_by_sha1(p, st, np, store, ocr_sig, plan):
            plan.new_files.append(str(p))

    return plan


def index_files(
    paths: Iterable[str | Path],
    store: OcrTextStore,
    cfg: OcrConfig,
    opts: ReadOptions | None = None,
    cancelled: Callable[[], bool] | None = None,
    progress: Callable[[int, int, str], None] | None = None,
    reader_fn: Callable[[Path | str, OcrConfig, ReadOptions | None], DocInfo] | None = None,
) -> list[CachedDoc]:
    """Read/OCR `paths` and store clean results in `store`."""
    items = [str(p) for p in paths]
    if not items:
        return []
    opts = opts or ReadOptions(ocr=cfg.enabled, rotate=cfg.autorotate, mrz=False, deskew=cfg.deskew)
    ocr_sig = ocr_config_signature(cfg)
    reader = reader_fn or read_document
    cancelled = cancelled or (lambda: False)
    progress = progress or (lambda _i, _t, _m: None)
    out: list[CachedDoc] = []

    for i, raw in enumerate(items):
        if cancelled():
            break
        p = Path(raw)
        progress(i, len(items), p.name)
        doc_info = reader(p, cfg, opts)
        try:
            st = p.stat()
            size, mtime_ns = st.st_size, st.st_mtime_ns
        except OSError:
            size, mtime_ns = 0, 0
        sha1 = doc_info.hash or (file_hash(p) if p.is_file() else "")
        page_texts = list(doc_info.page_texts) if doc_info.page_texts else ([doc_info.text] if doc_info.text else [])
        text = doc_info.text or "\n".join(page_texts)
        nt = normalize_for_search(text, ocr_tolerant=True)
        cdoc = CachedDoc(
            path=str(p),
            norm_path=norm_path(p),
            size=size,
            mtime_ns=mtime_ns,
            sha1=sha1,
            ocr_sig=ocr_sig,
            kind=doc_info.kind,
            pages=max(1, int(doc_info.pages or len(page_texts) or 1)),
            used_ocr=bool(doc_info.used_ocr),
            text=text,
            page_texts=page_texts,
            norm_text=nt,
            word_count=len(nt.split()),
            char_count=len(text.strip()),
            error=doc_info.error or "",
            updated_at=time.time(),
            origin="fresh",
        )
        if not cdoc.error:
            store.put(cdoc)
        out.append(cdoc)

    progress(len(out), len(items), "Done")
    return out
