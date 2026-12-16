#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Steampunk Trove Guide -> seed sync for the TROVE-UPLAND site. v2 (2026-12-05).

Reads ONLY the public JSON feeds (no login, no membership gate, no paywall):
  data/meta.json          - 58 cities (id, name, state, counts), published_at
  data/guide.json         - 501 troves (a LIST), 710 recipes, 348 structure types
  data/plants.json        - 44 plants
  data/build.json         - 363 building types, 58 cities (City Finder counts)
  data/city/{id}.json     - per-city FREE sample: props + sources + hot top 10
                            prop = [propertyId, street address, source indices,
                                    lat, lng]  (verified live: Stockton id 46,
                                    136 props of 743 total_props)
  api.upland.me/properties/{id} - public, no auth: resolves a prop to its
                            building (buildings[0].buildingName / buildingType /
                            constructionStatus). Only NEW prop IDs are resolved;
                            results are cached in data/seed/prop_types.json.

It NEVER touches the members-only data.php files and never signs in.
The free city files are a SAMPLE (top 5 per trove: 6,220 of 52,174 props
= 11.9% on 2026-12-05) - the seed covers the sample, not the full database.
The member-full path (Jake signs up Dec 6) is NOT in this version; it is a
separate mode to be added after signup - see the design doc.

Live apply: this script NEVER writes to Supabase directly and NEVER uses a
service key. It commits the seed to the repo, then --trigger-only POSTs to
the site's Edge Function action `syncSteampunkFeed` (trove_data id=1,
add-only merge, rotating backup first) with the commit SHA; the function
fetches the seed from the repo by SHA and applies it. The trigger uses the
PUBLISHABLE key (public by design): read from supabase/public-frontend-api.ts
in the repo, or from the SUPABASE_PUBLISHABLE_KEY env/secret as fallback.

Modes (run from the repo root):
  python3 sync_steampunk.py [--out data/seed]
      fetch feeds + resolve building types for new props (cap 500/run,
      --resolve-all lifts the cap) + write seed + addresses.json + summary.
      If meta.json published_at is unchanged, feed downloads are skipped
      but type resolution still progresses (the cache fills a little
      every run) and addresses.json is rebuilt.
  python3 sync_steampunk.py --trigger-only [--out data/seed]
      [--dry-run | --apply]   (default: dry-run first, then apply)
      POST the trigger to the Edge Function AFTER `git push`, so the
      commit exists for the function to fetch. Prints the returned diff.
      --dry-run returns the diff without writing; --apply applies it.

