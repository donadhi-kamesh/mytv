#!/usr/bin/env python3
"""Build a slim, CORS-friendly epg.xml.gz for MyTV playlists using stdlib only."""

from concurrent.futures import ThreadPoolExecutor, as_completed
import datetime
import gzip
import os
import re
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape

PLAYLIST_FILES = ["jiotv-webos-mpd.m3u", "jiotv-webos.m3u"]
OUTPUT_FILE = "epg.xml.gz"

# Ordered by schedule accuracy & Indian OTT/DTH coverage
EPG_SOURCES = [
    {
        "name": "airtelxstream",
        "urls": [
            "https://cdn.jsdelivr.net/gh/rajveer-mahida-groovy/india-epg-guides@main/guides/airtelxstream.in.xml.gz",
            "https://raw.githubusercontent.com/rajveer-mahida-groovy/india-epg-guides/main/guides/airtelxstream.in.xml.gz",
        ],
        "detect_dish_ist": False,
    },
    {
        "name": "epgshare_in4",
        "urls": [
            "https://epgshare01.online/epgshare01/epg_ripper_IN4.xml.gz",
        ],
        "detect_dish_ist": False,
    },
    {
        "name": "dishtv",
        "urls": [
            "https://cdn.jsdelivr.net/gh/rajveer-mahida-groovy/india-epg-guides@main/guides/dishtv.in.xml.gz",
            "https://raw.githubusercontent.com/rajveer-mahida-groovy/india-epg-guides/main/guides/dishtv.in.xml.gz",
        ],
        "detect_dish_ist": False,
    },
    {
        "name": "epgshare_in1",
        "urls": [
            "https://epgshare01.online/epgshare01/epg_ripper_IN1.xml.gz",
        ],
        "detect_dish_ist": False,
    },
    {
        "name": "ganesht2305",
        "urls": [
            "https://ganesht2305.github.io/india-epg/epg.xml.gz",
            "https://cdn.jsdelivr.net/gh/GaneshT2305/india-epg@main/epg.xml.gz",
        ],
        "detect_dish_ist": True,
    },
    {
        "name": "mitthu786",
        "urls": [
            "https://mitthu786.github.io/tvepg/epg.xml.gz",
            "https://cdn.jsdelivr.net/gh/mitthu786/tvepg@main/epg.xml.gz",
        ],
        "detect_dish_ist": False,
    },
]

CHANNEL_ALIASES = {
    "dd5 podhigai": ["dd tamil", "dd podhigai", "podhigai"],
    "abn andhra jyothy": ["abn telugu news", "abn andhra jyothi", "abn"],
    "kalaignar seithigal": ["seithigal", "kalaignar seithigal"],
    "news18 tamil nadu": ["news 18 tamilnadu", "news18 tamilnadu"],
    "gemini music telugu": ["sun gemini music", "gemini music"],
    "nick junior fhd telugu": ["nick jr", "nick junior"],
    "etv music": ["etv music"],
    "thanthi tv": ["thanthi tv", "thanthi"],
    "abp nadu": ["abp nadu"],
    "zee telugu news": ["zee telugu news", "zee news telugu"],
}


def canon_name(name):
    s = (name or "").lower()
    s = s.replace("jyothy", "jyothi").replace("thalimurai", "thalaimurai")
    s = re.sub(r"\bdd5\b", "dd", s)
    s = re.sub(r"\bnat\s+geo\b", "national geographic", s)
    s = re.sub(r"\btv5\s+news\b", "tv5 telugu", s)
    s = re.sub(r"\bnews\s*18\b", "news18", s)
    s = re.sub(r"\btamil\s*nadu\b", "tamilnadu", s)
    s = re.sub(r"\bj\s*movies?\b", "j movies", s)
    s = re.sub(r"[-–—]+", " ", s)
    s = re.sub(r"\bdolby\s+vision\b", " ", s)
    s = re.sub(r"\b(fhd|uhd|hd|sd|tv|channel|24x7|24/7)\b", " ", s)
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return s


