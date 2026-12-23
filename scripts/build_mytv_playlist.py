#!/usr/bin/env python3
"""Build the MyTV MPD playlist from the working JioTV M3U source.

The upstream playlist contains direct Jio CDN DASH manifests (with short-lived
tokens) and matching ClearKey licenses.  MyTV expects the playlist metadata and
grouping from scripts/mytv_mpd_channels.json, with the stream/DRM lines placed
after each #EXTINF entry.
"""

import argparse
import json
import os
import re
import sys
import urllib.request

UPSTREAM_URL = "https://sxcce.dpdns.org/jtv.m3u"
PLAYLIST_HEADER = (
    '#EXTM3U url-tvg="https://raw.githubusercontent.com/donadhi-kamesh/mytv/main/epg.xml.gz,'
    'https://cdn.jsdelivr.net/gh/donadhi-kamesh/mytv@main/epg.xml.gz"'
)
MIN_CHANNELS = 80


def normalize_name(value):
    return re.sub(r"[\s\u00a0]+", " ", value or "").strip()


def fetch_text(source):
    if os.path.exists(source):
        with open(source, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    req = urllib.request.Request(
        source,
        headers={
            "User-Agent": "Mozilla/5.0 (Linux; Android 10) MyTV-Playlist-Builder",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as response:
        return response.read().decode("utf-8", errors="replace")


def parse_upstream(text):
    entries = {}
    pending_props = []
    pending_opts = []
    pending_http = []
    current = None

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#KODIPROP:"):
            pending_props.append(line)
        elif line.startswith("#EXTVLCOPT:"):
            pending_opts.append(line)
        elif line.startswith("#EXTHTTP:"):
            pending_http.append(line)
        elif line.startswith("#EXTINF:"):
            name = normalize_name(line.rsplit(",", 1)[-1])
            current = {
                "name": name,
                "props": pending_props,
                "opts": pending_opts,
                "http": pending_http,
            }
            pending_props, pending_opts, pending_http = [], [], []
        elif line.startswith("http") and current is not None:
            current["url"] = line
            entries.setdefault(current["name"], []).append(current)
            current = None

    return entries


def pick_mpd_entry(entries):
    for entry in entries or []:
        url = entry.get("url", "")
        props = entry.get("props", [])
        if ".mpd" in url and any("license_key=" in prop for prop in props):
            return entry
    return None


def build_playlist(template, upstream_text):
    entries = parse_upstream(upstream_text)
    active = [item for item in template if item.get("source")]
    output = [PLAYLIST_HEADER]
    rendered = 0
    missing = []
    groups = {}

    for item in active:
        source_name = normalize_name(item["source"])
        entry = pick_mpd_entry(entries.get(source_name))
        if not entry:
            missing.append((item["source"], item["extinf"].rsplit(",", 1)[-1].strip()))
            continue

        props = list(entry.get("props", []))
        opts = list(entry.get("opts", []))
        http_headers = list(entry.get("http", []))
        if not any("license_type=" in prop for prop in props):
            props.insert(0, "#KODIPROP:inputstream.adaptive.license_type=com.clearkey.alpha")
        if not opts:
            opts.append("#EXTVLCOPT:http-user-agent=plaYtv/7.1.4 (Linux;Android 10) 1.0")
        if not http_headers:
            raise RuntimeError(f"Missing request headers for {source_name}")
        if not any("license_key=" in prop for prop in props):
            raise RuntimeError(f"Missing ClearKey license for {source_name}")

        output.append(item["extinf"])
        output.append("#KODIPROP:inputstream.adaptive.manifest_type=mpd")
        output.extend(props)
        output.extend(opts)
        output.extend(http_headers)
        output.append(entry["url"])
        rendered += 1

        match = re.search(r'group-title="([^"]*)"', item["extinf"])
        group = match.group(1) if match else "Unknown"
        groups[group] = groups.get(group, 0) + 1

    if rendered < MIN_CHANNELS:
        raise RuntimeError(f"Only {rendered} channels rendered (minimum {MIN_CHANNELS})")

    return "\n".join(output) + "\n", rendered, groups, missing


def main():
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", default=UPSTREAM_URL, help="Upstream JioTV M3U URL or local file")
    parser.add_argument(
        "--template",
        default=os.path.join(repo_root, "scripts", "mytv_mpd_channels.json"),
        help="Channel metadata/order template JSON",
    )
    parser.add_argument(
        "--output",
        default=os.path.join(repo_root, "jiotv-webos-mpd.m3u"),
        help="Output playlist path",
    )
    args = parser.parse_args()

    with open(args.template, "r", encoding="utf-8") as f:
        template = json.load(f)

    upstream_text = fetch_text(args.source)
    if "#EXTM3U" not in upstream_text or "#EXTINF" not in upstream_text:
        raise RuntimeError("Upstream response is not a valid M3U playlist")

    playlist, rendered, groups, missing = build_playlist(template, upstream_text)
    output_path = args.output
    tmp_path = output_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(playlist)
    os.replace(tmp_path, output_path)

    print(f"Wrote {rendered} channels to {output_path}")
    print("Groups: " + ", ".join(f"{name}={count}" for name, count in sorted(groups.items())))
    if missing:
        print(
            "Skipped unavailable source channels: "
            + ", ".join(f"{display} ({source})" for source, display in missing),
            file=sys.stderr,
        )
    for item in template:
        if not item.get("source"):
            print(f"Template-disabled channel: {item['extinf'].rsplit(',', 1)[-1].strip()}")


if __name__ == "__main__":
    main()