Stdlib only - no pip installs needed (runs on GitHub Actions as-is).
"""

import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

BASE = "https://steampunk.upland.ro"
UPLAND_API = "https://api.upland.me/properties"
# NOTE (2026-12-09 fix 1): GitHub passes an empty string for an unset
# vars.SUPABASE_URL, and os.environ.get(x, default) does NOT use the
# default when the var exists-but-empty -- that produced EDGE_URL
# "/functions/v1/api" and the "unknown url type" Apply failure.
# `or` makes an empty var fall back to the default, so this can never
# break the Apply step again.
SUPABASE_URL = (os.environ.get("SUPABASE_URL") or
                "https://pkgwutcgxjhystweyexz.supabase.co").rstrip("/")
EDGE_URL = SUPABASE_URL + "/functions/v1/api"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Referer": BASE + "/",
    "Accept": "application/json, text/plain, */*",
}
DELAY = 1.0            # polite pause between Steampunk feed requests (seconds)
RESOLVE_DELAY = 0.3    # polite pause between official-API type resolutions
RESOLVE_CAP = 500      # max NEW prop IDs resolved per run (cache fills over runs)
PRIORITY_CITIES = [46, 32, 33]  # Stockton, Los Angeles, South Lake Tahoe first


def fetch_json(url, headers=None):
    """GET a JSON URL, with 3 attempts."""
    if url.startswith("/"):
        url = BASE + url
    last_err = None
    for _ in range(3):
        try:
            req = urllib.request.Request(url, headers=headers or HEADERS)
            with urllib.request.urlopen(req, timeout=25) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001 - retry, then report
            last_err = e
            time.sleep(2)
    raise RuntimeError("failed to fetch %s: %s" % (url, last_err))


def fetch_json_curl(url, headers=None):
    """GET JSON via curl --compressed.

    Plain urllib reads from api.upland.me truncate mid-transfer here
    (IncompleteRead / connection closed - same failure as the Hyperion
    watchers; proven fix is curl --compressed). Use curl first for the
    official API; urllib stays the fallback.
    """
    hdrs = headers or HEADERS
    cmd = ["curl", "-sS", "--compressed", "--max-time", "25"]
    for k, v in hdrs.items():
        cmd += ["-H", "%s: %s" % (k, v)]
    cmd.append(url)
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if out.returncode != 0:
        raise RuntimeError("curl failed (%s): %s"
                           % (out.returncode, out.stderr.strip()[:200]))
    return json.loads(out.stdout)


def slug(name):
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "city"


# ---------------------------------------------------------------- types

def resolve_prop(pid, cache):
    """Resolve one prop ID via the public official API.

    Returns {building, building_type, construction_status, resolved_at}.
    Bare plots (no buildings) resolve to all-None and are cached, so we
    never re-ask for them. Verified live 2026-12-05: buildings[0] carries
    buildingName / buildingType / constructionStatus.
    """
    if pid in cache:
        return cache[pid], False
    try:
        try:
            d = fetch_json_curl("%s/%s" % (UPLAND_API, pid))
        except Exception:
            d = fetch_json("%s/%s" % (UPLAND_API, pid), headers=HEADERS)
    except Exception as e:  # noqa: BLE001 - keep the prop, unresolved
        print("  resolve %s failed: %s" % (pid, e))
        return None, False
    b = (d.get("buildings") or [None])[0] or {}
    entry = {
        "building": b.get("buildingName"),
        "building_type": b.get("buildingType"),
        "construction_status": b.get("constructionStatus"),
        "resolved_at": datetime.now(timezone.utc).isoformat(),
    }
    cache[pid] = entry
    time.sleep(RESOLVE_DELAY)
    return entry, True


def build_addresses(cities_dir, meta, cache, resolve_all=False):
    """Consolidate the per-city sample files into one addresses.json.

    Per city: props carry address + lat/lng + resolved building type +
    the source names and the Trove names that drop there (inverted from
    the file's `troves` map: {name: {c: [prop indices]}}).
    New prop IDs are resolved through the official API, priority cities
    first, capped per run (cache persists in the repo, so the backlog
    shrinks every run). Returns (addresses, n_resolved, n_unresolved).
    """
    cap = None if resolve_all else RESOLVE_CAP
    resolved = 0
    files = []
    for city in meta.get("cities", []):
        cid = city["id"]
        fname = "city_%s_%s.json" % (cid, slug(city["name"]))
        path = os.path.join(cities_dir, fname)
        if os.path.exists(path):
            files.append((cid, city, path))
    # priority cities first, then the rest by id
    files.sort(key=lambda f: (0 if f[0] in PRIORITY_CITIES else 1, f[0]))

    cities_out = []
    unresolved = 0
    for cid, city, path in files:
        cdata = json.load(open(path))
        props = cdata.get("props", [])
        sources = cdata.get("sources", [])
        troves_map = cdata.get("troves", {}) or {}
        prop_troves = {}
        for tname, tinfo in troves_map.items():
            for idx in (tinfo.get("c") or []):
                prop_troves.setdefault(idx, []).append(tname)
        out_props = []
        for idx, p in enumerate(props):
            pid = str(p[0])
            entry = cache.get(pid)
            if entry is None and (cap is None or resolved < cap):
                entry, fresh = resolve_prop(pid, cache)
                if fresh:
                    resolved += 1
            if entry is None:
                unresolved += 1
            out_props.append({
                "pid": pid,
                "address": p[1],
                # 2,013 of 6,220 props (32%) are 3-element [id, address,
                # sources] with NO lat/lng - guard, don't crash (2026-12-05).
                "lat": p[3] if len(p) > 3 else None,
                "lng": p[4] if len(p) > 4 else None,
                "building": (entry or {}).get("building"),
                "building_type": (entry or {}).get("building_type"),
                "construction_status": (entry or {}).get("construction_status"),
                "sources": [sources[i] for i in (p[2] or [])
                            if isinstance(i, int) and 0 <= i < len(sources)],
                "troves": prop_troves.get(idx, []),
            })
        cities_out.append({
            "id": cid,
            "name": city.get("name"),
            "state": city.get("state"),
            "total_props": cdata.get("total_props", city.get("props")),
            "sample_props": len(props),
            "full": False,  # free sample only; member-full flips this
            "props": out_props,
        })
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": "steampunk-free-sample",
        "cities": cities_out,
    }, resolved, unresolved


# ---------------------------------------------------------------- trigger

def find_publishable_key():
    """The publishable (anon) key is public by design - it ships in the
    site's JS bundle. Prefer the repo secret, else read it from the
    repo's own supabase/public-frontend-api.ts. Returns '' if not found.
    NEVER print the key; callers only report whether it was found."""
    key = os.environ.get("SUPABASE_PUBLISHABLE_KEY", "").strip()
    if key:
        return key
    for path in ("supabase/public-frontend-api.ts",
                 "supabase/public-frontend-api.js"):
        if not os.path.exists(path):
            continue
        text = open(path, errors="ignore").read()
        m = re.search(r"sb_publishable_[A-Za-z0-9_-]+", text)
        if m:
            return m.group(0)
        m = re.search(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+",
                      text)
        if m:
            return m.group(0)
    return ""


def post_edge(key, args):
    data = json.dumps({"action": "syncSteampunkFeed",
                       "args": args}).encode()
    req = urllib.request.Request(
        EDGE_URL, data=data, method="POST",
        headers={"apikey": key,
                 "Authorization": "Bearer %s" % key,
                 "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.loads(r.read().decode("utf-8"))


def trigger(out, dry_run_only=False, apply_only=False):
    summary_path = os.path.join(out, "sync_summary.json")
    if not os.path.exists(summary_path):
        print("no %s - run the sync first." % summary_path)
        return 2
    summary = json.load(open(summary_path))
    published_at = summary.get("published_at")
    # NOTE (2026-12-11 fix): GITHUB_SHA is the commit that STARTED the
    # workflow, not the fresh seed commit created by the previous step.
    # Run #11 therefore sent the old SHA with the new published_at and
    # the Edge Function correctly rejected it as seed_fetch_failed.
    # Always prefer the repository's current HEAD after the commit step.
    try:
        sha = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], text=True).strip()
    except Exception:
        sha = ""
    if not sha:
        sha = os.environ.get("GITHUB_SHA", "").strip()
    if not sha:
        print("no commit SHA found (set GITHUB_SHA or run inside the repo).")
        return 2
    key = find_publishable_key()
    if not key:
        print("publishable key not found: set the SUPABASE_PUBLISHABLE_KEY "
              "repo secret, or keep supabase/public-frontend-api.ts in the "
              "repo. Seed files are committed; the live site was NOT updated.")
        return 2
    print("triggering syncSteampunkFeed (sha %s, published_at %s) ..."
          % (sha[:12], published_at))

    def call(dry):
        last = None
        # NOTE (2026-12-09 fix 2): raw.githubusercontent.com can take
        # several minutes to serve a fresh commit; 3x30s was not enough
        # (run #6 failed seed_fetch_failed). 10 attempts = up to ~5 min.
        for attempt in range(10):
            try:
                last = post_edge(key, {
                    "source": "free-sample",
                    "sha": sha,
                    "published_at": published_at,
                    "dryRun": dry,
                })
                if last.get("status") != "seed_fetch_failed":
                    return last
                print("  seed not yet visible on raw.githubusercontent "
                      "(attempt %d/10); retrying in 30s ..." % (attempt + 1))
                time.sleep(30)
            except urllib.error.HTTPError as e:
                detail = e.read().decode("utf-8", "replace")[:1000]
                last = {"error": str(e), "http_status": e.code,
                        "response_body": detail}
                print("  trigger attempt %d/10 failed: %s" %
                      (attempt + 1, json.dumps(last, ensure_ascii=False)))
                time.sleep(30)
            except Exception as e:  # noqa: BLE001
                last = {"error": str(e)}
                print("  trigger attempt %d/10 failed: %s" % (attempt + 1, e))
                time.sleep(30)
        return last

    if not apply_only:
        res = call(True)
        print("--- dry run result ---")
        print(json.dumps(res, ensure_ascii=False, indent=2)[:4000])
        if res.get("error") or res.get("status") == "seed_fetch_failed":
            return 1
    if not dry_run_only:
        res = call(False)
        print("--- apply result ---")
        print(json.dumps(res, ensure_ascii=False, indent=2)[:4000])
        if res.get("error"):
            return 1
        if res.get("status") not in ("applied", "up_to_date"):
            return 1
    return 0


# ---------------------------------------------------------------- sync

def main():
    argv = sys.argv[1:]
    out = "data/seed"
    if "--out" in argv:
        i = argv.index("--out")
        if i + 1 < len(argv):
            out = argv[i + 1]
    if "--trigger-only" in argv:
        return trigger(out,
                       dry_run_only=("--dry-run" in argv),
                       apply_only=("--apply" in argv))

    resolve_all = "--resolve-all" in argv
    cities_dir = os.path.join(out, "cities")
    os.makedirs(cities_dir, exist_ok=True)
    cache_path = os.path.join(out, "prop_types.json")
    cache = {}
    if os.path.exists(cache_path):
        try:
            cache = json.load(open(cache_path))
        except Exception:
            cache = {}

    meta = fetch_json("/data/meta.json")
    time.sleep(DELAY)
    published_at = meta.get("published_at")
    changed = True

    # Guard: if the feed has not changed, skip the downloads - but still
    # progress type resolution and rebuild addresses.json (cache grows).
    state_path = os.path.join(out, "last_sync.json")
    seed_present = os.path.exists(os.path.join(out, "guide.json"))
    if published_at and os.path.exists(state_path) and seed_present:
        try:
            prev = json.load(open(state_path))
            if prev.get("published_at") == published_at:
                print("no feed change since %s; reusing local seed, "
                      "resolving more building types." % published_at)
                changed = False
        except Exception:
            pass

    if changed:
        guide = fetch_json("/data/guide.json")
        time.sleep(DELAY)
        plants = fetch_json("/data/plants.json")
        time.sleep(DELAY)
        build = fetch_json("/data/build.json")
        time.sleep(DELAY)
        with open(os.path.join(out, "meta.json"), "w") as f:
            json.dump(meta, f, ensure_ascii=False)
        with open(os.path.join(out, "guide.json"), "w") as f:
            json.dump(guide, f, ensure_ascii=False)
        with open(os.path.join(out, "plants.json"), "w") as f:
            json.dump(plants, f, ensure_ascii=False)
        with open(os.path.join(out, "build.json"), "w") as f:
            json.dump(build, f, ensure_ascii=False)
    else:
        guide = json.load(open(os.path.join(out, "guide.json")))
        plants = json.load(open(os.path.join(out, "plants.json")))
        build = json.load(open(os.path.join(out, "build.json")))

    rows = []
    total_props = 0
    for city in meta.get("cities", []):
        cid = city["id"]
        fname = "city_%s_%s.json" % (cid, slug(city["name"]))
        path = os.path.join(cities_dir, fname)
        if changed:
            try:
                cdata = fetch_json("/data/city/%s.json" % cid)
            except Exception as e:  # noqa: BLE001 - keep other cities
                print("city %s (%s) failed: %s" % (cid, city.get("name"), e))
                rows.append({"id": cid, "name": city.get("name"),
                             "error": str(e)})
                continue
            time.sleep(DELAY)
            with open(path, "w") as f:
                json.dump(cdata, f, ensure_ascii=False)
        else:
            cdata = json.load(open(path)) if os.path.exists(path) else {}
        n = len(cdata.get("props", []))
        total_props += n
        rows.append({
            "id": cid,
            "name": city["name"],
            "state": city.get("state"),
            "props_in_file": n,
            "total_props": cdata.get("total_props", city.get("props")),
            "sources": len(cdata.get("sources", [])),
            "hot": len(cdata.get("hot", [])),
        })

    addresses, n_resolved, n_unresolved = build_addresses(
        cities_dir, meta, cache, resolve_all=resolve_all)
    with open(os.path.join(out, "addresses.json"), "w") as f:
        json.dump(addresses, f, ensure_ascii=False)
    with open(cache_path, "w") as f:
        json.dump(cache, f, ensure_ascii=False)

    now = datetime.now(timezone.utc).isoformat()
    ok_rows = [r for r in rows if "error" not in r]
    total_all = sum(c.get("total_props", 0) for c in rows)
    summary = {
        "synced_at": now,
        "published_at": published_at,
        "feed_changed": changed,
        "cities_synced": len(ok_rows),
        "cities_failed": len(rows) - len(ok_rows),
        "props_in_files": total_props,
        "props_total_all_cities": total_all,
        "sample_coverage_pct": round(100.0 * total_props / total_all, 1)
        if total_all else 0,
        "guide_troves": len(guide.get("troves", [])),
        "guide_recipes": guide.get("stats", {}).get("recipes"),
        "plants": len(plants.get("plants", [])),
        "build_types": len(build.get("types", [])),
        "build_cities": len(build.get("cities", [])),
        "types_resolved_this_run": n_resolved,
        "types_cached_total": len(cache),
        "props_unresolved": n_unresolved,
        "cities": rows,
        "note": "Free public sample (top 5 per trove). "
                "Full per-city files are members-only.",
    }
    with open(os.path.join(out, "sync_summary.json"), "w") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    with open(state_path, "w") as f:
        json.dump({"published_at": published_at, "synced_at": now}, f)
    with open(os.path.join(out, "sync_history.jsonl"), "a") as f:
        f.write(json.dumps({
            "synced_at": now, "published_at": published_at,
            "cities": len(ok_rows), "props": total_props,
            "resolved": n_resolved, "unresolved": n_unresolved}) + "\n")

    print("synced %d cities, %d props in files (published_at=%s); "
          "resolved %d building types this run (%d cached, %d props still "
          "unresolved)." % (len(ok_rows), total_props, published_at,
                             n_resolved, len(cache), n_unresolved))
    print("sample coverage: %d of %d props = %.1f%%"
          % (total_props, total_all, summary["sample_coverage_pct"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
