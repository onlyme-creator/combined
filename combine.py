#!/usr/bin/env python3
"""
combine.py — merges finished playlists + guides from several repos into one.

Sources (edit below):
  Mirror — every channel and live event
  myt1   — your extra channels (24-7 / Pluto / famelack list) that Mirror does not have,
           plus backup streams for ESPN / ESPN2 / ESPNU / NFL Network (added as "(Alt)")
  A channel that is already in an earlier source (same name) is skipped.
Outputs: playlist.m3u, epg.xml, epg.xml.gz, report.txt
Runs on GitHub Actions — nothing to run on your desktop.
"""

import datetime
import gzip
import io
import os
import re
import sys
import xml.etree.ElementTree as ET

import requests

# ─────────────────────────────────────────────────────────────────────────────
# 1.  SOURCES  — order = priority (first one wins when a channel appears twice)
# ─────────────────────────────────────────────────────────────────────────────

PLAYLIST_SOURCES = [
    # (name, raw playlist URL, filter)   filter = None keeps everything
    ("Mirror", "https://raw.githubusercontent.com/onlyme-creator/mirror/refs/heads/main/playlist.m3u", None),

    # myt1 now holds only the channels you want from it, so everything is kept.
    # Safety: entries on providers with dead/expired logins are never copied.
    ("myt1", "https://raw.githubusercontent.com/onlyme-creator/myt1/refs/heads/main/playlist.m3u", {
        "exclude_hosts": ["rocketdns.info", "kstv.us"],
    }),
    # ← add more ("Name", "raw playlist URL", filter-or-None) lines here
]

EPG_SOURCES = [
    ("Mirror", "https://raw.githubusercontent.com/onlyme-creator/mirror/main/epg.xml.gz"),
    ("myt1",   "https://raw.githubusercontent.com/onlyme-creator/myt1/refs/heads/main/shrunk_epg.xml"),
    # ← add more ("Name", "raw EPG URL") lines here (.xml or .xml.gz)
]

# Channels where a second source's DIFFERENT stream is kept as "(Alt)".
# Every other duplicate is dropped (first source wins).
ALT_CHANNELS = ["ESPN", "ESPN2", "ESPNU", "NFL Network"]
MAX_ALTS     = 2

# ─────────────────────────────────────────────────────────────────────────────
# 2.  SETTINGS
# ─────────────────────────────────────────────────────────────────────────────

# Only these two categories appear in the finished playlist.
TV_GROUP     = "TV"
LIVE_GROUP   = "Live Events"

OUT_PLAYLIST = "playlist.m3u"
OUT_EPG      = "epg.xml"
OUT_EPG_GZ   = "epg.xml.gz"
OUT_REPORT   = "report.txt"
TIMEOUT      = 90
MIN_ENTRIES  = 50     # safety net: fewer than this → keep the previous files

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                         "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"}
LOG = []   # (kind, name, status)

# ─────────────────────────────────────────────────────────────────────────────
# 3.  HELPERS
# ─────────────────────────────────────────────────────────────────────────────

def fetch(kind, name, url):
    last = ""
    for _ in range(2):
        try:
            r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
            r.raise_for_status()
            data = r.content
            if url.endswith(".gz") or data[:2] == b"\x1f\x8b":
                data = gzip.decompress(data)
            LOG.append((kind, name, "OK"))
            return data
        except Exception as exc:
            last = f"{type(exc).__name__}: {str(exc)[:70]}"
    print(f"  [WARN] {name} {kind}: {last}")
    LOG.append((kind, name, f"FAILED ({last})"))
    return None


# Programmes that ended more than a day ago are useless; skipping them also
# stops an out-of-date guide source from padding epg.xml.
CUTOFF = (datetime.datetime.now(datetime.timezone.utc)
          - datetime.timedelta(hours=24)).strftime("%Y%m%d%H%M%S")


def already_over(stop):
    return bool(stop) and stop[:14] < CUTOFF


def norm(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())


def attr(line, name):
    m = re.search(rf'{name}="([^"]*)"', line)
    return m.group(1) if m else ""


def disp(line):
    return line.rsplit(",", 1)[-1].strip() if "," in line else ""


def set_group(extinf, group):
    if 'group-title="' in extinf:
        return re.sub(r'group-title="[^"]*"', f'group-title="{group}"', extinf, count=1)
    return re.sub(r"^(#EXTINF:\S+)", rf'\g<1> group-title="{group}"', extinf, count=1)