def strip_brand(s):
    return re.sub(r"^(sun|star)\s+", "", s).strip()


def strip_lang(s):
    return re.sub(r"\s+", " ", re.sub(r"\b(telugu|tamil|english|hindi)\b", " ", s)).strip()


def region_rank(epg_id):
    cid = (epg_id or "").lower()
    if re.search(r"\.in(@|$)", cid):
        return 3
    if re.search(r"\.(my|sg|uk|us|ca|au|ae|za)(@|$)", cid) or re.search(r"(malaysia|singapore|usa|uk|middleeast)", cid):
        return 0
    return 2


def quality_rank(epg_id, want_hd):
    cid = (epg_id or "").lower()
    is_hd = "@hd" in cid or ".hd." in cid
    is_sd = "@sd" in cid
    if want_hd:
        return 2 if is_hd else (0 if is_sd else 1)
    return 2 if is_sd else (0 if is_hd else 1)


def parse_playlists(repo_root):
    seen = set()
    channels = []
    for rel in PLAYLIST_FILES:
        path = os.path.join(repo_root, rel)
        if not os.path.exists(path):
            continue
        with open(path, "r", encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line.startswith("#EXTINF:"):
                    continue
                sep = line.rfind(",")
                if sep == -1:
                    continue
                attrs = line[:sep]
                name = line[sep + 1 :].strip()
                if not name:
                    continue
                key = name.lower()
                if key in seen:
                    continue
                seen.add(key)
                m_id = re.search(r'\btvg-id="([^"]+)"', attrs, re.I)
                m_name = re.search(r'\btvg-name="([^"]+)"', attrs, re.I)
                m_grp = re.search(r'\bgroup-title="([^"]+)"', attrs, re.I)
                tvg_id = m_id.group(1).strip() if m_id else ""
                tvg_name = m_name.group(1).strip() if m_name else ""
                group = m_grp.group(1).strip() if m_grp else ""
                out_id = tvg_id or ("mytv." + re.sub(r"[^a-z0-9]+", "-", key).strip("-"))
                channels.append({
                    "out_id": out_id,
                    "tvg_id": tvg_id,
                    "tvg_name": tvg_name,
                    "name": name,
                    "group": group,
                })
    return channels


def parse_xmltv_time(raw, force_ist=False):
    m = re.match(r"^(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})(?:\s*([+-])(\d{2})(\d{2}))?", raw or "")
    if not m:
        return 0
    dt = datetime.datetime(
        int(m.group(1)), int(m.group(2)), int(m.group(3)),
        int(m.group(4)), int(m.group(5)), int(m.group(6)),
        tzinfo=datetime.timezone.utc,
    )
    ts = dt.timestamp()
    if force_ist and (not m.group(7) or (m.group(7) == "+" and m.group(8) == "00" and m.group(9) == "00")):
        return ts - 330 * 60
    if m.group(7):
        offset_min = int(m.group(8)) * 60 + int(m.group(9))
        ts += (-offset_min if m.group(7) == "+" else offset_min) * 60
    return ts


def fmt_xmltv_utc(ts):
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).strftime("%Y%m%d%H%M%S +0000")


def fetch_source(source):
    for url in source["urls"]:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "MyTV-EPG-Builder/1.0"})
            with urllib.request.urlopen(req, timeout=25) as r:
                raw = r.read()
            if raw[:2] == b"\x1f\x8b":
                data = gzip.decompress(raw)
            else:
                data = raw
            if len(data) > 500:
                return source["name"], source["detect_dish_ist"], data
        except Exception as exc:
            print(f"[{source['name']}] fetch failed ({url}): {exc}", file=sys.stderr)
    return source["name"], source["detect_dish_ist"], None


