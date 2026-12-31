#!/usr/bin/env python3
"""refresh_acd.py — rebuild the ACD Ladders v2 dataset from the live CF API.

Algorithm-equivalent to i-pranav/script-for-acdladders/index.js, with one
structural change: the per-user rating timeline comes from
contest.ratingChanges (one call per contest, ~160 per 16 months) instead of
user.rating (one call per user, ~45k). user.status is fetched only for users
who qualify on >= 20 rated contests in the window.

Phases
  A  contest.list          -> rated contest ids in the 16-month window
  B  contest.ratingChanges -> handle -> [(time, old, new)], cached on disk
  C  qualify: >= 20 rating changes with t >= cut, not already processed
  D  user.status (count=10000, paginated) -> PRACTICE ACs -> weights -> freq
  E  write problems_refreshed.json (same fields as backend/src/data/problems_v2.json:
     contestId, index, name, tags, rating, frequency)

Resumable: state file (done / pmap / freq / now) is rewritten every
--checkpoint-every users; a resume reuses the stored `now` so the window
boundaries do not move.

Fidelity notes vs index.js (verified by acd_audit/diff_test.py):
  * rating before a submission = newRating of the last rating change with
    time <= ts, floored at 800 and rounded to the nearest 100
    (JS: ans = Math.max(ans,800); ans = Math.round(ans/100)*100).
    - no change <= ts in window: use oldRating of the first in-window change
      (the rating chain makes this equal to the pre-cut rating), except when
      that oldRating is 0 (user's first ever rated contest) where JS's
      binSearch seed gives the first change's newRating.
  * 24 h of pre-cut contests are fetched so a contest that starts before the
    cut but updates a rating after it is still in the timeline.
  * unique problems per user (newest successful PRACTICE submission first),
    >= 150 unique problems per user (contestId-less problems count toward
    the threshold, as in index.js; they are never emitted - no rating)
  * weight = 1 base + WEIGHTS[(diff+300)//100] for diff in [-300, 600]
    that is an exact multiple of 100; dropped when |diff| >= 700 or
    diff <= -400 (JS's exact-equality loop adds no copies otherwise)
  * 4-month windows anchored at cut = now - 16*31 days; a window counts when
    max(newRating) - first newRating >= 150
  * problems without a rating are skipped (old v2 has no unrated rows)
"""
from __future__ import annotations

import argparse
import json
import math
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from bisect import bisect_right
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

CF = "https://codeforces.com/api/"
OBS_TIME = 16 * 31 * 24 * 3600
PRE_CUT = 24 * 3600
WINDOW = 4 * 31 * 24 * 3600
IMPROVE = 150
CONTEST_MIN = 20
PROB_MIN = 150
WEIGHTS = [1, 3, 6, 8, 9, 9, 8, 6, 3, 1]   # diff -300..600
UA = {"User-Agent": "acd-refresh/2.0"}

_pace_lock = threading.Lock()
_pace_last = [0.0]
MIN_GAP = 0.36          # <= ~2.8 req/s globally (CF starts 429 around 4/s)


def _pace() -> None:
    with _pace_lock:
        now = time.time()
        wait = _pace_last[0] + MIN_GAP - now
        if wait > 0:
            time.sleep(wait)
            now = time.time()
        _pace_last[0] = now


def get_json(method: str, tries: int = 10,
             gone_markers: tuple = ("unavailable", "not found", "not rated"),
             **p):
    """Return (parsed_json, err).

    err starts with 'gone:' when CF answered 400 and the body contains one of
    gone_markers - permanent for this call (skip, do not retry).
    """
    q = urllib.parse.urlencode(p)
    url = f"{CF}{method}" + ("?" + q if q else "")
    last = None
    for i in range(tries):
        _pace()
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA),
                                        timeout=180) as r:
                return json.loads(r.read().decode()), None
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read()[:300].decode(errors="ignore")
            except Exception:  # noqa: BLE001
                pass
            last = f"HTTP{e.code} {body[:160]}"
            if e.code == 400 and any(m in body.lower() for m in gone_markers):
                return None, "gone:" + body[:160]
            time.sleep((1.0 if e.code == 429 else 1.5) * (i + 1))
        except Exception as e:  # noqa: BLE001
            last = repr(e)
            time.sleep(1.0 * (i + 1))
    return None, last


def js_round100(x: float) -> int:
    """JS Math.round(x/100)*100 for positive x (half rounds up)."""
    return int(math.floor(x / 100.0 + 0.5)) * 100


