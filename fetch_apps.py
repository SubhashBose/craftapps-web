#!/usr/bin/env python3
"""Download the web builds of the ArtCraft "Craft" apps and build an index page.

Every app repo under https://github.com/storytold publishes a self-contained
web bundle as a release asset named ``<repo>-web-<version>.zip``. This script
finds the newest such asset for each app, extracts it to ``<out>/<app>/`` and
writes ``<out>/index.html`` linking to all of them.

Usage:
    python3 fetch_apps.py                 # download/update everything into ./site
    python3 fetch_apps.py photocraft pdfcraft   # only these apps
    python3 fetch_apps.py --pre           # allow release candidates
    python3 fetch_apps.py --index-only    # just regenerate index.html
    python3 fetch_apps.py --serve         # serve ./site on http://localhost:8000
    python3 fetch_apps.py --no-compress   # keep large files uncompressed (see below)

By default large files that the page fetches itself (mainly the .wasm) are
stored gzipped, and a small script added to each app's index.html decompresses
them in the browser. This keeps the site under GitHub Pages' 1 GB limit, since
Pages won't serve pre-compressed files transparently. Use --no-compress for
hosts without a size limit.

Set GITHUB_TOKEN (or be logged in with `gh`) to use the GitHub API without the
60 requests/hour anonymous limit. Without the API the script falls back to the
public release feeds and direct download URLs, which are not rate limited.

Only the Python standard library is used.
"""

from __future__ import annotations

import argparse
import gzip
import concurrent.futures as cf
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

ORG = "storytold"
# Apps hosted outside the storytold org: {repo: owner}.
# Example: {"solidcraft": "tangency-labs"}
OTHER_OWNERS: dict[str, str] = {}
UA = "craft-web-collector"
MANIFEST = ".craft-web.json"

# Known apps, used when the API can't be reached and to fill in metadata.
# Repos not listed here are still picked up by API discovery.
KNOWN_APPS = {
    "photocraft": ("PhotoCraft", "Photo editor", "https://getartcraft.com/apps/photocraft"),
    "lightcraft": ("LightCraft", "Non-destructive photo editor", "https://getartcraft.com/apps/lightcraft"),
    "vectorcraft": ("VectorCraft", "Vector art tool", "https://getartcraft.com/apps/vectorcraft"),
    "designcraft": ("DesignCraft", "Page and layout design editor", "https://getartcraft.com/apps/designcraft"),
    "figcraft": ("FigCraft", "Interface design and prototyping", "https://getartcraft.com/apps/figcraft"),
    "texturecraft": ("TextureCraft", "3D texture painting", "https://getartcraft.com/apps/texturecraft"),
    "materialcraft": ("MaterialCraft", "Node-based material designer", "https://getartcraft.com/apps/materialcraft"),
    "anicraft": ("AniCraft", "2D animation editor"),
    "filmcraft": ("FilmCraft", "Nonlinear video editor", "https://getartcraft.com/apps/filmcraft"),
    "effectcraft": ("EffectCraft", "Motion graphics and compositing", "https://getartcraft.com/apps/effectcraft"),
    "soundcraft": ("SoundCraft", "Digital audio workstation", "https://getartcraft.com/apps/soundcraft"),
    "cadcraft": ("CADCraft", "Computer-aided design and drafting"),
    "pdfcraft": ("PdfCraft", "PDF reader and editor", "https://getartcraft.com/apps/pdfcraft"),
    "wordcraft": ("WordCraft", "Word processor", "https://getartcraft.com/apps/wordcraft"),
    "gridcraft": ("GridCraft", "Spreadsheet"),
    "deckcraft": ("DeckCraft", "Presentations and slide shows", "https://getartcraft.com/apps/slidecraft"),
}

CATEGORIES = [
    ("Documents & office", ["pdfcraft", "wordcraft", "gridcraft", "deckcraft"]),
    ("Image & design", ["photocraft", "lightcraft", "vectorcraft", "designcraft", "figcraft"]),
    ("3D", ["texturecraft", "materialcraft", "cadcraft"]),
    ("Motion, video & audio", ["anicraft", "filmcraft", "effectcraft", "soundcraft"]),
]


# --------------------------------------------------------------------------- HTTP

