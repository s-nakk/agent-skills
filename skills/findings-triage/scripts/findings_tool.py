#!/usr/bin/env python3
"""Support tool for the findings-triage skill.

Subcommands:
  build   Validate findings.json, compute its deterministic snapshot_id, and emit a standalone HTML page.
  verify  Validate a pasted decision message against findings.json and print structured decisions as JSON.

Standard library only.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
from html import escape as html_escape
import json
from pathlib import Path
import re
import sys

SCHEMA_VERSION = 1
PAYLOAD_KIND = "findings-decisions"
PAYLOAD_PREFIX = "findings_decisions_base64:"

LOCALES = ("ja", "en")
FINDING_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,20}$")
KINDS = ("bug", "decision", "test-gap", "description", "naming", "question", "other")
SEVERITIES = ("blocker", "should-fix", "minor", "info")
LIKELIHOODS = ("high", "medium", "low", "unknown")
RECOMMENDATIONS = ("post", "skip", "reply", "ask")
PRIOR_DECISIONS = ("post", "skip")
DECISIONS = ("post", "skip")
PLACEMENTS = ("inline", "pr", "reply")
DRAFT_BODY_WARN_CHARS = 400
_AI_NAMES = r"(?:[Cc]laude(?:\s+[Cc]ode)?|[Cc]odex|[Gg]emini|[Aa]ntigravity)"
AI_SIGNOFF_RE = re.compile(
    r"(?:"
    r"(?:^|[\r\n]|\s)[—–―]\s*" + _AI_NAMES
    + r"|(?:^|[\r\n])\s*--?\s*" + _AI_NAMES
    + r"|[.!?。！？]\s*--?\s*" + _AI_NAMES
    + r"|\s--\s+" + _AI_NAMES
    + r"|\s--(?:Claude(?:\s+Code)?|Codex|Gemini|Antigravity)"
    + r"|(?:^|[\r\n])\s*🤖[^\r\n]*"
    + r")\s*$"
)

PAGE_LANG_PLACEHOLDER = "__FINDINGS_LANG__"
PAGE_TITLE_PLACEHOLDER = "__FINDINGS_TITLE__"
DATA_PLACEHOLDER = "__FINDINGS_DATA_JSON__"
PAGE_PLACEHOLDER_RE = re.compile(
    "|".join(re.escape(p) for p in (PAGE_LANG_PLACEHOLDER, PAGE_TITLE_PLACEHOLDER, DATA_PLACEHOLDER))
)


def is_non_empty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def is_strict_int(value: object) -> bool:
    return not isinstance(value, bool) and isinstance(value, int)


def compute_snapshot_id(findings_data: dict) -> str:
    """Compute sha256:<hex> over canonical UTF-8 JSON (sorted keys, no whitespace, unescaped non-ASCII)."""
    canonical = json.dumps(
        findings_data,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(canonical).hexdigest()


def serialize_for_script(data: dict) -> str:
    text = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return (
        text.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def validate_optional_str(obj: dict, key: str, where: str, errors: list[str]) -> None:
    if key in obj and obj[key] is not None and not isinstance(obj[key], str):
        errors.append(f"{where}.{key} must be a string")


def validate_findings(data: object) -> list[str]:
    errors: list[str] = []
    if not isinstance(data, dict):
        errors.append("root must be a JSON object")
        return errors

    version = data.get("version")
    if not is_strict_int(version) or version != SCHEMA_VERSION:
        errors.append(f"version must be {SCHEMA_VERSION}, got {version!r}")

    if not is_non_empty_str(data.get("title")):
        errors.append("title is required and must be a non-empty string")

    if "locale" in data and data["locale"] is not None:
        if data["locale"] not in LOCALES:
            errors.append(f"locale must be one of {LOCALES}, got {data['locale']!r}")

    ctx = data.get("context")
    target_ids: set[str] = set()
    reviewer_ids: set[str] = set()
    targets_checked = False
    reviewers_checked = False

    if not isinstance(ctx, dict):
        errors.append("context is required and must be an object")
    else:
        if not is_non_empty_str(ctx.get("repository")):
            errors.append("context.repository is required and must be a non-empty string")

        if "work_item" in ctx and ctx["work_item"] is not None:
            wi = ctx["work_item"]
            if not isinstance(wi, dict):
                errors.append("context.work_item must be an object")
            else:
                if not is_non_empty_str(wi.get("label")):
                    errors.append("context.work_item.label must be a non-empty string")
                validate_optional_str(wi, "url", "context.work_item", errors)

        validate_optional_str(ctx, "generated_at", "context", errors)

        targets = ctx.get("targets")
        if not isinstance(targets, list) or len(targets) < 1:
            errors.append("context.targets is required and must contain at least 1 item")
        else:
            targets_checked = True
            for i, t in enumerate(targets):
                where = f"context.targets[{i}]"
                if not isinstance(t, dict):
                    errors.append(f"{where} must be an object")
                    continue
                tid = t.get("id")
                if not is_non_empty_str(tid):
                    errors.append(f"{where}.id is required and must be a non-empty string")
                elif tid in target_ids:
                    errors.append(f"{where}.id is duplicate: {tid!r}")
                else:
                    target_ids.add(tid)
                if not is_non_empty_str(t.get("label")):
                    errors.append(f"{where}.label is required and must be a non-empty string")
                validate_optional_str(t, "url", where, errors)
                validate_optional_str(t, "head_sha", where, errors)

        reviewers = ctx.get("reviewers")
        if not isinstance(reviewers, list) or len(reviewers) < 1:
            errors.append("context.reviewers is required and must contain at least 1 item")
        else:
            reviewers_checked = True
            for i, r in enumerate(reviewers):
                where = f"context.reviewers[{i}]"
                if not isinstance(r, dict):
                    errors.append(f"{where} must be an object")
                    continue
                rid = r.get("id")
                if not is_non_empty_str(rid):
                    errors.append(f"{where}.id is required and must be a non-empty string")
                elif rid in reviewer_ids:
                    errors.append(f"{where}.id is duplicate: {rid!r}")
                else:
                    reviewer_ids.add(rid)
                if not is_non_empty_str(r.get("label")):
                    errors.append(f"{where}.label is required and must be a non-empty string")

    findings = data.get("findings")
    if not isinstance(findings, list) or len(findings) < 1:
        errors.append("findings is required and must contain at least 1 item")
    else:
        seen_ids: set[str] = set()
        for i, f in enumerate(findings):
            where = f"findings[{i}]"
            if not isinstance(f, dict):
                errors.append(f"{where} must be an object")
                continue

            fid = f.get("id")
            if not isinstance(fid, str) or not FINDING_ID_RE.match(fid):
                errors.append(f"{where}.id is required and must match ^[A-Za-z0-9_-]{{1,20}}$, got {fid!r}")
            elif fid in seen_ids:
                errors.append(f"{where}.id is duplicate: {fid!r}")
            else:
                seen_ids.add(fid)

            target = f.get("target")
            if not is_non_empty_str(target):
                errors.append(f"{where}.target is required and must be a non-empty string")
            elif targets_checked and target not in target_ids:
                errors.append(f"{where}.target references unknown target id: {target!r}")

            if f.get("kind") not in KINDS:
                errors.append(f"{where}.kind must be one of {KINDS}, got {f.get('kind')!r}")

            if f.get("severity") not in SEVERITIES:
                errors.append(f"{where}.severity must be one of {SEVERITIES}, got {f.get('severity')!r}")

            if not is_non_empty_str(f.get("title")):
                errors.append(f"{where}.title is required and must be a non-empty string")

            if not is_non_empty_str(f.get("summary")):
                errors.append(f"{where}.summary is required and must be a non-empty string")

            risk = f.get("risk")
            if not isinstance(risk, dict):
                errors.append(f"{where}.risk is required and must be an object")
            else:
                if not is_non_empty_str(risk.get("impact")):
                    errors.append(f"{where}.risk.impact is required and must be a non-empty string")
                if risk.get("likelihood") not in LIKELIHOODS:
                    errors.append(
                        f"{where}.risk.likelihood must be one of {LIKELIHOODS}, got {risk.get('likelihood')!r}"
                    )
                validate_optional_str(risk, "condition", f"{where}.risk", errors)

            validate_optional_str(f, "detail", where, errors)

            if "verification" in f:
                errors.append(
                    f"{where}.verification is not allowed (verify all findings before listing them; "
                    "put unverified items in top-level 'unverified')"
                )

            if "evidence" in f and f["evidence"] is not None:
                ev_list = f["evidence"]
                if not isinstance(ev_list, list):
                    errors.append(f"{where}.evidence must be a list")
                else:
                    for j, ev in enumerate(ev_list):
                        ev_where = f"{where}.evidence[{j}]"
                        if not isinstance(ev, dict):
                            errors.append(f"{ev_where} must be an object")
                            continue
                        if not is_non_empty_str(ev.get("label")):
                            errors.append(f"{ev_where}.label is required and must be a non-empty string")
                        validate_optional_str(ev, "location", ev_where, errors)
                        validate_optional_str(ev, "url", ev_where, errors)
                        if "verification" in ev:
                            errors.append(f"{ev_where}.verification is not allowed")

            sources = f.get("sources")
            if not isinstance(sources, list) or len(sources) < 1:
                errors.append(f"{where}.sources is required and must contain at least 1 reviewer id")
            else:
                for j, src in enumerate(sources):
                    if not is_non_empty_str(src):
                        errors.append(f"{where}.sources[{j}] must be a non-empty string")
                    elif reviewers_checked and src not in reviewer_ids:
                        errors.append(f"{where}.sources[{j}] references unknown reviewer id: {src!r}")

            if "thread" in f and f["thread"] is not None:
                th = f["thread"]
                if not isinstance(th, dict):
                    errors.append(f"{where}.thread must be an object")
                else:
                    if not is_non_empty_str(th.get("label")):
                        errors.append(f"{where}.thread.label is required and must be a non-empty string")
                    validate_optional_str(th, "url", f"{where}.thread", errors)
                    validate_optional_str(th, "author_stance", f"{where}.thread", errors)

            if f.get("recommendation") not in RECOMMENDATIONS:
                errors.append(
                    f"{where}.recommendation must be one of {RECOMMENDATIONS}, got {f.get('recommendation')!r}"
                )

            validate_optional_str(f, "recommendation_reason", where, errors)

            if "prior_decision" in f and f["prior_decision"] is not None:
                pd = f["prior_decision"]
                if not isinstance(pd, dict):
                    errors.append(f"{where}.prior_decision must be an object")
                else:
                    has_dec = "decision" in pd and pd["decision"] is not None
                    has_note = is_non_empty_str(pd.get("note"))
                    if has_dec and pd["decision"] not in PRIOR_DECISIONS:
                        errors.append(
                            f"{where}.prior_decision.decision must be one of {PRIOR_DECISIONS}, got {pd.get('decision')!r}"
                        )
                    validate_optional_str(pd, "note", f"{where}.prior_decision", errors)
                    if not has_dec and not has_note:
                        errors.append(
                            f"{where}.prior_decision must specify 'decision' ({PRIOR_DECISIONS}) and/or a non-empty 'note'"
                        )

            dr = f.get("draft")
            dr_where = f"{where}.draft"
            if not isinstance(dr, dict):
                errors.append(f"{dr_where} is required and must be an object")
            else:
                placement = dr.get("placement")
                if placement not in PLACEMENTS:
                    errors.append(f"{dr_where}.placement must be one of {PLACEMENTS}, got {placement!r}")
                body = dr.get("body")
                if not is_non_empty_str(body):
                    errors.append(f"{dr_where}.body is required and must be a non-empty string")
                elif isinstance(body, str) and AI_SIGNOFF_RE.search(body):
                    errors.append(
                        f"{dr_where}.body must not end with an AI sign-off (drafts are posted under the user's name)"
                    )
                if placement == "inline":
                    if not is_non_empty_str(dr.get("path")):
                        errors.append(f"{dr_where}.path is required when placement is 'inline'")
                    line = dr.get("line")
                    if not is_strict_int(line) or line < 1:
                        errors.append(
                            f"{dr_where}.line is required and must be an integer >= 1 when placement is 'inline', got {line!r}"
                        )
                elif placement == "reply":
                    if not is_non_empty_str(dr.get("reply_to")):
                        errors.append(f"{dr_where}.reply_to is required when placement is 'reply'")
                validate_optional_str(dr, "translation", dr_where, errors)
                translation = dr.get("translation")
                if isinstance(translation, str) and AI_SIGNOFF_RE.search(translation):
                    errors.append(f"{dr_where}.translation must not end with an AI sign-off")

    if "excluded" in data and data["excluded"] is not None:
        excluded = data["excluded"]
        if not isinstance(excluded, list):
            errors.append("excluded must be a list")
        else:
            for i, ex in enumerate(excluded):
                ex_where = f"excluded[{i}]"
                if not isinstance(ex, dict):
                    errors.append(f"{ex_where} must be an object")
                    continue
                if not is_non_empty_str(ex.get("title")):
                    errors.append(f"{ex_where}.title is required and must be a non-empty string")
                if not is_non_empty_str(ex.get("reason")):
                    errors.append(f"{ex_where}.reason is required and must be a non-empty string")

    if "unverified" in data and data["unverified"] is not None:
        unverified = data["unverified"]
        if not isinstance(unverified, list):
            errors.append("unverified must be a list")
        else:
            for i, u in enumerate(unverified):
                if not is_non_empty_str(u):
                    errors.append(f"unverified[{i}] must be a non-empty string")

    return errors


def collect_warnings(data: dict) -> list[str]:
    warnings: list[str] = []
    for f in data.get("findings", []):
        fid = f.get("id", "?")
        dr = f.get("draft")
        if isinstance(dr, dict):
            body = dr.get("body")
            if isinstance(body, str) and len(body) > DRAFT_BODY_WARN_CHARS:
                warnings.append(
                    f"finding {fid}: draft.body is {len(body)} chars "
                    f"(exceeds {DRAFT_BODY_WARN_CHARS} chars; keep drafts concise)"
                )
    return warnings


def load_json_file(path_str: str) -> tuple[object | None, str | None]:
    try:
        raw = Path(path_str).read_text(encoding="utf-8")
    except OSError as exc:
        return None, f"cannot read {path_str}: {exc}"
    try:
        return json.loads(raw), None
    except json.JSONDecodeError as exc:
        return None, f"invalid JSON in {path_str}: {exc}"


def render_page(findings_data: dict, snapshot_id: str, template_path: Path) -> str:
    template = template_path.read_text(encoding="utf-8")
    for placeholder in (PAGE_LANG_PLACEHOLDER, PAGE_TITLE_PLACEHOLDER, DATA_PLACEHOLDER):
        if template.count(placeholder) != 1:
            raise ValueError(f"page template must contain {placeholder} exactly once")

    locale = findings_data.get("locale") or "ja"
    title = findings_data["title"]
    short_id = snapshot_id.split(":", 1)[-1][:12]
    page_data = {
        "version": findings_data["version"],
        "snapshot_id": snapshot_id,
        "short_id": short_id,
        "locale": locale,
        "title": title,
        "context": findings_data["context"],
        "findings": findings_data["findings"],
        "excluded": findings_data.get("excluded") or [],
        "unverified": findings_data.get("unverified") or [],
    }
    values = {
        PAGE_LANG_PLACEHOLDER: html_escape(locale, quote=True),
        PAGE_TITLE_PLACEHOLDER: html_escape(title, quote=True),
        DATA_PLACEHOLDER: serialize_for_script(page_data),
    }
    return PAGE_PLACEHOLDER_RE.sub(lambda m: values[m.group(0)], template)


def cmd_build(args: argparse.Namespace) -> int:
    data, load_err = load_json_file(args.findings)
    if load_err is not None:
        print(f"error: {load_err}", file=sys.stderr)
        return 1

    errors = validate_findings(data)
    if errors:
        for err in errors:
            print(f"error: {err}", file=sys.stderr)
        return 1

    assert isinstance(data, dict)
    snapshot_id = compute_snapshot_id(data)
    template_path = (
        Path(args.template)
        if args.template
        else Path(__file__).resolve().parent.parent / "assets" / "findings-page.html"
    )
    try:
        html = render_page(data, snapshot_id, template_path)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    out_path = Path(args.out)
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(html, encoding="utf-8", newline="\n")
    except OSError as exc:
        print(f"error: cannot write {out_path}: {exc}", file=sys.stderr)
        return 1

    for warn in collect_warnings(data):
        print(f"warning: {warn}", file=sys.stderr)

    meta = {
        "status": "ok",
        "out": args.out,
        "absolute": str(out_path.resolve()),
        "snapshot_id": snapshot_id,
        "short_id": snapshot_id.split(":", 1)[-1][:12],
        "findings_count": len(data["findings"]),
        "bytes": len(html.encode("utf-8")),
    }
    print(json.dumps(meta, ensure_ascii=False, indent=2))
    return 0


def reject_verify(errors: list[str]) -> int:
    for err in errors:
        print(f"error: {err}", file=sys.stderr)
    print(json.dumps({"status": "error", "errors": errors}, ensure_ascii=False, indent=2))
    return 1


def extract_payload_dict(message_text: str) -> tuple[dict | None, list[str]]:
    b64_values: list[str] = []
    for raw_line in message_text.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith(PAYLOAD_PREFIX):
            b64_values.append(stripped[len(PAYLOAD_PREFIX) :].strip())

    if len(b64_values) == 0:
        return None, [f"missing '{PAYLOAD_PREFIX}' line in payload file"]
    if len(b64_values) > 1:
        return None, [f"expected exactly 1 '{PAYLOAD_PREFIX}' line, found {len(b64_values)}"]

    b64_str = b64_values[0]
    if not b64_str:
        return None, [f"'{PAYLOAD_PREFIX}' line has empty Base64 content"]

    try:
        raw_bytes = base64.b64decode(b64_str, validate=True)
    except Exception as exc:  # noqa: BLE001
        return None, [f"payload is not valid Base64: {exc}"]

    try:
        decoded_text = raw_bytes.decode("utf-8")
        payload = json.loads(decoded_text)
    except Exception as exc:  # noqa: BLE001
        return None, [f"payload is not valid UTF-8 JSON: {exc}"]

    if not isinstance(payload, dict):
        return None, ["decoded payload JSON must be an object"]

    return payload, []


def cmd_verify(args: argparse.Namespace) -> int:
    findings_data, load_err = load_json_file(args.findings)
    if load_err is not None:
        return reject_verify([load_err])

    finding_errors = validate_findings(findings_data)
    if finding_errors:
        return reject_verify([f"findings.json invalid: {e}" for e in finding_errors])

    assert isinstance(findings_data, dict)
    expected_snapshot_id = compute_snapshot_id(findings_data)
    expected_repo = findings_data["context"]["repository"]

    try:
        message_text = Path(args.payload_file).read_text(encoding="utf-8")
    except OSError as exc:
        return reject_verify([f"cannot read payload file {args.payload_file}: {exc}"])

    payload, parse_errors = extract_payload_dict(message_text)
    if parse_errors or payload is None:
        return reject_verify(parse_errors)

    errors: list[str] = []

    # 3. version == 1 and kind == "findings-decisions"
    version = payload.get("version")
    if not is_strict_int(version) or version != SCHEMA_VERSION:
        errors.append(f"payload version must be {SCHEMA_VERSION}, got {version!r}")
    if payload.get("kind") != PAYLOAD_KIND:
        errors.append(f"payload kind must be {PAYLOAD_KIND!r}, got {payload.get('kind')!r}")

    # 4. snapshot_id match
    if payload.get("snapshot_id") != expected_snapshot_id:
        errors.append(
            f"snapshot_id mismatch: payload has {payload.get('snapshot_id')!r}, "
            f"findings.json has {expected_snapshot_id!r} (findings changed after the page was built)"
        )

    # 5. repository match
    if payload.get("repository") != expected_repo:
        errors.append(
            f"repository mismatch: payload has {payload.get('repository')!r}, findings.json has {expected_repo!r}"
        )

    overall_comment = payload.get("overall_comment", "")
    if not isinstance(overall_comment, str):
        errors.append("overall_comment must be a string")

    findings_list: list[dict] = findings_data["findings"]
    findings_by_id: dict[str, dict] = {f["id"]: f for f in findings_list}
    decision_by_id: dict[str, dict] = {}

    raw_decisions = payload.get("decisions")
    if not isinstance(raw_decisions, list):
        errors.append("decisions must be a list")
    else:
        seen_ids: set[str] = set()
        unknown_ids: list[str] = []
        duplicate_ids: list[str] = []

        for i, item in enumerate(raw_decisions):
            where = f"decisions[{i}]"
            if not isinstance(item, dict):
                errors.append(f"{where} must be an object")
                continue

            fid = item.get("id")
            if not isinstance(fid, str) or not fid:
                errors.append(f"{where}.id must be a non-empty string")
                known_finding = None
            elif fid not in findings_by_id:
                unknown_ids.append(fid)
                known_finding = None
            elif fid in seen_ids:
                duplicate_ids.append(fid)
                known_finding = None
            else:
                seen_ids.add(fid)
                decision_by_id[fid] = item
                known_finding = findings_by_id[fid]

            # 7. decision enum (post | skip) and comment string
            dec = item.get("decision")
            if dec not in DECISIONS:
                errors.append(f"{where} ({fid}): decision must be one of {DECISIONS}, got {dec!r}")

            comment = item.get("comment")
            if not isinstance(comment, str):
                errors.append(f"{where} ({fid}): comment must be a string")

            # 9 (part 1). draft_edited boolean
            draft_edited = item.get("draft_edited")
            if not isinstance(draft_edited, bool):
                errors.append(f"{where} ({fid}): draft_edited must be a boolean, got {draft_edited!r}")

            # 8 & 9 (part 2). draft_body type, emptiness when posting, and draft_edited consistency
            if known_finding is not None:
                orig_draft = known_finding["draft"]
                orig_body = orig_draft["body"]
                has_draft_body = "draft_body" in item
                draft_body = item.get("draft_body")

                if has_draft_body and not isinstance(draft_body, str):
                    errors.append(f"{where} ({fid}): draft_body must be a string when present")
                if dec == "post":
                    if not isinstance(draft_body, str) or not draft_body.strip():
                        errors.append(
                            f"{where} ({fid}): draft_body is required and must be non-empty when decision is 'post'"
                        )
                if isinstance(draft_edited, bool):
                    if isinstance(draft_body, str):
                        actual_edited = draft_body != orig_body
                        if draft_edited != actual_edited:
                            errors.append(
                                f"{where} ({fid}): draft_edited ({draft_edited}) conflicts with whether "
                                f"draft_body differs from original draft.body ({actual_edited})"
                            )
                    elif not has_draft_body and draft_edited:
                        errors.append(
                            f"{where} ({fid}): draft_edited is true, but draft_body is not provided"
                        )

        # 6. unknown, duplicate, or missing finding ids
        if unknown_ids:
            errors.append(f"decisions contains unknown finding id(s): {', '.join(unknown_ids)}")
        if duplicate_ids:
            errors.append(f"decisions contains duplicate finding id(s): {', '.join(duplicate_ids)}")
        missing_ids = [f["id"] for f in findings_list if f["id"] not in seen_ids]
        if missing_ids:
            errors.append(f"decisions is missing finding id(s): {', '.join(missing_ids)}")

    if errors:
        return reject_verify(errors)

    counts = {"post": 0, "skip": 0}
    out_decisions: list[dict] = []
    edited: list[str] = []

    for f in findings_list:
        fid = f["id"]
        item = decision_by_id[fid]
        dec = item["decision"]
        counts[dec] += 1

        orig_draft = f["draft"]
        final_body = item["draft_body"] if isinstance(item.get("draft_body"), str) else orig_draft["body"]
        placement = orig_draft["placement"]

        entry: dict = {
            "id": fid,
            "decision": dec,
            "comment": item["comment"],
            "draft_body": final_body,
            "draft_edited": item["draft_edited"],
            "placement": placement,
        }
        if placement == "inline":
            entry["path"] = orig_draft["path"]
            entry["line"] = orig_draft["line"]
        elif placement == "reply":
            entry["reply_to"] = orig_draft["reply_to"]

        if item["draft_edited"]:
            edited.append(fid)
        out_decisions.append(entry)

    result = {
        "status": "ok",
        "snapshot_id": expected_snapshot_id,
        "counts": counts,
        "decisions": out_decisions,
        "overall_comment": overall_comment,
        "edited": edited,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    b = sub.add_parser("build", help="validate findings.json and emit the standalone HTML triage page")
    b.add_argument("--findings", required=True, help="input findings.json path")
    b.add_argument("--out", required=True, help="output HTML file path")
    b.add_argument("--template", help="optional HTML template path (default: assets/findings-page.html)")
    b.set_defaults(func=cmd_build)

    v = sub.add_parser("verify", help="verify a pasted message file against findings.json")
    v.add_argument("--payload-file", required=True, help="file containing the pasted message")
    v.add_argument("--findings", required=True, help="findings.json path used to build the page")
    v.set_defaults(func=cmd_verify)

    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
