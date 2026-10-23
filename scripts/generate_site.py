#!/usr/bin/env python3
"""Generate the MDSD.tools update site from the p2 repositories in the ``content`` branch.

The script works on a copy of the content branch (``--site``) and adds everything that is not
deployed by the project builds themselves:

* ``<project>/releases/latest/`` as a p2 composite repository pointing to the highest release
  (GitHub Pages does not serve symlinks, the old server used one),
* HTML pages: an overview, one page per project and a browsable index for every directory,
* ``CNAME`` / ``.nojekyll`` and the shared stylesheet.

Afterwards it verifies that every path listed in ``paths.lock`` still is a p2 repository, so that
no target platform consuming the update site breaks. Only the Python standard library is used.
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import lzma
import os
import re
import shutil
import sys
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

P2_FILES = ("content.jar", "content.xml.xz", "content.xml", "compositeContent.jar", "compositeContent.xml")
SITE_URL_DEFAULT = "https://updatesite.mdsd.tools"


# --------------------------------------------------------------------------------------------
# p2 metadata
# --------------------------------------------------------------------------------------------
@dataclass
class Feature:
    id: str
    version: str
    name: str


@dataclass
class P2Repo:
    path: Path                      # absolute directory
    rel: str                        # path relative to the site root, with trailing slash
    composite: bool = False
    children: list[str] = field(default_factory=list)
    features: list[Feature] = field(default_factory=list)
    timestamp: dt.datetime | None = None


def is_p2_repo(directory: Path) -> bool:
    return any((directory / name).is_file() for name in P2_FILES)


def _read_xml(directory: Path, stem: str) -> ET.Element | None:
    """Read <stem>.jar, <stem>.xml.xz or <stem>.xml from a p2 repository directory."""
    try:
        jar = directory / f"{stem}.jar"
        if jar.is_file():
            with zipfile.ZipFile(jar) as archive:
                return ET.fromstring(archive.read(f"{stem}.xml"))
        xz = directory / f"{stem}.xml.xz"
        if xz.is_file():
            return ET.fromstring(lzma.decompress(xz.read_bytes()))
        plain = directory / f"{stem}.xml"
        if plain.is_file():
            return ET.fromstring(plain.read_bytes())
    except (zipfile.BadZipFile, KeyError, lzma.LZMAError, ET.ParseError) as error:
        print(f"WARNING: cannot read {stem} metadata in {directory}: {error}", file=sys.stderr)
    return None


def _timestamp(root: ET.Element) -> dt.datetime | None:
    for prop in root.iter("property"):
        if prop.get("name") == "p2.timestamp":
            try:
                return dt.datetime.fromtimestamp(int(prop.get("value")) / 1000, tz=dt.timezone.utc)
            except (TypeError, ValueError):
                return None
    return None


def _feature_name(unit: ET.Element) -> str:
    props = {p.get("name"): p.get("value") for p in unit.iter("property")}
    name = props.get("org.eclipse.equinox.p2.name") or unit.get("id")
    if name and name.startswith("%"):
        name = props.get(f"df_LT.{name[1:]}", name)
    return name


def read_repo(directory: Path, site_root: Path) -> P2Repo:
    rel = directory.relative_to(site_root).as_posix().strip(".") + "/"
    repo = P2Repo(path=directory, rel=rel.lstrip("/"))
    composite = _read_xml(directory, "compositeContent")
    if composite is not None:
        repo.composite = True
        repo.children = [c.get("location") for c in composite.iter("child") if c.get("location")]
        repo.timestamp = _timestamp(composite)
        return repo
    content = _read_xml(directory, "content")
    if content is not None:
        repo.timestamp = _timestamp(content)
        for unit in content.iter("unit"):
            unit_id = unit.get("id", "")
            if unit_id.endswith(".feature.group") and not unit_id.endswith(".source.feature.group"):
                repo.features.append(Feature(unit_id[: -len(".feature.group")], unit.get("version", ""), _feature_name(unit)))
        repo.features.sort(key=lambda f: f.id)
    return repo


# --------------------------------------------------------------------------------------------
# Composite "latest"
# --------------------------------------------------------------------------------------------
def version_key(version: str):
    parts = re.split(r"[.\-_]", version)
    return [(0, int(p), "") if p.isdigit() else (1, 0, p) for p in parts]


def release_versions(project: Path) -> list[str]:
    releases = project / "releases"
    if not releases.is_dir():
        return []
    versions = [d.name for d in releases.iterdir() if d.is_dir() and d.name != "latest" and is_p2_repo(d)]
    return sorted(versions, key=version_key)


COMPOSITE_TEMPLATE = """<?xml version='1.0' encoding='UTF-8'?>
<?{kind} version='1.0.0'?>
<repository name='{name}' type='{type}' version='1.0.0'>
  <properties size='2'>
    <property name='p2.timestamp' value='{timestamp}'/>
    <property name='p2.atomic.composite.loading' value='true'/>
  </properties>
  <children size='1'>
    <child location='{child}'/>
  </children>
