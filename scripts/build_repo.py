#!/usr/bin/env python3
"""Build a flat APT repository (Sileo / Zebra / Cydia) from GitHub Releases."""

import argparse
import bz2
import email.utils
import gzip
import hashlib
import html
import io
import json
import lzma
import os
import re
import shutil
import subprocess
import tarfile
import urllib.request
from datetime import datetime, timezone

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(REPO_ROOT, "repos.json")


def site_base_url(site_cfg):
    if "url" in site_cfg and site_cfg["url"]:
        return site_cfg["url"].rstrip("/")
    return "https://" + site_cfg["host"].strip().strip("/")


def github_headers():
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "teebee1337-apt-repo-builder",
    }
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def http_get_json(url):
    req = urllib.request.Request(url, headers=github_headers())
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def download_file(url, dest_path):
    headers = {"User-Agent": "teebee1337-apt-repo-builder"}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token and "api.github.com" in url:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as resp, open(dest_path, "wb") as out:
        shutil.copyfileobj(resp, out)


def extract_control_pure_python(deb_path):
    """Fallback .deb control extractor using pure Python (ar + tarfile)."""
    with open(deb_path, "rb") as f:
        magic = f.read(8)
        if magic != b"!<arch>\n":
            raise ValueError(f"Not a valid ar/deb archive: {deb_path}")
        while True:
            hdr = f.read(60)
            if not hdr or len(hdr) < 60:
                break
            name = hdr[:16].decode("ascii", "ignore").strip().rstrip("/")
            size = int(hdr[48:58].decode("ascii").strip())
            data = f.read(size)
            if size % 2 == 1:
                f.read(1)
            if name.startswith("control.tar"):
                with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tf:
                    for member in tf.getmembers():
                        base = os.path.basename(member.name)
                        if base == "control" and member.isfile():
                            return tf.extractfile(member).read().decode("utf-8")
    raise ValueError(f"control file not found inside {deb_path}")


def extract_control_text(deb_path):
    dpkg_deb = shutil.which("dpkg-deb")
    if dpkg_deb:
        res = subprocess.run([dpkg_deb, "-f", deb_path], capture_output=True, text=True, check=True)
        return res.stdout
    return extract_control_pure_python(deb_path)


def parse_control_fields(control_text):
    """Parse RFC822-style Debian control text preserving field order."""
    fields = []
    current_key = None
    current_val = []
    for raw_line in control_text.replace("\r\n", "\n").split("\n"):
        if not raw_line.strip():
            continue
        if raw_line[0] in (" ", "\t") and current_key is not None:
            current_val.append(raw_line)
        elif ":" in raw_line:
            if current_key is not None:
                fields.append((current_key, "\n".join(current_val)))
            key, val = raw_line.split(":", 1)
            current_key = key.strip()
            current_val = [val.strip()]
    if current_key is not None:
        fields.append((current_key, "\n".join(current_val)))
    return fields


def set_field(fields, key, value):
    lower = key.lower()
    for idx, (k, _) in enumerate(fields):
        if k.lower() == lower:
            fields[idx] = (key, value)
            return
    fields.append((key, value))


def get_field(fields, key, default=""):
    lower = key.lower()
    for k, v in fields:
        if k.lower() == lower:
            return v
    return default


def file_hashes(path):
    h_md5 = hashlib.md5()
    h_sha1 = hashlib.sha1()
    h_sha256 = hashlib.sha256()
    h_sha512 = hashlib.sha512()
    size = 0
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            size += len(chunk)
            h_md5.update(chunk)
            h_sha1.update(chunk)
            h_sha256.update(chunk)
            h_sha512.update(chunk)
    return {
        "size": size,
        "md5": h_md5.hexdigest(),
        "sha1": h_sha1.hexdigest(),
        "sha256": h_sha256.hexdigest(),
        "sha512": h_sha512.hexdigest(),
    }


def arch_label(arch):
    if arch == "iphoneos-arm64":
        return "Rootless (iphoneos-arm64)"
    if arch == "iphoneos-arm":
        return "Rootful (iphoneos-arm)"
    return arch


def clean_release_notes(body, fallback):
    text = (body or "").replace("\r\n", "\n").strip()
    if not text:
        return fallback
    if len(text) > 3500:
        text = text[:3497].rstrip() + "..."
    return text