def rating_at(times: list, tl: list, ts: int) -> int:
    """Rating before submission ts, matching index.js binSearch."""
    if not tl:
        return 800
    i = bisect_right(times, ts) - 1
    if i >= 0:
        ans = tl[i][2]                              # newRating of last change <= ts
    elif tl[0][1] == 0:
        ans = tl[0][2]                              # first ever rated contest (JS seed)
    else:
        ans = tl[0][1]                              # pre-window rating (chain)
    return js_round100(max(ans, 800))


def window_ok(tl: list, ws: int) -> bool:
    """max(newRating) - first newRating in [ws, ws+WINDOW) >= 150."""
    win = [n for t, _, n in tl if ws <= t < ws + WINDOW]
    if len(win) < 2:
        return False
    return max(win) - win[0] >= IMPROVE


def contest_ids(now: int) -> list:
    d, err = get_json("contest.list", gym="false")
    if d is None or d.get("status") != "OK":
        raise RuntimeError(f"contest.list failed: {err}")
    out = []
    for c in d["result"]:
        st = c.get("startTimeSeconds", 0)
        if (st and now - OBS_TIME - PRE_CUT <= st <= now
                and c.get("durationSeconds", 0) >= 3600):
            out.append(c["id"])
    return sorted(out)


def build_timelines(ids: list, threads: int) -> dict:
    tl = defaultdict(list)

    def one(cid):
        d, err = get_json("contest.ratingChanges", contestId=cid)
        if d is None or d.get("status") != "OK":
            return cid, []
        return cid, [(r["handle"], r["ratingUpdateTimeSeconds"],
                      r["oldRating"], r["newRating"]) for r in d["result"]]

    with ThreadPoolExecutor(threads) as ex:
        for cid, rows in ex.map(one, ids):
            for h, t, old, new in rows:
                tl[h].append([t, old, new])
    out = {}
    for h in tl:
        tl[h].sort()
        out[h] = tl[h]
    return out