def _token() -> str | None:
    tok = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if tok:
        return tok
    if shutil.which("gh"):
        try:
            out = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=10)
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    return None


TOKEN = _token()


class RateLimited(Exception):
    pass


def http_get(url: str, *, api: bool = False, timeout: int = 60) -> bytes:
    headers = {"User-Agent": UA}
    if api:
        headers["Accept"] = "application/vnd.github+json"
        if TOKEN:
            headers["Authorization"] = f"Bearer {TOKEN}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        if api and e.code in (403, 429) and e.headers.get("x-ratelimit-remaining") == "0":
            raise RateLimited(url) from e
        raise


def api_json(path: str):
    return json.loads(http_get(f"https://api.github.com{path}", api=True))


def url_exists(url: str) -> bool:
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status == 200
    except urllib.error.HTTPError:
        return False


# ---------------------------------------------------------------- release lookup

def owner(repo: str) -> str:
    return OTHER_OWNERS.get(repo, ORG)


def is_prerelease_tag(tag: str) -> bool:
    return "-" in tag.lstrip("v")


def find_release_api(repo: str, allow_pre: bool) -> dict | None:
    releases = api_json(f"/repos/{owner(repo)}/{repo}/releases?per_page=30")
    for rel in releases:
        if rel.get("draft") or (rel.get("prerelease") and not allow_pre):
            continue
        for a in rel.get("assets", []):
            if re.fullmatch(rf"{re.escape(repo)}-web-.+\.zip", a["name"]):
                return {
                    "tag": rel["tag_name"],
                    "version": rel["tag_name"].lstrip("v"),
                    "prerelease": bool(rel.get("prerelease")),
                    "published": rel.get("published_at"),
                    "url": a["browser_download_url"],
                    "size": a.get("size"),
                }
    return None


def find_release_feed(repo: str, allow_pre: bool) -> dict | None:
    """Fallback without the API: read releases.atom and probe the asset URL."""
    feed = http_get(f"https://github.com/{owner(repo)}/{repo}/releases.atom")
    ns = {"a": "http://www.w3.org/2005/Atom"}
    for entry in ET.fromstring(feed).findall("a:entry", ns):
        link = entry.find("a:link", ns)
        if link is None:
            continue
        tag = link.get("href", "").rsplit("/", 1)[-1]
        if not tag or (is_prerelease_tag(tag) and not allow_pre):
            continue
        version = tag.lstrip("v")
        url = f"https://github.com/{owner(repo)}/{repo}/releases/download/{tag}/{repo}-web-{version}.zip"
        if url_exists(url):
            updated = entry.find("a:updated", ns)
            return {
                "tag": tag,
                "version": version,
                "prerelease": is_prerelease_tag(tag),
                "published": updated.text if updated is not None else None,
                "url": url,
                "size": None,
            }
    return None


class Finder:
    """Uses the API while it works, then switches to the feed fallback for good."""

    def __init__(self) -> None:
        self.use_api = True

    def find(self, repo: str, allow_pre: bool) -> dict | None:
        if self.use_api:
            try:
                return find_release_api(repo, allow_pre)
            except RateLimited:
                print("  GitHub API rate limit reached; using release feeds instead "
                      "(set GITHUB_TOKEN to avoid this).", file=sys.stderr)
                self.use_api = False
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return None
                raise
        return find_release_feed(repo, allow_pre)


def known_meta(repo: str) -> dict:
    name, tagline, *home = KNOWN_APPS.get(repo, (repo.capitalize(), ""))
    return {"name": name, "tagline": tagline, "description": "", "homepage": home[0] if home else ""}


