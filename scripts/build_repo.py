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
    arch_list = " &middot; ".join(f'<span class="mono">{html.escape(a)}</span>' for a in archs)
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
            f'<h2 class="sec-label">Screenshots</h2>'
            f'<section class="group pad"><div class="shots">{shot_items}</div></section>'
        )

    notes_html = render_markdown_basic(
        clean_release_notes(
            live_info.get("release_body"),
            f"Latest packaged release ({live_info['version']}).",
        )
    )
    release_tag = live_info.get("release_tag") or f"v{live_info['version']}"
    release_date = live_info.get("release_date") or ""
    release_heading = f"Latest Release ({release_tag}, {release_date})" if release_date else f"Latest Release ({release_tag})"
    repo_url = f"https://github.com/{meta['repo']}"
    support_url = site_cfg.get("support_url", "")
    support_row = (
        f'<a class="row-link" href="{html.escape(support_url)}" target="_blank" rel="noopener"><span>Buy Me a Coffee</span><span class="chev">&rsaquo;</span></a>'
        if support_url
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(meta['name'])} - {html.escape(site_cfg['origin'])}</title>
<link rel="icon" type="image/png" href="{site_url}/{meta['icon'].lstrip('/')}">
<style>
:root {{
  color-scheme: light dark;
  --bg: #f2f2f7;
  --surface: #ffffff;
  --text: #000000;
  --muted: #6e6e73;
  --sep: rgba(60, 60, 67, 0.22);
  --link: #007aff;
  --code-bg: rgba(118, 118, 128, 0.12);
}}
@media (prefers-color-scheme: dark) {{
  :root {{
    --bg: #000000;
    --surface: #1c1c1e;
    --text: #ffffff;
    --muted: #8e8e93;
    --sep: rgba(84, 84, 88, 0.55);
    --link: #0a84ff;
    --code-bg: rgba(118, 118, 128, 0.24);
  }}
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0;
  padding: 16px 16px 48px;
  font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Helvetica Neue", sans-serif;
  background: var(--bg);
  color: var(--text);
  font-size: 15px;
  line-height: 1.48;
  -webkit-font-smoothing: antialiased;
}}
main {{ max-width: 640px; margin: 0 auto; }}
a {{ color: var(--link); text-decoration: none; }}
a:hover {{ text-decoration: underline; }}
.back {{
  display: inline-block;
  font-size: 15px;
  margin-bottom: 14px;
}}
.pkg-header {{
  display: flex;
  gap: 14px;
  align-items: center;
  margin-bottom: 20px;
}}
.pkg-header img {{
  width: 60px;
  height: 60px;
  border-radius: 14px;
  flex-shrink: 0;
  border: 0.5px solid var(--sep);
}}
.pkg-header h1 {{
  margin: 0;
  font-size: 22px;
  font-weight: 700;
  letter-spacing: -0.02em;
  line-height: 1.2;
}}
.pkg-header .tagline {{
  margin: 2px 0 0;
  color: var(--muted);
  font-size: 14px;
}}
.pkg-header .submeta {{
  margin: 5px 0 0;
  color: var(--muted);
  font-size: 12.5px;
  font-variant-numeric: tabular-nums;
}}
.mono {{
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 0.92em;
}}
.sec-label {{
  margin: 20px 0 7px 14px;
  font-size: 12.5px;
  font-weight: 500;
  text-transform: uppercase;
  letter-spacing: 0.02em;
  color: var(--muted);
}}
.group {{
  background: var(--surface);
  border-radius: 10px;
  overflow: hidden;
}}
.group.pad {{ padding: 14px 16px; }}
.group p {{ margin: 0 0 10px; }}
.group p:last-child {{ margin-bottom: 0; }}
.group h3 {{ margin: 12px 0 6px; font-size: 15px; }}
.group h4 {{ margin: 10px 0 4px; font-size: 14px; color: var(--muted); }}
.group ul {{ margin: 8px 0 0; padding-left: 18px; }}
.group li {{ margin-bottom: 6px; }}
.group li:last-child {{ margin-bottom: 0; }}
.kv {{ width: 100%; border-collapse: collapse; font-size: 14.5px; }}
.kv tr + tr td {{ border-top: 0.5px solid var(--sep); }}
.kv td {{ padding: 11px 16px; vertical-align: top; }}
.kv td:first-child {{ color: var(--muted); width: 34%; padding-right: 10px; }}
.kv td:last-child {{ text-align: right; word-break: break-word; }}
.row-link {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 11px 16px;
  color: var(--link);
  font-size: 15px;
}}
.row-link + .row-link {{ border-top: 0.5px solid var(--sep); }}
.row-link:hover {{ text-decoration: none; background: var(--code-bg); }}
.chev {{ color: var(--muted); font-size: 18px; line-height: 1; opacity: 0.65; }}
.shots {{
  display: flex;
  gap: 10px;
  overflow-x: auto;
  -webkit-overflow-scrolling: touch;
}}
.shot {{ margin: 0; flex: 0 0 auto; width: 170px; }}
.shot img {{
  width: 170px;
  height: auto;
  border-radius: 8px;
  border: 0.5px solid var(--sep);
  display: block;
}}
.shot figcaption {{
  font-size: 12px;
  color: var(--muted);
  margin-top: 5px;
  text-align: center;
}}
code {{
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 0.88em;
  padding: 1px 5px;
  border-radius: 4px;
  background: var(--code-bg);
}}
dialog.lightbox {{
  padding: 0;
  border: 0.5px solid var(--sep);
  border-radius: 12px;
  background: var(--surface);
  color: var(--text);
  max-width: min(94vw, 500px);
  max-height: 90vh;
  overflow: hidden;
}}
dialog.lightbox::backdrop {{ background: rgba(0, 0, 0, 0.65); }}
.lb-head {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 10px 14px;
  border-bottom: 0.5px solid var(--sep);
  font-size: 14px;
  font-weight: 600;
}}
.lb-close {{
  border: none;
  background: transparent;
  color: var(--link);
  font-size: 15px;
  font-weight: 500;
  cursor: pointer;
}}
.lb-body {{ padding: 12px; overflow: auto; max-height: calc(90vh - 46px); text-align: center; }}
.lb-body img {{ max-width: 100%; height: auto; border-radius: 8px; display: block; margin: 0 auto; }}
</style>
</head>
<body>
<main>
  <a class="back" href="{site_url}/">&lsaquo; {html.escape(site_cfg['origin'])}</a>

  <header class="pkg-header">
    <img src="{site_url}/{meta['icon'].lstrip('/')}" alt="{html.escape(meta['name'])} icon">
    <div>
      <h1>{html.escape(meta['name'])}</h1>
      <p class="tagline">{html.escape(meta['tagline'])}</p>
      <p class="submeta">v{version} &middot; {arch_list}</p>
    </div>
  </header>

  <h2 class="sec-label">Overview</h2>
  <section class="group pad">
    <p>{html.escape(meta['summary'])}</p>
    <ul>{highlights_html}</ul>
  </section>

  {shots_html}

  <h2 class="sec-label">{html.escape(release_heading)}</h2>
  <section class="group pad">
    {notes_html}
  </section>

  <h2 class="sec-label">Information</h2>
  <section class="group">
    <table class="kv">
      <tr><td>Package ID</td><td><code>{html.escape(pkg_id)}</code></td></tr>
      <tr><td>Version</td><td>{version}</td></tr>
      <tr><td>Architectures</td><td>{html.escape(arch_str)}</td></tr>
      <tr><td>Compatibility</td><td>{html.escape(meta['compatibility'])}</td></tr>
      <tr><td>Author</td><td>{html.escape(live_info['author'])}</td></tr>
      <tr><td>License</td><td>{html.escape(meta['license'])}</td></tr>
    </table>
  </section>

  <h2 class="sec-label">Links</h2>
  <section class="group">
    <a class="row-link" href="{html.escape(repo_url)}" target="_blank" rel="noopener"><span>GitHub Repository</span><span class="chev">&rsaquo;</span></a>
    <a class="row-link" href="{html.escape(repo_url)}/releases" target="_blank" rel="noopener"><span>All Releases</span><span class="chev">&rsaquo;</span></a>
    {support_row}
  </section>
