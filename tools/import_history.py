#!/usr/bin/env python3
"""Backfill bts_log.db from the Home Assistant recorder.

Replays each slot's mode/voltage/current/temperature/counter history and
files every charge or discharge it finds as a run (source='imported'), using
the same rules as the live logger. Runs only once unless --force.

usage: python3 -I import_history.py [/config/home-assistant_v2.db] [/config/bts_log.db] [--force]
"""

from __future__ import annotations

import bisect
import json
import os
import sqlite3
import sys

sys.path.insert(
    0,
    os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "custom_components", "lion_lvrt"
    ),
)
from history_store import MIN_ACTIVE_S, BtsStore, plausible, sanitize  # noqa: E402

TEST_STATES = ("check_rest", "charge", "rest", "discharge", "discharge_rest", "recharge")
GAP_S = 60  # an unavailable gap shorter than this does not end a run
SESSION_IDLE_S = 120
STATE_OUTCOME = {"fault": "fault", "aborted": "aborted", "complete": "complete"}


def main() -> None:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    force = "--force" in sys.argv
    ha_db = args[0] if args else "/config/home-assistant_v2.db"
    out_db = args[1] if len(args) > 1 else "/config/bts_log.db"

    store = BtsStore(out_db)
    with store._lock:  # noqa: SLF001
        n = store._db.execute("SELECT COUNT(*) FROM runs WHERE source='imported'").fetchone()[0]  # noqa: SLF001
    if n and not force:
        print(f"{n} imported runs already present; pass --force to import again")
        return

    ha = sqlite3.connect(f"file:{ha_db}?mode=ro", uri=True)
    reg = json.load(open("/config/.storage/core.entity_registry"))["data"]["entities"]
    by_uid = {e["unique_id"]: e["entity_id"] for e in reg if e.get("platform") == "lion_lvrt"}
    entries = sorted({u.split("_slot")[0] for u in by_uid if "_slot" in u})
    lion_cycles = _lion_cycles()

    total = 0
    for entry in entries:
        for slot0 in range(8):
            ids = {
                k: by_uid.get(f"{entry}_slot{slot0}_{u}")
                for k, u in {
                    "mode": "mode", "state": "state", "v": "voltage", "i": "current",
                    "temp": "temperature", "cmah": "bts_charge_mah",
                    "cmwh": "bts_charge_mwh", "dmah": "bts_discharge_mah",
                    "dmwh": "bts_discharge_mwh", "model": "model",
                    "cap": "capacity", "cc": "charge_c", "dc": "discharge_c",
                    "chem": "chemistry",
                }.items()
            }
            if not ids["mode"]:
                continue
            series = {k: _series(ha, e) for k, e in ids.items() if e}
            total += _import_slot(store, slot0 + 1, series, lion_cycles)
    print(f"imported {total} runs into {out_db}")


def _series(ha, entity_id):
    row = ha.execute(
        "SELECT metadata_id FROM states_meta WHERE entity_id=?", (entity_id,)
    ).fetchone()
    if not row:
        return [], []
    rows = ha.execute(
        "SELECT last_updated_ts, state FROM states WHERE metadata_id=? "
        "ORDER BY last_updated_ts",
        row,
    ).fetchall()
    return [r[0] for r in rows], [r[1] for r in rows]


def _at(series, ts, numeric=True):
    times, vals = series
    k = bisect.bisect_right(times, ts) - 1
    if k < 0:
        return None
    v = vals[k]
    if not numeric:
        return v
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _lion_cycles():
    out = []
    path = "/config/.storage"
    for name in os.listdir(path):
        if name.startswith("lion_lvrt_assignments."):
            try:
                out += json.load(open(os.path.join(path, name)))["data"]["cycles"]
            except Exception:  # noqa: BLE001
                pass
    from datetime import datetime  # noqa: PLC0415

    for c in out:
        try:
            c["_ts"] = datetime.fromisoformat(c["timestamp"]).timestamp()
        except Exception:  # noqa: BLE001
            c["_ts"] = 0
    return out