def build_sileo_depiction(site_cfg, pkg_id, meta, live_info):
    site_url = site_base_url(site_cfg)
    version = live_info["version"]
    archs = sorted(live_info["archs"])
    arch_str = ", ".join(arch_label(a) for a in archs)
    repo_url = f"https://github.com/{meta['repo']}"
    releases_url = f"{repo_url}/releases"
    support_url = site_cfg.get("support_url", "")

    details_views = [
        {
            "class": "DepictionSubheaderView",
            "title": meta["tagline"],
            "useBoldText": True,
            "useBottomMargin": False,
        },
        {
            "class": "DepictionMarkdownView",
            "markdown": meta["summary"],
            "useSpacing": True,
        },
    ]

    if meta.get("highlights"):
        bullet_md = "\n".join(f"- {item}" for item in meta["highlights"])
        details_views.extend([
            {"class": "DepictionSeparatorView"},
            {"class": "DepictionHeaderView", "title": "Highlights"},
            {
                "class": "DepictionMarkdownView",
                "markdown": bullet_md,
                "useSpacing": True,
            },
        ])

    if meta.get("screenshots"):
        shots = []
        for s in meta["screenshots"]:
            shots.append({
                "accessibilityText": s.get("caption", meta["name"]),
                "url": f"{site_url}/{s['path'].lstrip('/')}",
                "fullSizeURL": f"{site_url}/{s['path'].lstrip('/')}",
            })
        details_views.extend([
            {"class": "DepictionSeparatorView"},
            {"class": "DepictionHeaderView", "title": "Screenshots"},
            {
                "class": "DepictionScreenshotsView",
                "itemCornerRadius": 10,
                "itemSize": "{180, 320}",
                "screenshots": shots,
            },
        ])

    details_views.extend([
        {"class": "DepictionSeparatorView"},
        {"class": "DepictionHeaderView", "title": "Information"},
        {"class": "DepictionTableTextView", "title": "Version", "text": version},
        {"class": "DepictionTableTextView", "title": "Architectures", "text": arch_str},
        {"class": "DepictionTableTextView", "title": "Compatibility", "text": meta["compatibility"]},
        {"class": "DepictionTableTextView", "title": "Author", "text": live_info["author"]},
        {"class": "DepictionTableTextView", "title": "License", "text": meta["license"]},
        {"class": "DepictionSeparatorView"},
        {
            "class": "DepictionTableButtonView",
            "title": "Source Code (GitHub)",
            "action": repo_url,
        },
        {
            "class": "DepictionTableButtonView",
            "title": "All Releases",
            "action": releases_url,
        },
    ])
    if support_url:
        details_views.append({
            "class": "DepictionTableButtonView",
            "title": "Buy Me a Coffee",
            "action": support_url,
        })

    release_tag = live_info.get("release_tag") or version
    release_date = live_info.get("release_date") or ""
    release_notes = clean_release_notes(
        live_info.get("release_body"),
        f"Latest packaged release ({version}). See GitHub Releases for full notes.",
    )
    changelog_views = [
        {
            "class": "DepictionSubheaderView",
            "title": f"{release_tag}" + (f" ({release_date})" if release_date else ""),
            "useBoldText": True,
            "useBottomMargin": False,
        },
        {
            "class": "DepictionMarkdownView",
            "markdown": release_notes,
            "useSpacing": True,
        },
        {"class": "DepictionSeparatorView"},
        {
            "class": "DepictionTableButtonView",
            "title": "View Full Changelog on GitHub",
            "action": releases_url,
        },
    ]

    return {
        "minVersion": "0.1",
        "class": "DepictionTabView",
        "tintColor": meta["tint"],
        "headerImage": f"{site_url}/{meta['banner'].lstrip('/')}",
        "tabs": [
            {
                "class": "DepictionStackView",
                "tabname": "Details",
                "views": details_views,
            },
            {
                "class": "DepictionStackView",
                "tabname": "Changelog",
                "views": changelog_views,
            },
        ],
    }


def _inline_md(text):
    escaped = html.escape(text)
    escaped = re.sub(r"`([^`]+)`", r"<code>\1</code>", escaped)
    escaped = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", escaped)
    escaped = re.sub(
        r"\[([^\]]+)\]\((https?://[^)\s]+)\)",
        r'<a href="\2" target="_blank" rel="noopener">\1</a>',
        escaped,
    )
    return escaped


def render_markdown_basic(md_text):
    lines = (md_text or "").replace("\r\n", "\n").split("\n")
    out = []
    in_list = False
    for line in lines:
        stripped = line.strip()
        if not stripped:
            if in_list:
                out.append("</ul>")
                in_list = False
            continue
        if stripped.startswith(("- ", "* ")):
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{_inline_md(stripped[2:])}</li>")
        elif stripped.startswith("### "):
            if in_list:
                out.append("</ul>")
                in_list = False
            out.append(f"<h4>{_inline_md(stripped[4:])}</h4>")
        elif stripped.startswith("## "):
            if in_list:
                out.append("</ul>")
                in_list = False
            out.append(f"<h3>{_inline_md(stripped[3:])}</h3>")
        else:
            if in_list:
                out.append("</ul>")
                in_list = False
            out.append(f"<p>{_inline_md(stripped)}</p>")
    if in_list:
        out.append("</ul>")
    return "\n".join(out)


