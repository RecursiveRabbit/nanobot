"""Apply file edits by providing structured edit instructions."""

from __future__ import annotations

import difflib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from nanobot.agent.tools.base import ToolResult, tool_parameters
from nanobot.agent.tools.filesystem import _FsTool  # pyright: ignore[reportPrivateUsage]
from nanobot.agent.tools.schema import (
    ArraySchema,
    BooleanSchema,
    ObjectSchema,
    StringSchema,
    tool_parameters_schema,
)


@dataclass(slots=True)
class _PatchSummary:
    action: str
    path: str
    added: int = 0
    deleted: int = 0


class _PatchError(ValueError):
    pass


def _validate_patch_path(path: str) -> str:
    normalized = path.strip()
    if not normalized:
        raise _PatchError("patch path cannot be empty")
    if "\0" in normalized:
        raise _PatchError(f"patch path contains a null byte: {path!r}")
    return normalized


def _text_line_count(text: str) -> int:
    if not text:
        return 0
    return len(text.splitlines())


def _line_diff_stats(before: str, after: str) -> tuple[int, int]:
    before_lines = before.replace("\r\n", "\n").splitlines()
    after_lines = after.replace("\r\n", "\n").splitlines()
    added = 0
    deleted = 0
    matcher = difflib.SequenceMatcher(a=before_lines, b=after_lines, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        if tag in ("replace", "delete"):
            deleted += i2 - i1
        if tag in ("replace", "insert"):
            added += j2 - j1
    return added, deleted


def _append_text(content: str, addition: str) -> str:
    """Append text without merging it into an unterminated final line."""
    base = content.replace("\r\n", "\n")
    extra = addition.replace("\r\n", "\n")
    if base and extra and not base.endswith("\n") and not extra.startswith("\n"):
        base += "\n"
    combined = base + extra
    if combined and not combined.endswith("\n"):
        combined += "\n"
    return combined


def _format_summary(summary: _PatchSummary) -> str:
    stats = ""
    if summary.added or summary.deleted:
        stats = f" (+{summary.added}/-{summary.deleted})"
    return f"- {summary.action} {summary.path}{stats}"


# A token worth searching a file for: three or more word characters. Shorter than that and the
# token matches everything, which produces a "nearest lines" list that is really noise.
_ANCHOR_TOKEN = re.compile(r"[A-Za-z0-9_]{3,}")


def _anchor_tokens(text: str, limit: int = 8) -> list[str]:
    """Distinct 3+ character word tokens in an anchor, in the order they appear."""
    ordered: list[str] = []
    for match in _ANCHOR_TOKEN.finditer(text):
        token = match.group(0)
        if token not in ordered:
            ordered.append(token)
        if len(ordered) >= limit:
            break
    return ordered


def _anchor_hint(content: str, old_text: str, path: str) -> str:
    """Say which part of the anchor is not in the file, or where it moved to.

    Only lines that literally contain a token are printed. There is deliberately no fuzzy
    match and no nearest-guess: a plausible-looking wrong anchor is how a caller edits a line
    they did not mean, which is worse than being told the text is absent.

    The token is chosen for INFORMATION, not position. A token the file does not contain at
    all explains the failure outright, so it wins; failing that the LEAST COMMON token is
    used, because the first word in an anchor is usually a keyword (`return`, `def`, `import`)
    whose matching lines are noise rather than news.
    """
    tokens = _anchor_tokens(old_text)
    if not tokens:
        return (
            "\n  the anchor contains no word of 3+ characters to search for;"
            " paste an exact run of the file's own text"
        )

    lines = content.splitlines()
    counts = {token: sum(1 for line in lines if token in line) for token in tokens}

    for token in tokens:
        if counts[token] == 0:
            return f"\n  no line in {path} contains {token!r} -- the anchor is not in this file"

    token = min(tokens, key=lambda t: counts[t])
    hits = [(number, line) for number, line in enumerate(lines, start=1) if token in line]
    shown = hits[:3]
    body = "\n".join(f"    {number}: {line.strip()[:160]}" for number, line in shown)
    tail = ""
    if len(hits) > len(shown):
        tail = f"\n    ... and {len(hits) - len(shown)} more line(s) contain it"
    return f"\n  nearest line(s) containing {token!r} in {path}:\n{body}{tail}"


@tool_parameters(
    tool_parameters_schema(
        edits=ArraySchema(
            items=ObjectSchema(
                path=StringSchema(
                    "Path to the file to edit. Relative paths resolve against the "
                    "workspace; absolute paths and '..' obey the workspace access policy."
                ),
                action=StringSchema(
                    "Operation type: replace or add.",
                    enum=["replace", "add"],
                ),
                old_text=StringSchema(
                    "Exact text to search for in the file. Required for replace.",
                    nullable=True,
                ),
                new_text=StringSchema(
                    "Text to replace with or append. Required for replace and add.",
                    nullable=True,
                ),
                required=["path", "action"],
            ),
            description="List of edits to apply. Each edit specifies a file and the change to make.",
            min_items=1,
            max_items=20,
        ),
        dry_run=BooleanSchema(
            description="Validate and summarize the patch without writing files.",
            default=False,
        ),
        required=["edits"],
    )
)
class ApplyPatchTool(_FsTool):
    """Apply file edits by providing structured edit instructions."""
    _scopes = {"core", "subagent"}

    @property
    def name(self) -> str:
        return "apply_patch"

    @property
    def description(self) -> str:
        return (
            "Default tool for code edits. Supports multi-file changes in a single call. "
            "Provide a list of structured edits, each specifying a file path, action "
            "(replace/add), and the exact text to change. "
            "Paths are resolved by the current workspace access policy. "
            "Set dry_run=true to validate and preview without writing files. "
            "Use edit_file only for small exact replacements on a single file."
        )

    # One minimal valid payload, kept beside the schema so the example cannot drift from the
    # thing it is an example of.
    _ENVELOPE_EXAMPLE = (
        '{"edits": [{"path": "some/file.py", "action": "replace", '
        '"old_text": "...", "new_text": "..."}]}'
    )

    def schema_rejection_hint(
        self, params: dict[str, Any], errors: list[str]
    ) -> str | None:
        """Turn the schema's diagnosis into a correction the caller can act on.

        The measured fault this answers was a caller flattening ONE edit to the top level:
        `{"path": ..., "action": ..., "old_text": ...}` with no `edits` array, which the
        validator correctly reported as `missing required edits[0].path; unexpected parameter
        path` -- a sentence that names the key placement but shows no way out of it.

        Side effect, and it is the only reason this is not a pure function: each call counts
        one schema rejection for this session and, from the SECOND onward, appends the last
        payload this session had accepted. That memory lives on the per-session
        `FileStates`, so a template can never come from another session.
        """
        lines = ["  received keys: " + (", ".join(sorted(str(k) for k in params)) or "(none)")]
        edits = params.get("edits")
        if isinstance(edits, list):
            edits_list = cast(list[Any], edits)
            first: Any = edits_list[0] if edits_list else None
            if isinstance(first, dict):
                first_map = cast(dict[str, Any], first)
                inner = ", ".join(sorted(str(k) for k in first_map)) or "(none)"
                lines.append(f"  edits[0] keys: {inner}")
            elif first is None:
                lines.append("  edits: [] -- empty, and at least one edit is required")
            else:
                lines.append(f"  edits[0] is {type(first).__name__}, not an object")
        elif edits is None:
            lines.append("  edits: absent")
        else:
            lines.append(f"  edits is {type(edits).__name__}, not a list")

        lines.append("  each edit is an object and `path` goes INSIDE it, not beside `edits`:")
        lines.append(f"  {self._ENVELOPE_EXAMPLE}")

        # Session-scoped teaching. `self.name` rather than a literal so a rename cannot
        # silently split one tool's memory into two.
        states = self._file_states
        if states.note_schema_rejection(self.name) >= 2:
            template = states.last_accepted_payload(self.name)
            if template is not None:
                lines.append(
                    "  this session's last ACCEPTED apply_patch payload, shape only, "
                    "long strings shortened:"
                )
                lines.append("  " + json.dumps(template, ensure_ascii=False)[:800])
        return "\n".join(lines)

    async def execute(
        self,
        edits: list[object] | None = None,
        dry_run: bool = False,
        **kwargs: Any,
    ) -> str:
        try:
            if not edits:
                raise _PatchError("must provide edits")

            writes: dict[Path, str] = {}
            summaries: list[_PatchSummary] = []

            for edit_value in edits:
                if not isinstance(edit_value, dict):
                    raise _PatchError("each edit must be an object")
                edit = cast(dict[str, Any], edit_value)
                raw_path = edit.get("path")
                if not isinstance(raw_path, str):
                    raise _PatchError("path required for edit")
                path = _validate_patch_path(raw_path)
                action = edit.get("action")
                if not isinstance(action, str):
                    raise _PatchError(f"action required for edit: {path}")
                source = self._resolve_write(path)

                if action == "add":
                    new_text = edit.get("new_text")
                    if new_text is None:
                        raise _PatchError(f"new_text required for add: {path}")
                    new_text = cast(str, new_text)

                    pending = writes.get(source)
                    if pending is not None:
                        content = pending
                        exists = True
                    elif source.exists():
                        raw = source.read_bytes()
                        try:
                            content = raw.decode("utf-8")
                        except UnicodeDecodeError:
                            raise _PatchError(f"file is not UTF-8 text: {path}")
                        exists = True
                    else:
                        content = ""
                        exists = False

                    if exists:
                        uses_crlf = "\r\n" in content
                        new_norm = _append_text(content, new_text)
                        if uses_crlf:
                            new_norm = new_norm.replace("\n", "\r\n")
                        writes[source] = new_norm
                        added, deleted = _line_diff_stats(content, new_norm)
                        action_name = "update"
                    else:
                        new_norm = new_text.replace("\r\n", "\n")
                        if new_norm and not new_norm.endswith("\n"):
                            new_norm += "\n"
                        writes[source] = new_norm
                        added = _text_line_count(new_norm)
                        deleted = 0
                        action_name = "add"

                    summaries.append(
                        _PatchSummary(
                            action=action_name, path=path, added=added, deleted=deleted
                        )
                    )

                elif action == "replace":
                    old_text = edit.get("old_text") or ""
                    if not old_text:
                        raise _PatchError(f"old_text required for replace: {path}")
                    old_text = cast(str, old_text)
                    new_text = edit.get("new_text")
                    if new_text is None:
                        raise _PatchError(f"new_text required for replace: {path}")
                    new_text = cast(str, new_text)

                    pending = writes.get(source)
                    if pending is not None:
                        content = pending
                    elif source.exists():
                        raw = source.read_bytes()
                        try:
                            content = raw.decode("utf-8")
                        except UnicodeDecodeError:
                            raise _PatchError(f"file is not UTF-8 text: {path}")
                    else:
                        raise _PatchError(f"file to update does not exist: {path}")

                    if pending is None and not source.is_file():
                        raise _PatchError(f"path to update is not a file: {path}")

                    uses_crlf = "\r\n" in content
                    norm_content = content.replace("\r\n", "\n")
                    norm_old = old_text.replace("\r\n", "\n")

                    pos = norm_content.find(norm_old)
                    if pos < 0:
                        raise _PatchError(
                            f"old_text not found in {path}" + _anchor_hint(norm_content, norm_old, path)
                        )
                    if norm_content.find(norm_old, pos + 1) >= 0:
                        raise _PatchError(f"old_text appears multiple times in {path}")

                    new_norm = (
                        norm_content[:pos]
                        + new_text.replace("\r\n", "\n")
                        + norm_content[pos + len(norm_old) :]
                    )
                    if new_norm and not new_norm.endswith("\n"):
                        new_norm += "\n"
                    if uses_crlf:
                        new_norm = new_norm.replace("\n", "\r\n")

                    writes[source] = new_norm
                    added, deleted = _line_diff_stats(content, new_norm)
                    summaries.append(
                        _PatchSummary(
                            action="update", path=path, added=added, deleted=deleted
                        )
                    )

                else:
                    raise _PatchError(f"unknown action: {action}")

            if dry_run:
                return "Patch dry-run succeeded:\n" + "\n".join(
                    _format_summary(summary) for summary in summaries
                )

            backups: dict[Path, bytes | None] = {}
            for path in writes:
                backups[path] = path.read_bytes() if path.exists() else None

            try:
                for path, content in writes.items():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(content, encoding="utf-8", newline="")
            except Exception:
                for path, data in backups.items():
                    if data is None:
                        if path.exists():
                            path.unlink()
                    else:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(data)
                raise

            for path in writes:
                self._file_states.record_write(path)
            # Accepted means applied: recorded here rather than at validation time, so a
            # dry_run that validated but changed nothing does not become a template.
            self._file_states.record_accepted_payload(
                self.name, {"edits": edits, "dry_run": dry_run}
            )
            return "Patch applied:\n" + "\n".join(
                _format_summary(summary) for summary in summaries
            )
        except PermissionError as exc:
            return ToolResult.error(f"Error: {exc}")
        except _PatchError as exc:
            return ToolResult.error(f"Error applying patch: {exc}")
        except Exception as exc:
            return ToolResult.error(f"Error applying patch: {exc}")
