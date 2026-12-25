#!/usr/bin/env python3
"""Build the MyTV MPD playlist from the working JioTV M3U sources.

The upstream playlist contains direct Jio CDN DASH manifests (with short-lived
tokens) and matching ClearKey licenses.  MyTV expects the playlist metadata and
grouping from scripts/mytv_mpd_channels.json, with the stream/DRM lines placed
after each #EXTINF entry.

Two extra sources are used for channels absent from the main upstream:
  * zmhd JioTV playlist supplies the Zee Telugu HD / Zee Thirai HD BTS MPDs
    with fresh tokens and ClearKey keys.
  * Two channels that only have verified live HLS relays are included with
    #KODIPROP:inputstream.adaptive.manifest_type=mpd so MyTV routes them
    through its Shaka path; Shaka's bundled HLS parser plays the relay through
    MyTV's local proxy.

If an upstream temporarily fails or a channel is missing, the previously
generated entry in the output playlist is retained so the playlist always keeps
the full channel count.
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

UPSTREAM_URL = "https://sxcce.dpdns.org/jtv.m3u"
SUPPLEMENTAL_URLS = {
    "zmhd": "https://raw.githubusercontent.com/zmhd-cpu/m3uplaylist/main/jiotvplus.m3u",
}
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


def split_pipe_url(line):
    """Split Kodi-style ``url|header=value&header=value`` lines."""
    url_part, sep, header_part = line.partition("|")
    url = url_part.strip()
    if not sep:
        return url, []

    opts = []
    http_headers = {}
    for key, value in urllib.parse.parse_qsl(header_part.strip(), keep_blank_values=True):
        key_norm = key.strip().lower()
        value = value.strip()
        if not value:
            continue
        if key_norm in ("user-agent", "http-user-agent", "ua"):
            opts.append("#EXTVLCOPT:http-user-agent=" + value)
        elif key_norm in ("cookie", "referer", "referrer", "origin"):
            header_name = {
                "referer": "referer",
                "referrer": "referer",
                "origin": "origin",
            }.get(key_norm, key_norm)
            http_headers[header_name] = value
    http_lines = ["#EXTHTTP:" + json.dumps(http_headers, separators=(",", ":"))] if http_headers else []
    return url, opts + http_lines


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
            url, pipe_lines = split_pipe_url(line)
            # Metadata lines may appear before the #EXTINF (some playlists) or
            # between the #EXTINF and the URL (standard Kodi-style playlists).
            if pending_props:
                current["props"] = list(current.get("props", [])) + pending_props
                pending_props = []
            if pending_opts:
                current["opts"] = list(current.get("opts", [])) + pending_opts
                pending_opts = []
            if pending_http:
                current["http"] = list(current.get("http", [])) + pending_http
                pending_http = []
            if pipe_lines:
                opts = list(current.get("opts", []))
                http_headers = list(current.get("http", []))
                for extra in pipe_lines:
                    if extra.startswith("#EXTVLCOPT:"):
                        opts.append(extra)
                    elif extra.startswith("#EXTHTTP:"):
                        http_headers.append(extra)
                current["opts"] = opts
                current["http"] = http_headers
            current["url"] = url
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


def parse_existing_blocks(text):
    """Map display name -> rendered playlist lines from the previous output."""
    blocks = {}
    current_name = None
    current_lines = []
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            if current_name is not None:
                blocks[current_name] = current_lines
            current_name = line.rsplit(",", 1)[-1].strip()
            current_lines = [line]
        elif current_name is not None:
            current_lines.append(line)
    if current_name is not None:
        blocks[current_name] = current_lines
    return blocks


def is_token_fresh(url, min_ttl_seconds=60):
    """Return False when a URL carries an __hdnea__ exp timestamp already expired/near-expiry."""
    match = re.search(r"exp=(\d+)", url or "")
    if not match:
        return True
    return int(match.group(1)) > (int(time.time()) + min_ttl_seconds)


def is_url_live(url, opts, http_headers, timeout=6):
    """Lightweight GET check for channels with a configured fallback_static."""
    headers = {"User-Agent": "plaYtv/7.1.4 (Linux;Android 10) 1.0"}
    for opt in opts or []:
        if opt.startswith("#EXTVLCOPT:http-user-agent="):
            headers["User-Agent"] = opt.split("=", 1)[1].strip()
    for line in http_headers or []:
        if line.startswith("#EXTHTTP:"):
            try:
                headers.update(json.loads(line.split(":", 1)[1].strip()))
            except Exception:
                pass
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def render_static(item, override_static=None):
    static = override_static if override_static is not None else (item.get("static") or {})
    url = (static.get("url") or "").strip()
    if not url:
        raise RuntimeError("Static entry missing URL: " + item.get("extinf", ""))
    props = list(static.get("props") or [])
    if not any("manifest_type=" in prop for prop in props):
        props.insert(0, "#KODIPROP:inputstream.adaptive.manifest_type=mpd")
    opts = list(static.get("opts") or [])
    http_headers = list(static.get("http") or [])
    return [item["extinf"]] + props + opts + http_headers + [url]


def build_playlist(template, upstream_entries, previous_text):
    previous_blocks = parse_existing_blocks(previous_text)
    output = [PLAYLIST_HEADER]
    rendered = 0
    fallback_used = []
    missing = []
    groups = {}

    for item in template:
        display = item["extinf"].rsplit(",", 1)[-1].strip()
        lines = None

        if item.get("static"):
            lines = render_static(item)
        else:
            source = item.get("source")
            if not source:
                missing.append((display, "no source configured"))
            else:
                upstream_name = item.get("upstream") or "sxcce"
                entries = upstream_entries.get(upstream_name, {})
                source_name = normalize_name(source)
                entry = pick_mpd_entry(entries.get(source_name))
                fallback_static = item.get("fallback_static")
                entry_usable = bool(entry and is_token_fresh(entry.get("url", "")))
                if entry_usable and fallback_static:
                    entry_usable = is_url_live(
                        entry["url"], entry.get("opts", []), entry.get("http", [])
                    )
                if entry_usable:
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
                    lines = [item["extinf"], "#KODIPROP:inputstream.adaptive.manifest_type=mpd"]
                    lines.extend(props)
                    lines.extend(opts)
                    lines.extend(http_headers)
                    lines.append(entry["url"])
                elif fallback_static:
                    lines = render_static(item, fallback_static)
                    fallback_used.append(display + " (live relay)")
                elif entry:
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
                    lines = [item["extinf"], "#KODIPROP:inputstream.adaptive.manifest_type=mpd"]
                    lines.extend(props)
                    lines.extend(opts)
                    lines.extend(http_headers)
                    lines.append(entry["url"])
                    fallback_used.append(display + " (expired upstream)")
                else:
                    missing.append((display, source))

        if lines is None:
            fallback = previous_blocks.get(display)
            if fallback:
                lines = fallback
                fallback_used.append(display)
                if missing and missing[-1][0] == display:
                    missing.pop()
            else:
                continue

        output.extend(lines)
        rendered += 1
        match = re.search(r'group-title="([^"]*)"', item["extinf"])
        group = match.group(1) if match else "Unknown"
        groups[group] = groups.get(group, 0) + 1

    if rendered != len(template):
        raise RuntimeError(
            f"Rendered {rendered} channels but template requires {len(template)}; "
            f"missing: {missing}"
        )
    if rendered < MIN_CHANNELS:
        raise RuntimeError(f"Only {rendered} channels rendered (minimum {MIN_CHANNELS})")

    return "\n".join(output) + "\n", rendered, groups, missing, fallback_used


def read_optional_text(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def main():
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", default=UPSTREAM_URL, help="Upstream JioTV M3U URL or local file")
    parser.add_argument(
        "--zmhd-source",
        default=SUPPLEMENTAL_URLS["zmhd"],
        help="Supplemental JioTV M3U with Zee BTS entries",
    )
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

    sources = {
        "sxcce": args.source,
        "zmhd": args.zmhd_source,
    }
    upstream_texts = {}
    for name, source in sources.items():
        try:
            upstream_texts[name] = fetch_text(source)
        except Exception as exc:
            print(f"Warning: could not fetch {name} source: {exc}", file=sys.stderr)
            upstream_texts[name] = ""

    upstream_entries = {}
    for name, text in upstream_texts.items():
        if "#EXTM3U" not in text or "#EXTINF" not in text:
            print(f"Warning: {name} source is not a valid M3U playlist", file=sys.stderr)
            upstream_entries[name] = {}
            continue
        upstream_entries[name] = parse_upstream(text)

    previous_text = read_optional_text(args.output)
    playlist, rendered, groups, missing, fallback_used = build_playlist(
        template, upstream_entries, previous_text
    )
    output_path = args.output
    tmp_path = output_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(playlist)
    os.replace(tmp_path, output_path)

    print(f"Wrote {rendered} channels to {output_path}")
    print("Groups: " + ", ".join(f"{name}={count}" for name, count in sorted(groups.items())))
    if fallback_used:
        print("Reused previous entries for: " + ", ".join(fallback_used), file=sys.stderr)
    if missing:
        print(
            "Skipped unavailable source channels: " + ", ".join(str(x) for x in missing),
            file=sys.stderr,
        )


if __name__ == "__main__":
    main()