def build_web_depiction_html(site_cfg, pkg_id, meta, live_info):
    site_url = site_base_url(site_cfg)
    version = html.escape(live_info["version"])
    archs = sorted(live_info["archs"])
    arch_str = ", ".join(arch_label(a) for a in archs)
    arch_badges = "".join(
        f'<span class="pill arch" title="{html.escape(arch_label(a))}">{html.escape(a)}</span>'
        for a in archs
    )
    highlights_html = "".join(
        f"<li>{html.escape(item)}</li>" for item in meta.get("highlights", [])
    )
    shots_html = ""
    if meta.get("screenshots"):
        shot_items = "".join(
            f'<figure class="shot">'
            f'<a href="{site_url}/{s["path"].lstrip("/")}" class="shot-link" data-caption="{html.escape(s.get("caption", meta["name"]))}">'
            f'<img src="{site_url}/{s["path"].lstrip("/")}" alt="{html.escape(s.get("caption", meta["name"]))}" loading="lazy">'
            f'</a>'
            f'<figcaption>{html.escape(s.get("caption", ""))}</figcaption>'
            f'</figure>'
            for s in meta["screenshots"]
        )
        shots_html = (
            f'<section class="card">'
            f'<div class="section-head"><h2>Screenshots</h2><span class="section-meta">{len(meta["screenshots"])} preview{"s" if len(meta["screenshots"]) != 1 else ""}</span></div>'
            f'<div class="shots">{shot_items}</div>'
            f'</section>'
        )

    notes_html = render_markdown_basic(
        clean_release_notes(
            live_info.get("release_body"),
            f"Latest packaged release ({live_info['version']}).",
        )
    )
    release_tag = live_info.get("release_tag") or f"v{live_info['version']}"
    release_date = live_info.get("release_date") or ""
    release_meta = f"{release_tag} · {release_date}" if release_date else release_tag
    repo_url = f"https://github.com/{meta['repo']}"
    support_url = site_cfg.get("support_url", "")
    support_btn = (
        f'<a class="btn secondary" href="{html.escape(support_url)}" target="_blank" rel="noopener">Buy Me a Coffee</a>'
        if support_url
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(meta['name'])} - {html.escape(site_cfg['origin'])} Repo</title>
<link rel="icon" type="image/png" href="{site_url}/{meta['icon'].lstrip('/')}">
<style>
:root {{
  color-scheme: light dark;
  --accent: {meta['tint']};
  --accent-text: color-mix(in srgb, var(--accent) 70%, #000000);
  --accent-soft: color-mix(in srgb, var(--accent) 13%, transparent);
  --accent-border: color-mix(in srgb, var(--accent) 30%, transparent);
  --bg: #f3f4f6;
  --surface: #ffffff;
  --surface-subtle: #f8f9fb;
  --text: #111318;
  --muted: #525866;
  --border: rgba(17, 19, 24, 0.10);
  --border-strong: rgba(17, 19, 24, 0.16);
  --shadow: 0 1px 2px rgba(17, 19, 24, 0.05), 0 8px 24px rgba(17, 19, 24, 0.04);
}}
@media (prefers-color-scheme: dark) {{
  :root {{
    --accent-text: color-mix(in srgb, var(--accent) 88%, #ffffff);
    --accent-soft: color-mix(in srgb, var(--accent) 16%, transparent);
    --accent-border: color-mix(in srgb, var(--accent) 36%, transparent);
    --bg: #0a0b0e;
    --surface: #13151a;
    --surface-subtle: #191c23;
    --text: #f3f4f6;
    --muted: #9ca3af;
    --border: rgba(255, 255, 255, 0.09);
    --border-strong: rgba(255, 255, 255, 0.16);
    --shadow: 0 1px 2px rgba(0, 0, 0, 0.35), 0 12px 32px rgba(0, 0, 0, 0.28);
  }}
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0;
  padding: 20px 16px 56px;
  font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", Roboto, sans-serif;
  background: var(--bg);
  color: var(--text);
  line-height: 1.55;
  -webkit-font-smoothing: antialiased;
}}
main {{ max-width: 780px; margin: 0 auto; }}
.topbar {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 14px;
}}
.back {{
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 0.88rem;
  font-weight: 600;
  color: var(--muted);
  text-decoration: none;
  padding: 6px 10px;
  margin-left: -10px;
  border-radius: 8px;
  transition: color 0.15s ease, background 0.15s ease;
}}
.back:hover {{ color: var(--text); background: var(--border); }}
.hero-card {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 18px;
  overflow: hidden;
  box-shadow: var(--shadow);
  margin-bottom: 16px;
}}
.banner-wrap {{
  width: 100%;
  aspect-ratio: 5 / 2;
  background: #0b0c10;
  border-bottom: 1px solid var(--border);
  overflow: hidden;
}}
.banner-wrap img {{
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}}
.hero-body {{
  display: flex;
  gap: 16px;
  align-items: center;
  padding: 18px 20px;
}}
.hero-icon {{
  width: 68px;
  height: 68px;
  border-radius: 16px;
  flex-shrink: 0;
  border: 1px solid var(--border-strong);
  box-shadow: 0 4px 12px rgba(0, 0, 0, 0.14);
}}
.hero-copy {{ min-width: 0; }}
.hero-copy h1 {{
  margin: 0;
  font-size: 1.5rem;
  letter-spacing: -0.02em;
  line-height: 1.2;
}}
.hero-copy p {{
  margin: 4px 0 0;
  color: var(--muted);
  font-size: 0.94rem;
}}
.pills {{
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 10px;
}}
.pill {{
  display: inline-flex;
  align-items: center;
  font-size: 0.76rem;
  font-weight: 600;
  padding: 3px 9px;
  border-radius: 999px;
  font-variant-numeric: tabular-nums;
  background: var(--accent-soft);
  color: var(--accent-text);
  border: 1px solid var(--accent-border);
}}
.pill.arch {{
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 0.73rem;
  font-weight: 600;
  background: var(--surface-subtle);
  color: var(--muted);
  border-color: var(--border-strong);
}}
.card {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 16px;
  padding: 18px 20px;
  margin-bottom: 14px;
  box-shadow: var(--shadow);
}}
.section-head {{
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
}}
.card h2 {{
  margin: 0 0 12px;
  font-size: 1.02rem;
  letter-spacing: -0.01em;
}}
.section-head h2 {{ margin: 0; }}
.section-meta {{
  font-size: 0.8rem;
  color: var(--muted);
  font-variant-numeric: tabular-nums;
}}
.card h3 {{ margin: 14px 0 6px; font-size: 0.96rem; }}
.card h4 {{ margin: 12px 0 6px; font-size: 0.9rem; color: var(--muted); }}
.card p {{ margin: 0 0 10px; font-size: 0.94rem; }}
.card p:last-child {{ margin-bottom: 0; }}
.card ul {{
  margin: 8px 0 0;
  padding-left: 18px;
}}
.card li {{
  margin-bottom: 7px;
  font-size: 0.93rem;
}}
.card li::marker {{ color: var(--accent-text); }}
.card li:last-child {{ margin-bottom: 0; }}
.meta {{
  width: 100%;
  border-collapse: collapse;
  font-size: 0.91rem;
}}
.meta td {{
  padding: 9px 0;
  border-bottom: 1px solid var(--border);
  vertical-align: top;
}}
.meta tr:last-child td {{ border-bottom: none; padding-bottom: 0; }}
.meta tr:first-child td {{ padding-top: 0; }}
.meta td:first-child {{ color: var(--muted); width: 34%; padding-right: 12px; }}
.meta td:last-child {{ text-align: right; font-weight: 500; word-break: break-word; }}
.shots {{
  display: flex;
  gap: 12px;
  overflow-x: auto;
  scroll-snap-type: x mandatory;
  padding-bottom: 6px;
  -webkit-overflow-scrolling: touch;
}}
.shot {{
  margin: 0;
  flex: 0 0 auto;
  width: 188px;
  scroll-snap-align: start;
}}
.shot-link {{
  display: block;
  border-radius: 12px;
  overflow: hidden;
  border: 1px solid var(--border-strong);
  background: var(--surface-subtle);
  transition: transform 0.16s ease, border-color 0.16s ease;
}}
.shot-link:hover {{
  transform: translateY(-2px);
  border-color: var(--accent-border);
}}
.shot img {{
  width: 100%;
  height: auto;
  display: block;
}}
.shot figcaption {{
  font-size: 0.79rem;
  color: var(--muted);
  margin-top: 7px;
  text-align: center;
  line-height: 1.3;
}}
.actions {{
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  margin-top: 18px;
}}
.btn {{
  display: inline-flex;
  align-items: center;
  justify-content: center;
  text-decoration: none;
  font-weight: 600;
  font-size: 0.9rem;
  padding: 10px 16px;
  border-radius: 11px;
  background: #181a20;
  color: #ffffff;
  border: 1px solid transparent;
  transition: opacity 0.15s ease, transform 0.15s ease, background 0.15s ease;
}}
@media (prefers-color-scheme: dark) {{
  .btn {{
    background: #f3f4f6;
    color: #0b0c10;
  }}
}}
.btn:hover {{ opacity: 0.9; transform: translateY(-1px); }}
.btn.secondary {{
  background: var(--surface);
  color: var(--text);
  border-color: var(--border-strong);
}}
.btn.secondary:hover {{ background: var(--surface-subtle); opacity: 1; }}
code {{
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 0.85em;
  padding: 2px 6px;
  border-radius: 6px;
  background: var(--surface-subtle);
  border: 1px solid var(--border);
}}
a {{ color: var(--accent-text); }}
dialog.lightbox {{
  padding: 0;
  border: 1px solid var(--border-strong);
  border-radius: 16px;
  background: var(--surface);
  color: var(--text);
  max-width: min(92vw, 520px);
  max-height: 90vh;
  overflow: hidden;
  box-shadow: 0 24px 64px rgba(0, 0, 0, 0.55);
}}
dialog.lightbox::backdrop {{
  background: rgba(0, 0, 0, 0.72);
  backdrop-filter: blur(4px);
}}
.lb-head {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 10px 14px;
  border-bottom: 1px solid var(--border);
  font-size: 0.88rem;
  font-weight: 600;
}}
.lb-close {{
  border: 1px solid var(--border-strong);
  background: var(--surface-subtle);
  color: var(--text);
  border-radius: 8px;
  padding: 4px 10px;
  font-size: 0.82rem;
  font-weight: 600;
  cursor: pointer;
}}
.lb-body {{
  padding: 12px;
  overflow: auto;
  max-height: calc(90vh - 52px);
  text-align: center;
}}
.lb-body img {{
  max-width: 100%;
  height: auto;
  border-radius: 10px;
  display: block;
  margin: 0 auto;
}}
@media (max-width: 560px) {{
  body {{ padding: 14px 12px 44px; }}
  .hero-body {{ padding: 16px; gap: 14px; align-items: flex-start; }}
  .hero-icon {{ width: 58px; height: 58px; border-radius: 14px; }}
  .hero-copy h1 {{ font-size: 1.32rem; }}
  .card {{ padding: 16px; }}
  .shot {{ width: 164px; }}
  .actions .btn {{ flex: 1 1 auto; }}
}}
</style>
</head>
<body>
<main>
  <nav class="topbar">
    <a class="back" href="{site_url}/">&larr; {html.escape(site_cfg['origin'])} APT Repository</a>
  </nav>

  <header class="hero-card">
    <div class="banner-wrap">
      <img src="{site_url}/{meta['banner'].lstrip('/')}" alt="{html.escape(meta['name'])} banner">
    </div>
    <div class="hero-body">
      <img class="hero-icon" src="{site_url}/{meta['icon'].lstrip('/')}" alt="{html.escape(meta['name'])} icon">
      <div class="hero-copy">
        <h1>{html.escape(meta['name'])}</h1>
        <p>{html.escape(meta['tagline'])}</p>
        <div class="pills">
          <span class="pill">v{version}</span>
          {arch_badges}
        </div>
      </div>
    </div>
  </header>

  <section class="card">
    <h2>Overview</h2>
    <p>{html.escape(meta['summary'])}</p>
    <ul>{highlights_html}</ul>
  </section>

  {shots_html}

  <section class="card">
    <div class="section-head">
      <h2>Latest Release Notes</h2>
      <span class="section-meta">{html.escape(release_meta)}</span>
    </div>
    {notes_html}
  </section>

  <section class="card">
    <h2>Information</h2>
    <table class="meta">
      <tr><td>Package ID</td><td><code>{html.escape(pkg_id)}</code></td></tr>
      <tr><td>Version</td><td>{version}</td></tr>
      <tr><td>Architectures</td><td>{html.escape(arch_str)}</td></tr>
      <tr><td>Compatibility</td><td>{html.escape(meta['compatibility'])}</td></tr>
      <tr><td>Author</td><td>{html.escape(live_info['author'])}</td></tr>
      <tr><td>License</td><td>{html.escape(meta['license'])}</td></tr>
    </table>
  </section>

  <div class="actions">
    <a class="btn" href="{html.escape(repo_url)}" target="_blank" rel="noopener">GitHub Repository</a>
    <a class="btn secondary" href="{html.escape(repo_url)}/releases" target="_blank" rel="noopener">All Releases</a>
    {support_btn}
  </div>
