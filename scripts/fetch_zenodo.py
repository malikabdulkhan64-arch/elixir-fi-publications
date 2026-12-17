#!/usr/bin/env python3
"""
Fetch publications from a Zenodo community and extract PDF text.

Examples:
  python fetch_zenodo.py --community elixir-fi --count 5 --out pubs
  python fetch_zenodo.py --query "sensitive data" --count 5 --out pubs
  python fetch_zenodo.py --ids 24523556 23732587 --out pubs
  python fetch_zenodo.py --mirror owner/repo --count 5 --out pubs
  python fetch_zenodo.py --all --incremental --text-only --out records

With --mirror, Zenodo is tried first. If it cannot be reached,
the records are read from the GitHub copy instead.
--mirror-only skips Zenodo.
"""
import argparse
import functools
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

print = functools.partial(print, flush=True)

try:
    import requests
except ImportError:
    requests = None

API = "https://zenodo.org/api/records"
HEADERS = {"User-Agent": "elixir-publication-storyteller/0.3"}
MAX_PDF_MB = 40


def clean_html(text):
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def list_records(community, query, count):
    """Zenodo gives max 25 records per page, so page through."""
    hits = []
    page = 1
    while len(hits) < count:
        params = {
            "communities": community,
            "sort": "newest",
            "size": min(25, count - len(hits)),
            "page": page,
        }
        if query:
            params["q"] = query
            params["sort"] = "bestmatch"
        r = requests.get(API, params=params,
                         headers=HEADERS, timeout=30)
        if r.status_code >= 400:
            print("Zenodo answered", r.status_code, r.text[:300])
        r.raise_for_status()
        batch = r.json().get("hits", {}).get("hits", [])
        if not batch:
            break
        hits += batch
        page += 1
    return hits[:count]


def get_record(rec_id):
    r = requests.get(API + "/" + str(rec_id),
                     headers=HEADERS, timeout=30)
    r.raise_for_status()
    return r.json()


def pdf_text(path, limit=120):
    """Extract text; give up after `limit` seconds."""
    skipped = "[text extraction took too long]"
    if shutil.which("pdftotext"):
        try:
            cmd = ["pdftotext", path, "-"]
            res = subprocess.run(cmd, capture_output=True,
                                 text=True, timeout=limit)
            if res.stdout.strip():
                return res.stdout
        except subprocess.TimeoutExpired:
            return skipped
        except Exception:
            pass
    code = (
        "import sys\n"
        "from pypdf import PdfReader\n"
        "r = PdfReader(sys.argv[1])\n"
        "for p in r.pages[:200]:\n"
        "    print(p.extract_text() or '')\n"
    )
    try:
        cmd = [sys.executable, "-c", code, path]
        res = subprocess.run(cmd, capture_output=True,
                             text=True, timeout=limit)
        return res.stdout
    except subprocess.TimeoutExpired:
        return skipped
    except Exception as e:
        return "[text extraction failed: " + str(e) + "]"


def file_link(f):
    links = f.get("links") or {}
    return (links.get("self") or links.get("download")
            or links.get("content"))


def clone_mirror(mirror, tmp):
    is_url = "://" in mirror or mirror.startswith("/")
    if is_url:
        url = mirror
    else:
        url = "https://github.com/" + mirror + ".git"
    cmd = ["git", "clone", "-q", "--depth", "1", url, tmp]
    if subprocess.run(cmd).returncode == 0:
        return True
    if shutil.which("gh") and not is_url:
        shutil.rmtree(tmp, ignore_errors=True)
        cmd = ["gh", "repo", "clone", mirror, tmp,
               "--", "-q", "--depth", "1"]
        return subprocess.run(cmd).returncode == 0
    return False