def discover_apps(finder: Finder) -> dict[str, dict]:
    """Return {repo: meta} for every app repo. Falls back to KNOWN_APPS."""
    apps = {r: known_meta(r) for r in KNOWN_APPS}
    try:
        page, repos = 1, []
        while True:
            batch = api_json(f"/orgs/{ORG}/repos?per_page=100&page={page}")
            repos += batch
            if len(batch) < 100:
                break
            page += 1
    except (RateLimited, urllib.error.URLError) as e:
        if isinstance(e, RateLimited):
            finder.use_api = False
        print("  Could not list org repos via API; using the built-in app list.", file=sys.stderr)
        return apps
    for r in repos:
        name = r["name"]
        if r.get("archived") or not re.fullmatch(r"[a-z]+craft", name):
            continue
        meta = apps.setdefault(name, {"name": name.capitalize(), "tagline": "", "homepage": ""})
        desc = (r.get("description") or "").strip()
        meta["description"] = desc
        if not meta["tagline"] and ":" in desc:
            meta["tagline"] = desc.split(":", 1)[1].strip().split(";")[0].rstrip(".")
        if desc and ":" in desc:
            meta["name"] = desc.split(":", 1)[0].strip() or meta["name"]
        meta["homepage"] = r.get("homepage") or meta.get("homepage", "")
    return apps


# ------------------------------------------------------------------ download