</main>
<dialog class="lightbox" id="shot-lightbox">
  <div class="lb-head">
    <span id="lb-caption"></span>
    <button class="lb-close" type="button" id="lb-close">Close</button>
  </div>
  <div class="lb-body">
    <img id="lb-img" src="" alt="">
  </div>
</dialog>
<script>
(function() {{
  var dlg = document.getElementById("shot-lightbox");
  if (!dlg || typeof dlg.showModal !== "function") return;
  var lbImg = document.getElementById("lb-img");
  var lbCap = document.getElementById("lb-caption");
  var closeBtn = document.getElementById("lb-close");
  document.querySelectorAll(".shot-link").forEach(function(link) {{
    link.addEventListener("click", function(e) {{
      e.preventDefault();
      lbImg.src = link.getAttribute("href");
      lbImg.alt = link.getAttribute("data-caption") || "";
      lbCap.textContent = link.getAttribute("data-caption") || "Preview";
      dlg.showModal();
    }});
  }});
  closeBtn.addEventListener("click", function() {{ dlg.close(); }});
  dlg.addEventListener("click", function(e) {{ if (e.target === dlg) dlg.close(); }});
}})();
</script>
</body>
</html>
"""


def build_index_html(site_cfg, packages_meta, live_packages):
    site_url = site_base_url(site_cfg)
    repo_url_slash = site_url + "/"
    sileo_url = "sileo://source/" + repo_url_slash
    zebra_url = "zbra://sources/add/" + repo_url_slash
    cydia_share_host = "cydia.saurik.com"
    cydia_url = "cydia://url/https://" + cydia_share_host + "/api/share#?source=" + repo_url_slash

    cards = []
    pkg_count = 0
    for pkg_id, meta in packages_meta.items():
        if pkg_id not in live_packages:
            continue
        pkg_count += 1
        info = live_packages[pkg_id]
        arch_pills = "".join(
            f'<span class="pill arch" title="{html.escape(arch_label(a))}">{html.escape(a)}</span>'
            for a in sorted(info["archs"])
        )
        cards.append(f"""
      <article class="pkg" style="--accent:{meta['tint']}">
        <div class="pkg-top-bar"></div>
        <div class="pkg-inner">
          <div class="pkg-head">
            <img src="{meta['icon'].lstrip('/')}" alt="{html.escape(meta['name'])} icon">
            <div class="pkg-title-wrap">
              <h3><a href="depictions/web/{html.escape(pkg_id)}.html">{html.escape(meta['name'])}</a></h3>
              <div class="pills">
                <span class="pill ver">v{html.escape(info['version'])}</span>
                {arch_pills}
              </div>
            </div>
          </div>
          <p class="pkg-desc">{html.escape(meta['tagline'])}</p>
          <div class="pkg-meta">{html.escape(meta['compatibility'])}</div>
          <div class="pkg-links">
            <a class="pkg-detail-btn" href="depictions/web/{html.escape(pkg_id)}.html">Details</a>
            <a href="https://github.com/{html.escape(meta['repo'])}" target="_blank" rel="noopener">GitHub</a>
            <a href="https://github.com/{html.escape(meta['repo'])}/releases" target="_blank" rel="noopener">Releases</a>
          </div>
        </div>
      </article>""")

    cards_html = "\n".join(cards)
    support_url = site_cfg.get("support_url", "")
    support_html = (
        f'<footer class="footer-note">'
        f'<a href="{html.escape(support_url)}" target="_blank" rel="noopener">Buy Me a Coffee</a>'
        f'<span class="dot">&middot;</span>'
        f'<a href="https://github.com/teebee1337" target="_blank" rel="noopener">github.com/teebee1337</a>'
        f'</footer>'
        if support_url
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(site_cfg['origin'])} APT Repository</title>
<link rel="icon" type="image/png" href="CydiaIcon.png">
<style>
:root {{
  color-scheme: light dark;
  --bg: #f3f4f6;
  --surface: #ffffff;
  --surface-subtle: #f8f9fb;
  --text: #111318;
  --muted: #525866;
  --border: rgba(17, 19, 24, 0.10);
  --border-strong: rgba(17, 19, 24, 0.16);
  --shadow: 0 1px 2px rgba(17, 19, 24, 0.05), 0 8px 24px rgba(17, 19, 24, 0.04);
  --btn-dark: #181a20;
  --btn-dark-hover: #262933;
  --sileo: #2c2f3a;
  --zebra: #2563eb;
  --cydia: #92400e;
}}
@media (prefers-color-scheme: dark) {{
  :root {{
    --bg: #0a0b0e;
    --surface: #13151a;
    --surface-subtle: #191c23;
    --text: #f3f4f6;
    --muted: #9ca3af;
    --border: rgba(255, 255, 255, 0.09);
    --border-strong: rgba(255, 255, 255, 0.16);
    --shadow: 0 1px 2px rgba(0, 0, 0, 0.35), 0 12px 32px rgba(0, 0, 0, 0.28);
    --btn-dark: #f3f4f6;
    --btn-dark-hover: #e5e7eb;
    --sileo: #2b303d;
    --zebra: #2563eb;
    --cydia: #9a4a16;
  }}
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0;
  padding: 32px 16px 56px;
  font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "Segoe UI", Roboto, sans-serif;
  background: var(--bg);
  color: var(--text);
  line-height: 1.5;
  -webkit-font-smoothing: antialiased;
}}
main {{ max-width: 860px; margin: 0 auto; }}
.repo-header {{
  display: flex;
  gap: 18px;
  align-items: center;
  margin-bottom: 22px;
}}
.repo-header img {{
  width: 76px;
  height: 76px;
  border-radius: 18px;
  border: 1px solid var(--border-strong);
  box-shadow: 0 6px 18px rgba(0, 0, 0, 0.14);
  flex-shrink: 0;
}}
.eyebrow {{
  display: inline-block;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 0.72rem;
  font-weight: 700;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--muted);
  margin-bottom: 3px;
}}
.repo-header h1 {{
  margin: 0;
  font-size: 1.75rem;
  letter-spacing: -0.025em;
  line-height: 1.15;
}}
.repo-header p {{
  margin: 5px 0 0;
  color: var(--muted);
  font-size: 0.95rem;
}}
.add-box {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 18px;
  padding: 18px;
  margin-bottom: 28px;
  box-shadow: var(--shadow);
}}
.url-row {{
  display: flex;
  gap: 8px;
  align-items: stretch;
  margin-bottom: 12px;
}}
.url-row code {{
  flex: 1;
  min-width: 0;
  padding: 11px 13px;
  border-radius: 11px;
  background: var(--surface-subtle);
  border: 1px solid var(--border);
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 0.89rem;
  color: var(--text);
  overflow-x: auto;
  white-space: nowrap;
}}
.copy-btn {{
  padding: 0 16px;
  border-radius: 11px;
  border: 1px solid var(--border-strong);
  background: var(--surface);
  color: var(--text);
  font-weight: 600;
  font-size: 0.88rem;
  cursor: pointer;
  white-space: nowrap;
  transition: background 0.15s ease, border-color 0.15s ease, color 0.15s ease;
}}
.copy-btn:hover {{ background: var(--surface-subtle); }}
.copy-btn.copied {{
  background: #16a34a;
  border-color: #16a34a;
  color: #ffffff;
}}
.managers {{
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px;
}}
.mgr {{
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  text-decoration: none;
  font-weight: 600;
  font-size: 0.92rem;
  padding: 11px 14px;
  border-radius: 11px;
  color: #ffffff;
  border: 1px solid rgba(255, 255, 255, 0.10);
  transition: transform 0.15s ease, filter 0.15s ease;
}}
.mgr:hover {{ transform: translateY(-1px); filter: brightness(1.08); }}
.mgr svg {{ width: 16px; height: 16px; flex-shrink: 0; }}
.mgr.sileo {{ background: var(--sileo); }}
.mgr.zebra {{ background: var(--zebra); }}
.mgr.cydia {{ background: var(--cydia); }}
.section-bar {{
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px;
  margin: 0 0 14px;
}}
.section-bar h2 {{
  margin: 0;
  font-size: 1.15rem;
  letter-spacing: -0.015em;
}}
.section-count {{
  font-size: 0.84rem;
  color: var(--muted);
  font-variant-numeric: tabular-nums;
}}
.grid {{
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px;
}}
.pkg {{
  --accent-text: color-mix(in srgb, var(--accent) 70%, #000000);
  --accent-soft: color-mix(in srgb, var(--accent) 13%, transparent);
  --accent-border: color-mix(in srgb, var(--accent) 30%, transparent);
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 16px;
  overflow: hidden;
  display: flex;
  flex-direction: column;
  box-shadow: var(--shadow);
  transition: border-color 0.16s ease, transform 0.16s ease;
}}
@media (prefers-color-scheme: dark) {{
  .pkg {{
    --accent-text: color-mix(in srgb, var(--accent) 88%, #ffffff);
    --accent-soft: color-mix(in srgb, var(--accent) 16%, transparent);
    --accent-border: color-mix(in srgb, var(--accent) 36%, transparent);
  }}
}}
.pkg:hover {{
  border-color: var(--accent-border);
  transform: translateY(-1px);
}}
.pkg-top-bar {{
  height: 3px;
  background: var(--accent);
  opacity: 0.85;
}}
.pkg-inner {{
  padding: 16px 18px 17px;
  display: flex;
  flex-direction: column;
  flex: 1;
}}
.pkg-head {{
  display: flex;
  gap: 13px;
  align-items: flex-start;
  margin-bottom: 11px;
}}
.pkg-head img {{
  width: 54px;
  height: 54px;
  border-radius: 13px;
  border: 1px solid var(--border-strong);
  flex-shrink: 0;
}}
.pkg-title-wrap {{ min-width: 0; flex: 1; }}
.pkg-head h3 {{
  margin: 0;
  font-size: 1.08rem;
  letter-spacing: -0.01em;
  line-height: 1.25;
}}
.pkg-head h3 a {{
  color: var(--text);
  text-decoration: none;
}}
.pkg-head h3 a:hover {{ text-decoration: underline; }}
.pills {{
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  margin-top: 6px;
}}
.pill {{
  display: inline-flex;
  align-items: center;
  font-size: 0.72rem;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: 999px;
  font-variant-numeric: tabular-nums;
  background: var(--accent-soft);
  color: var(--accent-text);
  border: 1px solid var(--accent-border);
}}
.pill.arch {{
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 0.7rem;
  background: var(--surface-subtle);
  color: var(--muted);
  border-color: var(--border-strong);
}}
.pkg-desc {{
  margin: 0 0 10px;
  color: var(--muted);
  font-size: 0.91rem;
  line-height: 1.48;
  flex: 1;
}}
.pkg-meta {{
  font-size: 0.79rem;
  color: var(--muted);
  margin-bottom: 12px;
  opacity: 0.88;
}}
.pkg-links {{
  display: flex;
  align-items: center;
  gap: 14px;
  padding-top: 12px;
  border-top: 1px solid var(--border);
  font-size: 0.86rem;
  font-weight: 600;
}}
.pkg-links a {{
  color: var(--muted);
  text-decoration: none;
  transition: color 0.15s ease;
}}
.pkg-links a:hover {{ color: var(--text); }}
.pkg-links a.pkg-detail-btn {{
  color: var(--accent-text);
  padding: 4px 10px;
  border-radius: 8px;
  background: var(--accent-soft);
  border: 1px solid var(--accent-border);
}}
.pkg-links a.pkg-detail-btn:hover {{
  filter: brightness(1.06);
}}
.footer-note {{
  margin-top: 32px;
  padding-top: 18px;
  border-top: 1px solid var(--border);
  text-align: center;
  font-size: 0.85rem;
  color: var(--muted);
}}
.footer-note a {{
  color: var(--muted);
  text-decoration: none;
  font-weight: 500;
}}
.footer-note a:hover {{ color: var(--text); text-decoration: underline; }}
.footer-note .dot {{ margin: 0 8px; opacity: 0.5; }}
@media (max-width: 680px) {{
  body {{ padding: 20px 12px 44px; }}
  .repo-header {{ gap: 14px; align-items: flex-start; }}
  .repo-header img {{ width: 64px; height: 64px; border-radius: 15px; }}
  .repo-header h1 {{ font-size: 1.45rem; }}
  .managers {{ grid-template-columns: 1fr; }}
  .grid {{ grid-template-columns: 1fr; }}
}}
</style>
</head>
<body>
<main>
  <header class="repo-header">
    <img src="CydiaIcon.png" alt="Repo icon">
    <div>
      <span class="eyebrow">APT Repository</span>
      <h1>{html.escape(site_cfg['origin'])}</h1>
      <p>{html.escape(site_cfg['description'])}</p>
    </div>
  </header>

  <section class="add-box" aria-label="Add repository">
    <div class="url-row">
      <code id="repo-url">{html.escape(repo_url_slash)}</code>
      <button class="copy-btn" type="button" onclick="copyRepoUrl(this)">Copy URL</button>
    </div>
    <div class="managers">
      <a class="mgr sileo" href="{html.escape(sileo_url)}">
        <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><path d="M10 2.5L16.5 6.25V13.75L10 17.5L3.5 13.75V6.25L10 2.5Z"/><path d="M10 10L16.5 6.25M10 10V17.5M10 10L3.5 6.25"/></svg>
        Add to Sileo
      </a>
      <a class="mgr zebra" href="{html.escape(zebra_url)}">
        <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><path d="M4 5.5H16L4 14.5H16"/></svg>
        Add to Zebra
      </a>
      <a class="mgr cydia" href="{html.escape(cydia_url)}">
        <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><rect x="3.5" y="4.5" width="13" height="11" rx="2"/><path d="M3.5 8.5H16.5M8.5 4.5V8.5"/></svg>
        Add to Cydia
      </a>
    </div>
  </section>

  <div class="section-bar">
    <h2>Packages</h2>
    <span class="section-count">{pkg_count} package{"s" if pkg_count != 1 else ""}</span>
  </div>
  <section class="grid">{cards_html}
  </section>

  {support_html}
</main>
<script>
function copyRepoUrl(btn) {{
  var text = document.getElementById("repo-url").textContent;
  function markCopied() {{
    btn.textContent = "Copied";
    btn.classList.add("copied");
    setTimeout(function() {{
      btn.textContent = "Copy URL";
      btn.classList.remove("copied");
    }}, 1600);
  }}
  if (navigator.clipboard && navigator.clipboard.writeText) {{
    navigator.clipboard.writeText(text).then(markCopied).catch(fallbackCopy);
  }} else {{
    fallbackCopy();
  }}
  function fallbackCopy() {{
    var ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    try {{ document.execCommand("copy"); markCopied(); }} catch (e) {{}}
    document.body.removeChild(ta);
  }}
}}
</script>
</body>
</html>
"""