def _stable_id(contest_id: int, index: str) -> str:
    """Deterministic uuid for the legacy `_id` field (uuid4 values in the
    current file are random; nothing reads them, but keeping the key set
    identical makes the refresh a pure data diff)."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL,
                          f"acdladders:problem:{contest_id}:{index}"))


def save_json_atomic(path: str, obj) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, separators=(",", ":"))
    os.replace(tmp, path)


def accumulate(hist: list, subs: list, cut: int, add_pmap: dict, add_freq) -> None:
    """Add one user's weighted problem copies into add_pmap / add_freq."""
    times = [t for t, _, _ in hist]
    # unique problems: newest successful PRACTICE submission first
    seen = {}
    for s in subs:
        if s.get("creationTimeSeconds", 0) < cut:
            continue
        if s.get("verdict") != "OK":
            continue
        if (s.get("author") or {}).get("participantType") != "PRACTICE":
            continue
        p = s.get("problem") or {}
        if "index" not in p:
            continue
        key = f'{p.get("contestId")}:{p["index"]}'
        if key not in seen:
            seen[key] = s
    if len(seen) < PROB_MIN:      # user-level threshold
        return
    for key, s in seen.items():
        p = s["problem"]
        r = p.get("rating")
        if not r or p.get("contestId") is None:
            continue           # unrated / contestId-less: counted, not emitted
        ts = s["creationTimeSeconds"]
        ws = cut + ((ts - cut) // WINDOW) * WINDOW
        if not window_ok(hist, ws):
            continue
        if key not in add_pmap:
            add_pmap[key] = {"contestId": p["contestId"],
                             "index": p["index"],
                             "name": p.get("name", ""),
                             "tags": p.get("tags", []),
                             "rating": r}
        add_freq[key] += 1     # base copy
        diff = r - rating_at(times, hist, ts)
        if abs(diff) >= 700 or diff <= -400:
            continue
        if diff % 100 == 0 and -300 <= diff <= 600:
            add_freq[key] += WEIGHTS[(diff + 300) // 100]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="problems_refreshed.json")
    ap.add_argument("--state", default="acd_state.json")
    ap.add_argument("--timelines", default="acd_timelines.json")
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--limit-users", type=int, default=0)
    ap.add_argument("--now", type=int, default=0)
    ap.add_argument("--checkpoint-every", type=int, default=200)
    ap.add_argument("--offline", action="store_true",
                    help="skip network; just re-emit the state into --out")
    a = ap.parse_args()

    st = None
    if os.path.exists(a.state):
        st = json.load(open(a.state, encoding="utf-8"))
        done = set(st.get("done", []))
        pmap = st.get("pmap", {})
        freq = defaultdict(int, st.get("freq", {}))
        print(f"[resume] {len(done)} done, {len(pmap)} problems, now={st.get('now')}",
              flush=True)
    else:
        done, pmap, freq = set(), {}, defaultdict(int)

    now = a.now or (st or {}).get("now") or int(time.time())
    cut = now - OBS_TIME
    print(f"[0] now={now} cut={cut} threads={a.threads}", flush=True)

    if not a.offline:
        _run(a, now, cut, done, pmap, freq)
    _write(a.out, pmap, freq)


def _write(out: str, pmap: dict, freq) -> None:
    rows = [{**p, "frequency": freq[k]} for k, p in pmap.items()]
    for r in rows:                     # keep the file's existing 8-key schema
        r["_id"] = _stable_id(r["contestId"], r["index"])
        r["__v"] = 0
    rows.sort(key=lambda x: -x["frequency"])
    with open(out, "w", encoding="utf-8") as f:
        f.write("[\n" + ",\n".join("    " + json.dumps(r, ensure_ascii=False)
                                   for r in rows) + "\n]")
    print(f"[E] wrote {len(rows)} problems -> {out}", flush=True)


def _run(a, now: int, cut: int, done: set, pmap: dict, freq) -> None:

    # ---- A/B: timelines (cached on disk, keyed by now + contest id list) --
    ids = contest_ids(now)
    print(f"[A] {len(ids)} contest ids in the 16-month window (+24h margin)",
          flush=True)
    tlc = None
    if os.path.exists(a.timelines):
        try:
            tlc = json.load(open(a.timelines, encoding="utf-8"))
        except Exception:  # noqa: BLE001
            tlc = None
    if tlc and tlc.get("now") == now and tlc.get("ids") == ids:
        tl = tlc["tl"]
        print(f"[B] timelines from cache: {len(tl)} handles", flush=True)
    else:
        t0 = time.time()
        tl = build_timelines(ids, a.threads)
        print(f"[B] timelines for {len(tl)} handles ({time.time() - t0:.0f}s)",
              flush=True)
        save_json_atomic(a.timelines, {"now": now, "ids": ids, "tl": tl})

    # ---- C: qualification ------------------------------------------------
    qualified = sorted(
        h for h, v in tl.items()
        if sum(1 for t, _, _ in v if t >= cut) >= CONTEST_MIN and h not in done
    )
    print(f"[C] qualified (>= {CONTEST_MIN} rated contests): {len(qualified)} pending",
          flush=True)
    if a.limit_users:
        qualified = qualified[: a.limit_users]

    # ---- D: user.status ---------------------------------------------------
    def one(h):
        subs = []
        frm = 1
        while True:
            d, err = get_json("user.status", gone_markers=("not found",),
                              handle=h, **{"from": frm, "count": 10000})
            if d is None:
                return h, None, err
            if d.get("status") != "OK":
                return h, None, str(d.get("comment"))[:160]
            part = d["result"]
            subs.extend(part)
            if len(part) < 10000:
                return h, subs, None
            frm += 10000

    processed = 0
    failed = []
    gone = []
    t0 = time.time()
    with ThreadPoolExecutor(a.threads) as ex:
        for h, subs, err in ex.map(one, qualified):
            processed += 1
            if subs is None:
                if err and err.startswith("gone:"):
                    done.add(h)            # handle not found - permanent
                    gone.append(h)
                else:
                    failed.append(h)       # transient - retried on next resume
            else:
                add_pmap, add_freq = {}, defaultdict(int)
                try:
                    accumulate(tl[h], subs, cut, add_pmap, add_freq)
                except Exception as e:  # noqa: BLE001
                    print(f"[warn] {h}: {e!r}", flush=True)
                    failed.append(h)       # never mark done on a partial result
                else:
                    done.add(h)
                    for k, v in add_pmap.items():
                        pmap.setdefault(k, v)
                    for k, v in add_freq.items():
                        freq[k] += v

            if processed % 50 == 0:
                el = time.time() - t0
                rate = processed / el if el else 0
                left = (len(qualified) - processed) / rate if rate else 0
                print(f"[D] {processed}/{len(qualified)} users "
                      f"({rate:.2f}/s, eta {left / 60:.0f} min), "
                      f"{len(pmap)} problems, failed {len(failed)}", flush=True)
            if processed % a.checkpoint_every == 0:
                save_json_atomic(a.state, {"now": now, "done": sorted(done),
                                           "pmap": pmap, "freq": dict(freq),
                                           "failed": failed, "gone": gone})

    save_json_atomic(a.state, {"now": now, "done": sorted(done), "pmap": pmap,
                               "freq": dict(freq), "failed": failed, "gone": gone})
    print(f"[D] done: {len(done)} users, failed(pending) {len(failed)}, "
          f"gone {len(gone)}", flush=True)


if __name__ == "__main__":
    main()