def from_mirror(mirror, query, count, ids, out):
    """Read records from the GitHub copy."""
    tmp = tempfile.mkdtemp(prefix="zenodo_mirror_")
    if not clone_mirror(mirror, tmp):
        sys.exit("Could not read the GitHub copy " + mirror)
    rec_dir = os.path.join(tmp, "records")
    mpath = os.path.join(rec_dir, "manifest.json")
    with open(mpath, encoding="utf-8") as fh:
        manifest = json.load(fh)

    def local(name):
        return os.path.join(rec_dir, os.path.basename(name or ""))

    if ids:
        manifest = [m for m in manifest if m["id"] in ids]
    elif query:
        words = re.findall(r"\w+", query.lower())
        words = [w for w in words if len(w) > 2]

        def score(m):
            txt = " ".join([m.get("title", ""),
                            m.get("description", ""),
                            " ".join(m.get("keywords") or [])])
            txt = txt.lower()
            body = ""
            tf = local(m.get("text_file"))
            if m.get("text_file") and os.path.exists(tf):
                with open(tf, encoding="utf-8") as fh:
                    body = fh.read().lower()
            total = 0
            for w in words:
                total += 3 * txt.count(w)
                total += min(body.count(w), 10)
            return total

        manifest = sorted(manifest, key=score, reverse=True)
        manifest = [m for m in manifest if score(m) > 0]
    else:
        manifest = sorted(manifest,
                          key=lambda m: m.get("date", ""),
                          reverse=True)
    if not ids:
        manifest = manifest[:count]

    os.makedirs(out, exist_ok=True)
    for m in manifest:
        new_pdfs = []
        for pth in m.get("pdfs", []):
            src = local(pth)
            if os.path.exists(src):
                dst = os.path.join(out, os.path.basename(src))
                shutil.copy(src, dst)
                new_pdfs.append(dst)
        m["pdfs"] = new_pdfs
        src_txt = local(m.get("text_file"))
        if m.get("text_file") and os.path.exists(src_txt):
            dst = os.path.join(out, os.path.basename(src_txt))
            shutil.copy(src_txt, dst)
            m["text_file"] = dst
        print("OK", m.get("date"), m.get("title", "")[:80],
              "(from GitHub copy)")

    when = "unknown"
    last = os.path.join(rec_dir, "LAST_SYNC")
    if os.path.exists(last):
        with open(last) as fh:
            when = fh.read().strip()
    with open(os.path.join(out, "manifest.json"), "w",
              encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=2)
    shutil.rmtree(tmp, ignore_errors=True)
    print("Wrote", len(manifest), "records to", out,
          "- GitHub copy last synced", when)


def zenodo_reachable():
    if requests is None:
        return False
    try:
        r = requests.get(API, params={"size": 1},
                         headers=HEADERS, timeout=15)
        return r.status_code == 200
    except Exception:
        return False


def download(link, path, max_seconds=180):
    start = time.time()
    with requests.get(link, headers=HEADERS,
                      timeout=60, stream=True) as r:
        r.raise_for_status()
        with open(path, "wb") as fh:
            for chunk in r.iter_content(1 << 16):
                fh.write(chunk)
                if time.time() - start > max_seconds:
                    raise TimeoutError("download too slow")


def make_entry(rec):
    m = rec.get("metadata", {}) or {}
    rid = str(rec.get("id"))
    lic = m.get("license")
    if isinstance(lic, dict):
        lic = lic.get("id", "")
    links = rec.get("links") or {}
    return {
        "id": rid,
        "title": html.unescape(m.get("title", "")).strip(),
        "date": m.get("publication_date", ""),
        "type": (m.get("resource_type") or {}).get("title", ""),
        "authors": [c.get("name", "")
                    for c in (m.get("creators") or [])],
        "description": clean_html(m.get("description", "")),
        "keywords": m.get("keywords", []),
        "license": lic or "",
        "doi": rec.get("doi") or m.get("doi", ""),
        "url": links.get("html")
        or "https://zenodo.org/records/" + rid,
        "updated": rec.get("updated", ""),
        "pdfs": [],
        "pdf_urls": [],
        "text_file": "",
    }


