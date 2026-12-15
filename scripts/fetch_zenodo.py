#!/usr/bin/env python3
"""
Fetch publications from a Zenodo community and extract the text of their PDFs.

Usage:
  python fetch_zenodo.py --community elixir-fi --count 5 --out ./zenodo_pubs
  python fetch_zenodo.py --community elixir-fi --query "sensitive data" --count 5 --out ./zenodo_pubs
  python fetch_zenodo.py --ids 24523556 23732587 --out ./zenodo_pubs
  python fetch_zenodo.py --mirror <owner>/elixir-fi-publications --count 5 --out ./zenodo_pubs

With --mirror, Zenodo is tried first; if it cannot be reached (for example a blocked
network), the records are read from the GitHub copy made by the sync workflow instead.
Add --mirror-only to skip Zenodo. The mirror can also be set with ELIXIR_ZENODO_MIRROR.

Writes <out>/manifest.json (one entry per record: title, date, type, authors, description,
url, doi, pdf files, text file) and <out>/<record id>.txt with the extracted PDF text.
Only the standard library plus requests and pypdf (falls back to `pdftotext` if pypdf is missing).
"""
import argparse
import html
import json
import os
import re
import subprocess
import sys

import shutil
import tempfile
import time
import functools
print = functools.partial(print, flush=True)

try:
    import requests
except ImportError:
    requests = None

API = "https://zenodo.org/api/records"
HEADERS = {"User-Agent": "elixir-publication-storyteller/0.1 (Claude plugin)"}
MAX_PDF_MB = 40


def clean_html(text):
    text = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def list_records(community, query, count):
    """Zenodo allows at most 25 records per page without a login, so page through."""
    hits, page = [], 1
    while len(hits) < count:
        params = {"communities": community, "sort": "newest", "size": min(25, count - len(hits)), "page": page}
        if query:
            params["q"] = query
            params["sort"] = "bestmatch"
        r = requests.get(API, params=params, headers=HEADERS, timeout=30)
        if r.status_code >= 400:
            print(f"Zenodo answered {r.status_code}: {r.text[:300]}")
        r.raise_for_status()
        batch = r.json().get("hits", {}).get("hits", [])
        if not batch:
            break
        hits += batch
        page += 1
    return hits[:count]


def get_record(rec_id):
    r = requests.get(f"{API}/{rec_id}", headers=HEADERS, timeout=30)
    r.raise_for_status()
    return r.json()


def pdf_text(path, limit=120):
    """Extract text, at most `limit` seconds per PDF (pdftotext first, it is much faster)."""
    if shutil.which("pdftotext"):
        try:
            out = subprocess.run(["pdftotext", "-layout", path, "-"], capture_output=True,
                                 text=True, timeout=limit).stdout
            if out.strip():
                return out
        except subprocess.TimeoutExpired:
            return "[text extraction took too long and was skipped]"
        except Exception:
            pass
    code = ("import sys\nfrom pypdf import PdfReader\nr=PdfReader(sys.argv[1])\n"
            "print('\\n'.join((p.extract_text() or '') for p in r.pages[:200]))")
    try:
        return subprocess.run([sys.executable, "-c", code, path], capture_output=True,
                              text=True, timeout=limit).stdout
    except subprocess.TimeoutExpired:
        return "[text extraction took too long and was skipped]"
    except Exception as e:
        return f"[text extraction failed: {e}]"


def file_link(f):
    links = f.get("links") or {}
    return links.get("self") or links.get("download") or links.get("content")


