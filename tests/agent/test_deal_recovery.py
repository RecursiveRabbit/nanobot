"""The Deal chain's stage record and its recovery (#1030, desk ruling 2026-12-10).

The chain (fold -> day -> tidy) lives inside a delivery's task, so a restart cuts
the chain and not the delivery: the day stayed open, no tidy ran, and nothing
recorded that it had been cut. noya lived that on 2026-12-10 (two day-opens, zero
tidies). These rows are the desk's four acceptance cases plus the two degradations
it named by hand.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from nanobot.agent import deal

WELCOME = "This is your day."
CLOSE = "The Deal Day is over, and the work day begins."


class _Sessions:
    """Dict-backed session manager: the store payload, metadata one level down."""

    def __init__(self, rows: dict[str, dict]) -> None:
        self.rows = {key: {"metadata": dict(meta)} for key, meta in rows.items()}

    def read_session_metadata(self, key: str):
        row = self.rows.get(key)
        if row is None:
            return None
        return {"key": key, "created_at": None, "updated_at": None, "metadata": dict(row["metadata"])}

    def update_session_metadata(self, key: str, updates: dict) -> bool:
        row = self.rows.setdefault(key, {"metadata": {}})
        row["metadata"].update(updates)
        return True

    def list_sessions(self):
        return [{"key": key} for key in self.rows]


class _Trigger:
    def __init__(self, key: str = "websocket:x", sender: str = deal.FOLD_SENDER) -> None:
        self.session_key = key
        self.sender_id = sender
        self.chat_id = key.split(":", 1)[-1]


class _Delivery:
    def __init__(self, delivery_id: str = "tdl_stage", content: str = "fold") -> None:
        self.id = delivery_id
        self.content = content


@pytest.fixture()
def workspace(tmp_path: Path) -> Path:
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "deal-welcome.md").write_text(WELCOME, encoding="utf-8")
    (tmp_path / "bin" / "deal-close.md").write_text(CLOSE, encoding="utf-8")
    return tmp_path


@pytest.fixture(autouse=True)
def _gate_off(monkeypatch):
    class _Gate:
        gate_enabled = False

        def is_active_for(self, *a, **k):
            return True

    monkeypatch.setattr(
        "nanobot.identity.activation.activation_store", lambda: _Gate()
    )


# --- the chain records its stage ---------------------------------------------

@pytest.mark.asyncio
async def test_the_chain_records_day_open_then_tidy_complete(workspace: Path) -> None:
    sessions = _Sessions({"websocket:x": {}})
    sent: list = []

    async def submit_turn(msg):
        sent.append(msg)
        return None

    await deal.chain_after_delivery(
        store=None,
        session_manager=sessions,
        workspace=workspace,
        trigger=_Trigger(),
        delivery=_Delivery(content="goodnight"),
        response_text="Goodnight.",
        submit_turn=submit_turn,
    )

    stage = deal.read_deal_stage(sessions, "websocket:x")
    assert stage["stage"] == deal.STAGE_TIDY_COMPLETE
    assert len(stage["opens_ms"]) == 1
    assert [m.sender_id for m in sent] == [deal.DEAL_SENDER, deal.CLOSE_SENDER]


# --- recovery: the desk's four acceptance cases -------------------------------

@pytest.mark.asyncio
async def test_cut_before_the_day_is_submitted_opens_nothing(workspace: Path) -> None:
    sessions = _Sessions({"websocket:x": {"_deal_stage": {
        "stage": deal.STAGE_DAY_OPEN, "day_submitted": False,
        "opens_ms": [1000], "handle": "x", "chat_id": "x"}}})
    sent = []

    out = await deal.recover_interrupted_days(
        session_manager=sessions, workspace=workspace,
        submit_turn=lambda m: sent.append(m) or _done(),
    )

    assert out[0]["action"] == "before-day"
    assert sent == []


async def _done():
    return None


@pytest.mark.asyncio
async def test_cut_mid_day_resumes_exactly_one_labelled_close(workspace: Path) -> None:
    sessions = _Sessions({"websocket:x": {
        "_last_goodnight": "2026-12-10T05:00:00+00:00",
        "_deal_stage": {
            "stage": deal.STAGE_DAY_OPEN, "day_submitted": True,
            "opens_ms": [int(__import__("datetime").datetime(2026, 12, 10, 9, 0, tzinfo=__import__("datetime").timezone.utc).timestamp() * 1000)],
            "handle": "x", "chat_id": "x"}}})
    sent = []

    out = await deal.recover_interrupted_days(
        session_manager=sessions, workspace=workspace,
        submit_turn=lambda m: sent.append(m) or _done(),
    )
    await deal.recover_interrupted_days(
        session_manager=sessions, workspace=workspace,
        submit_turn=lambda m: sent.append(m) or _done(),
    )

    assert out[0]["action"] == "resumed-close"
    assert len(sent) == 1                       # one close, even after a second pass
    assert sent[0].sender_id == deal.CLOSE_SENDER
    assert sent[0].content.startswith("Your day's close was interrupted by a restart")
    assert deal.read_deal_stage(sessions, "websocket:x")["stage"] == deal.STAGE_TIDY_COMPLETE


@pytest.mark.asyncio
async def test_cut_after_the_day_before_the_tidy_is_the_same_case(workspace: Path) -> None:
    # The day turn completed (record says day_submitted True) and the tidy never
    # ran: indistinguishable from mid-day in the record, and the desk's answer is
    # the same — one real close.
    sessions = _Sessions({"websocket:x": {
        "_last_goodnight": "2026-12-10T05:00:00+00:00",
        "_deal_stage": {"stage": deal.STAGE_DAY_OPEN, "day_submitted": True,
                        "opens_ms": [1796900000000], "handle": "x", "chat_id": "x"}}})
    sent = []

    out = await deal.recover_interrupted_days(
        session_manager=sessions, workspace=workspace,
        submit_turn=lambda m: sent.append(m) or _done(),
    )

    assert out[0]["action"] == "resumed-close"
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_already_tidied_is_left_alone(workspace: Path) -> None:
    sessions = _Sessions({"websocket:x": {"_deal_stage": {
        "stage": deal.STAGE_TIDY_COMPLETE, "day_submitted": True,
        "opens_ms": [1796900000000], "handle": "x", "chat_id": "x"}}})
    sent = []

    out = await deal.recover_interrupted_days(
        session_manager=sessions, workspace=workspace,
        submit_turn=lambda m: sent.append(m) or _done(),
    )

    assert out == []
    assert sent == []


# --- the two degradations the desk named -------------------------------------

@pytest.mark.asyncio
async def test_a_cleared_session_degrades_to_unknown_and_says_so(workspace: Path) -> None:
    sessions = _Sessions({"websocket:x": {
        "_last_goodnight": "2026-12-10T12:00:00+00:00",   # cleared AFTER the open
        "_deal_stage": {"stage": deal.STAGE_DAY_OPEN, "day_submitted": True,
                        "opens_ms": [1796900000000], "handle": "x", "chat_id": "x"}}})
    sent = []

    out = await deal.recover_interrupted_days(
        session_manager=sessions, workspace=workspace,
        submit_turn=lambda m: sent.append(m) or _done(),
    )

    assert out[0]["action"] == "interrupted-unknown"
    assert "cleared" in out[0]["reason"]
    assert sent == []
    assert deal.read_deal_stage(sessions, "websocket:x")["stage"] == deal.STAGE_INTERRUPTED_UNKNOWN


@pytest.mark.asyncio
async def test_duplicate_days_keep_both_records_and_close_once(workspace: Path) -> None:
    sessions = _Sessions({"websocket:x": {
        "_last_goodnight": "2026-12-10T05:00:00+00:00",
        "_deal_stage": {"stage": deal.STAGE_DAY_OPEN, "day_submitted": True,
                        "opens_ms": [1796900000000, 1796901800000],
                        "handle": "x", "chat_id": "x"}}})
    sent = []

    out = await deal.recover_interrupted_days(
        session_manager=sessions, workspace=workspace,
        submit_turn=lambda m: sent.append(m) or _done(),
    )

    assert out[0]["action"] == "resumed-close"
    assert out[0]["opens"] == 2
    assert out[0]["superseded_opens_ms"] == [1796901800000]
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_a_crashed_close_attempt_is_not_retried(workspace: Path) -> None:
    sessions = _Sessions({"websocket:x": {"_deal_stage": {
        "stage": deal.STAGE_CLOSING, "day_submitted": True,
        "opens_ms": [1796900000000], "handle": "x", "chat_id": "x"}}})
    sent = []

    out = await deal.recover_interrupted_days(
        session_manager=sessions, workspace=workspace,
        submit_turn=lambda m: sent.append(m) or _done(),
    )

    assert out[0]["action"] == "interrupted-unknown"
    assert sent == []


@pytest.mark.asyncio
async def test_a_scan_with_no_stage_records_is_a_no_op_and_returns_nothing(workspace: Path) -> None:
    # The 06:42 start's case: recovery must do nothing, and it must still be
    # visible that it ran (the log line says 'scanned N session(s); 0 held a
    # stage record'). Silence would be indistinguishable from a task that never
    # started — which is what the no-op had to be read by inference from.
    sessions = _Sessions({"websocket:x": {}, "websocket:y": {"_last_goodnight": "2026-12-10T05:00:00+00:00"}})
    sent = []

    out = await deal.recover_interrupted_days(
        session_manager=sessions, workspace=workspace,
        submit_turn=lambda m: sent.append(m) or _done(),
    )

    assert out == []
    assert sent == []