FILTER_LOG = {}   # source name -> {"kept": [...], "skipped": [...]}


def keep_entry(e, rule):
    if not rule:
        return True
    url = e["url"].lower()
    if any(h in url for h in rule.get("exclude_hosts", [])):
        return False
    if not any(k in rule for k in ("hosts", "id_regex", "name_regex", "names")):
        return True
    if any(h in url for h in rule.get("hosts", [])):
        return True
    if rule.get("id_regex") and re.search(rule["id_regex"], e["id"]):
        return True
    if rule.get("name_regex") and re.search(rule["name_regex"], e["name"], re.I):
        return True
    return norm(e["name"]) in {norm(n) for n in rule.get("names", [])}


from urllib.parse import quote


def parse_playlist(text):
    """Yield dicts: extinf line, option lines, stream url (converting #EXTVLCOPT headers to | pipes)."""
    lines = [l.strip() for l in text.splitlines()]
    i = 0
    while i < len(lines):
        if not lines[i].startswith("#EXTINF"):
            i += 1
            continue
        extinf, opts, pipe_headers, url = lines[i], [], [], ""
        j = i + 1
        while j < len(lines):
            l = lines[j]
            if not l:
                j += 1
            elif l.startswith("#EXTINF"):
                break
            elif l.startswith("#EXTVLCOPT:"):
                opt = l.split(":", 1)[1]
                if opt.startswith("http-referrer="):
                    val = quote(opt.split("=", 1)[1], safe=":/")
                    pipe_headers.append(f"Referer={val}")
                elif opt.startswith("http-origin="):
                    val = quote(opt.split("=", 1)[1], safe=":/")
                    pipe_headers.append(f"Origin={val}")
                elif opt.startswith("http-user-agent="):
                    val = quote(opt.split("=", 1)[1], safe="")
                    pipe_headers.append(f"User-Agent={val}")
                else:
                    opts.append(l)
                j += 1
            elif l.startswith("#"):
                opts.append(l)
                j += 1
            else:
                url = l
                j += 1
                break
        if url:
            if pipe_headers and "|" not in url:
                url = url + "|" + "&".join(pipe_headers)
            yield {"extinf": extinf, "opts": opts, "url": url,
                   "id": attr(extinf, "tvg-id"), "name": disp(extinf)}
        i = j


# ─────────────────────────────────────────────────────────────────────────────
# 4.  COMBINE PLAYLISTS
# ─────────────────────────────────────────────────────────────────────────────

def combine_playlists():
    entries, by_key = [], {}
    added = {}
    alt_norm = {norm(n) for n in ALT_CHANNELS}
    names_seen = set()
    for name, url, rule in PLAYLIST_SOURCES:
        prev_names = set(names_seen)   # names from EARLIER sources only
        print(f"[INFO] playlist: {name}")
        data = fetch("playlist", name, url)
        added[name] = 0
        FILTER_LOG[name] = {"kept": [], "skipped": []}
        if data is None:
            continue
        for e in parse_playlist(data.decode("utf-8", errors="replace")):
            if not keep_entry(e, rule):
                FILTER_LOG[name]["skipped"].append(e["name"])
                continue
            if norm(e["name"]) in prev_names and norm(e["name"]) not in alt_norm:
                FILTER_LOG[name]["skipped"].append(e["name"] + " (already in an earlier source)")
                continue
            FILTER_LOG[name]["kept"].append(e["name"])
            names_seen.add(norm(e["name"]))
            e["extinf"] = re.sub(r'\s*tvg-chno="[^"]*"', "", e["extinf"])  # numbers clash between repos
            is_live = attr(e["extinf"], "group-title").strip().lower() == LIVE_GROUP.lower()
            e["extinf"] = set_group(e["extinf"], LIVE_GROUP if is_live else TV_GROUP)
            key = (e["id"], norm(e["name"]))
            if key not in by_key:
                by_key[key] = [e]
                entries.append(e)
                added[name] += 1
            elif norm(e["name"]) in alt_norm:
                group = by_key[key]
                if all(e["url"] != g["url"] for g in group) and len(group) <= MAX_ALTS:
                    label = "(Alt)" if len(group) == 1 else f"(Alt {len(group)})"
                    # same tvg-id on purpose, so the guide still works on the alt
                    e["extinf"] = e["extinf"].rsplit(",", 1)[0] + f",{e['name']} {label}"
                    group.append(e)
                    entries.append(e)
                    added[name] += 1
    entries.sort(key=lambda e: attr(e["extinf"], "group-title") == LIVE_GROUP)  # TV first, then Live Events
    return entries, added