def save_manifest(entries, out):
    rows = sorted(entries.values(),
                  key=lambda m: m.get("date", ""), reverse=True)
    tmp = os.path.join(out, "manifest.json.part")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(rows, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, os.path.join(out, "manifest.json"))


def load_manifest(out):
    path = os.path.join(out, "manifest.json")
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as fh:
        return {m["id"]: m for m in json.load(fh)}


def fetch_record(rec, a):
    entry = make_entry(rec)
    rid = entry["id"]
    texts = []
    for f in rec.get("files") or []:
        name = f.get("key") or f.get("filename") or ""
        link = file_link(f)
        if not name.lower().endswith(".pdf") or not link:
            continue
        size = f.get("size") or 0
        if size > a.max_mb * 1024 * 1024:
            print("  skipped large file", name)
            continue
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", name)
        path = os.path.join(a.out, rid + "_" + safe)
        try:
            download(link, path)
            texts.append(pdf_text(path))
            entry["pdf_urls"].append(link)
            if a.text_only:
                os.remove(path)
            else:
                entry["pdfs"].append(path)
        except Exception as e:
            print("  could not download", name, e)
    if texts:
        tf = os.path.join(a.out, rid + ".txt")
        with open(tf, "w", encoding="utf-8") as fh:
            fh.write("\n\n".join(texts))
        entry["text_file"] = tf
    return entry


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--community", default="elixir-fi")
    ap.add_argument("--query", default="")
    ap.add_argument("--count", type=int, default=5)
    ap.add_argument("--all", action="store_true",
                    help="every record in the community")
    ap.add_argument("--incremental", action="store_true",
                    help="keep records already in --out")
    ap.add_argument("--max-new", type=int, default=0,
                    help="stop after this many new records")
    ap.add_argument("--ids", nargs="*", default=[])
    ap.add_argument("--out", default="./zenodo_pubs")
    ap.add_argument("--mirror",
                    default=os.environ.get("ELIXIR_ZENODO_MIRROR", ""))
    ap.add_argument("--mirror-only", action="store_true")
    ap.add_argument("--max-mb", type=float, default=MAX_PDF_MB)
    ap.add_argument("--text-only", action="store_true")
    a = ap.parse_args()

    if a.mirror and (a.mirror_only or not zenodo_reachable()):
        if not a.mirror_only:
            print("zenodo.org cannot be reached; using", a.mirror)
        from_mirror(a.mirror, a.query, a.count, a.ids, a.out)
        return
    if requests is None:
        sys.exit("Install first: pip install requests pypdf")
    os.makedirs(a.out, exist_ok=True)

    count = 10 ** 6 if a.all else a.count
    if a.ids:
        records = [get_record(i) for i in a.ids]
    else:
        records = list_records(a.community, a.query, count)
    print("Zenodo lists", len(records), "records")

    entries = load_manifest(a.out) if a.incremental else {}
    new = kept = 0
    for rec in records:
        rid = str(rec.get("id"))
        old = entries.get(rid)
        same = old and old.get("updated") == rec.get("updated", "")
        if a.incremental and same and old.get("text_file"):
            kept += 1
            continue
        if a.max_new and new >= a.max_new:
            print("Reached --max-new; the rest come next run")
            break
        entry = fetch_record(rec, a)
        entries[rid] = entry
        new += 1
        print("OK", entry["date"], entry["title"][:80])
        save_manifest(entries, a.out)

    complete = not a.max_new or new < a.max_new
    if a.all and not a.query and not a.ids and complete:
        listed = {str(r.get("id")) for r in records}
        for rid in [r for r in entries if r not in listed]:
            print("removed from community:", rid)
            tf = os.path.join(a.out, rid + ".txt")
            if os.path.exists(tf):
                os.remove(tf)
            del entries[rid]
    save_manifest(entries, a.out)
    print("Wrote", len(entries), "records:", new, "new or updated,",
          kept, "unchanged")


if __name__ == "__main__":
    main()
