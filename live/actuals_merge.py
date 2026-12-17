"""One merge of the Mac's and Mya's copies of an Actuals store, used on both machines.

upload_to_mya.sh used to pull Mya's copy, merge, and seconds later copy the merged file over hers.
A + (or a fill, an X) tapped in between was overwritten (user 2026-12-17: 'close that gap'). Now the
Mac sends its copy to Mya and Mya merges it into her CURRENT file, under the lock the site's own
Actuals writes hold (webapp._actuals_lock), so there is no window.

    python3 actuals_merge.py --into <store.json> < incoming.json      (runs on Mya)

Standard library only: Mya's system python runs it.
"""
from __future__ import annotations
import fcntl, json, os, sys, tempfile, time
from pathlib import Path

# The user's inline edits, typed on the site, so Mya's copy wins. qty: contracts (2026-11-02);
# closed: X -> Closed (2026-11-05). Everything else (marks, settlement) comes from the Mac.
USER_KEYS = ("actual_credit", "actual_max_loss", "qty", "closed")


def empty() -> dict:
    return {"version": 1, "trades": []}


def merge(local: dict, remote: dict) -> dict:
    """local = the Mac's copy, remote = Mya's. Field-aware (2026-09-15): the Mac's trade is the base,
    Mya's USER_KEYS go on top; trades only one side has are kept."""
    merged = empty()
    loc = {t.get("id"): t for t in (local.get("trades") or []) if t.get("id")}
    rem = {t.get("id"): t for t in (remote.get("trades") or []) if t.get("id")}
    # Ids X'd on the site are tombstoned in Mya's "deleted" (2026-10-14). Tombstones start on Mya, the
    # local ones are copies: a trade Mya holds and no longer lists was added back after its X (NEE
    # 80/81, 2026-12-17), so the local copy's tombstone is stale.
    deleted = set(remote.get("deleted") or []) | {d for d in (local.get("deleted") or []) if d not in rem}
    out = []
    for tid in list(loc) + [k for k in rem if k not in loc]:
        if tid in deleted:
            continue
        if tid in loc and tid in rem:
            t = dict(loc[tid])
            for k in USER_KEYS:
                if k in rem[tid]:
                    t[k] = rem[tid][k]
            out.append(t)
        else:
            out.append(loc.get(tid) or rem.get(tid))
    merged["trades"] = out
    if deleted:
        merged["deleted"] = sorted(deleted)
    updated = max([x for x in (local.get("updated_at"), remote.get("updated_at")) if x] or [""])
    if updated:
        merged["updated_at"] = updated
    return merged


def lock(path: Path, timeout: float = 15.0):
    """Exclusive lock for a store; close the returned file to release it. Raises TimeoutError."""
    f = open(str(path) + ".lock", "a")
    end = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f
        except OSError:
            if time.monotonic() >= end:
                f.close()
                raise TimeoutError(f"{path.name} is locked")
            time.sleep(0.05)


def merge_into(path: Path, incoming: dict) -> dict:
    if not isinstance(incoming, dict) or not isinstance(incoming.get("trades"), list):
        raise ValueError("incoming store has no trades list")
    with lock(path):
        # An unreadable store raises here and is left alone, never replaced by the incoming copy.
        current = json.loads(path.read_text()) if path.exists() else empty()
        merged = merge(incoming, current)
        mode = (path.stat().st_mode & 0o777) if path.exists() else 0o600
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".json")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(merged, f, indent=2)
            os.chmod(tmp, mode)
            os.replace(tmp, path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
    return merged


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "--into":
        sys.exit(__doc__)
    m = merge_into(Path(sys.argv[2]), json.load(sys.stdin))
    print(f"merged {len(m['trades'])} trade(s)")