def from_mirror(mirror, query, count, ids, out):
    """Clone the GitHub copy and pick records from its manifest."""
    tmp = tempfile.mkdtemp(prefix="zenodo_mirror_")
    url = mirror if ("://" in mirror or mirror.startswith("/")) else f"https://github.com/{mirror}.git"
    ok = subprocess.run(["git", "clone", "-q", "--depth", "1", url, tmp]).returncode == 0
    if not ok and shutil.which("gh") and "://" not in mirror:
        shutil.rmtree(tmp, ignore_errors=True)
        ok = subprocess.run(["gh", "repo", "clone", mirror, tmp, "--", "-q", "--depth", "1"]).returncode == 0
    if not ok:
        sys.exit(f"Could not read the GitHub copy {mirror} either.")
    rec_dir = os.path.join(tmp, "records")
    manifest = json.load(open(os.path.join(rec_dir, "manifest.json"), encoding="utf-8"))
    if ids:
        manifest = [m for m in manifest if m["id"] in ids]
    elif query:
        words = [w.lower() for w in re.findall(r"\w+", query) if len(w) > 2]
        def score(m):
            txt = " ".join([m["title"], m["description"], " ".join(m.get("keywords") or [])]).lower()
            tf = os.path.join(rec_dir, os.path.basename(m.get("text_file") or ""))
            body = open(tf, encoding="utf-8").read().lower() if m.get("text_file") and os.path.exists(tf) else ""
            return sum(3 * txt.count(w) + min(body.count(w), 10) for w in words)
        manifest = [m for m in sorted(manifest, key=score, reverse=True) if score(m) > 0]
    else:
        manifest = sorted(manifest, key=lambda m: m.get("date", ""), reverse=True)
    manifest = manifest[:count] if not ids else manifest
    os.makedirs(out, exist_ok=True)
    for m in manifest:
        new_pdfs = []
        for pth in m.get("pdfs", []):
            src = os.path.join(rec_dir, os.path.basename(pth))
            if os.path.exists(src):
                dst = os.path.join(out, os.path.basename(pth)); shutil.copy(src, dst); new_pdfs.append(dst)
        m["pdfs"] = new_pdfs
        src_txt = os.path.join(rec_dir, os.path.basename(m.get("text_file") or ""))
        if m.get("text_file") and os.path.exists(src_txt):
            dst = os.path.join(out, os.path.basename(src_txt)); shutil.copy(src_txt, dst); m["text_file"] = dst
        print(f"✓ {m['date']}  {m['title'][:80]}  ({len(m['pdfs'])} PDF, from GitHub copy)")
    last = os.path.join(rec_dir, "LAST_SYNC")
    when = open(last).read().strip() if os.path.exists(last) else "unknown"
    with open(os.path.join(out, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=2)
    shutil.rmtree(tmp, ignore_errors=True)
    print(f"\nWrote {len(manifest)} records to {out}/manifest.json (GitHub copy, last synced {when})")


def zenodo_reachable():
    if requests is None:
        return False
    try:
        return requests.get(API, params={"size": 1}, headers=HEADERS, timeout=15).status_code == 200
    except Exception:
        return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--community", default="elixir-fi")
    ap.add_argument("--query", default="")
    ap.add_argument("--count", type=int, default=5)
    ap.add_argument("--ids", nargs="*", default=[])
    ap.add_argument("--out", default="./zenodo_pubs")
    ap.add_argument("--mirror", default=os.environ.get("ELIXIR_ZENODO_MIRROR", ""))
    ap.add_argument("--mirror-only", action="store_true")
    ap.add_argument("--max-mb", type=float, default=MAX_PDF_MB, help="skip PDFs larger than this")
    ap.add_argument("--text-only", action="store_true", help="keep only the extracted text, delete the PDFs")
    a = ap.parse_args()
    if a.mirror and (a.mirror_only or not zenodo_reachable()):
        if not a.mirror_only:
            print("zenodo.org cannot be reached; using the GitHub copy", a.mirror)
        return from_mirror(a.mirror, a.query, a.count, a.ids, a.out)
    if requests is None:
        sys.exit("Install requests first: pip install requests pypdf")
    os.makedirs(a.out, exist_ok=True)

    records = [get_record(i) for i in a.ids] if a.ids else list_records(a.community, a.query, a.count)
    manifest = []
    for rec in records:
        m = rec.get("metadata", {}) or {}
        rid = str(rec.get("id"))
        entry = {
            "id": rid,
            "title": html.unescape(m.get("title", "")).strip(),
            "date": m.get("publication_date", ""),
            "type": (m.get("resource_type") or {}).get("title", ""),
            "authors": [c.get("name", "") for c in (m.get("creators") or [])],
            "description": clean_html(m.get("description", "")),
            "keywords": m.get("keywords", []),
            "license": (m.get("license") or {}).get("id", "") if isinstance(m.get("license"), dict) else m.get("license", ""),
            "doi": rec.get("doi") or m.get("doi", ""),
            "url": (rec.get("links") or {}).get("html") or f"https://zenodo.org/records/{rid}",
            "pdfs": [],
            "text_file": "",
        }
        texts = []
        for f in rec.get("files") or []:
            name = f.get("key") or f.get("filename") or ""
            link = file_link(f)
            if not name.lower().endswith(".pdf") or not link:
                continue
            if (f.get("size") or 0) > a.max_mb * 1024 * 1024:
                print(f"  skipped large file {name} ({(f.get('size') or 0) / 1e6:.0f} MB)")
                entry.setdefault("skipped_files", []).append(name)
                continue
            path = os.path.join(a.out, f"{rid}_{re.sub(r'[^A-Za-z0-9._-]', '_', name)}")
            try:
                start = time.time()
                with requests.get(link, headers=HEADERS, timeout=60, stream=True) as r:
                    r.raise_for_status()
                    with open(path, "wb") as fh:
                        for chunk in r.iter_content(1 << 16):
                            fh.write(chunk)
                            if time.time() - start > 180:
                                raise TimeoutError("download took over 3 minutes")
                texts.append(pdf_text(path))
                entry.setdefault("pdf_urls", []).append(link)
                if a.text_only:
                    os.remove(path)
                else:
                    entry["pdfs"].append(path)
            except Exception as e:
                print(f"  could not download {name}: {e}")
        if texts:
            tf = os.path.join(a.out, f"{rid}.txt")
            with open(tf, "w", encoding="utf-8") as fh:
                fh.write("\n\n".join(texts))
            entry["text_file"] = tf
        manifest.append(entry)
        print(f"✓ {entry['date']}  {entry['title'][:80]}