def write_playlist(entries):
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    header = "#EXTM3U"
    if "/" in repo:
        owner, rname = repo.split("/", 1)
        header += f' x-tvg-url="https://{owner.lower()}.github.io/{rname}/epg.xml.gz"'
    with open(OUT_PLAYLIST, "w", encoding="utf-8") as fh:
        fh.write(header + "\n")
        for e in entries:
            fh.write(e["extinf"] + "\n")
            for o in e["opts"]:
                fh.write(o + "\n")
            fh.write(e["url"] + "\n")

# ─────────────────────────────────────────────────────────────────────────────
# 5.  COMBINE GUIDES (only channels that are in the combined playlist)
# ─────────────────────────────────────────────────────────────────────────────

def combine_epg(wanted):
    chans, progs, seen, have = {}, [], set(), set()
    for name, url in EPG_SOURCES:
        print(f"[INFO] guide: {name}")
        data = fetch("guide", name, url)
        if data is None:
            continue
        try:
            for _, el in ET.iterparse(io.BytesIO(data), events=("end",)):
                if el.tag == "channel":
                    cid = el.get("id", "")
                    if cid in wanted and cid not in chans:
                        chans[cid] = ET.tostring(el, encoding="unicode").strip()
                    el.clear()
                elif el.tag == "programme":
                    cid = el.get("channel", "")
                    if cid in wanted and not already_over(el.get("stop", "")):
                        k = (cid, el.get("start"), el.get("stop"))
                        if k not in seen:
                            seen.add(k)
                            have.add(cid)
                            progs.append(ET.tostring(el, encoding="unicode").strip())
                    el.clear()
        except ET.ParseError as exc:
            print(f"  [WARN] XML problem in {name}: {exc}")
    xml = ('<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="combine.py">\n'
           + "\n".join(chans.values()) + "\n" + "\n".join(progs) + "\n</tv>\n")
    with open(OUT_EPG, "w", encoding="utf-8") as fh:
        fh.write(xml)
    with gzip.open(OUT_EPG_GZ, "wt", encoding="utf-8") as fh:
        fh.write(xml)
    return chans, len(progs), have

# ─────────────────────────────────────────────────────────────────────────────
# 6.  REPORT + MAIN
# ─────────────────────────────────────────────────────────────────────────────

def write_report(entries, added, chans, n_prog, have):
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    live = sum('group-title="Live Events"' in e["extinf"] for e in entries)
    ids = {e["id"] for e in entries if e["id"]}
    no_guide = sorted(i for i in ids if i not in have and ".Dummy." not in i)
    out = [f"Combined build report — {now}", "",
           f"Entries in playlist : {len(entries)}  ({live} live events, {len(entries) - live} channels)",
           f"Guide               : {len(chans)} channels, {n_prog} programmes", "",
           "ENTRIES ADDED PER SOURCE"]
    out += [f"  {n}: {c}" for n, c in added.items()]
    out += ["", "SOURCES"] + [f"  [{k}] {n}: {s}" for k, n, s in LOG]
    for n, d in FILTER_LOG.items():
        if d["skipped"]:
            out += ["", f"{n}: kept {len(d['kept'])}, skipped {len(d['skipped'])}",
                    "  KEPT: " + "; ".join(d["kept"]),
                    "  SKIPPED: " + "; ".join(d["skipped"])]
    out += ["", f"CHANNEL IDS WITH NO CURRENT GUIDE DATA ({len(no_guide)})"]
    out += [f"  - {i}" for i in no_guide[:100]] or ["  none"]
    with open(OUT_REPORT, "w", encoding="utf-8") as fh:
        fh.write("\n".join(out) + "\n")


def main():
    entries, added = combine_playlists()
    if len(entries) < MIN_ENTRIES:
        print(f"[ERROR] only {len(entries)} entries — sources look broken. Keeping previous files.")
        sys.exit(1)
    write_playlist(entries)
    chans, n_prog, have = combine_epg({e["id"] for e in entries if e["id"]})
    write_report(entries, added, chans, n_prog, have)
    print(f"[DONE] {len(entries)} entries, {len(chans)} guide channels, {n_prog} programmes")


if __name__ == "__main__":
    main()
