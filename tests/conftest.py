"""Suite-wide isolation for runtime state that resolves through the data dir.

Why this file exists (#137): the session-message tests construct the real
`SendSessionMessageTool`, and every send files a receipt at
`_receipts_path()` -> `get_runtime_subdir("session-messages") / "receipts.json"`
-> `get_config_path().parent`. Nothing in the rig isolated that, so a test run
wrote the LIVE receipt store — and because filing a receipt also prunes
anything older than `_RECEIPT_RETENTION_S`, a run under a mutated retention
constant deleted real receipts inside their documented 24h life.

Measured before the fix: one row moved the live file (mtime 09:47:31 ->
09:48:07, 27598 -> 27756 bytes) and the mutated 43_200 run took the live store
from 242 receipts / 23.6h to 172 / 11.7h.

The seam is a module attribute (`session_messages._RECEIPTS_PATH_OVERRIDE`)
rather than an environment variable, so a running process cannot point its own
receipts somewhere else by accident.
"""

from __future__ import annotations

import pytest
from pytest import MonkeyPatch


@pytest.fixture(scope="session", autouse=True)
def _isolated_receipt_store(tmp_path_factory: pytest.TempPathFactory) -> object:
    """Point receipt writing at a throwaway file for the whole suite."""
    from nanobot.agent.tools import session_messages as module

    doomed = tmp_path_factory.mktemp("session-message-receipts") / "receipts.json"
    patcher = MonkeyPatch()
    patcher.setattr(module, "_RECEIPTS_PATH_OVERRIDE", doomed)
    yield doomed
    patcher.undo()
