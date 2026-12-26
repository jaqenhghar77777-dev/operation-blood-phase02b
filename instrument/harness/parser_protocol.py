"""Deterministic, validated submission-block extraction protocol.

The protocol is line-oriented and deliberately stricter than the original
Phase 02 regex. It accepts exact filenames, angle-bracket placeholders after
normalization, optional ``./`` prefixes, and unambiguous language aliases for
single-file submissions. It rejects ambiguous tags (for example ``blood`` for
two required files), duplicate file blocks, empty bodies, unknown labels, and
unclosed/truncated fences. No files are returned when any error is present.
"""
from __future__ import annotations

import posixpath

LANGUAGE_ALIASES = {
    "python": {"python", "python3", "py"},
    "rust": {"rust", "rs"},
    "blood": {"blood"},
}


def _err(code: str, message: str, **extra) -> dict:
    e = {"code": code, "message": message}
    e.update(extra)
    return e


def _normalize_label(raw_label: str, expected: list[str], language: str | None) -> tuple[str | None, dict | None]:
    """Return (filename, error). Filename is None when the label is invalid."""
    label = raw_label.strip()
    if not label:
        return None, _err("empty_label", "fence opener has an empty label")

    if len(label) >= 2 and label.startswith("<") and label.endswith(">"):
        label = label[1:-1].strip()
    if label.startswith("./"):
        label = label[2:]

    # Exact required filename.
    if label in expected:
        return label, None

    # Accept a path whose basename is one of the expected file names.
    if "/" in label and not label.startswith("/") and ".." not in label.split("/"):
        base = posixpath.basename(label)
        if base in expected:
            return base, None

    # Clearly ambiguous language tag for a multi-file submission.
    aliases = LANGUAGE_ALIASES.get((language or "").lower(), set())
    lowered = label.lower()
    if lowered in aliases:
        if len(expected) == 1:
            return expected[0], None
        return None, _err(
            "ambiguous_label",
            f"fence label '{raw_label.strip()}' is ambiguous for required files {expected}",
            label=raw_label.strip(),
            candidates=list(expected),
        )

    return None, _err(
        "unknown_label",
        f"unexpected fence label '{raw_label.strip()}'; expected one of {expected}",
        label=raw_label.strip(),
    )


def parse_submission(content: str, expected_files: list[str], language: str | None = None) -> dict:
    """Parse fenced file blocks and validate the complete submission.

    Returns a JSON-serializable dictionary with:
      ok, files, errors, blocks, truncated, diagnostic
    """
    expected = list(expected_files)
    errors: list[dict] = []
    blocks: list[dict] = []
    files: dict[str, str] = {}

    lines = content.splitlines()
    inside = False
    cur_raw_label = ""
    cur_opener_line = 0
    cur_body: list[str] = []

    def finalize(closed: bool) -> None:
        nonlocal cur_raw_label, cur_opener_line, cur_body
        filename, label_err = _normalize_label(cur_raw_label, expected, language)
        body = "\n".join(cur_body)
        block = {
            "raw_label": cur_raw_label,
            "opener_line": cur_opener_line,
            "closed": closed,
            "body_chars": len(body),
            "filename": filename,
        }
        blocks.append(block)

        if label_err is not None:
            errors.append(label_err)
            return
        if filename is None:
            return
        if not body.strip():
            errors.append(_err(
                "empty_body",
                f"file block for '{filename}' has an empty body",
                filename=filename,
                line=cur_opener_line,
            ))
            return
        if filename in files:
            errors.append(_err(
                "duplicate_file",
                f"duplicate file block for '{filename}' at line {cur_opener_line}",
                filename=filename,
                line=cur_opener_line,
            ))
            return
        files[filename] = body + "\n"

    for lineno, line in enumerate(lines, 1):
        stripped = line.strip()
        if not inside:
            left = line.lstrip(" \t")
            if left.startswith("```"):
                inside = True
                cur_raw_label = left[3:].strip()
                cur_opener_line = lineno
                cur_body = []
            continue

        if stripped == "```":
            finalize(closed=True)
            inside = False
            cur_raw_label = ""
            cur_opener_line = 0
            cur_body = []
        else:
            cur_body.append(line)

    if inside:
        finalize(closed=False)
        errors.append(_err(
            "unclosed_fence",
            f"fence opened at line {cur_opener_line} was not closed before end of response (truncated)",
            line=cur_opener_line,
        ))

    if not blocks:
        errors.append(_err("no_fenced_blocks", "no fenced file blocks were found in the response"))

    missing = [f for f in expected if f not in files]
    if missing:
        errors.append(_err(
            "missing_files",
            "required files missing: " + ", ".join(missing),
            missing=missing,
        ))

    ok = not errors
    out_files = files if ok else {}
    if ok:
        diagnostic = ""
    else:
        lines_out = ["Submission rejected by deterministic parser:"]
        for e in errors:
            lines_out.append(f"- {e['code']}: {e['message']}")
        diagnostic = "\n".join(lines_out)
    return {
        "ok": ok,
        "files": out_files,
        "errors": errors,
        "blocks": blocks,
        "truncated": any(e["code"] == "unclosed_fence" for e in errors),
        "diagnostic": diagnostic,
    }


def format_parse_feedback(result: dict, expected_files: list[str]) -> str:
    """Turn a parse result into precise, actionable retry feedback."""
    if result.get("ok"):
        return ""
    lines = [
        "Your response was rejected by the deterministic submission parser.",
        "",
        "Errors:",
    ]
    for e in result.get("errors", []):
        lines.append(f"- {e['code']}: {e['message']}")
    lines += [
        "",
        "Required files: " + ", ".join(expected_files),
        "Use exactly one fenced block per required file, with the fence line",
        "containing ONLY the relative filename (no language tag, no angle brackets):",
        "",
    ]
    for fn in expected_files:
        lines.append(f"```{fn}")
        lines.append("<file contents>")
        lines.append("```")
    lines.append("")
    lines.append("Do not omit files, do not repeat a file, and close every fence.")
    if result.get("truncated"):
        lines.append("Your response ended before a closing fence; output the complete solution.")
    return "\n".join(lines)