</repository>
"""


def write_latest(project: Path, latest_version: str) -> None:
    latest = project / "releases" / "latest"
    if latest.is_dir() and is_p2_repo(latest) and not (latest / ".generated").exists():
        # a real (deployed) repository called "latest" wins over the generated composite
        return
    latest.mkdir(parents=True, exist_ok=True)
    timestamp = int(dt.datetime.now(tz=dt.timezone.utc).timestamp() * 1000)
    name = html.escape(f"{project.name} latest release ({latest_version})", quote=True)
    child = f"../{latest_version}"
    (latest / "compositeContent.xml").write_text(COMPOSITE_TEMPLATE.format(
        kind="compositeMetadataRepository", name=name, timestamp=timestamp, child=child,
        type="org.eclipse.equinox.internal.p2.metadata.repository.CompositeMetadataRepository"), encoding="utf-8")
    (latest / "compositeArtifacts.xml").write_text(COMPOSITE_TEMPLATE.format(
        kind="compositeArtifactRepository", name=name, timestamp=timestamp, child=child,
        type="org.eclipse.equinox.internal.p2.artifact.repository.CompositeArtifactRepository"), encoding="utf-8")
    (latest / "p2.index").write_text(
        "version=1\nmetadata.repository.factory.order=compositeContent.xml,\\!\n"
        "artifact.repository.factory.order=compositeArtifacts.xml,\\!\n", encoding="utf-8")
    (latest / ".generated").write_text(latest_version, encoding="utf-8")


# --------------------------------------------------------------------------------------------
# HTML
# --------------------------------------------------------------------------------------------
def esc(value) -> str:
    return html.escape(str(value), quote=True)


def page(title: str, body: str, depth: int, breadcrumbs: list[tuple[str, str]]) -> str:
    root = "../" * depth
    crumbs = " / ".join(f'<a href="{esc(href)}">{esc(label)}</a>' for label, href in breadcrumbs)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)}</title>
<link rel="stylesheet" href="{root}assets/style.css">
</head>
<body>
<header><div class="wrap"><a class="brand" href="{root}index.html">MDSD.tools <span>Update Site</span></a></div></header>
<main class="wrap">
<nav class="crumbs">{crumbs}</nav>
{body}
</main>
<footer><div class="wrap">Generated {dt.datetime.now(tz=dt.timezone.utc):%Y-%m-%d %H:%M} UTC &middot;
<a href="https://github.com/MDSD-Tools/updatesite">MDSD-Tools/updatesite</a></div></footer>
<script>
document.addEventListener('click', e => {{
  const b = e.target.closest('button[data-copy]'); if (!b) return;
  navigator.clipboard.writeText(b.dataset.copy).then(() => {{ b.textContent = 'Copied'; setTimeout(() => b.textContent = 'Copy', 1500); }});
}});
</script>
</body>
</html>
"""


def url_box(url: str) -> str:
    return f'<div class="url"><code>{esc(url)}</code><button data-copy="{esc(url)}">Copy</button></div>'


def fmt_date(value: dt.datetime | None) -> str:
    return f"{value:%Y-%m-%d}" if value else "&ndash;"