def _segments(mode_series):
    """[(direction, start, end)] from the mode history, pauses bridged."""
    times, vals = mode_series
    segs = []
    cur = None  # [direction, start, last_seen_flowing]
    for ts, v in zip(times, vals):
        if v in ("charge", "discharge"):
            if cur and cur[0] == v:
                cur[2] = ts
                continue
            if cur:
                segs.append((cur[0], cur[1], ts))
            cur = [v, ts, ts]
        elif v == "paused" and cur:
            continue  # frozen, not finished
        elif v in ("unavailable", "unknown") and cur:
            continue  # decided when it comes back
        elif cur:
            segs.append((cur[0], cur[1], ts))
            cur = None
    if cur:
        segs.append((cur[0], cur[1], cur[2]))
    return segs


def _import_slot(store, slot, s, lion_cycles) -> int:
    segs = _segments(s["mode"])
    n = 0
    last_end, session = None, ""
    for direction, start, end in segs:
        pre = "c" if direction == "charge" else "d"
        times = sorted(
            {t for k in ("v", "i", "temp", pre + "mah") for t in s[k][0] if start <= t <= end}
        )
        # Active time: wall time minus the paused / unavailable stretches.
        mode_t, mode_v = s["mode"]
        rows, t_active, prev = [], 0.0, None
        for ts in times:
            m = _at(s["mode"], ts, numeric=False)
            if m != direction:
                prev = None
                continue
            if prev is not None:
                t_active += min(ts - prev, 10.0)
            prev = ts
            rows.append(
                (ts, round(t_active, 1), _at(s["v"], ts), _at(s["i"], ts),
                 _at(s[pre + "mah"], ts), _at(s[pre + "mwh"], ts), _at(s["temp"], ts))
            )
        if len(rows) < 3 or rows[-1][1] < MIN_ACTIVE_S:
            continue
        rows = [sanitize((0, *r))[1:] for r in rows]
        after = _at(s["state"], end + 1, numeric=False) if "state" in s else ""
        if after in TEST_STATES:
            outcome = "phase"
        else:
            outcome = STATE_OUTCOME.get(after, "stopped")
        lion = next(
            (c for c in lion_cycles
             if c.get("slot") == slot - 1 and c.get("direction") == direction
             and abs(c["_ts"] - end) < 30),
            None,
        )
        mah = next((r[4] for r in reversed(rows) if r[4] is not None), 0)
        mwh = next((r[5] for r in reversed(rows) if r[5] is not None), 0)
        if lion:
            outcome = lion.get("outcome") or outcome
            l_mah, l_mwh = plausible(lion.get("mah"), lion.get("mwh"), rows[-1][1])
            mah = l_mah or mah
            mwh = l_mwh or mwh
        model = _at(s["model"], start, numeric=False) if "model" in s else ""
        model = "" if model in (None, "none", "unavailable", "unknown") else model
        cap = _at(s["cap"], start) if "cap" in s else 0
        c_rate = _at(s["cc" if direction == "charge" else "dc"], start) if "cc" in s else 0
        if last_end is None or start - last_end > SESSION_IDLE_S:
            session = ""
        currents = sorted(abs(r[3]) for r in rows if r[3] is not None)
        nominal = round(currents[min(len(currents) - 1, int(len(currents) * 0.8))], 2) if currents else 0
        states = [_at(s["state"], ts, numeric=False) for ts in (start + 2, (start + end) / 2)] if "state" in s else []
        phase = next((p for p in states if p in ("charge", "discharge", "recharge", "direct")), "")
        run = store.open_run(
            started=start, slot=slot, direction=direction, mode="imported", phase=phase,
            session=session, cell_type=model, model=model,
            chemistry=(_at(s["chem"], start, numeric=False) or "") if "chem" in s else "",
            capacity_mah=cap or 0, c_rate=c_rate or 0, current_a=nominal,
            v_start=rows[0][2], source="imported",
        )
        if not session:
            session = run["run_no"]
            store.update_run(run["id"], session=session)
        store.add_samples([(run["id"], ts, t, v, i, mah_, mwh_, temp)
                           for ts, t, v, i, mah_, mwh_, temp in rows])
        tmax = store.final_counters(run["id"])[2]
        store.update_run(
            run["id"], ended=end, outcome=outcome, mah=mah, mwh=mwh,
            active_s=rows[-1][1], v_end=rows[-1][2], t_max=tmax,
        )
        last_end = end
        n += 1
        print(f"  slot {slot} {direction:9} {phase:9} {run['run_no']}  {rows[-1][1]/60:6.1f} min  "
              f"{nominal:4.2f} A  {mah:7.1f} mAh  {outcome}")
    return n


if __name__ == "__main__":
    main()