def index_source(name, detect_dish_ist, xml_bytes, channels, now_ts):
    exact_map = {}
    canon_map = {}
    nobrand_map = {}
    nolang_map = {}
    seen_dish = False
    seen_airtel = False
    fake_ist_ids = set()

    def push(mp, k, cid):
        if not k:
            return
        lst = mp.setdefault(k, [])
        if cid not in lst:
            lst.append(cid)

    # Pass 1: channel elements
    # Stream-parse with iterparse to stay fast and low-memory
    import io
    progs_by_id = {}
    min_stop = now_ts - 2 * 3600
    max_start = now_ts + 48 * 3600
    candidates = None
    wanted_ids = None

    def build_candidates():
        def rank_ids(arr, want_hd):
            if not arr or len(arr) <= 1:
                return arr or []
            return sorted(arr, key=lambda cid: (region_rank(cid), quality_rank(cid, want_hd)), reverse=True)

        cand_list = []
        wanted = set()
        for ch in channels:
            want_hd = bool(re.search(r"\b(hd|fhd|uhd|4k)\b", ch["name"], re.I))
            tiers = []
            if ch["tvg_id"]:
                tiers.append([ch["tvg_id"]])
            names_to_try = [n for n in [ch["tvg_name"], ch["name"]] if n]
            for n in names_to_try:
                low = n.lower().strip()
                c = canon_name(n)
                nb = strip_brand(c)
                nl = strip_lang(c)
                nbl = strip_brand(nl)
                grp = ch["group"].lower()
                is_news = "news" in c.split()
                tiers.extend([
                    rank_ids(exact_map.get(low), want_hd),
                    rank_ids(canon_map.get(c), want_hd),
                    rank_ids(canon_map.get((c + " " + grp).strip()), want_hd) if grp else [],
                    rank_ids(nobrand_map.get(nb), want_hd),
                    [] if is_news else rank_ids(canon_map.get(nl), want_hd),
                    [] if is_news else rank_ids(nobrand_map.get(nbl), want_hd),
                    [] if is_news else rank_ids(nolang_map.get(nbl), want_hd),
                ])
                for alias in CHANNEL_ALIASES.get(low, []) + CHANNEL_ALIASES.get(c, []):
                    ac = canon_name(alias)
                    tiers.append(rank_ids(exact_map.get(alias.lower()), want_hd))
                    tiers.append(rank_ids(canon_map.get(ac), want_hd))
            ordered = []
            for arr in tiers:
                for cid in arr:
                    if cid not in ordered:
                        ordered.append(cid)
                        wanted.add(cid)
            if ordered:
                cand_list.append((ch, ordered))
        return cand_list, wanted

    for event, elem in ET.iterparse(io.BytesIO(xml_bytes), events=("end",)):
        tag = elem.tag
        if tag == "channel":
            cid = elem.attrib.get("id", "").strip()
            if cid:
                if detect_dish_ist:
                    if cid.startswith("dishtv_"):
                        seen_dish = True
                    if cid.startswith("airtel_"):
                        seen_airtel = True
                    if seen_dish and not seen_airtel and not cid.startswith(("Astro", "SunTVMalaysia")):
                        fake_ist_ids.add(cid)
                for dn in elem.findall("display-name"):
                    cname = (dn.text or "").strip()
                    if not cname:
                        continue
                    c = canon_name(cname)
                    push(exact_map, cname.lower(), cid)
                    push(canon_map, c, cid)
                    push(nobrand_map, strip_brand(c), cid)
                    push(nolang_map, strip_brand(strip_lang(c)), cid)
            elem.clear()
        elif tag == "programme":
            if candidates is None:
                candidates, wanted_ids = build_candidates()
            cid = elem.attrib.get("channel", "").strip()
            if cid and cid in wanted_ids:
                is_fake_ist = detect_dish_ist and (cid in fake_ist_ids)
                start_ts = parse_xmltv_time(elem.attrib.get("start", ""), is_fake_ist)
                stop_ts = parse_xmltv_time(elem.attrib.get("stop", ""), is_fake_ist)
                if start_ts and stop_ts and stop_ts > min_stop and start_ts < max_start:
                    title = ""
                    for t in elem.findall("title"):
                        txt = (t.text or "").strip()
                        if txt and (not title or t.attrib.get("lang", "").lower() == "en"):
                            title = txt
                            if t.attrib.get("lang", "").lower() == "en":
                                break
                    if title:
                        desc = ""
                        for d in elem.findall("desc"):
                            txt = (d.text or "").strip()
                            if txt and (not desc or d.attrib.get("lang", "").lower() == "en"):
                                desc = txt
                                if d.attrib.get("lang", "").lower() == "en":
                                    break
                        progs_by_id.setdefault(cid, []).append((start_ts, stop_ts, title, desc))
            elem.clear()

    if candidates is None:
        return {}

    matched = {}
    for ch, ids in candidates:
        for cid in ids:
            plist = progs_by_id.get(cid)
            if not plist:
                continue
            # Require at least one programme active now or starting in the next 12h
            if not any(sp > now_ts and st < now_ts + 12 * 3600 for st, sp, _, _ in plist):
                continue
            plist.sort(key=lambda x: x[0])
            matched[ch["name"].lower()] = {
                "source": name,
                "src_id": cid,
                "programmes": plist,
            }
            break
    return matched


