"""Fold-retry ledger — sweep-side regression tests.

Ruling: the-townline/requests/2026-11-08-from-pore-to-pore-fold-arming-queued-delivery.md
(Evans via nime, 2026-11-08): no fold while the agent is busy; retry
DELIVERY about an hour later and keep retrying until the prompt is
delivered. Evans 2026-11-10: delivery is the ledger's whole horizon — the
resident's reply is the fold stage's business, never this bookkeeping's,
so there is no decline/gate/sentinel classification here at all. Busy
then idle; repeated busy skips; restart with a due retry; duplicate
suppression; no watermark advance; a delivered prompt clears its entry;
provider errors requeue; goodnight cancellation; and a report containing
the busy-skip and the next attempt.

These run the REAL sweep script (subprocess) against fixture dirs via the
DAILY_COMPACTION_* seams, same pattern as test_fold_mint_sweep.py. When the
sweep or the prompt files are absent (pod checkouts, partial clones),
every test here skips rather than failing blind.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from nanobot.utils.runtime import EMPTY_FINAL_RESPONSE_MESSAGE

NANOBOT_REPO = Path(__file__).resolve().parents[2]
WORKSPACE = Path(
    os.environ.get("SWEEP_WORKSPACE", NANOBOT_REPO.parent / "workspace")
)
SWEEP = WORKSPACE / "bin" / "daily-compaction.sh"
TEMPLATE_FILE = WORKSPACE / "batons" / "TEMPLATE.json"
FOLD_PROMPT_FILE = WORKSPACE / "bin" / "fold-prompt.md"
MINT_PROMPT_FILE = WORKSPACE / "bin" / "fold-prompt-mint.md"

pytestmark = pytest.mark.skipif(
    not all(p.is_file() for p in (SWEEP, TEMPLATE_FILE, FOLD_PROMPT_FILE, MINT_PROMPT_FILE)),
    reason="sweep or baton skeleton not present in the sibling workspace",
)

REAL_TEMPLATE = TEMPLATE_FILE.read_bytes() if TEMPLATE_FILE.is_file() else b""
REAL_FOLD_PROMPT = FOLD_PROMPT_FILE.read_text().strip() if FOLD_PROMPT_FILE.is_file() else ""

KEY = "websocket:retry-test-0001"
TID = "compact-websocket-retry-test-0001"


def _write_session(sess_dir: Path, key: str, *, handle: str | None = "tester",
                   pending: bool = False, goodnight: str | None = None,
                   tail: list[dict] | None = None,
                   archived: int = 0,
                   extra_meta: dict | None = None) -> Path:
    """A minimal session file: metadata line + one qualifying work line +
    optional tail lines (the delivered turn's evidence)."""
    day = sess_dir / "deadbeefcafe"
    day.mkdir(parents=True, exist_ok=True)
    path = day / "session.jsonl"
    ts = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    metadata: dict = {"_compaction_route": {"channel": "websocket", "chat_id": "abc"}}
    if handle is not None:
        metadata["session_handle"] = handle
    if pending:
        metadata["pending_user_turn"] = True
    if goodnight is not None:
        metadata["_last_goodnight"] = goodnight
    if extra_meta:
        metadata.update(extra_meta)
    rows = [json.dumps({
        "_type": "metadata", "key": key, "created_at": ts, "updated_at": ts,
        "metadata": metadata, "last_archived": archived,
    })]
    rows.append(json.dumps({
        "role": "user", "content": "work today", "timestamp": ts,
    }))
    for extra in tail or []:
        rows.append(json.dumps(extra))
    path.write_text("\n".join(rows) + "\n")
    return path


def _age(path: Path, minutes: int = 20) -> None:
    """The beat's busy-guard reads mtime; age the file past it."""
    old = time.time() - minutes * 60
    os.utime(path, (old, old))


def _assistant(text: str, *, when: datetime | None = None) -> dict:
    return {"role": "assistant", "content": text,
            "timestamp": (when or datetime.now()).strftime("%Y-%m-%dT%H:%M:%S")}


@pytest.fixture()
def rig(tmp_path: Path):
    sess_dir = tmp_path / "sessions"
    trig_dir = tmp_path / "triggers"
    state_dir = tmp_path / "state"
    workspace = tmp_path / "workspace"
    for d in (sess_dir, state_dir):
        d.mkdir()
    (trig_dir / "inbox").mkdir(parents=True)
    (trig_dir / "processing").mkdir(parents=True)
    (trig_dir / "triggers.json").write_text('{"triggers": [], "version": 1}')
    (workspace / "batons").mkdir(parents=True)
    (workspace / "bin").mkdir(parents=True)
    (workspace / "batons" / "TEMPLATE.json").write_bytes(REAL_TEMPLATE)
    (workspace / "batons" / "tester_baton.json").write_text('{"written": true}')
    (workspace / "bin" / "fold-prompt.md").write_text(REAL_FOLD_PROMPT)
    (workspace / "bin" / "fold-prompt-mint.md").write_text("mint")
    cfg = tmp_path / "gateway-config.json"
    cfg.write_text("{}")

    def run(*, dry: bool = False, retry: bool = False, force: bool = True) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env.update({
            "DAILY_COMPACTION_SESS_DIR": str(sess_dir),
            "DAILY_COMPACTION_TRIGGERS_DIR": str(trig_dir),
            "DAILY_COMPACTION_WORKSPACE": str(workspace),
            "DAILY_COMPACTION_STATE_DIR": str(state_dir),
            "DAILY_COMPACTION_GATEWAY_CONFIG": str(cfg),
            "DAILY_COMPACTION_NOTIFY": "0",
        })
        # The rig is a fixture, not the world: an 05:00-only safety gate must not
        # decide whether a ledger row can be observed. Without this, five rows in
        # this file were red for every hour but five in the morning — found
        # 2026-12-05 when the gate turned them red and nothing said why. The gate
        # has its own row below, and that one runs WITHOUT the force.
        env.pop("DAILY_COMPACTION_FORCE", None)
        if force:
            env["DAILY_COMPACTION_FORCE"] = "1"
        if dry:
            env["DAILY_COMPACTION_DRY_RUN"] = "1"
        argv = ["bash", str(SWEEP)] + (["--retry"] if retry else [])
        return subprocess.run(argv, env=env, capture_output=True, text=True,
                              timeout=120)

    return {
        "sess_dir": sess_dir, "trig_dir": trig_dir, "state_dir": state_dir,
        "workspace": workspace, "run": run,
    }


def _deliveries(trig_dir: Path) -> list[dict]:
    return [json.loads(p.read_text()) for p in (trig_dir / "inbox").glob("*.json")]


def _ledger(rig) -> dict:
    f = rig["state_dir"] / "retry.json"
    return json.loads(f.read_text()) if f.is_file() else {}


def _arm(rig, path: Path, *, reason: str = "delivered", due: bool = True,
         attempts: int = 0, first_ago_s: int = 3600) -> None:
    """Write a retry entry the way the sweep would have, `first_ago_s` past."""
    now = time.time()
    first_at = now - first_ago_s
    (rig["state_dir"] / "retry.json").write_text(json.dumps({
        KEY: {
            "next_attempt_at": now - 60 if due else now + 3600,
            "attempts": attempts,
            "reason": reason,
            "first_at": first_at,
            "anchor": {"bytes": path.stat().st_size, "archived": 0,
                       "goodnight": ""},
        }
    }))


def _sweep_log(rig) -> str:
    f = rig["state_dir"] / "sweep.log"
    return f.read_text() if f.is_file() else ""


def _record_delivery(rig, *, status: str = "ok", when_ago_s: int = 1800) -> None:
    """Write the trigger-store's record of a delivery attempt, like the
    gateway does after running the trigger."""
    store = json.loads((rig["trig_dir"] / "triggers.json").read_text())
    store["triggers"].append({
        "id": TID, "name": TID, "enabled": True, "channel": "websocket",
        "chatId": "abc", "sessionKey": KEY, "senderId": "daily-compaction",
        "lastStatus": status,
        "lastError": None if status == "ok" else "provider error",
        "lastRunAtMs": int((time.time() - when_ago_s) * 1000)})
    (rig["trig_dir"] / "triggers.json").write_text(json.dumps(store))


def test_sweep_arms_busy_skip_and_reports_it(rig):
    path = _write_session(rig["sess_dir"], KEY, pending=True)
    before = path.read_bytes()
    r = rig["run"]()
    assert r.returncode == 0, r.stderr
    assert _deliveries(rig["trig_dir"]) == []  # nothing delivered while busy
    ent = _ledger(rig)[KEY]
    assert ent["reason"] == "busy-skip"
    assert ent["attempts"] == 0
    assert ent["next_attempt_at"] > time.time() + 3000  # ~1h ahead
    # the report names the busy-skip AND the next attempt time
    log = _sweep_log(rig)
    assert f"skip    {KEY} — busy (pending, idle 0m) — retry ~" in log
    assert "retry-tracked" in log
    assert "retry ledger:" in log
    assert KEY in log.split("retry ledger:")[1]
    # the watermark is untouched — the file is byte-identical
    assert path.read_bytes() == before


def test_beat_delivers_once_idle(rig):
    path = _write_session(rig["sess_dir"], KEY)
    _age(path)
    _arm(rig, path, reason="busy-skip")
    r = rig["run"](retry=True)
    assert r.returncode == 0, r.stderr
    ds = _deliveries(rig["trig_dir"])
    assert len(ds) == 1
    assert ds[0]["triggerId"] == TID
    assert ds[0]["content"] == REAL_FOLD_PROMPT
    ent = _ledger(rig)[KEY]
    assert ent["attempts"] == 1
    assert ent["next_attempt_at"] > time.time() + 3000


def test_repeated_busy_skips_keep_one_entry_and_deliver_nothing(rig):
    path = _write_session(rig["sess_dir"], KEY, pending=True)
    rig["run"]()
    rig["run"]()
    assert len(_ledger(rig)) == 1
    assert _deliveries(rig["trig_dir"]) == []
    # and a beat while still busy pushes the attempt out, delivering nothing
    _arm(rig, path, reason="busy-skip", attempts=2)
    r = rig["run"](retry=True)
    assert r.returncode == 0, r.stderr
    assert _deliveries(rig["trig_dir"]) == []
    ent = _ledger(rig)[KEY]
    assert ent["attempts"] == 2  # preserved, not reset
    assert ent["next_attempt_at"] > time.time() + 3000
    assert "still busy" in _sweep_log(rig)


def test_restart_with_due_retry_delivers(rig):
    # No sweep this process-life: the ledger file is the whole state. A fresh
    # invocation with a due entry is the restart case.
    path = _write_session(rig["sess_dir"], KEY)
    _age(path)
    _arm(rig, path, reason="busy-skip", attempts=3)
    r = rig["run"](retry=True)
    assert r.returncode == 0, r.stderr
    assert len(_deliveries(rig["trig_dir"])) == 1
    assert _ledger(rig)[KEY]["attempts"] == 4


def test_in_flight_delivery_is_never_duplicated(rig):
    path = _write_session(rig["sess_dir"], KEY)
    _age(path)
    _arm(rig, path)
    (rig["trig_dir"] / "inbox" / f"{int(time.time()*1000)}-existing.json").write_text(json.dumps({
        "id": "existing", "triggerId": TID, "content": REAL_FOLD_PROMPT,
        "createdAtMs": int(time.time() * 1000), "attempts": 0,
        "lastError": None}))
    r = rig["run"](retry=True)
    assert r.returncode == 0, r.stderr
    assert len(_deliveries(rig["trig_dir"])) == 1  # still exactly one
    assert KEY in _ledger(rig)  # entry kept for the next beat
    assert "coalesced" in _sweep_log(rig)


def test_an_old_page_on_file_still_suppresses_a_second_delivery(rig):
    # 2026-12-04, live: the in-flight set aged out at a hard 3h while the batch
    # was still draining (3h25m), so a page that was still QUEUED stopped
    # counting as in flight and a SECOND fold delivery was minted for the same
    # session. Its victim is a fresh Deal day, not only a delayed fold.
    # A page on file is a page that may still run; its age is not a licence to
    # mint another. The wait must name the age rather than say "in flight".
    path = _write_session(rig["sess_dir"], KEY)
    _age(path)
    _arm(rig, path)
    old_ms = int((time.time() - 4 * 3600) * 1000)
    (rig["trig_dir"] / "inbox" / f"{old_ms}-existing.json").write_text(json.dumps({
        "id": "existing", "triggerId": TID, "content": REAL_FOLD_PROMPT,
        "createdAtMs": old_ms, "attempts": 0, "lastError": None}))
    r = rig["run"](retry=True)
    assert r.returncode == 0, r.stderr
    got = _deliveries(rig["trig_dir"])
    assert len(got) == 1, "a second delivery was minted for a session with a page on file"
    assert got[0]["id"] == "existing"
    assert KEY in _ledger(rig)  # entry kept for the next beat
    log = _sweep_log(rig)
    assert "coalesced" in log
    assert "on file" in log  # the age is named, not hidden behind "in flight"


def test_a_gateway_shaped_page_on_file_suppresses_a_second_delivery(rig):
    # TWO SHAPES ON DISK. The beat mints flat pages; the gateway writes
    # {"version": 1, "delivery": {...}}. Duplicate suppression read
    # .get("triggerId") on the raw file, so a gateway-enqueued page was
    # invisible to it. A fold page sent through the trigger API is exactly that
    # shape, and it must suppress a second delivery just like a flat one.
    path = _write_session(rig["sess_dir"], KEY)
    _age(path)
    _arm(rig, path)
    old_ms = int((time.time() - 4 * 3600) * 1000)
    (rig["trig_dir"] / "inbox" / f"{old_ms}-nested.json").write_text(json.dumps({
        "version": 1,
        "delivery": {
            "id": "nested", "triggerId": TID, "content": REAL_FOLD_PROMPT,
            "createdAtMs": old_ms, "attempts": 0, "lastError": None}}))
    r = rig["run"](retry=True)
    assert r.returncode == 0, r.stderr
    got = _deliveries(rig["trig_dir"])
    assert [d.get("id") or (d.get("delivery") or {}).get("id") for d in got] == ["nested"]
    assert "coalesced" in _sweep_log(rig)


def test_a_queued_page_older_than_the_goodnight_is_held_not_delivered(rig):
    # The guard for the duplicate-fold half. Once a session's goodnight is NEWER
    # than a queued fold page's createdAt, that page must not fold the resident
    # again: the fold it was minted for already happened. Hold it (reversible,
    # named) — never delete it, because a page is somebody's record.
    # Inbox only: a page in processing/ is either running or #16's recovery's.
    gn = datetime.now().isoformat()
    path = _write_session(rig["sess_dir"], KEY, goodnight=gn)
    _age(path)
    _arm(rig, path, first_ago_s=7200)
    old_ms = int((time.time() - 2 * 3600) * 1000)
    (rig["trig_dir"] / "inbox" / f"{old_ms}-stale.json").write_text(json.dumps({
        "id": "stale", "triggerId": TID, "content": REAL_FOLD_PROMPT,
        "createdAtMs": old_ms, "attempts": 0, "lastError": None}))
    r = rig["run"](retry=True)
    assert r.returncode == 0, r.stderr
    assert _deliveries(rig["trig_dir"]) == []
    held = list((rig["trig_dir"] / "held").glob("*stale*"))
    assert len(held) == 1, "the stale page was not held"
    assert "stale" in _sweep_log(rig).lower()


def test_a_page_newer_than_the_goodnight_is_left_alone(rig):
    # The control that makes the row above a measurement: a goodnight OLDER than
    # the page means the page is the current fold, not a duplicate of a finished
    # one. It must survive untouched, in the inbox, with nothing held.
    gn = (datetime.now() - timedelta(hours=2)).isoformat()
    path = _write_session(rig["sess_dir"], KEY, goodnight=gn)
    _age(path)
    now_ms = int(time.time() * 1000)
    (rig["trig_dir"] / "inbox" / f"{now_ms}-fresh.json").write_text(json.dumps({
        "id": "fresh", "triggerId": TID, "content": REAL_FOLD_PROMPT,
        "createdAtMs": now_ms, "attempts": 0, "lastError": None}))
    r = rig["run"](retry=True)
    assert r.returncode == 0, r.stderr
    assert [d["id"] for d in _deliveries(rig["trig_dir"])] == ["fresh"]
    assert list((rig["trig_dir"] / "held").glob("*")) == []


def test_the_off_window_gate_refuses_without_the_force(rig):
    # The 2026-11-25 gate ("running it now folds the house") had no row at all
    # until 2026-12-05, when it was found by turning five unrelated ledger rows
    # red. That absence is the point: a safety control nobody tests is a control
    # nobody can see fail. Non-interactive + no force + outside 05:00 must refuse
    # with exit 3 and enqueue nothing.
    if time.localtime().tm_hour == 5:
        pytest.skip("inside the 05:00 window; the gate is designed to pass here")
    _write_session(rig["sess_dir"], KEY)
    r = rig["run"](force=False)
    assert r.returncode == 3, (r.returncode, r.stderr)
    assert "outside the 05:00 window" in r.stderr
    assert _deliveries(rig["trig_dir"]) == []


def test_goodnight_cancels_every_pending_retry(rig):
    path = _write_session(rig["sess_dir"], KEY,
                          goodnight=datetime.now().isoformat())
    _age(path)
    _arm(rig, path, first_ago_s=7200)
    r = rig["run"](retry=True)
    assert r.returncode == 0, r.stderr
    assert _deliveries(rig["trig_dir"]) == []
    assert KEY not in _ledger(rig)
    assert "folded" in _sweep_log(rig)


def test_busy_arm_with_work_text_redelivers_not_declines(rig):
    # The nime shape (2026-11-10): armed while the agent was busy; its
    # in-flight turn finished after arming with ordinary work text; no
    # fold prompt was ever delivered. The bookkeeping must not read that
    # text as an answer — it delivers.
    tail = [_assistant("The blockers are cleared. Pushing the record now.")]
    path = _write_session(rig["sess_dir"], KEY, tail=tail)
    _age(path)
    _arm(rig, path, reason="busy-skip")
    r = rig["run"](retry=True)
    assert r.returncode == 0, r.stderr
    assert len(_deliveries(rig["trig_dir"])) == 1
    assert _ledger(rig)[KEY]["attempts"] == 1
    assert "declined" not in _sweep_log(rig)


def test_delivered_prompt_clears_entry_without_reading_the_reply(rig):
    # Delivery is the whole horizon: once the prompt is delivered, the
    # entry clears — whatever the resident says is the fold stage's issue.
    tail = [_assistant("Sleep is wrong tonight — the bench run is mid-flight; "
                       "I'll fold in the morning. Carrying on.")]
    path = _write_session(rig["sess_dir"], KEY, tail=tail)
    _age(path)
    _arm(rig, path, reason="delivered")
    _record_delivery(rig, status="ok")
    r = rig["run"](retry=True)
    assert r.returncode == 0, r.stderr
    assert _deliveries(rig["trig_dir"]) == []
    assert KEY not in _ledger(rig)
    assert "delivered" in _sweep_log(rig)
    assert "declined" not in _sweep_log(rig)


def test_provider_error_requeues(rig):
    path = _write_session(rig["sess_dir"], KEY)
    _age(path)
    _arm(rig, path)
    store = json.loads((rig["trig_dir"] / "triggers.json").read_text())
    store["triggers"].append({
        "id": TID, "name": TID, "enabled": True, "channel": "websocket",
        "chatId": "abc", "sessionKey": KEY, "senderId": "daily-compaction",
        "lastStatus": "error", "lastError": "provider 529",
        "lastRunAtMs": int((time.time() - 1800) * 1000)})
    (rig["trig_dir"] / "triggers.json").write_text(json.dumps(store))
    r = rig["run"](retry=True)
    assert r.returncode == 0, r.stderr
    assert len(_deliveries(rig["trig_dir"])) == 1
    ent = _ledger(rig)[KEY]
    assert ent["attempts"] == 1
    assert ent["reason"] == "delivery-error"


def test_harness_nonanswer_does_not_change_delivery_bookkeeping(rig):
    tail = [_assistant(EMPTY_FINAL_RESPONSE_MESSAGE)]
    path = _write_session(rig["sess_dir"], KEY, tail=tail)
    _age(path)
    _arm(rig, path)
    _record_delivery(rig, status="ok")
    r = rig["run"](retry=True)
    assert r.returncode == 0, r.stderr
    assert _deliveries(rig["trig_dir"]) == []
    assert KEY not in _ledger(rig)
    assert "delivered" in _sweep_log(rig)


def test_pause_gate_text_is_not_a_verdict(rig):
    tail = [_assistant("⏸ **Context pause gate.**\n\nThis turn crossed the "
                       "model's context window … send `/strip-again` …")]
    path = _write_session(rig["sess_dir"], KEY, tail=tail)
    _age(path)
    _arm(rig, path)
    _record_delivery(rig, status="ok")
    r = rig["run"](retry=True)
    assert r.returncode == 0, r.stderr
    assert _deliveries(rig["trig_dir"]) == []
    assert KEY not in _ledger(rig)
    assert "delivered" in _sweep_log(rig)


def test_dry_run_arms_and_delivers_nothing(rig):
    path = _write_session(rig["sess_dir"], KEY, pending=True)
    rig["run"](dry=True)
    assert _ledger(rig) == {}
    assert _deliveries(rig["trig_dir"]) == []
    _age(path)
    _arm(rig, path)
    r = rig["run"](dry=True, retry=True)
    assert r.returncode == 0, r.stderr
    assert _deliveries(rig["trig_dir"]) == []
    # the ledger on disk is untouched by the rehearsal
    assert _ledger(rig)[KEY]["attempts"] == 0


def _pin_window(rig, window: int, preset: str = "testpin") -> None:
    cfg = rig["sess_dir"].parent / "gateway-config.json"
    cfg.write_text(json.dumps({
        "modelPresets": {preset: {"contextWindowTokens": window}},
        "agents": {"defaults": {"modelPreset": preset}},
    }))


def test_busy_gate_yields_to_context_pressure(rig):
    """A session at nine tenths of its window gets the fold even if it wrote
    a second ago: the fold outranks the work, and a wedged agent cannot run a
    work turn anyway (nime, 2026-11-11 — three mornings lost to this)."""
    _pin_window(rig, 1000)
    path = _write_session(
        rig["sess_dir"], KEY, pending=True,
        extra_meta={"_nanobot_model_preset": "testpin",
                    "_last_usage": {"context_tokens": 980}},
    )
    _arm(rig, path, reason="busy-skip")
    r = rig["run"](retry=True)
    assert r.returncode == 0, r.stderr
    ds = _deliveries(rig["trig_dir"])
    assert len(ds) == 1, "pressure must outrank the busy gate"
    assert "busy gate overridden: pressure" in _sweep_log(rig)


def test_busy_gate_yields_to_a_dead_turn(rig):
    """pending_user_turn set with the file quiet for 20+ minutes is a turn
    that died without an end; nothing will ever clear the flag, so the fold
    must not wait on it forever."""
    path = _write_session(rig["sess_dir"], KEY, pending=True)
    _age(path, minutes=25)
    _arm(rig, path, reason="busy-skip")
    r = rig["run"](retry=True)
    assert r.returncode == 0, r.stderr
    ds = _deliveries(rig["trig_dir"])
    assert len(ds) == 1, "a dead turn must not hold the fold shut"
    assert "busy gate overridden: dead-turn" in _sweep_log(rig)


# ---------------------------------------------------------------------------
# 2026-12-11: the trigger row must be on disk before the page that names it.
#
# At 05:00 the runner claimed pages while the sweep was still enqueuing, and
# dropped eight of fourteen with "Trigger: dropped delivery ... trigger not
# found": the page was claimable the millisecond it landed in inbox/, but
# triggers.json was written once, after the whole loop. Six residents folded
# only on the 06:10 beat's redelivery; two reached the context gate instead.
# The race needs a live runner claiming within milliseconds, so these rows
# assert the ORDER and the ATOMICITY in the script rather than replaying it.
# Mutation: delete a _flush_trigger_store() call, or make the publish a plain
# json.dump instead of temp+rename, and one of these goes red.
# ---------------------------------------------------------------------------

def test_the_trigger_row_is_published_before_its_page():
    src = SWEEP.read_text()
    starts = [i for i in range(len(src))
              if src.startswith("_ensure_trigger(tid, key, channel, chat_id)", i)
              and not src[max(0, i - 4):i].endswith("def ")]
    assert len(starts) == 2, (
        f"expected the enqueue and the redeliver call sites, found {len(starts)}"
    )
    for i_ensure in starts:
        i_flush = src.find("_flush_trigger_store()", i_ensure)
        i_page = src.find("-{did}.json", i_ensure)
        assert i_page != -1, "no inbox page write after _ensure_trigger"
        assert i_flush != -1, "no _flush_trigger_store() call after _ensure_trigger"
        assert i_flush < i_page, (
            "the runner can claim a page whose trigger row is not on disk yet"
        )


def test_the_trigger_store_publish_is_atomic():
    src = SWEEP.read_text()
    i_def = src.find("def _flush_trigger_store():")
    assert i_def != -1, "the publish helper is gone"
    i_next = src.find("\ndef _branch_and_content(", i_def)
    body = src[i_def:i_next]
    assert "os.replace(" in body, (
        "a plain dump lets the runner read a half-written store and drop the page"
    )
    assert ".tmp-" in body, "no temp+rename: the publish is not atomic"


def test_a_due_time_a_second_ahead_is_this_pass_s(rig):
    """2026-12-11: the beat stamps next_attempt_at one hour from its own start
    (06:10:01.99) and cron fires at :10:01, so the entry came due 0.99 s after
    the pass that was meant to judge it and was skipped — 8 tracked, 0 actions,
    at 07:10. A due time a couple of seconds ahead is this pass's business."""
    path = _write_session(rig["sess_dir"], KEY)
    _age(path)
    now = time.time()
    (rig["state_dir"] / "retry.json").write_text(json.dumps({KEY: {
        "next_attempt_at": now + 2,
        "attempts": 0,
        "reason": "delivered",
        "first_at": now - 3600,
        "anchor": {"bytes": path.stat().st_size, "archived": 0, "goodnight": ""},
    }}))
    r = rig["run"](retry=True)
    assert r.returncode == 0, r.stderr
    assert len(_deliveries(rig["trig_dir"])) == 1, (
        "an entry due within this pass's second must not wait an hour"
    )


def test_the_trigger_store_is_never_written_in_place():
    """2026-12-11, from dova's census of the 05:00 batch: after 2c4189d fixed
    the ORDER, the sweep's final save was still a truncate-and-write, so a
    reader could catch a partial file. The gateway then moved it aside as
    .corrupt-<ts> and started with no triggers (43 -> 0), and every page
    already handed over said "trigger not found". Every write to the store
    must go through the atomic helper; a single in-place write is enough to
    lose the whole file."""
    src = SWEEP.read_text()
    assert src.count('open(trig_path, "w")') == 0, (
        "an in-place write to triggers.json remains: a reader can see a partial store"
    )