def write_text_lf(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)


def build_repo(out_dir, local_debs_dir=None):
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    site_cfg = cfg["site"]
    site_url = site_base_url(site_cfg)
    packages_meta = cfg["packages"]

    if os.path.exists(out_dir):
        shutil.rmtree(out_dir)
    debs_dir = os.path.join(out_dir, "debs")
    os.makedirs(debs_dir, exist_ok=True)

    shutil.copy2(os.path.join(REPO_ROOT, "CydiaIcon.png"), os.path.join(out_dir, "CydiaIcon.png"))
    shutil.copytree(os.path.join(REPO_ROOT, "assets"), os.path.join(out_dir, "assets"))
    write_text_lf(os.path.join(out_dir, ".nojekyll"), "")

    release_info_by_pkg = {}
    if local_debs_dir:
        for fn in sorted(os.listdir(local_debs_dir)):
            if fn.endswith(".deb"):
                shutil.copy2(os.path.join(local_debs_dir, fn), os.path.join(debs_dir, fn))
    else:
        for src in cfg["sources"]:
            repo = src["repo"]
            api_url = f"https://api.github.com/repos/{repo}/releases/latest"
            print(f"Fetching latest release for {repo}...")
            rel = http_get_json(api_url)
            tag = rel.get("tag_name", "")
            body = rel.get("body", "")
            pub = (rel.get("published_at") or "")[:10]
            deb_assets = [a for a in rel.get("assets", []) if a.get("name", "").endswith(".deb")]
            if not deb_assets:
                raise RuntimeError(f"No .deb assets found in latest release {tag} of {repo}")
            for asset in deb_assets:
                name = os.path.basename(asset["name"])
                dest = os.path.join(debs_dir, name)
                print(f"  Downloading {name} ({asset.get('size', 0)} bytes)")
                download_file(asset["browser_download_url"], dest)
            for pkg_id in src.get("packages", []):
                release_info_by_pkg[pkg_id] = {
                    "release_tag": tag,
                    "release_body": body,
                    "release_date": pub,
                }

    extra_debs_dir = os.path.join(REPO_ROOT, "debs")
    if os.path.isdir(extra_debs_dir):
        for fn in sorted(os.listdir(extra_debs_dir)):
            if fn.endswith(".deb"):
                dest = os.path.join(debs_dir, fn)
                if not os.path.exists(dest):
                    shutil.copy2(os.path.join(extra_debs_dir, fn), dest)

    deb_files = sorted(fn for fn in os.listdir(debs_dir) if fn.endswith(".deb"))
    if not deb_files:
        raise RuntimeError("No .deb files available to index")

    stanzas = []
    live_packages = {}
    all_archs = set()

    for fn in deb_files:
        deb_path = os.path.join(debs_dir, fn)
        control_text = extract_control_text(deb_path)
        fields = parse_control_fields(control_text)
        pkg_id = get_field(fields, "Package")
        version = get_field(fields, "Version")
        arch = get_field(fields, "Architecture")
        author = get_field(fields, "Author") or get_field(fields, "Maintainer") or site_cfg["origin"]
        if not pkg_id or not version or not arch:
            raise RuntimeError(f"Missing Package/Version/Architecture in {fn}")

        all_archs.add(arch)
        meta = packages_meta.get(pkg_id)
        if meta:
            set_field(fields, "Homepage", f"https://github.com/{meta['repo']}")
            set_field(fields, "Depiction", f"{site_url}/depictions/web/{pkg_id}.html")
            set_field(fields, "SileoDepiction", f"{site_url}/depictions/sileo/{pkg_id}.json")
            set_field(fields, "Icon", f"{site_url}/{meta['icon'].lstrip('/')}")

        hashes = file_hashes(deb_path)
        set_field(fields, "Filename", f"debs/{fn}")
        set_field(fields, "Size", str(hashes["size"]))
        set_field(fields, "MD5sum", hashes["md5"])
        set_field(fields, "SHA1", hashes["sha1"])
        set_field(fields, "SHA256", hashes["sha256"])
        set_field(fields, "SHA512", hashes["sha512"])

        stanza_text = "\n".join(f"{k}: {v}" for k, v in fields)
        stanzas.append(((pkg_id, arch, version), stanza_text))

        info = live_packages.setdefault(pkg_id, {
            "version": version,
            "author": author,
            "archs": set(),
            **release_info_by_pkg.get(pkg_id, {}),
        })
        info["archs"].add(arch)

    stanzas.sort(key=lambda item: item[0])
    packages_text = "\n\n".join(text for _, text in stanzas) + "\n"
    packages_bytes = packages_text.encode("utf-8")

    with open(os.path.join(out_dir, "Packages"), "wb") as f:
        f.write(packages_bytes)
    with open(os.path.join(out_dir, "Packages.gz"), "wb") as f:
        f.write(gzip.compress(packages_bytes, compresslevel=9, mtime=0))
    with open(os.path.join(out_dir, "Packages.bz2"), "wb") as f:
        f.write(bz2.compress(packages_bytes, compresslevel=9))
    with open(os.path.join(out_dir, "Packages.xz"), "wb") as f:
        f.write(lzma.compress(packages_bytes, preset=6))

    index_names = ["Packages", "Packages.gz", "Packages.bz2", "Packages.xz"]
    index_meta = {name: file_hashes(os.path.join(out_dir, name)) for name in index_names}
    arch_list = " ".join(sorted(all_archs | {"iphoneos-arm", "iphoneos-arm64"}))
    now_rfc2822 = email.utils.format_datetime(datetime.now(timezone.utc), usegmt=True)

    release_lines = [
        f"Origin: {site_cfg['origin']}",
        f"Label: {site_cfg['label']}",
        f"Suite: {site_cfg['suite']}",
        f"Version: {site_cfg['version']}",
        f"Codename: {site_cfg['codename']}",
        f"Architectures: {arch_list}",
        f"Components: {site_cfg['components']}",
        f"Description: {site_cfg['description']}",
        f"Date: {now_rfc2822}",
        "MD5Sum:",
        *(f" {index_meta[n]['md5']} {index_meta[n]['size']} {n}" for n in index_names),
        "SHA256:",
        *(f" {index_meta[n]['sha256']} {index_meta[n]['size']} {n}" for n in index_names),
        "SHA512:",
        *(f" {index_meta[n]['sha512']} {index_meta[n]['size']} {n}" for n in index_names),
    ]
    write_text_lf(os.path.join(out_dir, "Release"), "\n".join(release_lines) + "\n")

    for pkg_id, meta in packages_meta.items():
        if pkg_id not in live_packages:
            continue
        live_info = live_packages[pkg_id]
        sileo_doc = build_sileo_depiction(site_cfg, pkg_id, meta, live_info)
        write_text_lf(
            os.path.join(out_dir, "depictions", "sileo", f"{pkg_id}.json"),
            json.dumps(sileo_doc, indent=2, ensure_ascii=False) + "\n",
        )
        web_html = build_web_depiction_html(site_cfg, pkg_id, meta, live_info)
        write_text_lf(os.path.join(out_dir, "depictions", "web", f"{pkg_id}.html"), web_html)

    write_text_lf(os.path.join(out_dir, "index.html"), build_index_html(site_cfg, packages_meta, live_packages))

    verify_repo(out_dir, site_url)
    print(f"Built and verified APT repo in {out_dir}: {len(stanzas)} deb entries across {len(live_packages)} packages")