def download(url: str, dest: Path, label: str) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=120) as r, open(dest, "wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        done, last = 0, 0.0
        while chunk := r.read(1 << 20):
            f.write(chunk)
            done += len(chunk)
            if total and time.monotonic() - last > 5:
                last = time.monotonic()
                print(f"  {label}: {done * 100 // total}% of {total / 1e6:.0f} MB", flush=True)


def safe_extract(zip_path: Path, dest: Path) -> None:
    """Extract, stripping a single top-level folder, refusing paths outside dest."""
    dest = dest.resolve()
    with zipfile.ZipFile(zip_path) as zf:
        names = [n for n in zf.namelist() if n and not n.endswith("/")]
        tops = {n.split("/", 1)[0] for n in zf.namelist()}
        strip = len(tops) == 1 and all("/" in n for n in names)
        for info in zf.infolist():
            name = info.filename.split("/", 1)[1] if strip else info.filename
            if not name or name.endswith("/"):
                continue
            target = (dest / name).resolve()
            if dest not in target.parents:
                raise ValueError(f"unsafe path in archive: {info.filename}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)


IMPORT_RE = re.compile(r"""(?:\bfrom|\bimport)\s*\(?\s*["'](\.{1,2}/[^"'?#]+)["']""")


def fix_bundle(root: Path) -> list[str]:
    """Work around packaging quirks in a freshly extracted bundle. Returns notes."""
    notes = []

    # 1. Precompressed copies (x.gz / x.br next to x): static hosts like GitHub Pages
    #    never serve them, so they only cost space.
    freed = 0
    for f in list(root.rglob("*")):
        if f.suffix in (".gz", ".br") and f.is_file() and f.with_suffix("").is_file():
            freed += f.stat().st_size
            f.unlink()
    if freed:
        notes.append(f"removed precompressed copies ({freed / 1e6:.0f} MB)")

    # 2. JS modules importing relative paths that don't exist (e.g. photocraft's
    #    app/photocraft-web.js importing ./snippets/... that ships at the root).
    #    Copy the file from the bundle root when it exists there.
    for js in root.rglob("*.js"):
        try:
            text = js.read_text(errors="replace")
        except OSError:
            continue
        for spec in set(IMPORT_RE.findall(text)):
            target = (js.parent / spec).resolve()
            if target.exists() or root.resolve() not in target.parents:
                continue
            source = (root / spec.lstrip("./")).resolve()
            if source.is_file() and root.resolve() in source.parents:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
                notes.append(f"copied missing {target.relative_to(root.resolve())}")
    return notes


# Files the page may load with fetch(): candidates for gzip storage.
COMPRESSIBLE = {".wasm", ".otf", ".ttf", ".onnx", ".bin", ".data", ".dat"}
COMPRESS_MIN_SIZE = 1_000_000
COMPRESS_MIN_SAVING = 0.10  # skip files that are already compressed

# Runs before the app's own scripts. Requests for the listed files fetch "<file>.gz"
# instead and decompress it with the browser's DecompressionStream.
GZIP_SHIM = """<script>/* fetch_apps.py: serves gzipped files, see --no-compress */
(() => {
  const files = new Set(%s.map((p) => new URL(p, document.baseURI).pathname));
  const types = { wasm: "application/wasm", otf: "font/otf", ttf: "font/ttf" };
  const realFetch = window.fetch.bind(window);
  window.fetch = function (input, init) {
    let url;
    try { url = new URL(input instanceof Request ? input.url : String(input), document.baseURI); } catch (e) {}
    if (!url || url.origin !== location.origin || !files.has(url.pathname)) return realFetch(input, init);
    const ext = url.pathname.split(".").pop();
    url.pathname += ".gz";
    const opts = Object.assign({}, init);
    delete opts.integrity;
    return realFetch(url, opts).then((r) => {
      if (!r.ok) return r;
      if (typeof DecompressionStream === "undefined") throw new Error("This browser can't decompress " + url.pathname + "; please update it.");
      return new Response(r.body.pipeThrough(new DecompressionStream("gzip")), {
        status: 200, statusText: "OK", headers: { "Content-Type": types[ext] || "application/octet-stream" },
      });
    });
  };
})();
</script>
"""


def compress_bundle(root: Path) -> tuple[list[str], list[str]]:
    """Gzip large files that index.html's inline scripts fetch. Returns (files, notes).

    Only files named in the page's own scripts are touched: those are fetched on the main
    thread, where the shim runs. Files loaded by workers, CSS or the browser itself are
    left alone, so an app whose loader doesn't match is simply not compressed.
    """
    index = root / "index.html"
    page = index.read_text(errors="replace")
    scripts = "\n".join(re.findall(r"<script\b(?![^>]*\bsrc=)[^>]*>(.*?)</script>", page, re.S | re.I))

    files, saved = [], 0
    for f in sorted(root.rglob("*")):
        if not f.is_file() or f.suffix.lower() not in COMPRESSIBLE or f.stat().st_size < COMPRESS_MIN_SIZE:
            continue
        rel = f.relative_to(root).as_posix()
        if not re.search(r"""["'](?:\./)?%s["'?#]""" % re.escape(rel), scripts):
            continue
        gz = f.with_name(f.name + ".gz")
        with open(f, "rb") as src, gzip.GzipFile(gz, "wb", compresslevel=9, mtime=0) as dst:
            shutil.copyfileobj(src, dst, 1 << 20)
        before, after = f.stat().st_size, gz.stat().st_size
        if after > before * (1 - COMPRESS_MIN_SAVING):
            gz.unlink()
            continue
        f.unlink()
        files.append(rel)
        saved += before - after
    if not files:
        return [], []

    targets = {(root / r).resolve() for r in files}

    def is_target(href: str) -> bool:
        href = href.split("?")[0].split("#")[0]
        return bool(href) and not re.match(r"[a-z]+:|//", href, re.I) and (root / href).resolve() in targets

    # Preload hints for the original files would 404 (and fail their integrity hashes).
    def drop_preload(m: re.Match) -> str:
        href = re.search(r"""\bhref=["']([^"']+)["']""", m.group(0))
        return "" if href and is_target(href.group(1)) else m.group(0)

    page = re.sub(r"<link\b[^>]*>", drop_preload, page, flags=re.I)
    shim = GZIP_SHIM % json.dumps(["./" + r for r in files])
    head = re.search(r"<head\b[^>]*>", page, re.I)
    page = page[: head.end()] + "\n" + shim + page[head.end():] if head else shim + page
    index.write_text(page)

    # Service workers that precache the files by name: point them at the .gz.
    for js in root.rglob("*.js"):
        text = js.read_text(errors="replace")
        if "caches" not in text:
            continue
        new = text
        for r in files:
            for q in ('"', "'"):
                new = new.replace(f"{q}./{r}{q}", f"{q}./{r}.gz{q}").replace(f"{q}{r}{q}", f"{q}{r}.gz{q}")
        if new != text:
            js.write_text(new)

    return files, [f"gzipped {len(files)} file(s) (-{saved / 1e6:.0f} MB)"]


def read_manifest(app_dir: Path) -> dict | None:
    try:
        return json.loads((app_dir / MANIFEST).read_text())
    except (OSError, ValueError):
        return None


def install(repo: str, meta: dict, rel: dict, out: Path, force: bool, compress: bool) -> str:
    app_dir = out / repo
    current = read_manifest(app_dir)
    if (not force and current and current.get("version") == rel["version"]
            and current.get("compress", False) == compress and (app_dir / "index.html").exists()):
        return f"{repo}: already at {rel['version']}"

    with tempfile.TemporaryDirectory(dir=out, prefix=f".{repo}-") as tmp:
        tmp = Path(tmp)
        zpath = tmp / "web.zip"
        download(rel["url"], zpath, repo)
        stage = tmp / "app"
        stage.mkdir()
        safe_extract(zpath, stage)
        if not (stage / "index.html").exists():
            raise RuntimeError("archive has no index.html")
        notes = fix_bundle(stage)
        gzipped = []
        if compress:
            gzipped, more = compress_bundle(stage)
            notes += more
        title = re.search(r"<title>(.*?)</title>", (stage / "index.html").read_text(errors="replace"), re.S)
        manifest = {
            "repo": repo,
            "owner": owner(repo),
            "name": (title.group(1).strip() if title else "") or meta["name"],
            "tagline": meta.get("tagline", ""),
            "description": meta.get("description", ""),
            "homepage": meta.get("homepage", ""),
            "version": rel["version"],
            "tag": rel["tag"],
            "prerelease": rel["prerelease"],
            "published": rel["published"],
            "source": rel["url"],
            "fetched": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "compress": compress,
            "gzipped": gzipped,
        }
        (stage / MANIFEST).write_text(json.dumps(manifest, indent=2))
        # Swap in the new version with minimal downtime.
        old = tmp / "old"
        if app_dir.exists():
            app_dir.rename(old)
        stage.rename(app_dir)
    before = f" (was {current['version']})" if current else ""
    fixed = f"; {', '.join(notes)}" if notes else ""
    return f"{repo}: installed {rel['version']}{before}{fixed}"


# --------------------------------------------------------------------- index

def build_index(out: Path) -> int:
    apps = {}
    for d in sorted(out.iterdir()):
        m = read_manifest(d) if d.is_dir() and not d.name.startswith(".") else None
        if m and (d / "index.html").exists():
            apps[d.name] = m
    (out / "apps.json").write_text(json.dumps(list(apps.values()), indent=2))

    groups, placed = [], set()
    for title, repos in CATEGORIES:
        items = [apps[r] for r in repos if r in apps]
        placed.update(r for r in repos if r in apps)
        if items:
            groups.append((title, items))
    rest = [m for r, m in apps.items() if r not in placed]
    if rest:
        groups.append(("More", rest))

    def card(m: dict) -> str:
        e = html.escape
        repo = m["repo"]
        hue = sum(map(ord, repo)) * 47 % 360
        tagline = m.get("tagline") or known_meta(repo)["tagline"]
        pre = '<span class="pre">pre-release</span>' if m.get("prerelease") else ""
        search = e(f"{m['name']} {repo} {tagline} {m.get('description', '')}".lower())
        return f"""
      <article class="card" data-search="{search}" style="--hue:{hue}">
        <a class="launch" href="{e(repo)}/" aria-label="Open {e(m['name'])}">
          <span class="mark">{e(m['name'][:1])}</span>
          <span class="txt"><span class="name">{e(m['name'])}</span>
          <span class="tag">{e(tagline)}</span></span>
        </a>
        <footer>
          <span class="ver">v{e(m['version'])}</span>{pre}
          <span class="links"><a href="https://github.com/{e(m.get('owner') or owner(repo))}/{e(repo)}" target="_blank" rel="noopener">GitHub</a></span>
        </footer>
      </article>"""

    sections = "\n".join(
        f'    <section><h2>{html.escape(t)}</h2>\n    <div class="grid">{"".join(card(m) for m in items)}\n    </div></section>'
        for t, items in groups
    )
    updated = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
    page = INDEX_TEMPLATE.replace("{{SECTIONS}}", sections or '<p class="empty">No apps downloaded yet.</p>')
    page = page.replace("{{COUNT}}", str(len(apps))).replace("{{UPDATED}}", updated)
    (out / "index.html").write_text(page)
    return len(apps)


INDEX_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Craft Apps</title>
<style>
  :root {
    --bg: #f4f4f6; --surface: #ffffff; --text: #18181b; --muted: #6b6b75;
    --line: #e2e2e7; --accent: #4f46e5;
  }
  @media (prefers-color-scheme: dark) {
    :root { --bg: #131316; --surface: #1c1c21; --text: #ececf1; --muted: #9a9aa6;
            --line: #2b2b32; --accent: #8b85ff; }
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--text);
         font: 15px/1.45 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
  .wrap { max-width: 1120px; margin: 0 auto; padding: 40px 16px 64px; }
  header.top { display: flex; flex-wrap: wrap; gap: 16px; align-items: end; justify-content: space-between; margin-bottom: 28px; }
  h1 { margin: 0; font-size: 28px; letter-spacing: -0.02em; }
  .sub { margin: 4px 0 0; color: var(--muted); }
  input[type=search] { width: min(320px, 100%); padding: 9px 12px; border-radius: 8px;
         border: 1px solid var(--line); background: var(--surface); color: var(--text); font: inherit; }
  input[type=search]:focus { outline: 2px solid var(--accent); outline-offset: 1px; }
  h2 { font-size: 13px; text-transform: uppercase; letter-spacing: .08em; color: var(--muted);
       margin: 32px 0 12px; font-weight: 600; }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); gap: 12px; }
  .card { background: var(--surface); border: 1px solid var(--line); border-radius: 12px;
          display: flex; flex-direction: column; transition: border-color .15s, transform .15s; }
  .card:hover { border-color: hsl(var(--hue) 60% 55%); transform: translateY(-1px); }
  .launch { display: flex; gap: 12px; align-items: center; padding: 16px; color: inherit; text-decoration: none; flex: 1; }
  .launch:focus-visible { outline: 2px solid var(--accent); outline-offset: -2px; border-radius: 12px; }
  .mark { flex: none; width: 44px; height: 44px; border-radius: 10px; display: grid; place-items: center;
          font-weight: 700; font-size: 20px; color: #fff;
          background: linear-gradient(135deg, hsl(var(--hue) 70% 55%), hsl(calc(var(--hue) + 40) 70% 42%)); }
  .txt { display: flex; flex-direction: column; min-width: 0; }
  .name { font-weight: 600; font-size: 16px; }
  .tag { color: var(--muted); font-size: 13.5px; }
  .card footer { display: flex; align-items: center; gap: 8px; padding: 9px 16px;
                 border-top: 1px solid var(--line); font-size: 12.5px; color: var(--muted); }
  .ver { font-variant-numeric: tabular-nums; }
  .pre { background: hsl(40 90% 50% / .18); color: hsl(35 80% 40%); padding: 1px 6px; border-radius: 4px; }
  @media (prefers-color-scheme: dark) { .pre { color: hsl(40 90% 65%); } }
  .links { margin-left: auto; }
  .links a { color: var(--muted); }
  .links a:hover { color: var(--accent); }
  .empty, .none { color: var(--muted); }
  .hidden { display: none !important; }
  .foot { margin-top: 48px; color: var(--muted); font-size: 12.5px; }
</style>
</head>
<body>
<div class="wrap">
  <header class="top">
    <div>
      <h1>Craft Apps</h1>
      <p class="sub">Open-source <a href="https://github.com/storytold" style="color:inherit">ArtCraft</a> apps, running in your browser. These apps are checked daily from source and updated to latest release</p>
    </div>
    <input type="search" id="q" placeholder="Filter apps…" aria-label="Filter apps">
  </header>
  <main>
{{SECTIONS}}
    <p class="none hidden" id="none">No apps match.</p>
  </main>
  <p class="foot">Updated {{UPDATED}}</p>
</div>
<script>
  const q = document.getElementById('q');
  q.addEventListener('input', () => {
    const v = q.value.trim().toLowerCase();
    let any = false;
    document.querySelectorAll('section').forEach(s => {
      let shown = 0;
      s.querySelectorAll('.card').forEach(c => {
        const hit = !v || c.dataset.search.includes(v);
        c.classList.toggle('hidden', !hit); if (hit) shown++;
      });
      s.classList.toggle('hidden', !shown); if (shown) any = true;
    });
    document.getElementById('none').classList.toggle('hidden', any);
  });
  addEventListener('keydown', e => { if (e.key === '/' && document.activeElement !== q) { e.preventDefault(); q.focus(); } });
</script>
</body>
</html>
"""


# --------------------------------------------------------------------- serve

def serve(out: Path, port: int) -> None:
    import functools
    import http.server

    class Handler(http.server.SimpleHTTPRequestHandler):
        extensions_map = {**http.server.SimpleHTTPRequestHandler.extensions_map,
                          ".wasm": "application/wasm", ".js": "text/javascript",
                          ".onnx": "application/octet-stream"}

        def end_headers(self):
            self.send_header("Cross-Origin-Opener-Policy", "same-origin")
            self.send_header("X-Content-Type-Options", "nosniff")
            super().end_headers()

    handler = functools.partial(Handler, directory=str(out))
    with http.server.ThreadingHTTPServer(("127.0.0.1", port), handler) as httpd:
        print(f"Serving {out} at http://localhost:{port}/  (Ctrl+C to stop)")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass


# ---------------------------------------------------------------------- check

def check_against(source: str, found: dict[str, dict]) -> int:
    """Print changed=true|false: do the latest releases differ from a published apps.json?"""
    try:
        raw = http_get(source) if re.match(r"https?://", source) else Path(source).read_bytes()
        deployed = {m["repo"]: m["version"] for m in json.loads(raw)}
    except Exception as e:  # noqa: BLE001 - nothing usable published yet
        print(f"Could not read {source} ({e}); treating as changed.")
        print("changed=true")
        return 0
    latest = {r: rel["version"] for r, rel in found.items()}
    diffs = [f"  {r}: {deployed.get(r, '-')} -> {v}" for r, v in sorted(latest.items()) if deployed.get(r) != v]
    print("Updates:\n" + "\n".join(diffs) if diffs else "Everything is up to date.")
    print(f"changed={'true' if diffs else 'false'}")
    return 0


# ---------------------------------------------------------------------- main

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("apps", nargs="*", help="only these repos (default: all apps)")
    ap.add_argument("-o", "--out", default="site", help="output directory (default: site)")
    ap.add_argument("--pre", action="store_true", help="allow pre-releases (release candidates)")
    ap.add_argument("--force", action="store_true", help="re-download even if up to date")
    ap.add_argument("-j", "--jobs", type=int, default=4, help="parallel downloads (default: 4)")
    ap.add_argument("--compress", action=argparse.BooleanOptionalAction, default=True,
                    help="store large fetched files gzipped and decompress them in the browser "
                         "(default: on; --no-compress for hosts without GitHub Pages' 1 GB limit)")
    ap.add_argument("--index-only", action="store_true", help="only regenerate index.html")
    ap.add_argument("--check-against", metavar="URL_OR_FILE",
                    help="don't download; compare latest releases with a published apps.json "
                         "and print 'changed=true' or 'changed=false' as the last line")
    ap.add_argument("--serve", action="store_true", help="serve the output directory locally")
    ap.add_argument("--port", type=int, default=8000)
    args = ap.parse_args()
    sys.stdout.reconfigure(line_buffering=True)

    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)

    if args.serve:
        serve(out, args.port)
        return 0

    failures = 0
    if not args.index_only:
        print(f"GitHub API: {'token' if TOKEN else 'anonymous (60 req/h)'}")
        finder = Finder()
        if args.apps:
            apps = {r: known_meta(r) for r in args.apps}
        else:
            apps = discover_apps(finder)
        print(f"Looking up releases for {len(apps)} repos...")

        found = {}
        for repo in sorted(apps):
            try:
                rel = finder.find(repo, args.pre)
            except Exception as e:  # noqa: BLE001 - report and continue
                print(f"  {repo}: lookup failed: {e}", file=sys.stderr)
                failures += 1
                continue
            if rel:
                found[repo] = rel
                print(f"  {repo}: {rel['tag']}")
            else:
                print(f"  {repo}: no web build found{'' if args.pre else ' (try --pre)'}")

        if args.check_against:
            return check_against(args.check_against, found)

        with cf.ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
            futs = {pool.submit(install, r, apps[r], rel, out, args.force, args.compress): r for r, rel in found.items()}
            for fut in cf.as_completed(futs):
                try:
                    print(fut.result())
                except Exception as e:  # noqa: BLE001
                    print(f"{futs[fut]}: FAILED: {e}", file=sys.stderr)
                    failures += 1

    n = build_index(out)
    print(f"Wrote {out / 'index.html'} with {n} apps.")
    if not args.index_only:
        print(f"Open it with:  python3 {Path(sys.argv[0]).name} --serve -o {args.out}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
