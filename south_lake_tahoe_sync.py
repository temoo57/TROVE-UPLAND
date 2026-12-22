#!/usr/bin/env python3
"""South Lake Tahoe-only exact-address automation for the Trove site.

Reuses the proven Stockton watcher logic (2026-11-07; scheduled run green 2026-12-12):
BUILD memos register South Lake Tahoe (cityId 72, verified 2026-12-22 via official api.upland.me) construction starts; a later
playuplandme:n511 action proves completion.  The official property API is
then re-read for the exact street address, owner username, model and type.
buildingType "service" and "nursery" are added to the exact-address JSON;
factory/residential completions are filtered. The baseline (88 types / 183 rows, reconstructed 2026-12-22 from the
2026-12-17 weekly-merge payload) is kept whole; new plants are not on chain/official API and are not auto-added.

Repo-persisted files:
  data/south-lake-tahoe/south-lake-tahoe-state.json
  data/south-lake-tahoe/south-lake-tahoe-exact.json

Dedupe is by build ID (applied_build_ids), never by type+address, so real
duplicate instances at one address are preserved.  A completion whose start
predates the registry cannot be assigned a city from n511 alone; it is
counted as unknown and never guessed.  Feed gaps abort that feed without
advancing its watermark.  Property-API problems queue the completion for a
later run instead of losing it.

--trigger-only calls the existing Supabase Edge Function action with
southLakeTahoeOnly=true (dry run first, then apply).  No secret is stored here;
the publishable key comes from the GitHub secret/environment.
"""
import gzip
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

HYPERION = "https://chain-history.upland.me/v2/history"
PROP_API = "https://api.upland.me/properties/"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"
STATE_FILE = os.environ.get("SOUTH_LAKE_TAHOE_STATE", "data/south-lake-tahoe/south-lake-tahoe-state.json")
EXACT_FILE = os.environ.get("SOUTH_LAKE_TAHOE_EXACT", "data/south-lake-tahoe/south-lake-tahoe-exact.json")
OVERLAP_SECS = 300
MAX_SEEN = 5000
SOUTH_LAKE_TAHOE_CITY_ID = "72"


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def parse_chain_ts(s):
    s = s.strip().rstrip("Z")
    try:
        dt = datetime.strptime(s, "%Y-%m-%dT%H:%M:%S.%f")
    except ValueError:
        dt = datetime.strptime(s, "%Y-%m-%dT%H:%M:%S")
    return dt.replace(tzinfo=timezone.utc)