def verify_repo(out_dir, site_url):
    required = ["Release", "Packages", "Packages.gz", "Packages.bz2", "Packages.xz", "CydiaIcon.png", "index.html", ".nojekyll"]
    for rel_path in required:
        full = os.path.join(out_dir, rel_path)
        if not os.path.isfile(full):
            raise AssertionError(f"Missing required repo output: {rel_path}")

    plain = open(os.path.join(out_dir, "Packages"), "rb").read()
    if gzip.decompress(open(os.path.join(out_dir, "Packages.gz"), "rb").read()) != plain:
        raise AssertionError("Packages.gz mismatch")
    if bz2.decompress(open(os.path.join(out_dir, "Packages.bz2"), "rb").read()) != plain:
        raise AssertionError("Packages.bz2 mismatch")
    if lzma.decompress(open(os.path.join(out_dir, "Packages.xz"), "rb").read()) != plain:
        raise AssertionError("Packages.xz mismatch")

    prefix = site_url.rstrip("/") + "/"
    raw_stanzas = [s for s in plain.decode("utf-8").strip().split("\n\n") if s.strip()]
    if not raw_stanzas:
        raise AssertionError("Packages file has 0 stanzas")
    for stanza in raw_stanzas:
        fields = parse_control_fields(stanza)
        fname = get_field(fields, "Filename")
        deb_full = os.path.join(out_dir, fname)
        if not os.path.isfile(deb_full):
            raise AssertionError(f"Packages references missing deb: {fname}")
        h = file_hashes(deb_full)
        if str(h["size"]) != get_field(fields, "Size") or h["sha256"] != get_field(fields, "SHA256"):
            raise AssertionError(f"Checksum/size mismatch for {fname}")
        for url_field in ("Depiction", "SileoDepiction", "Icon"):
            val = get_field(fields, url_field)
            if val.startswith(prefix):
                local_asset = os.path.join(out_dir, val[len(prefix):])
                if not os.path.isfile(local_asset):
                    raise AssertionError(f"Missing referenced {url_field} asset: {val}")
                if url_field == "SileoDepiction":
                    json.loads(open(local_asset, "r", encoding="utf-8").read())

    rel_text = open(os.path.join(out_dir, "Release"), "r", encoding="utf-8").read()
    for name in ("Packages", "Packages.gz", "Packages.bz2", "Packages.xz"):
        h = file_hashes(os.path.join(out_dir, name))
        expected_sha256 = f" {h['sha256']} {h['size']} {name}"
        if expected_sha256 not in rel_text:
            raise AssertionError(f"Release missing expected SHA256 line for {name}")


def main():
    parser = argparse.ArgumentParser(description="Build static APT repository from GitHub Releases.")
    parser.add_argument("--out", default=os.path.join(REPO_ROOT, "_site"), help="Output directory")
    parser.add_argument("--local-debs", default=None, help="Optional local folder of .deb files for offline testing")
    args = parser.parse_args()
    build_repo(os.path.abspath(args.out), local_debs_dir=args.local_debs)


if __name__ == "__main__":
    main()