</main>
<dialog class="lightbox" id="shot-lightbox">
  <div class="lb-head">
    <span id="lb-caption"></span>
    <button class="lb-close" type="button" id="lb-close">Done</button>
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
  document.querySelectorAll(".shot-link").forEach(function(link) {{
    link.addEventListener("click", function(e) {{
      e.preventDefault();
      lbImg.src = link.getAttribute("href");
      lbImg.alt = link.getAttribute("data-caption") || "";
      lbCap.textContent = link.getAttribute("data-caption") || "";
      dlg.showModal();
    }});
  }});
  document.getElementById("lb-close").addEventListener("click", function() {{ dlg.close(); }});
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

    rows = []
    for pkg_id, meta in packages_meta.items():
        if pkg_id not in live_packages:
            continue
        info = live_packages[pkg_id]
        arch_txt = " &middot; ".join(html.escape(a) for a in sorted(info["archs"]))
        rows.append(f"""
      <a class="pkg-row" href="depictions/web/{html.escape(pkg_id)}.html">
        <img src="{meta['icon'].lstrip('/')}" alt="{html.escape(meta['name'])} icon">
        <div class="pkg-info">
          <div class="pkg-top">
            <span class="pkg-name">{html.escape(meta['name'])}</span>
            <span class="pkg-ver">{html.escape(info['version'])}</span>
          </div>
          <div class="pkg-tag">{html.escape(meta['tagline'])}</div>
          <div class="pkg-arch">{arch_txt}</div>
        </div>
        <span class="chev">&rsaquo;</span>
      </a>""")

    rows_html = "\n".join(rows)
    support_url = site_cfg.get("support_url", "")
    footer_links = [
        f'<a href="https://github.com/teebee1337" target="_blank" rel="noopener">GitHub</a>'
    ]
    if support_url:
        footer_links.insert(0, f'<a href="{html.escape(support_url)}" target="_blank" rel="noopener">Buy Me a Coffee</a>')
    footer_html = f'<footer class="footer">{" &middot; ".join(footer_links)}</footer>'

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(site_cfg['origin'])} Repo</title>
<link rel="icon" type="image/png" href="CydiaIcon.png">
<style>
:root {{
  color-scheme: light dark;
  --bg: #f2f2f7;
  --surface: #ffffff;
  --text: #000000;
  --muted: #6e6e73;
  --sep: rgba(60, 60, 67, 0.22);
  --link: #007aff;
  --hover: rgba(118, 118, 128, 0.10);
}}
@media (prefers-color-scheme: dark) {{
  :root {{
    --bg: #000000;
    --surface: #1c1c1e;
    --text: #ffffff;
    --muted: #8e8e93;
    --sep: rgba(84, 84, 88, 0.55);
    --link: #0a84ff;
    --hover: rgba(118, 118, 128, 0.20);
  }}
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0;
  padding: 24px 16px 48px;
  font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Helvetica Neue", sans-serif;
  background: var(--bg);
  color: var(--text);
  font-size: 15px;
  line-height: 1.45;
  -webkit-font-smoothing: antialiased;
}}
main {{ max-width: 640px; margin: 0 auto; }}
.repo-head {{
  display: flex;
  gap: 14px;
  align-items: center;
  margin-bottom: 22px;
}}
.repo-head img {{
  width: 60px;
  height: 60px;
  border-radius: 14px;
  border: 0.5px solid var(--sep);
  flex-shrink: 0;
}}
.repo-head h1 {{
  margin: 0;
  font-size: 24px;
  font-weight: 700;
  letter-spacing: -0.02em;
  line-height: 1.15;
}}
.repo-head p {{
  margin: 3px 0 0;
  color: var(--muted);
  font-size: 14px;
}}
.sec-label {{
  margin: 22px 0 7px 14px;
  font-size: 12.5px;
  font-weight: 500;
  text-transform: uppercase;
  letter-spacing: 0.02em;
  color: var(--muted);
}}
.group {{
  background: var(--surface);
  border-radius: 10px;
  overflow: hidden;
}}
.url-row {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 11px 16px;
}}
.url-row code {{
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 13.5px;
  color: var(--text);
  overflow-x: auto;
  white-space: nowrap;
}}
.copy-btn {{
  border: none;
  background: transparent;
  color: var(--link);
  font-family: inherit;
  font-size: 15px;
  font-weight: 500;
  padding: 2px 4px;
  cursor: pointer;
  flex-shrink: 0;
}}
.copy-btn:hover {{ text-decoration: underline; }}
.row-link {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 11px 16px;
  color: var(--link);
  text-decoration: none;
  font-size: 15px;
  border-top: 0.5px solid var(--sep);
}}
.row-link:hover {{ background: var(--hover); }}
.chev {{
  color: var(--muted);
  font-size: 19px;
  line-height: 1;
  opacity: 0.6;
  flex-shrink: 0;
}}
.pkg-row {{
  display: flex;
  align-items: center;
  gap: 13px;
  padding: 12px 16px;
  color: inherit;
  text-decoration: none;
}}
.pkg-row + .pkg-row {{ border-top: 0.5px solid var(--sep); }}
.pkg-row:hover {{ background: var(--hover); }}
.pkg-row img {{
  width: 46px;
  height: 46px;
  border-radius: 11px;
  border: 0.5px solid var(--sep);
  flex-shrink: 0;
}}
.pkg-info {{ min-width: 0; flex: 1; }}
.pkg-top {{
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
}}
.pkg-name {{
  font-size: 15.5px;
  font-weight: 600;
  color: var(--text);
}}
.pkg-ver {{
  font-size: 13px;
  color: var(--muted);
  font-variant-numeric: tabular-nums;
  flex-shrink: 0;
}}
.pkg-tag {{
  font-size: 13.5px;
  color: var(--muted);
  margin-top: 1px;
}}
.pkg-arch {{
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 11.5px;
  color: var(--muted);
  opacity: 0.8;
  margin-top: 3px;
}}
.footer {{
  margin-top: 28px;
  text-align: center;
  font-size: 13px;
  color: var(--muted);
}}
.footer a {{ color: var(--muted); text-decoration: none; }}
.footer a:hover {{ text-decoration: underline; }}
</style>
</head>
<body>
<main>
  <header class="repo-head">
    <img src="CydiaIcon.png" alt="Repo icon">
    <div>
      <h1>{html.escape(site_cfg['origin'])}</h1>
      <p>{html.escape(site_cfg['description'])}</p>
    </div>
  </header>

  <h2 class="sec-label">Add Source</h2>
  <section class="group">
    <div class="url-row">
      <code id="repo-url">{html.escape(repo_url_slash)}</code>
      <button class="copy-btn" type="button" onclick="copyRepoUrl(this)">Copy</button>
    </div>
    <a class="row-link" href="{html.escape(sileo_url)}"><span>Add to Sileo</span><span class="chev">&rsaquo;</span></a>
    <a class="row-link" href="{html.escape(zebra_url)}"><span>Add to Zebra</span><span class="chev">&rsaquo;</span></a>
    <a class="row-link" href="{html.escape(cydia_url)}"><span>Add to Cydia</span><span class="chev">&rsaquo;</span></a>
  </section>

  <h2 class="sec-label">Packages</h2>
  <section class="group">{rows_html}
  </section>

  {footer_html}
</main>
<script>
function copyRepoUrl(btn) {{
  var text = document.getElementById("repo-url").textContent;
  function done() {{
    btn.textContent = "Copied";
    setTimeout(function() {{ btn.textContent = "Copy"; }}, 1500);
  }}
  if (navigator.clipboard && navigator.clipboard.writeText) {{
    navigator.clipboard.writeText(text).then(done).catch(fallback);
  }} else {{
    fallback();
  }}
  function fallback() {{
    var ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    try {{ document.execCommand("copy"); done(); }} catch (e) {{}}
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