def main():
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    channels = parse_playlists(repo_root)
    if not channels:
        print("No channels found in playlists.", file=sys.stderr)
        return 1

    now_ts = time.time()
    fetched = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {pool.submit(fetch_source, src): src["name"] for src in EPG_SOURCES}
        for fut in as_completed(futures):
            name, detect_dish, data = fut.result()
            if data:
                fetched[name] = (detect_dish, data)

    remaining = list(channels)
    results = {}
    for src in EPG_SOURCES:
        if not remaining:
            break
        item = fetched.get(src["name"])
        if not item:
            continue
        detect_dish, data = item
        found = index_source(src["name"], detect_dish, data, remaining, now_ts)
        next_remaining = []
        for ch in remaining:
            k = ch["name"].lower()
            if k in found:
                results[k] = found[k]
            else:
                next_remaining.append(ch)
        remaining = next_remaining
        print(f"[{src['name']}] matched {len(found)} channels ({len(remaining)} remaining)")

    # Write slim XMLTV
    out_lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<tv generator-info-name="MyTV-EPG-Builder">',
    ]
    prog_lines = []
    for ch in channels:
        k = ch["name"].lower()
        res = results.get(k)
        if not res:
            continue
        out_id = escape(ch["out_id"], {'"': "&quot;"})
        disp = escape(ch["name"])
        out_lines.append(f'  <channel id="{out_id}"><display-name>{disp}</display-name></channel>')
        for st, sp, title, desc in res["programmes"]:
            st_s = fmt_xmltv_utc(st)
            sp_s = fmt_xmltv_utc(sp)
            t_esc = escape(title)
            if desc:
                d_esc = escape(desc)
                prog_lines.append(
                    f'  <programme start="{st_s}" stop="{sp_s}" channel="{out_id}">'
                    f'<title lang="en">{t_esc}</title><desc lang="en">{d_esc}</desc></programme>'
                )
            else:
                prog_lines.append(
                    f'  <programme start="{st_s}" stop="{sp_s}" channel="{out_id}">'
                    f'<title lang="en">{t_esc}</title></programme>'
                )

    out_lines.extend(prog_lines)
    out_lines.append("</tv>\n")
    xml_bytes = "\n".join(out_lines).encode("utf-8")
    gz_bytes = gzip.compress(xml_bytes, compresslevel=9, mtime=0)

    out_path = os.path.join(repo_root, OUTPUT_FILE)
    with open(out_path, "wb") as f:
        f.write(gz_bytes)

    print(
        f"Wrote {OUTPUT_FILE}: {len(results)}/{len(channels)} channels, "
        f"{len(prog_lines)} programmes, {len(gz_bytes)} bytes gzipped"
    )
    if remaining:
        print("Unmatched:", ", ".join(ch["name"] for ch in remaining))
    return 0


if __name__ == "__main__":
    sys.exit(main())