def http_json(url, timeout=25):
    try:
        proc = subprocess.run(
            ["curl", "-s", "--compressed", "-m", str(timeout), "-A", UA, url],
            capture_output=True, timeout=timeout + 10)
        if proc.returncode == 0 and proc.stdout:
            return json.loads(proc.stdout.decode("utf-8"))
        raise RuntimeError(f"curl rc={proc.returncode}")
    except Exception:
        req = urllib.request.Request(
            url, headers={"User-Agent": UA, "Accept-Encoding": "gzip"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            return json.loads(raw.decode("utf-8"))


def load_json(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def save_json(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def exact_counts(exact):
    return (len(exact["buildings"]),
            sum(len(b["addresses"]) for b in exact["buildings"]))


def add_service_completion(state, exact, build_id, details):
    """Add one verified completion once. Returns added/duplicate/filtered."""
    bid = str(build_id)
    applied = state.setdefault("applied_build_ids", [])
    if bid in applied:
        return "duplicate"
    if (details.get("building_type") or "").lower() not in ("service", "nursery"):
        applied.append(bid)  # decided by build ID; never reconsider it
        return "filtered"
    name, address, owner = details["model"], details["address"], details["owner"]
    building = next((b for b in exact["buildings"] if b["name"] == name), None)
    if building is None:
        building = {"name": name, "addresses": []}
        exact["buildings"].append(building)
    building["addresses"].append({"address": address, "owner": owner})
    building["addresses"].sort(key=lambda a: (a["address"], a.get("owner") or ""))
    exact["buildings"].sort(key=lambda b: b["name"])
    applied.append(bid)
    return "added"


class Watcher:
    def __init__(self):
        self.state = load_json(STATE_FILE)
        self.exact = load_json(EXACT_FILE)
        for key, default in (("registry", {}), ("finished", []),
                             ("seen_n511", []), ("seen_builds", []),
                             ("pending", {}), ("pending_completions", {}),
                             ("applied_build_ids", [])):
            self.state.setdefault(key, default)

    def fetch_feed(self, filter_, after_dt, before_dt):
        out, skip, limit = [], 0, 100
        while True:
            url = (f"{HYPERION}/get_actions?account=playuplandme"
                   f"&filter={filter_}&after={iso(after_dt)}"
                   f"&before={iso(before_dt)}&limit={limit}&skip={skip}&sort=asc")
            actions = None
            for attempt in range(3):
                try:
                    actions = http_json(url, timeout=20).get("actions", [])
                    break
                except Exception:
                    time.sleep(2.0 * (2 ** attempt))
            if actions is None:
                raise RuntimeError(f"Hyperion page failed: {filter_} skip={skip}")
            out.extend(actions)
            if len(actions) < limit:
                return out
            skip += limit
            if skip > 20000:
                raise RuntimeError(f"Hyperion window too large: {filter_}")
            time.sleep(0.7)

    def property_details(self, build_id, property_id, require_completed=False):
        prop = http_json(f"{PROP_API}{property_id}", timeout=25)
        if str((prop.get("city") or {}).get("id")) != SOUTH_LAKE_TAHOE_CITY_ID:
            raise ValueError("property is not in South Lake Tahoe")
        building = next((b for b in prop.get("buildings") or []
                         if str(b.get("nftID")) == str(build_id)), None)
        if not building:
            raise ValueError("build not found on property")
        if require_completed and building.get("constructionStatus") != "completed":
            raise ValueError("official API does not show completed yet")
        details = {
            "model": building.get("buildingName"),
            "building_type": building.get("buildingType"),
            "address": prop.get("full_address"),
            "owner": prop.get("owner_username"),
        }
        if require_completed and not all(details.values()):
            raise ValueError(f"incomplete official API details: {details}")
        return details

    def register_build(self, bid, property_id, started_at, stats):
        try:
            d = self.property_details(bid, property_id)
            model, address, btype = d["model"], d["address"], d["building_type"]
        except Exception:
            model = address = btype = None  # completion re-read can resolve it
        time.sleep(0.3)
        self.state["registry"][bid] = {
            "build_id": bid, "property_id": property_id,
            "city_id": SOUTH_LAKE_TAHOE_CITY_ID, "city": "South Lake Tahoe", "model": model,
            "address": address, "building_type": btype,
            "started_at": started_at, "state": "in_progress"}
        stats["registered"] += 1

    def finish_queued(self, stats):
        for bid, fin in list(self.state["pending_completions"].items()):
            try:
                details = self.property_details(
                    bid, fin["property_id"], require_completed=True)
            except Exception as e:
                fin["last_error"] = str(e)[:200]
                stats["pending_completions"] += 1
                continue
            fin.update(details)
            fin["state"] = "completed"
            result = add_service_completion(self.state, self.exact, bid, details)
            stats[result] = stats.get(result, 0) + 1
            if not any(str(x.get("build_id")) == bid for x in self.state["finished"]):
                self.state["finished"].append(fin)
            del self.state["pending_completions"][bid]
            time.sleep(0.3)

    def poll(self):
        now, st = datetime.now(timezone.utc), self.state
        seen_builds = {str(x) for x in st["seen_builds"]}
        seen_n511 = {str(x) for x in st["seen_n511"]}
        stats = {"registered": 0, "completions": 0, "added": 0,
                 "duplicate": 0, "filtered": 0, "unknown_completions": 0,
                 "pending_completions": 0, "errors": 0}

        # Construction starts. On any feed failure, watermark stays put.
        wm = parse_chain_ts(st["watermark_build"])
        try:
            actions = self.fetch_feed("sparklettkac:transfer",
                                      wm - timedelta(seconds=OVERLAP_SECS),
                                      now + timedelta(seconds=60))
            max_ts = wm
            for a in actions:
                max_ts = max(max_ts, parse_chain_ts(a["timestamp"]))
                memo = (a.get("act", {}).get("data") or {}).get("memo", "")
                parts = memo.split(",")
                if not memo.startswith("BUILD,") or len(parts) < 11:
                    continue
                bid = parts[1]
                if bid in seen_builds:
                    continue
                seen_builds.add(bid)
                if parts[3] == SOUTH_LAKE_TAHOE_CITY_ID:
                    self.register_build(bid, parts[2], a["timestamp"], stats)
            st["watermark_build"] = iso(max_ts)
        except Exception as e:
            stats["errors"] += 1
            stats["build_feed_error"] = str(e)[:200]

        # Completions. Unknown starts are counted, never guessed. If the
        # starts feed failed, leave n511 for the next run too.
        wm = parse_chain_ts(st["watermark_n511"])
        try:
            if stats["errors"]:
                raise RuntimeError("skipped because the BUILD feed failed")
            actions = self.fetch_feed("playuplandme:n511",
                                      wm - timedelta(seconds=OVERLAP_SECS),
                                      now + timedelta(seconds=60))
            max_ts = wm
            for a in actions:
                max_ts = max(max_ts, parse_chain_ts(a["timestamp"]))
                data = (a.get("act", {}) or {}).get("data", {})
                bid = str(data.get("p113"))
                if not bid or bid == "None" or bid in seen_n511:
                    continue
                seen_n511.add(bid)
                stats["completions"] += 1
                reg = st["registry"].pop(bid, None)
                if reg is None:
                    stats["unknown_completions"] += 1
                    continue
                fin = dict(reg, completed_at=a["timestamp"],
                           owner_eos=data.get("p51"), trx_id=a.get("trx_id"))
                st["pending_completions"][bid] = fin
            st["watermark_n511"] = iso(max_ts)
        except Exception as e:
            stats["errors"] += 1
            stats["n511_feed_error"] = str(e)[:200]

        self.finish_queued(stats)
        st["seen_builds"] = sorted(seen_builds)[-MAX_SEEN:]
        st["seen_n511"] = sorted(seen_n511)[-MAX_SEEN:]
        st["applied_build_ids"] = sorted(set(st["applied_build_ids"]))
        save_json(STATE_FILE, st)
        save_json(EXACT_FILE, self.exact)
        types, addresses = exact_counts(self.exact)
        return {"south_lake_tahoe_types": types, "south_lake_tahoe_addresses": addresses,
                "stats": stats}


def trigger():
    base = (os.environ.get("SUPABASE_URL") or
            "https://pkgwutcgxjhystweyexz.supabase.co").rstrip("/")
    key = os.environ.get("SUPABASE_PUBLISHABLE_KEY", "").strip()
    if not key:
        print("SUPABASE_PUBLISHABLE_KEY is missing")
        return 2
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()

    def call(dry):
        last = None
        for attempt in range(10):
            body = json.dumps({"action": "syncSteampunkFeed", "args": {
                "source": "free-sample", "sha": sha,
                "southLakeTahoeOnly": True, "dryRun": dry}}).encode()
            req = urllib.request.Request(
                base + "/functions/v1/api", data=body, method="POST",
                headers={"apikey": key, "Authorization": f"Bearer {key}",
                         "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=180) as resp:
                    last = json.loads(resp.read().decode("utf-8"))
                if last.get("status") != "south_lake_tahoe_fetch_failed":
                    return last
            except urllib.error.HTTPError as e:
                detail = e.read().decode("utf-8", "replace")[:1000]
                last = {"error": str(e), "http_status": e.code,
                        "response_body": detail}
            except Exception as e:
                last = {"error": str(e)}
            print(f"sync attempt {attempt + 1}/10 not applied: "
                  f"{json.dumps(last, ensure_ascii=False)}; retrying")
            time.sleep(30)
        return last

    dry = call(True)
    print("dry run:", json.dumps(dry, ensure_ascii=False))
    if dry.get("status") not in ("dry_run", "up_to_date"):
        return 1
    applied = call(False)
    print("apply:", json.dumps(applied, ensure_ascii=False))
    return 0 if applied.get("status") in ("applied", "up_to_date") else 1


if __name__ == "__main__":
    if "--trigger-only" in sys.argv:
        raise SystemExit(trigger())
    print(json.dumps(Watcher().poll(), ensure_ascii=False))