def fmt_size(size: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return str(size)


def feature_table(repo: P2Repo | None) -> str:
    if repo is None:
        return ""
    if repo.composite:
        items = "".join(f"<li><code>{esc(c)}</code></li>" for c in repo.children)
        return f'<p class="muted">Composite repository with children:</p><ul>{items}</ul>'
    if not repo.features:
        return '<p class="muted">No features found in the repository metadata.</p>'
    rows = "".join(f"<tr><td>{esc(f.name)}</td><td><code>{esc(f.id)}</code></td><td>{esc(f.version)}</td></tr>"
                   for f in repo.features)
    return f'<table><thead><tr><th>Feature</th><th>Id</th><th>Version</th></tr></thead><tbody>{rows}</tbody></table>'


@dataclass
class Project:
    folder: str
    title: str
    description: str
    repository: str
    nightly: P2Repo | None
    releases: list[tuple[str, P2Repo]]
    other: list[P2Repo]


def collect_projects(site: Path, repos: dict[str, P2Repo], meta: dict) -> list[Project]:
    projects = []
    for directory in sorted((d for d in site.iterdir() if d.is_dir() and not d.name.startswith((".", "assets"))),
                            key=lambda d: d.name.lower()):
        prefix = directory.name + "/"
        own = {rel: repo for rel, repo in repos.items() if rel.startswith(prefix)}
        if not own:
            continue
        info = meta.get(directory.name, {})
        nightly = own.get(prefix + "nightly/")
        releases = [(v, own[f"{prefix}releases/{v}/"]) for v in release_versions(directory) if f"{prefix}releases/{v}/" in own]
        known = {prefix + "nightly/", prefix + "releases/latest/"} | {f"{prefix}releases/{v}/" for v, _ in releases}
        other = [repo for rel, repo in sorted(own.items()) if rel not in known]
        projects.append(Project(directory.name, info.get("title", directory.name), info.get("description", ""),
                                info.get("repository", ""), nightly, list(reversed(releases)), other))
    return projects


def render_overview(projects: list[Project], site_url: str) -> str:
    cards = []
    for p in projects:
        latest = p.releases[0][0] if p.releases else None
        badges = []
        if latest:
            badges.append(f'<span class="badge rel">release {esc(latest)}</span>')
        if p.nightly:
            badges.append(f'<span class="badge night">nightly {fmt_date(p.nightly.timestamp)}</span>')
        if not latest and not p.nightly:
            badges.append('<span class="badge">archive</span>')
        main_url = (f"{site_url}/{p.folder}/releases/latest/" if latest
                    else f"{site_url}/{p.folder}/nightly/" if p.nightly else "")
        cards.append(f"""<article class="card" data-name="{esc((p.folder + ' ' + p.title + ' ' + p.description).lower())}">
<h2><a href="{esc(p.folder)}/index.html">{esc(p.title)}</a></h2>
<p class="muted">{esc(p.description) or esc(p.folder)}</p>
<div class="badges">{''.join(badges)}</div>
{url_box(main_url) if main_url else ''}
</article>""")
    body = f"""<h1>MDSD.tools Update Site</h1>
<p>Eclipse p2 update sites of the <a href="https://github.com/MDSD-Tools">MDSD-Tools</a> projects.
Add one of the URLs below to <em>Help &rarr; Install New Software&hellip;</em> or to your target platform.
<code>releases/latest/</code> always points to the newest release, <code>nightly/</code> to the latest build of the default branch.</p>
<input id="filter" type="search" placeholder="Filter projects&hellip;" autocomplete="off">
<section class="cards">{''.join(cards)}</section>
<script>
document.getElementById('filter').addEventListener('input', e => {{
  const q = e.target.value.toLowerCase();
  document.querySelectorAll('.card').forEach(c => c.hidden = !c.dataset.name.includes(q));
}});
</script>"""
    return page("MDSD.tools Update Site", body, 0, [("Update Site", "index.html")])


def render_project(p: Project, site_url: str) -> str:
    base = f"{site_url}/{p.folder}"
    parts = [f"<h1>{esc(p.title)}</h1>"]
    if p.description:
        parts.append(f"<p>{esc(p.description)}</p>")
    if p.repository:
        parts.append(f'<p><a href="{esc(p.repository)}">Source repository on GitHub</a></p>')
    if p.releases:
        version, repo = p.releases[0]
        parts.append(f"<h2>Latest release <span class=\"badge rel\">{esc(version)}</span></h2>{url_box(base + '/releases/latest/')}")
        parts.append(feature_table(repo))
    if p.nightly:
        parts.append(f"<h2>Nightly <span class=\"badge night\">{fmt_date(p.nightly.timestamp)}</span></h2>{url_box(base + '/nightly/')}")
        parts.append(feature_table(p.nightly))
    if p.releases:
        rows = "".join(f'<tr><td><a href="releases/{esc(v)}/index.html">{esc(v)}</a></td><td>{fmt_date(r.timestamp)}</td>'
                       f'<td>{url_box(f"{base}/releases/{v}/")}</td></tr>' for v, r in p.releases)
        parts.append(f"<h2>All releases</h2><table><thead><tr><th>Version</th><th>Date</th><th>URL</th></tr></thead><tbody>{rows}</tbody></table>")
    if p.other:
        rows = "".join(f'<tr><td><a href="{esc(r.rel[len(p.folder) + 1:])}index.html">{esc(r.rel[len(p.folder) + 1:])}</a></td>'
                       f'<td>{fmt_date(r.timestamp)}</td><td>{url_box(f"{site_url}/{r.rel}")}</td></tr>' for r in p.other)
        parts.append(f"<h2>Further repositories</h2><table><thead><tr><th>Path</th><th>Date</th><th>URL</th></tr></thead><tbody>{rows}</tbody></table>")
    parts.append('<p><a href="files.html">Browse all files</a></p>')
    return page(p.title, "\n".join(parts), 1, [("Update Site", "../index.html"), (p.title, "index.html")])


def render_listing(directory: Path, site: Path, site_url: str, repos: dict[str, P2Repo]) -> str:
    rel = directory.relative_to(site).as_posix()
    rel = "" if rel == "." else rel + "/"
    depth = rel.count("/")
    crumbs = [("Update Site", "../" * depth + "index.html")]
    acc = ""
    for i, segment in enumerate([s for s in rel.split("/") if s]):
        acc += segment + "/"
        crumbs.append((segment, "../" * (depth - i - 1) + "index.html"))
    rows = ['<tr><td><a href="../index.html">../</a></td><td></td><td></td></tr>'] if rel else []
    for entry in sorted(directory.iterdir(), key=lambda e: (not e.is_dir(), e.name.lower())):
        if entry.name in ("index.html", "files.html", ".generated", ".nojekyll", "CNAME") or entry.name.startswith("."):
            continue
        if entry.is_dir():
            target = "files.html" if (entry / "files.html").exists() and not (entry / "index.html").exists() else "index.html"
            rows.append(f'<tr><td><a href="{esc(entry.name)}/{target}">{esc(entry.name)}/</a></td><td>&ndash;</td><td></td></tr>')
        else:
            stat = entry.stat()
            rows.append(f'<tr><td><a href="{esc(entry.name)}">{esc(entry.name)}</a></td><td>{fmt_size(stat.st_size)}</td>'
                        f'<td>{dt.datetime.fromtimestamp(stat.st_mtime, tz=dt.timezone.utc):%Y-%m-%d}</td></tr>')
    repo = repos.get(rel)
    head = ""
    if repo is not None:
        head = f"<p>This directory is a p2 {'composite ' if repo.composite else ''}repository:</p>{url_box(f'{site_url}/{rel}')}{feature_table(repo)}<h2>Files</h2>"
    body = f"<h1>/{esc(rel)}</h1>{head}<table class=\"files\"><thead><tr><th>Name</th><th>Size</th><th>Date</th></tr></thead><tbody>{''.join(rows)}</tbody></table>"
    return page(f"/{rel}", body, depth, crumbs)


# --------------------------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site", required=True, type=Path, help="copy of the content branch, modified in place")
    parser.add_argument("--assets", required=True, type=Path, help="directory with style.css")
    parser.add_argument("--projects", type=Path, help="projects.json with titles/descriptions")
    parser.add_argument("--paths-lock", type=Path, help="paths that must stay p2 repositories")
    parser.add_argument("--site-url", default=SITE_URL_DEFAULT)
    parser.add_argument("--cname", default="", help="custom domain written to CNAME (empty: none)")
    args = parser.parse_args()

    site: Path = args.site.resolve()
    meta = json.loads(args.projects.read_text(encoding="utf-8")) if args.projects and args.projects.is_file() else {}

    # 1. latest composites
    for project in (d for d in site.iterdir() if d.is_dir() and not d.name.startswith(".")):
        versions = release_versions(project)
        if versions:
            write_latest(project, versions[-1])

    # 2. read all p2 repositories
    repos: dict[str, P2Repo] = {}
    for current, dirs, _files in os.walk(site):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        directory = Path(current)
        if directory != site and is_p2_repo(directory):
            repo = read_repo(directory, site)
            repos[repo.rel] = repo

    # 3. verify the path contract before writing any HTML
    if args.paths_lock and args.paths_lock.is_file():
        required = [line.strip().strip("/") + "/" for line in args.paths_lock.read_text(encoding="utf-8").splitlines()
                    if line.strip() and not line.startswith("#")]
        missing = [p for p in required if p not in repos]
        if missing:
            print("ERROR: these update site paths are required (paths.lock) but missing:", file=sys.stderr)
            for p in missing:
                print(f"  - {p}", file=sys.stderr)
            return 1
        print(f"paths.lock: all {len(required)} required p2 repositories present")

    # 4. HTML
    site_url = args.site_url.rstrip("/")
    projects = collect_projects(site, repos, meta)
    for current, dirs, _files in os.walk(site):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        directory = Path(current)
        if directory == site:
            continue
        target = directory / ("files.html" if (directory / "index.html").exists() else "index.html")
        if target.name == "index.html" or not (directory / "files.html").exists():
            target.write_text(render_listing(directory, site, site_url, repos), encoding="utf-8")
    for p in projects:
        project_dir = site / p.folder
        # the project page replaces the plain listing; the listing stays available as files.html
        listing = project_dir / "index.html"
        if listing.exists():
            listing.rename(project_dir / "files.html")
        (project_dir / "index.html").write_text(render_project(p, site_url), encoding="utf-8")
    (site / "index.html").write_text(render_overview(projects, site_url), encoding="utf-8")

    (site / "assets").mkdir(exist_ok=True)
    shutil.copy2(args.assets / "style.css", site / "assets" / "style.css")
    (site / ".nojekyll").write_text("", encoding="utf-8")
    if args.cname:
        (site / "CNAME").write_text(args.cname + "\n", encoding="utf-8")
    print(f"generated site for {len(projects)} projects, {len(repos)} p2 repositories")
    return 0


if __name__ == "__main__":
    sys.exit(main())
