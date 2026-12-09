import base64
import contextlib
import copy
import importlib.util
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

SKILL_DIR = Path(__file__).resolve().parent.parent
SAMPLE_PATH = SKILL_DIR / "assets" / "sample-findings.json"
SCRIPT_PATH = SKILL_DIR / "scripts" / "findings_tool.py"

spec = importlib.util.spec_from_file_location("findings_tool", SCRIPT_PATH)
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)


def load_sample() -> dict:
    return json.loads(SAMPLE_PATH.read_text(encoding="utf-8"))


def reverse_dict_keys(value):
    if isinstance(value, dict):
        return {k: reverse_dict_keys(value[k]) for k in reversed(list(value.keys()))}
    if isinstance(value, list):
        return [reverse_dict_keys(item) for item in value]
    return value


def encode_message(payload: dict, header: str = "指摘の判断\n出す (1): F1\n出さない (5): F2, F3, F4, F5, F6") -> str:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    b64 = base64.b64encode(raw).decode("ascii")
    return f"{header}\nfindings_decisions_base64: {b64}\n"


class ToolTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmpdir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write_json(self, name: str, data) -> Path:
        path = self.tmpdir / name
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return path

    def write_text(self, name: str, text: str) -> Path:
        path = self.tmpdir / name
        path.write_text(text, encoding="utf-8")
        return path

    def run_tool(self, argv: list[str]) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tool.main(argv)
        return code, out.getvalue(), err.getvalue()


class BuildTests(ToolTestBase):
    def test_build_sample_embeds_snapshot_id_and_data(self) -> None:
        sample = load_sample()
        out_html = self.tmpdir / "page.html"
        code, stdout, stderr = self.run_tool(["build", "--findings", str(SAMPLE_PATH), "--out", str(out_html)])
        self.assertEqual(code, 0, stderr)
        self.assertEqual(stderr, "", "sample findings have concise drafts (<=400 chars) so stderr must be empty")
        self.assertTrue(out_html.is_file(), "HTML output file must be created")

        meta = json.loads(stdout)
        expected_id = tool.compute_snapshot_id(sample)
        self.assertTrue(expected_id.startswith("sha256:") and len(expected_id) == len("sha256:") + 64)
        self.assertEqual(meta["snapshot_id"], expected_id)

        html = out_html.read_text(encoding="utf-8")
        self.assertIn(expected_id, html)
        self.assertIn("example-org/example-app", html)
        self.assertIn("同じ注文への同時キャンセル要求で在庫が二重に戻る", html)
        # Ensure standalone HTML without external CDN/script/font URLs
        self.assertNotIn("https://cdn.", html)
        self.assertNotIn("fonts.googleapis.com", html)

    def test_build_escapes_html_sensitive_characters_in_embedded_json(self) -> None:
        data = load_sample()
        data["findings"][0]["detail"] = "</script><script>alert('xss')</script>"
        in_path = self.write_json("xss.json", data)
        out_html = self.tmpdir / "xss.html"
        code, _, stderr = self.run_tool(["build", "--findings", str(in_path), "--out", str(out_html)])
        self.assertEqual(code, 0, stderr)
        html = out_html.read_text(encoding="utf-8")
        self.assertNotIn("</script><script>alert", html)

    def test_build_rejects_missing_required_fields_and_lists_all(self) -> None:
        data = load_sample()
        del data["title"]
        del data["context"]["repository"]
        del data["findings"][0]["summary"]
        del data["findings"][0]["recommendation"]
        del data["findings"][0]["draft"]
        in_path = self.write_json("missing.json", data)
        out_html = self.tmpdir / "missing.html"

        code, _, stderr = self.run_tool(["build", "--findings", str(in_path), "--out", str(out_html)])
        self.assertEqual(code, 1)
        self.assertFalse(out_html.exists())
        self.assertIn("title", stderr)
        self.assertIn("repository", stderr)
        self.assertIn("summary", stderr)
        self.assertIn("recommendation", stderr)
        self.assertIn("draft", stderr)

    def test_build_rejects_missing_draft(self) -> None:
        for mutator in [
            lambda d: d["findings"][1].pop("draft", None),
            lambda d: d["findings"][1].update(draft=None),
            lambda d: d["findings"][1]["draft"].update(body="   "),
        ]:
            data = load_sample()
            mutator(data)
            in_path = self.write_json("no_draft.json", data)
            out_html = self.tmpdir / "no_draft.html"
            code, _, stderr = self.run_tool(["build", "--findings", str(in_path), "--out", str(out_html)])
            self.assertEqual(code, 1)
            self.assertFalse(out_html.exists())
            self.assertIn("draft", stderr)

    def test_build_rejects_verification_on_finding_and_evidence(self) -> None:
        data = load_sample()
        data["findings"][0]["verification"] = "verified"
        data["findings"][0]["evidence"][0]["verification"] = "verified"
        in_path = self.write_json("has_verif.json", data)
        out_html = self.tmpdir / "has_verif.html"
        code, _, stderr = self.run_tool(["build", "--findings", str(in_path), "--out", str(out_html)])
        self.assertEqual(code, 1)
        self.assertFalse(out_html.exists())
        self.assertIn("findings[0].verification", stderr)
        self.assertIn("findings[0].evidence[0].verification", stderr)

    def test_build_rejects_hold_and_undecided_in_input(self) -> None:
        cases = [
            (lambda d: d["findings"][2]["prior_decision"].update(decision="hold"), "prior_decision"),
            (lambda d: d["findings"][2]["prior_decision"].update(decision="undecided"), "prior_decision"),
            (lambda d: d["findings"][0].update(recommendation="hold"), "recommendation"),
        ]
        for idx, (mutate, token) in enumerate(cases):
            with self.subTest(case=idx, token=token):
                data = load_sample()
                mutate(data)
                in_path = self.write_json(f"no_hold_{idx}.json", data)
                out_html = self.tmpdir / f"no_hold_{idx}.html"
                code, _, stderr = self.run_tool(["build", "--findings", str(in_path), "--out", str(out_html)])
                self.assertEqual(code, 1)
                self.assertIn(token, stderr)

    def test_build_warns_when_draft_body_exceeds_400_chars_without_failing(self) -> None:
        # Exactly 400 chars: no warning
        exact_data = load_sample()
        exact_data["findings"][0]["draft"]["body"] = "a" * 400
        p_exact = self.write_json("exact400.json", exact_data)
        c_exact, _, err_exact = self.run_tool(
            ["build", "--findings", str(p_exact), "--out", str(self.tmpdir / "exact400.html")]
        )
        self.assertEqual(c_exact, 0, err_exact)
        self.assertEqual(err_exact, "")

        # >400 chars on F1 (401) and F4 (450): exit 0, HTML built, warning per offending finding id on stderr
        long_data = load_sample()
        long_data["findings"][0]["draft"]["body"] = "a" * 401
        long_data["findings"][3]["draft"]["body"] = "あ" * 450
        p_long = self.write_json("long_draft.json", long_data)
        out_long = self.tmpdir / "long_draft.html"
        c_long, out_stdout, err_long = self.run_tool(["build", "--findings", str(p_long), "--out", str(out_long)])
        self.assertEqual(c_long, 0, err_long)
        self.assertTrue(out_long.is_file())
        self.assertEqual(json.loads(out_stdout)["status"], "ok")
        self.assertIn("F1", err_long)
        self.assertIn("F4", err_long)
        self.assertNotIn("F2", err_long)
        self.assertNotIn("F3", err_long)

    def test_build_rejects_empty_targets_reviewers_findings_and_sources(self) -> None:
        for field_mutator, expected_token in [
            (lambda d: d["context"].update(targets=[]), "targets"),
            (lambda d: d["context"].update(reviewers=[]), "reviewers"),
            (lambda d: d.update(findings=[]), "findings"),
            (lambda d: d["findings"][0].update(sources=[]), "sources"),
        ]:
            with self.subTest(expected=expected_token):
                data = load_sample()
                field_mutator(data)
                in_path = self.write_json(f"empty_{expected_token}.json", data)
                out_html = self.tmpdir / f"empty_{expected_token}.html"
                code, _, stderr = self.run_tool(["build", "--findings", str(in_path), "--out", str(out_html)])
                self.assertEqual(code, 1)
                self.assertIn(expected_token, stderr)

    def test_build_rejects_duplicate_and_malformed_finding_id(self) -> None:
        data = load_sample()
        data["findings"][1]["id"] = data["findings"][0]["id"]
        in_path = self.write_json("dup_id.json", data)
        code, _, stderr = self.run_tool(["build", "--findings", str(in_path), "--out", str(self.tmpdir / "dup.html")])
        self.assertEqual(code, 1)
        self.assertIn("F1", stderr)

        bad_id_data = load_sample()
        bad_id_data["findings"][0]["id"] = "invalid id with spaces!"
        bad_path = self.write_json("bad_id.json", bad_id_data)
        code2, _, stderr2 = self.run_tool(["build", "--findings", str(bad_path), "--out", str(self.tmpdir / "bad.html")])
        self.assertEqual(code2, 1)
        self.assertIn("id", stderr2)

    def test_build_rejects_unknown_target_and_source(self) -> None:
        data_target = load_sample()
        data_target["findings"][0]["target"] = "pr-999"
        p1 = self.write_json("unknown_target.json", data_target)
        code1, _, stderr1 = self.run_tool(["build", "--findings", str(p1), "--out", str(self.tmpdir / "t1.html")])
        self.assertEqual(code1, 1)
        self.assertIn("pr-999", stderr1)

        data_source = load_sample()
        data_source["findings"][0]["sources"] = ["self", "unknown-rev"]
        p2 = self.write_json("unknown_source.json", data_source)
        code2, _, stderr2 = self.run_tool(["build", "--findings", str(p2), "--out", str(self.tmpdir / "t2.html")])
        self.assertEqual(code2, 1)
        self.assertIn("unknown-rev", stderr2)

    def test_build_rejects_invalid_enum_values(self) -> None:
        cases = [
            (lambda d: d.update(locale="fr"), "locale"),
            (lambda d: d["findings"][0].update(kind="style"), "kind"),
            (lambda d: d["findings"][0].update(severity="critical"), "severity"),
            (lambda d: d["findings"][0].update(recommendation="merge"), "recommendation"),
            (lambda d: d["findings"][2]["prior_decision"].update(decision="approve"), "prior_decision"),
            (lambda d: d["findings"][0]["draft"].update(placement="commit"), "placement"),
        ]
        for idx, (mutate, token) in enumerate(cases):
            with self.subTest(token=token):
                data = load_sample()
                mutate(data)
                p = self.write_json(f"enum_{idx}.json", data)
                code, _, stderr = self.run_tool(["build", "--findings", str(p), "--out", str(self.tmpdir / f"e_{idx}.html")])
                self.assertEqual(code, 1)
                self.assertIn(token, stderr)

    def test_build_rejects_inline_missing_path_or_line_and_reply_missing_reply_to(self) -> None:
        # inline without path
        d1 = load_sample()
        del d1["findings"][0]["draft"]["path"]
        p1 = self.write_json("no_path.json", d1)
        c1, _, err1 = self.run_tool(["build", "--findings", str(p1), "--out", str(self.tmpdir / "o1.html")])
        self.assertEqual(c1, 1)
        self.assertIn("path", err1)

        # inline without line
        d2 = load_sample()
        del d2["findings"][0]["draft"]["line"]
        p2 = self.write_json("no_line.json", d2)
        c2, _, err2 = self.run_tool(["build", "--findings", str(p2), "--out", str(self.tmpdir / "o2.html")])
        self.assertEqual(c2, 1)
        self.assertIn("line", err2)

        # inline with line = 0
        d3 = load_sample()
        d3["findings"][0]["draft"]["line"] = 0
        p3 = self.write_json("zero_line.json", d3)
        c3, _, err3 = self.run_tool(["build", "--findings", str(p3), "--out", str(self.tmpdir / "o3.html")])
        self.assertEqual(c3, 1)
        self.assertIn("line", err3)

        # reply without reply_to
        d4 = load_sample()
        del d4["findings"][2]["draft"]["reply_to"]
        p4 = self.write_json("no_reply_to.json", d4)
        c4, _, err4 = self.run_tool(["build", "--findings", str(p4), "--out", str(self.tmpdir / "o4.html")])
        self.assertEqual(c4, 1)
        self.assertIn("reply_to", err4)

    def test_build_rejects_missing_risk(self) -> None:
        data = load_sample()
        del data["findings"][0]["risk"]
        in_path = self.write_json("no_risk.json", data)
        code, _, stderr = self.run_tool(["build", "--findings", str(in_path), "--out", str(self.tmpdir / "r1.html")])
        self.assertEqual(code, 1)
        self.assertIn("risk", stderr)

    def test_build_rejects_empty_risk_impact(self) -> None:
        for bad_impact in ["", "   ", None]:
            with self.subTest(impact=bad_impact):
                data = load_sample()
                if bad_impact is None:
                    del data["findings"][0]["risk"]["impact"]
                else:
                    data["findings"][0]["risk"]["impact"] = bad_impact
                in_path = self.write_json("empty_impact.json", data)
                code, _, stderr = self.run_tool(
                    ["build", "--findings", str(in_path), "--out", str(self.tmpdir / "r2.html")]
                )
                self.assertEqual(code, 1)
                self.assertIn("impact", stderr)

    def test_build_rejects_invalid_risk_likelihood(self) -> None:
        for bad_likelihood in ["certain", "", None]:
            with self.subTest(likelihood=bad_likelihood):
                data = load_sample()
                if bad_likelihood is None:
                    del data["findings"][0]["risk"]["likelihood"]
                else:
                    data["findings"][0]["risk"]["likelihood"] = bad_likelihood
                in_path = self.write_json("bad_likelihood.json", data)
                code, _, stderr = self.run_tool(
                    ["build", "--findings", str(in_path), "--out", str(self.tmpdir / "r3.html")]
                )
                self.assertEqual(code, 1)
                self.assertIn("likelihood", stderr)

    def test_build_allows_note_only_prior_decision_and_rejects_empty_prior_decision(self) -> None:
        data = load_sample()
        data["findings"][0]["prior_decision"] = {"note": "前回は出すを選択、今回文面案を書き換え"}
        p_ok = self.write_json("note_only_pd.json", data)
        c_ok, _, err_ok = self.run_tool(["build", "--findings", str(p_ok), "--out", str(self.tmpdir / "pd_ok.html")])
        self.assertEqual(c_ok, 0, err_ok)

        bad = load_sample()
        bad["findings"][0]["prior_decision"] = {}
        p_bad = self.write_json("empty_pd.json", bad)
        c_bad, _, err_bad = self.run_tool(
            ["build", "--findings", str(p_bad), "--out", str(self.tmpdir / "pd_bad.html")]
        )
        self.assertEqual(c_bad, 1)
        self.assertIn("prior_decision", err_bad)

    def test_build_rejects_ai_signoff_in_draft_body_and_translation(self) -> None:
        rejected_bodies = [
            "Remove the unused helper.\n\n— Claude",
            "Remove the unused helper. — Claude",
            "Remove the unused helper. – Claude Code",
            "Remove the unused helper.\n--Claude",
            "Remove the unused helper.\n-- claude",
            "Remove the unused helper.\n- Claude",
            "Remove the unused helper. --Claude",
            "不要なヘルパーを消してください。--claude",
            "Remove the unused helper.\n\n🤖 Generated with Claude Code",
        ]
        for idx, body in enumerate(rejected_bodies):
            with self.subTest(kind="body", idx=idx, body=body):
                data = load_sample()
                data["findings"][0]["draft"]["body"] = body
                in_path = self.write_json(f"signoff_body_{idx}.json", data)
                out_html = self.tmpdir / f"signoff_body_{idx}.html"
                code, _, stderr = self.run_tool(["build", "--findings", str(in_path), "--out", str(out_html)])
                self.assertEqual(code, 1, f"expected rejection for: {body!r}")
                self.assertFalse(out_html.exists())
                self.assertIn("findings[0].draft.body", stderr)

        data_tr = load_sample()
        data_tr["findings"][0]["draft"]["translation"] = "不要な分岐を削除してください。\n\n— Claude"
        p_tr = self.write_json("signoff_tr.json", data_tr)
        out_tr = self.tmpdir / "signoff_tr.html"
        c_tr, _, err_tr = self.run_tool(["build", "--findings", str(p_tr), "--out", str(out_tr)])
        self.assertEqual(c_tr, 1)
        self.assertFalse(out_tr.exists())
        self.assertIn("findings[0].draft.translation", err_tr)

        allowed_bodies = [
            "Update CLAUDE.md section 2 to match the new rule.",
            "Remove the `--claude` CLI option from the parser.",
            "Remove `--claude`",
            "Do not pass --claude",
            "- Claude configuration belongs in settings.json.",
        ]
        for idx, body in enumerate(allowed_bodies):
            with self.subTest(kind="allowed", idx=idx, body=body):
                data = load_sample()
                data["findings"][0]["draft"]["body"] = body
                in_path = self.write_json(f"allowed_body_{idx}.json", data)
                out_html = self.tmpdir / f"allowed_body_{idx}.html"
                code, _, stderr = self.run_tool(["build", "--findings", str(in_path), "--out", str(out_html)])
                self.assertEqual(code, 0, f"unexpected rejection for {body!r}: {stderr}")


class SnapshotIdTests(ToolTestBase):
    def test_same_content_with_reordered_keys_produces_identical_snapshot_id(self) -> None:
        sample = load_sample()
        reordered = reverse_dict_keys(sample)
        id1 = tool.compute_snapshot_id(sample)
        id2 = tool.compute_snapshot_id(reordered)
        self.assertTrue(id1.startswith("sha256:"))
        self.assertEqual(id1, id2)

        p1 = self.write_json("order1.json", sample)
        p2 = self.write_json("order2.json", reordered)
        c1, out1, _ = self.run_tool(["build", "--findings", str(p1), "--out", str(self.tmpdir / "b1.html")])
        c2, out2, _ = self.run_tool(["build", "--findings", str(p2), "--out", str(self.tmpdir / "b2.html")])
        self.assertEqual(c1, 0)
        self.assertEqual(c2, 0)
        self.assertEqual(json.loads(out1)["snapshot_id"], json.loads(out2)["snapshot_id"])

    def test_changing_one_character_in_draft_body_changes_snapshot_id(self) -> None:
        sample = load_sample()
        modified = copy.deepcopy(sample)
        modified["findings"][0]["draft"]["body"] = sample["findings"][0]["draft"]["body"] + "."
        id1 = tool.compute_snapshot_id(sample)
        id2 = tool.compute_snapshot_id(modified)
        self.assertTrue(id1.startswith("sha256:"))
        self.assertTrue(id2.startswith("sha256:"))
        self.assertNotEqual(id1, id2)

    def test_changing_risk_changes_snapshot_id(self) -> None:
        sample = load_sample()
        modified = copy.deepcopy(sample)
        modified["findings"][0]["risk"]["likelihood"] = "high"
        self.assertNotEqual(tool.compute_snapshot_id(sample), tool.compute_snapshot_id(modified))


class VerifyTests(ToolTestBase):
    def make_valid_payload(self, findings_data: dict | None = None) -> dict:
        data = findings_data if findings_data is not None else load_sample()
        edited_f3_body = data["findings"][2]["draft"]["body"] + " (updated)"
        decisions = [
            {
                "id": "F1",
                "decision": "post",
                "comment": "",
                "draft_body": data["findings"][0]["draft"]["body"],
                "draft_edited": False,
            },
            {
                "id": "F2",
                "decision": "post",
                "comment": "PO にも確認したい",
                "draft_body": data["findings"][1]["draft"]["body"],
                "draft_edited": False,
            },
            {
                "id": "F3",
                "decision": "post",
                "comment": "",
                "draft_body": edited_f3_body,
                "draft_edited": True,
            },
            {
                "id": "F4",
                "decision": "skip",
                "comment": "DB カラムはすべて UTC 格納なので問題なし",
                "draft_body": data["findings"][3]["draft"]["body"],
                "draft_edited": False,
            },
            {
                "id": "F5",
                "decision": "skip",
                "comment": "",
                "draft_body": data["findings"][4]["draft"]["body"],
                "draft_edited": False,
            },
            {
                "id": "F6",
                "decision": "skip",
                "comment": "",
                "draft_body": data["findings"][5]["draft"]["body"],
                "draft_edited": False,
            },
        ]
        return {
            "version": 1,
            "kind": "findings-decisions",
            "snapshot_id": tool.compute_snapshot_id(data),
            "repository": data["context"]["repository"],
            "decisions": decisions,
            "overall_comment": "F1〜F3 を中心に進めてください。",
        }

    def test_verify_valid_payload_returns_ok_counts_and_edited(self) -> None:
        sample = load_sample()
        payload = self.make_valid_payload(sample)
        msg_path = self.write_text("msg.txt", encode_message(payload))

        code, stdout, stderr = self.run_tool(
            ["verify", "--payload-file", str(msg_path), "--findings", str(SAMPLE_PATH)]
        )
        self.assertEqual(code, 0, stderr)
        res = json.loads(stdout)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["snapshot_id"], payload["snapshot_id"])
        self.assertEqual(res["counts"], {"post": 3, "skip": 3})
        self.assertEqual(res["edited"], ["F3"])
        self.assertEqual(res["overall_comment"], "F1〜F3 を中心に進めてください。")
        self.assertEqual(len(res["decisions"]), 6)

        by_id = {d["id"]: d for d in res["decisions"]}
        self.assertEqual(by_id["F1"]["placement"], "inline")
        self.assertEqual(by_id["F1"]["path"], "src/orders/cancel_service.py")
        self.assertEqual(by_id["F1"]["line"], 58)
        self.assertFalse(by_id["F1"]["draft_edited"])

        self.assertEqual(by_id["F2"]["placement"], "inline")
        self.assertEqual(by_id["F2"]["line"], 19)
        self.assertEqual(by_id["F2"]["comment"], "PO にも確認したい")

        self.assertEqual(by_id["F3"]["placement"], "reply")
        self.assertEqual(by_id["F3"]["reply_to"], "discussion_r501")
        self.assertTrue(by_id["F3"]["draft_edited"])
        self.assertTrue(by_id["F3"]["draft_body"].endswith(" (updated)"))

        self.assertEqual(by_id["F5"]["placement"], "pr")

    def test_reject_hold_and_undecided_in_verify(self) -> None:
        for forbidden in ("hold", "undecided"):
            with self.subTest(decision=forbidden):
                bad = self.make_valid_payload()
                bad["decisions"][4]["decision"] = forbidden
                msg_path = self.write_text(f"bad_{forbidden}.txt", encode_message(bad))
                code, stdout, _ = self.run_tool(
                    ["verify", "--payload-file", str(msg_path), "--findings", str(SAMPLE_PATH)]
                )
                self.assertEqual(code, 1)
                errors = json.loads(stdout)["errors"]
                self.assertTrue(any("decision must be one of" in e and forbidden in e for e in errors), errors)

    def test_reject_1_missing_or_multiple_payload_lines(self) -> None:
        # 0 lines
        p_none = self.write_text("none.txt", "出す (1): F1\nメッセージのみ\n")
        c1, out1, _ = self.run_tool(["verify", "--payload-file", str(p_none), "--findings", str(SAMPLE_PATH)])
        self.assertEqual(c1, 1)
        r1 = json.loads(out1)
        self.assertEqual(r1["status"], "error")
        self.assertTrue(any("missing" in e and "findings_decisions_base64:" in e for e in r1["errors"]), r1["errors"])

        # 2 lines
        payload = self.make_valid_payload()
        msg = encode_message(payload) + encode_message(payload)
        p_two = self.write_text("two.txt", msg)
        c2, out2, _ = self.run_tool(["verify", "--payload-file", str(p_two), "--findings", str(SAMPLE_PATH)])
        self.assertEqual(c2, 1)
        r2 = json.loads(out2)
        self.assertEqual(r2["status"], "error")
        self.assertTrue(any("expected exactly 1" in e for e in r2["errors"]), r2["errors"])

    def test_reject_2_unreadable_base64_or_json(self) -> None:
        p_bad_b64 = self.write_text("bad_b64.txt", "要約\nfindings_decisions_base64: %%%not-base64%%%\n")
        c1, out1, _ = self.run_tool(["verify", "--payload-file", str(p_bad_b64), "--findings", str(SAMPLE_PATH)])
        self.assertEqual(c1, 1)
        r1 = json.loads(out1)
        self.assertEqual(r1["status"], "error")
        self.assertTrue(any("Base64" in e for e in r1["errors"]), r1["errors"])

        not_json_b64 = base64.b64encode(b"{broken json").decode("ascii")
        p_bad_json = self.write_text("bad_json.txt", f"要約\nfindings_decisions_base64: {not_json_b64}\n")
        c2, out2, _ = self.run_tool(["verify", "--payload-file", str(p_bad_json), "--findings", str(SAMPLE_PATH)])
        self.assertEqual(c2, 1)
        r2 = json.loads(out2)
        self.assertEqual(r2["status"], "error")
        self.assertTrue(any("JSON" in e for e in r2["errors"]), r2["errors"])

    def test_reject_3_wrong_version_or_kind(self) -> None:
        p1_data = self.make_valid_payload()
        p1_data["version"] = 2
        p1 = self.write_text("v2.txt", encode_message(p1_data))
        c1, out1, _ = self.run_tool(["verify", "--payload-file", str(p1), "--findings", str(SAMPLE_PATH)])
        self.assertEqual(c1, 1)
        e1 = json.loads(out1)["errors"]
        self.assertTrue(any("version" in e for e in e1), e1)

        p2_data = self.make_valid_payload()
        p2_data["kind"] = "other-kind"
        p2 = self.write_text("bad_kind.txt", encode_message(p2_data))
        c2, out2, _ = self.run_tool(["verify", "--payload-file", str(p2), "--findings", str(SAMPLE_PATH)])
        self.assertEqual(c2, 1)
        e2 = json.loads(out2)["errors"]
        self.assertTrue(any("kind" in e for e in e2), e2)

    def test_reject_4_mismatched_snapshot_id(self) -> None:
        payload = self.make_valid_payload()
        changed_findings = load_sample()
        changed_findings["findings"][0]["summary"] += "（追記）"
        changed_path = self.write_json("changed_findings.json", changed_findings)
        msg_path = self.write_text("stale.txt", encode_message(payload))

        code, stdout, _ = self.run_tool(["verify", "--payload-file", str(msg_path), "--findings", str(changed_path)])
        self.assertEqual(code, 1)
        self.assertTrue(any("snapshot_id" in e for e in json.loads(stdout)["errors"]))

    def test_reject_5_mismatched_repository(self) -> None:
        payload = self.make_valid_payload()
        payload["repository"] = "example-org/another-repo"
        msg_path = self.write_text("repo_mismatch.txt", encode_message(payload))

        code, stdout, _ = self.run_tool(["verify", "--payload-file", str(msg_path), "--findings", str(SAMPLE_PATH)])
        self.assertEqual(code, 1)
        self.assertTrue(any("repository" in e for e in json.loads(stdout)["errors"]))

    def test_reject_6_unknown_duplicate_or_missing_id_in_decisions(self) -> None:
        # Unknown id
        p_unknown = self.make_valid_payload()
        p_unknown["decisions"].append(
            {"id": "F999", "decision": "skip", "comment": "", "draft_body": "x", "draft_edited": False}
        )
        c1, out1, _ = self.run_tool(
            ["verify", "--payload-file", str(self.write_text("u.txt", encode_message(p_unknown))), "--findings", str(SAMPLE_PATH)]
        )
        self.assertEqual(c1, 1)
        e1 = json.loads(out1)["errors"]
        self.assertTrue(any("unknown" in e and "F999" in e for e in e1), e1)

        # Duplicate id
        p_dup = self.make_valid_payload()
        p_dup["decisions"].append(copy.deepcopy(p_dup["decisions"][0]))
        c2, out2, _ = self.run_tool(
            ["verify", "--payload-file", str(self.write_text("d.txt", encode_message(p_dup))), "--findings", str(SAMPLE_PATH)]
        )
        self.assertEqual(c2, 1)
        e2 = json.loads(out2)["errors"]
        self.assertTrue(any("duplicate" in e and "F1" in e for e in e2), e2)

        # Missing id
        p_missing = self.make_valid_payload()
        p_missing["decisions"] = p_missing["decisions"][:-1]
        c3, out3, _ = self.run_tool(
            ["verify", "--payload-file", str(self.write_text("m.txt", encode_message(p_missing))), "--findings", str(SAMPLE_PATH)]
        )
        self.assertEqual(c3, 1)
        e3 = json.loads(out3)["errors"]
        self.assertTrue(any("missing" in e and "F6" in e for e in e3), e3)

    def test_reject_7_invalid_decision_value_or_non_string_comment(self) -> None:
        p_enum = self.make_valid_payload()
        p_enum["decisions"][0]["decision"] = "approve"
        c1, out1, _ = self.run_tool(
            ["verify", "--payload-file", str(self.write_text("enum.txt", encode_message(p_enum))), "--findings", str(SAMPLE_PATH)]
        )
        self.assertEqual(c1, 1)
        e1 = json.loads(out1)["errors"]
        self.assertTrue(any("decision must be one of" in e for e in e1), e1)

        p_comment = self.make_valid_payload()
        p_comment["decisions"][0]["comment"] = 12345
        c2, out2, _ = self.run_tool(
            ["verify", "--payload-file", str(self.write_text("comment.txt", encode_message(p_comment))), "--findings", str(SAMPLE_PATH)]
        )
        self.assertEqual(c2, 1)
        e2 = json.loads(out2)["errors"]
        self.assertTrue(any("comment must be a string" in e for e in e2), e2)

    def test_reject_8_missing_empty_or_non_string_draft_body(self) -> None:
        # Non-string draft_body
        p_non_str = self.make_valid_payload()
        p_non_str["decisions"][3]["draft_body"] = 999
        c1, out1, _ = self.run_tool(
            ["verify", "--payload-file", str(self.write_text("nonstr.txt", encode_message(p_non_str))), "--findings", str(SAMPLE_PATH)]
        )
        self.assertEqual(c1, 1)
        e1 = json.loads(out1)["errors"]
        self.assertTrue(any("draft_body must be a string" in e for e in e1), e1)

        # F1 decision == post, but draft_body is missing
        p_missing_body = self.make_valid_payload()
        del p_missing_body["decisions"][0]["draft_body"]
        c2, out2, _ = self.run_tool(
            ["verify", "--payload-file", str(self.write_text("miss_body.txt", encode_message(p_missing_body))), "--findings", str(SAMPLE_PATH)]
        )
        self.assertEqual(c2, 1)
        e2 = json.loads(out2)["errors"]
        self.assertTrue(any("draft_body is required" in e and "'post'" in e for e in e2), e2)

        # F1 decision == post, but draft_body is empty
        p_empty_body = self.make_valid_payload()
        p_empty_body["decisions"][0]["draft_body"] = "   "
        p_empty_body["decisions"][0]["draft_edited"] = True
        c3, out3, _ = self.run_tool(
            ["verify", "--payload-file", str(self.write_text("empty_body.txt", encode_message(p_empty_body))), "--findings", str(SAMPLE_PATH)]
        )
        self.assertEqual(c3, 1)
        e3 = json.loads(out3)["errors"]
        self.assertTrue(any("draft_body is required" in e and "'post'" in e for e in e3), e3)

    def test_reject_9_non_bool_or_inconsistent_draft_edited(self) -> None:
        # Not a boolean
        p_non_bool = self.make_valid_payload()
        p_non_bool["decisions"][0]["draft_edited"] = "false"
        c1, out1, _ = self.run_tool(
            ["verify", "--payload-file", str(self.write_text("non_bool.txt", encode_message(p_non_bool))), "--findings", str(SAMPLE_PATH)]
        )
        self.assertEqual(c1, 1)
        e1 = json.loads(out1)["errors"]
        self.assertTrue(any("draft_edited must be a boolean" in e for e in e1), e1)

        # Unchanged body but draft_edited == True
        p_false_true = self.make_valid_payload()
        p_false_true["decisions"][0]["draft_edited"] = True
        c2, out2, _ = self.run_tool(
            ["verify", "--payload-file", str(self.write_text("ft.txt", encode_message(p_false_true))), "--findings", str(SAMPLE_PATH)]
        )
        self.assertEqual(c2, 1)
        e2 = json.loads(out2)["errors"]
        self.assertTrue(any("draft_edited" in e and "conflicts" in e for e in e2), e2)

        # Changed body but draft_edited == False
        p_true_false = self.make_valid_payload()
        p_true_false["decisions"][2]["draft_edited"] = False
        c3, out3, _ = self.run_tool(
            ["verify", "--payload-file", str(self.write_text("tf.txt", encode_message(p_true_false))), "--findings", str(SAMPLE_PATH)]
        )
        self.assertEqual(c3, 1)
        e3 = json.loads(out3)["errors"]
        self.assertTrue(any("draft_edited" in e and "conflicts" in e for e in e3), e3)

    def test_cli_subprocess_execution(self) -> None:
        out_html = self.tmpdir / "cli.html"
        proc_build = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "build", "--findings", str(SAMPLE_PATH), "--out", str(out_html)],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(proc_build.returncode, 0, proc_build.stderr)
        self.assertTrue(out_html.is_file())

        payload = self.make_valid_payload()
        msg_path = self.write_text("cli_msg.txt", encode_message(payload))
        proc_verify = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "verify", "--payload-file", str(msg_path), "--findings", str(SAMPLE_PATH)],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(proc_verify.returncode, 0, proc_verify.stderr)
        self.assertEqual(json.loads(proc_verify.stdout)["status"], "ok")

    def test_minimal_findings_without_optional_fields(self) -> None:
        minimal = {
            "version": 1,
            "title": "Minimal findings",
            "context": {
                "repository": "example-org/example-app",
                "targets": [{"id": "t1", "label": "#10"}],
                "reviewers": [{"id": "self", "label": "Self"}],
            },
            "findings": [
                {
                    "id": "M1",
                    "target": "t1",
                    "kind": "other",
                    "severity": "info",
                    "title": "Minimal item",
                    "summary": "Summary only.",
                    "risk": {
                        "impact": "Minimal impact when left unfixed.",
                        "likelihood": "unknown",
                    },
                    "sources": ["self"],
                    "recommendation": "skip",
                    "draft": {
                        "placement": "pr",
                        "body": "Concise PR comment.",
                    },
                }
            ],
        }
        in_path = self.write_json("minimal.json", minimal)
        out_html = self.tmpdir / "minimal.html"
        c_build, _, err_build = self.run_tool(["build", "--findings", str(in_path), "--out", str(out_html)])
        self.assertEqual(c_build, 0, err_build)
        self.assertIn('<html lang="ja">', out_html.read_text(encoding="utf-8"))

        payload = {
            "version": 1,
            "kind": "findings-decisions",
            "snapshot_id": tool.compute_snapshot_id(minimal),
            "repository": "example-org/example-app",
            "decisions": [
                {
                    "id": "M1",
                    "decision": "skip",
                    "comment": "",
                    "draft_body": "Concise PR comment.",
                    "draft_edited": False,
                }
            ],
            "overall_comment": "",
        }
        msg_path = self.write_text("min_msg.txt", encode_message(payload))
        c_verify, stdout, err_verify = self.run_tool(
            ["verify", "--payload-file", str(msg_path), "--findings", str(in_path)]
        )
        self.assertEqual(c_verify, 0, err_verify)
        self.assertEqual(json.loads(stdout)["counts"], {"post": 0, "skip": 1})

    def test_verify_lists_all_rejection_reasons_together(self) -> None:
        bad = self.make_valid_payload()
        bad["version"] = 99
        bad["kind"] = "wrong"
        bad["snapshot_id"] = "sha256:" + "0" * 64
        bad["repository"] = "wrong/repo"
        bad["decisions"][0]["decision"] = "bad_dec"
        bad["decisions"][0]["comment"] = 123
        bad["decisions"][0]["draft_edited"] = "not_bool"
        msg_path = self.write_text("multi_bad.txt", encode_message(bad))

        code, stdout, _ = self.run_tool(["verify", "--payload-file", str(msg_path), "--findings", str(SAMPLE_PATH)])
        self.assertEqual(code, 1)
        errors = json.loads(stdout)["errors"]
        self.assertGreaterEqual(len(errors), 7, errors)


NODE_DOM_PREAMBLE = r"""
import fs from "node:fs";
import vm from "node:vm";
import assert from "node:assert/strict";

const htmlPath = process.argv[2];
const extraPath = process.argv[3] || "";
const html = fs.readFileSync(htmlPath, "utf8");

const dataMatch = html.match(/<script type="application\/json" id="ft-data">([\s\S]*?)<\/script>/);
assert.ok(dataMatch, "ft-data script tag must exist");
const scriptMatches = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)];
assert.equal(scriptMatches.length, 1, "must have exactly one executable script tag");
const jsSource = scriptMatches[0][1];

let scrolledElements = [];

class FakeNode {
  constructor(tag, text = null) {
    this.tagName = tag ? tag.toUpperCase() : "#TEXT";
    this.nodeType = tag ? 1 : 3;
    this._text = text;
    this.children = [];
    this.parentNode = null;
    this.attributes = {};
    this.listeners = {};
    this.className = "";
    this.hidden = false;
    this.disabled = false;
    this.value = "";
    this.style = {};
    this.href = "";
  }
  get textContent() {
    if (this.nodeType === 3) return this._text || "";
    return this.children.map((c) => c.textContent).join("");
  }
  set textContent(v) {
    if (this.nodeType === 3) {
      this._text = String(v);
    } else {
      this.children = [];
      if (v !== "" && v != null) this.appendChild(new FakeNode(null, String(v)));
    }
  }
  setAttribute(k, v) {
    this.attributes[k] = String(v);
    if (k === "id") this.id = String(v);
    if (k === "href") this.href = String(v);
    if (k === "type") this.type = String(v);
  }
  getAttribute(k) {
    return Object.prototype.hasOwnProperty.call(this.attributes, k) ? this.attributes[k] : null;
  }
  appendChild(child) {
    if (child.tagName === "#FRAGMENT") {
      for (const c of [...child.children]) this.appendChild(c);
      child.children = [];
      return child;
    }
    child.parentNode = this;
    this.children.push(child);
    return child;
  }
  addEventListener(type, fn) {
    (this.listeners[type] ||= []).push(fn);
  }
  dispatch(type, extra = {}) {
    let stopped = false;
    const ev = {
      target: extra.target || this,
      key: extra.key || "",
      ctrlKey: Boolean(extra.ctrlKey),
      metaKey: Boolean(extra.metaKey),
      altKey: Boolean(extra.altKey),
      preventDefault() {},
      stopPropagation() { stopped = true; },
    };
    for (const fn of this.listeners[type] || []) fn(ev);
    if (!stopped && type === "click" && this.parentNode) {
      this.parentNode.dispatch("click", { ...extra, target: ev.target });
    }
  }
  focus() {}
  select() {}
  scrollIntoView() {
    scrolledElements.push(this);
  }
}

function findAll(node, pred, acc = []) {
  if (node.nodeType === 1 && pred(node)) acc.push(node);
  for (const c of node.children || []) findAll(c, pred, acc);
  return acc;
}

const storage = new Map();
let rootEl;
let dataEl;
let clipboardText = null;
let winObj = null;
let docObj = null;

function mountPage(width = 1280) {
  rootEl = new FakeNode("div");
  rootEl.id = "ft-root";
  dataEl = new FakeNode("script");
  dataEl.id = "ft-data";
  dataEl.appendChild(new FakeNode(null, dataMatch[1]));
  scrolledElements = [];
  winObj = {
    innerWidth: width,
    _resize: [],
    addEventListener(t, fn) { if (t === "resize") this._resize.push(fn); },
    resizeTo(w) { this.innerWidth = w; for (const fn of this._resize) fn({}); }
  };
  const docKeyListeners = [];
  docObj = {
    createElement: (tag) => new FakeNode(tag),
    createTextNode: (text) => new FakeNode(null, String(text)),
    createDocumentFragment: () => new FakeNode("#fragment"),
    getElementById: (id) => (id === "ft-root" ? rootEl : id === "ft-data" ? dataEl : null),
    addEventListener(t, fn) { if (t === "keydown") docKeyListeners.push(fn); },
    dispatchKey(key, target = rootEl) {
      for (const fn of docKeyListeners) {
        fn({ key, target, ctrlKey: false, metaKey: false, altKey: false, preventDefault() {} });
      }
    },
    execCommand: () => false,
  };
  const env = {
    window: winObj,
    document: docObj,
    localStorage: {
      getItem: (k) => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, String(v)),
      removeItem: (k) => storage.delete(k),
    },
    navigator: {
      clipboard: {
        writeText: (t) => { clipboardText = t; return Promise.resolve(); },
      },
    },
    TextEncoder,
    btoa: (str) => Buffer.from(str, "binary").toString("base64"),
    encodeURIComponent,
    JSON, Object, String, Boolean, Array, RegExp, Promise,
  };
  vm.runInNewContext(jsSource, env);
}
"""


@unittest.skipUnless(shutil.which("node"), "node is required for DOM behavior tests")
class PageDomTests(ToolTestBase):
    def run_dom_script(self, html_path: Path, body_js: str, extra_arg: str = "") -> subprocess.CompletedProcess:
        mjs = self.tmpdir / "dom_check.mjs"
        mjs.write_text(NODE_DOM_PREAMBLE + "\n" + body_js, encoding="utf-8")
        return subprocess.run(
            ["node", str(mjs), str(html_path), extra_arg],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )

    def test_five_columns_toggle_initial_states_and_simplified_detail(self) -> None:
        out_html = self.tmpdir / "five_cols.html"
        code, _, err = self.run_tool(["build", "--findings", str(SAMPLE_PATH), "--out", str(out_html)])
        self.assertEqual(code, 0, err)

        proc = self.run_dom_script(
            out_html,
            r"""
mountPage(1280);

// 1. Table columns must be exactly 5: toggle (判断), ID, title (見出し), severity (重さ), risk (リスク)
const tables = findAll(rootEl, (n) => n.tagName === "TABLE");
assert.equal(tables.length, 2, "must have 2 target tables");
for (const tbl of tables) {
  const ths = findAll(tbl, (n) => n.tagName === "TH");
  assert.equal(ths.length, 5, "each table must have exactly 5 header columns, got: " + ths.map((h) => h.textContent).join(", "));
  const thTexts = ths.map((h) => h.textContent);
  assert.ok(!thTexts.some((t) => t.includes("確認") || t.includes("推奨") || t.includes("文面") || t.includes("コメント")));

  const dataRows = findAll(tbl, (n) => n.tagName === "TR" && n.getAttribute("data-id") != null);
  for (const r of dataRows) {
    const tds = r.children.filter((c) => c.tagName === "TD");
    assert.equal(tds.length, 5, "each finding row must have exactly 5 cells");
    const switches = findAll(r, (n) => n.getAttribute("role") === "switch");
    assert.equal(switches.length, 1, "each row must have exactly 1 binary toggle switch");
  }
  const accRows = findAll(tbl, (n) => n.tagName === "TR" && n.className === "ft-acc-row");
  for (const ar of accRows) {
    assert.equal(ar.children[0].getAttribute("colspan"), "5", "accordion colspan must match 5 columns");
  }
}

function getRow(fid) {
  return findAll(rootEl, (n) => n.tagName === "TR" && n.getAttribute("data-id") === fid)[0];
}
function getRowSwitch(fid) {
  return findAll(getRow(fid), (n) => n.getAttribute("role") === "switch")[0];
}

// 2. Toggle initial values:
// F3 has prior_decision.decision === "post" -> ON ("true" / "post") + "文面を確認" badge in title cell
assert.equal(getRow("F3").getAttribute("data-decision"), "post");
assert.equal(getRowSwitch("F3").getAttribute("aria-checked"), "true");
assert.ok(getRow("F3").textContent.includes("文面を確認"), "F3 with prior_decision=post must show 文面を確認 badge");

// F5 has prior_decision.decision === "skip" -> OFF ("false" / "skip")
assert.equal(getRow("F5").getAttribute("data-decision"), "skip");
assert.equal(getRowSwitch("F5").getAttribute("aria-checked"), "false");

// F4 has note-only prior_decision -> OFF ("false" / "skip")
assert.equal(getRow("F4").getAttribute("data-decision"), "skip");
assert.equal(getRowSwitch("F4").getAttribute("aria-checked"), "false");

// F1, F2, F6 have no prior_decision -> OFF ("false" / "skip")
for (const fid of ["F1", "F2", "F6"]) {
  assert.equal(getRow(fid).getAttribute("data-decision"), "skip");
  assert.equal(getRowSwitch(fid).getAttribute("aria-checked"), "false");
}

// 3. Simplified detail view check on F3 (has detail, thread, prior_decision) and F4 (note-only prior_decision) and F6 (no detail)
const side = findAll(rootEl, (n) => n.tagName === "ASIDE")[0];
getRow("F4").dispatch("click");
assert.ok(getRow("F3").textContent.includes("文面を確認"), "opening F4 must not clear F3's 文面を確認 badge");
assert.ok(side.textContent.includes("前回は出すを選択、今回文面案を簡潔に改稿"), "F4 detail must show 1-line prior_decision note");

getRow("F3").dispatch("click");
assert.ok(!getRow("F3").textContent.includes("文面を確認"), "opening F3 detail must clear 文面を確認 badge");

const factsBlocks = findAll(side, (n) => n.getAttribute("data-section") === "facts");
assert.equal(factsBlocks.length, 1, "upper half of detail must be 1 unified facts container");
assert.equal(findAll(factsBlocks[0], (n) => n.tagName === "H4").length, 0, "upper facts block must not be split by h4 headings");
const factLabels = findAll(factsBlocks[0], (n) => n.className === "ft-fact-k").map((n) => n.textContent);
assert.deepEqual(
  factLabels,
  ["要約", "対象のコード", "リスク", "推奨と理由", "根拠", "詳細"],
  "upper block labels must appear in exact simplified order"
);
assert.ok(factsBlocks[0].textContent.includes("discussion_r501"), "thread must appear inside 根拠");
assert.ok(factsBlocks[0].textContent.includes("タイムアウト再送を考慮し"), "author_stance must appear inside 根拠");

// F6 has no detail -> "詳細" row is omitted at the end of facts block
getRow("F6").dispatch("click");
const f6Facts = findAll(side, (n) => n.getAttribute("data-section") === "facts")[0];
const f6Labels = findAll(f6Facts, (n) => n.className === "ft-fact-k").map((n) => n.textContent);
assert.ok(!f6Labels.includes("詳細"), "optional detail row must be omitted when finding has no detail");
""",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)

    def test_sample_roundtrip_toggle_auto_open_export_summary_and_verify(self) -> None:
        out_html = self.tmpdir / "roundtrip.html"
        out_msg = self.tmpdir / "roundtrip_msg.txt"
        code, _, err = self.run_tool(["build", "--findings", str(SAMPLE_PATH), "--out", str(out_html)])
        self.assertEqual(code, 0, err)

        proc = self.run_dom_script(
            out_html,
            r"""
function getRow(fid) {
  return findAll(rootEl, (n) => n.tagName === "TR" && n.getAttribute("data-id") === fid)[0];
}
function getRowSwitch(fid) {
  return findAll(getRow(fid), (n) => n.getAttribute("role") === "switch")[0];
}

mountPage(1280);
const side = findAll(rootEl, (n) => n.tagName === "ASIDE")[0];

// 1. Toggle F1 ON from row at 1280px -> auto-opens F1 in side panel & scrolls to draft
scrolledElements = [];
getRowSwitch("F1").dispatch("click");
assert.equal(getRow("F1").getAttribute("data-decision"), "post");
assert.equal(getRowSwitch("F1").getAttribute("aria-checked"), "true");
assert.equal(findAll(side, (n) => n.getAttribute("data-detail-id") === "F1").length, 1, "side panel must auto-open F1");
assert.ok(scrolledElements.some((el) => el.textContent.includes("文面案")), "must scroll to draft section");

// Edit F1 draft in side panel
const f1DraftTa = findAll(side, (n) => n.tagName === "TEXTAREA" && n.className === "ft-draft-ta")[0];
f1DraftTa.value = f1DraftTa.value + " Please check.";
f1DraftTa.dispatch("input");

// 2. Resize to 850px (accordion) and toggle F4 ON from row -> auto-opens F4 accordion & scrolls to draft
winObj.resizeTo(850);
scrolledElements = [];
getRowSwitch("F4").dispatch("click");
assert.equal(getRow("F4").getAttribute("data-decision"), "post");
const openAcc = findAll(rootEl, (n) => n.tagName === "TR" && n.className === "ft-acc-row" && !n.hidden);
assert.equal(openAcc.length, 1, "accordion must auto-open below 1100px when toggled ON");
assert.equal(findAll(openAcc[0], (n) => n.getAttribute("data-detail-id") === "F4").length, 1);
assert.ok(scrolledElements.some((el) => el.textContent.includes("文面案")), "must scroll to draft section in accordion");

// 3. Open F5 and add a comment while leaving F5 OFF (skip), and add overall comment
getRow("F5").dispatch("click");
const openAccF5 = findAll(rootEl, (n) => n.tagName === "TR" && n.className === "ft-acc-row" && !n.hidden)[0];
const f5CommentTa = findAll(openAccF5, (n) => n.tagName === "TEXTAREA" && n.id === "ft-comment-F5")[0];
f5CommentTa.value = "リリース手順書へ転記します";
f5CommentTa.dispatch("input");

const overallTa = findAll(rootEl, (n) => n.tagName === "TEXTAREA" && n.id === "ft-overall-comment")[0];
overallTa.value = "F1・F3・F4 を pending review に置いてください";
overallTa.dispatch("input");

// 4. Export decisions and inspect summary format
const topExport = findAll(rootEl, (n) => n.tagName === "BUTTON" && n.textContent === "判断を書き出す")[0];
topExport.dispatch("click");
await Promise.resolve();

assert.ok(clipboardText, "exported message must be copied to clipboard");
assert.ok(clipboardText.includes("出す (3): F1, F3, F4"), "must list post findings: " + clipboardText);
assert.ok(clipboardText.includes("出さない (3): F2, F5, F6"), "must list skip findings: " + clipboardText);
assert.ok(clipboardText.includes("編集した文面 (1): F1"), "must list edited draft ids");
assert.ok(clipboardText.includes("コメントあり (1): F5"), "must list commented ids");
assert.ok(clipboardText.includes("全体コメント: あり"), "must show overall comment presence");
assert.ok(!clipboardText.includes("保留"), "must not contain 保留");
assert.ok(!clipboardText.includes("未選択"), "must not contain 未選択");
assert.equal(
  findAll(rootEl, (n) => n.getAttribute("role") === "alert").length,
  0,
  "must not render any undecided warning alert"
);

fs.writeFileSync(extraPath, clipboardText, "utf8");
""",
            str(out_msg),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)

        v_code, v_out, v_err = self.run_tool(
            ["verify", "--payload-file", str(out_msg), "--findings", str(SAMPLE_PATH)]
        )
        self.assertEqual(v_code, 0, v_err)
        verified = json.loads(v_out)
        self.assertEqual(verified["counts"], {"post": 3, "skip": 3})
        self.assertEqual(verified["edited"], ["F1"])
        self.assertEqual(verified["overall_comment"], "F1・F3・F4 を pending review に置いてください")
        by_id = {d["id"]: d for d in verified["decisions"]}
        self.assertTrue(by_id["F1"]["draft_body"].endswith(" Please check."))
        self.assertEqual(by_id["F5"]["comment"], "リリース手順書へ転記します")

    def test_export_invalidated_when_decision_or_text_changes(self) -> None:
        out_html = self.tmpdir / "page.html"
        out_msg = self.tmpdir / "msg.txt"
        code, _, err = self.run_tool(["build", "--findings", str(SAMPLE_PATH), "--out", str(out_html)])
        self.assertEqual(code, 0, err)

        proc = self.run_dom_script(
            out_html,
            r"""
mountPage(1280);
const topExport = findAll(rootEl, (n) => n.tagName === "BUTTON" && n.textContent === "判断を書き出す")[0];
topExport.dispatch("click");
await Promise.resolve();
assert.ok(clipboardText && clipboardText.includes("出す (1): F3"), "initial export must have F3 as post");
assert.ok(clipboardText.includes("出さない (5): F1, F2, F4, F5, F6"), "initial export must have remaining 5 as skip");
const oldCopyBtn = findAll(rootEl, (n) => n.tagName === "BUTTON" && n.textContent === "メッセージをコピー")[0];
assert.ok(oldCopyBtn, "copy button must be shown right after export");
assert.equal(
  findAll(rootEl, (n) => n.tagName === "TEXTAREA" && n.getAttribute("readonly") != null).length,
  1,
  "readonly export textarea must be shown right after export"
);

// Toggle F3 from post (ON) to skip (OFF) -> export box and copy button disappear
clipboardText = "UNCHANGED_CLIPBOARD";
const f3Row = findAll(rootEl, (n) => n.tagName === "TR" && n.getAttribute("data-id") === "F3")[0];
const f3Switch = findAll(f3Row, (n) => n.getAttribute("role") === "switch")[0];
f3Switch.dispatch("click");
oldCopyBtn.dispatch("click");
await Promise.resolve();

assert.equal(
  findAll(rootEl, (n) => n.tagName === "BUTTON" && n.textContent === "メッセージをコピー").length,
  0,
  "copy button must be removed after toggle change"
);
assert.equal(
  findAll(rootEl, (n) => n.tagName === "TEXTAREA" && n.getAttribute("readonly") != null).length,
  0,
  "stale export textarea must be removed after toggle change"
);
assert.ok(
  rootEl.textContent.includes("判断が変わったので、もう一度書き出してください"),
  "must prompt user to export again"
);
assert.equal(clipboardText, "UNCHANGED_CLIPBOARD", "stale message must not be copied");

// Re-exporting produces the updated message, and editing overall comment also invalidates it
topExport.dispatch("click");
await Promise.resolve();
assert.ok(clipboardText.includes("出す (0): なし"), "re-exported message must reflect 0 post");
assert.ok(clipboardText.includes("出さない (6): F1, F2, F3, F4, F5, F6"), "re-exported message must reflect 6 skip");
fs.writeFileSync(extraPath, clipboardText, "utf8");

const overallTa = findAll(rootEl, (n) => n.tagName === "TEXTAREA" && n.id === "ft-overall-comment")[0];
overallTa.value = "追記";
overallTa.dispatch("input");
assert.equal(
  findAll(rootEl, (n) => n.tagName === "BUTTON" && n.textContent === "メッセージをコピー").length,
  0,
  "copy button must also be removed after comment edit"
);
""",
            str(out_msg),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)

        v_code, v_out, v_err = self.run_tool(
            ["verify", "--payload-file", str(out_msg), "--findings", str(SAMPLE_PATH)]
        )
        self.assertEqual(v_code, 0, v_err)
        by_id = {d["id"]: d for d in json.loads(v_out)["decisions"]}
        self.assertEqual(by_id["F3"]["decision"], "skip")

    def test_evidence_location_link_rules(self) -> None:
        base_draft = {"placement": "pr", "body": "Short draft comment."}
        data = {
            "version": 1,
            "title": "Evidence link rules",
            "context": {
                "repository": "example-org/example-app",
                "targets": [
                    {
                        "id": "gh-with-sha",
                        "label": "GH with SHA",
                        "url": "https://github.com/example-org/example-app/pull/10",
                        "head_sha": "1111111111111111111111111111111111111111",
                    },
                    {
                        "id": "gh-no-sha",
                        "label": "GH without SHA",
                        "url": "https://github.com/example-org/example-app/pull/11",
                    },
                    {
                        "id": "gitlab-with-sha",
                        "label": "GitLab with SHA",
                        "url": "https://gitlab.example.com/example-org/example-app/-/merge_requests/12",
                        "head_sha": "2222222222222222222222222222222222222222",
                    },
                    {
                        "id": "repo-fallback-with-sha",
                        "label": "No target.url, fallback to context.repository",
                        "head_sha": "3333333333333333333333333333333333333333",
                    },
                ],
                "reviewers": [{"id": "self", "label": "自分"}],
            },
            "findings": [
                {
                    "id": "E1",
                    "target": "gh-with-sha",
                    "kind": "bug",
                    "severity": "minor",
                    "title": "Evidence cases on GH with SHA",
                    "summary": "Summary",
                    "risk": {"impact": "Impact", "likelihood": "low"},
                    "evidence": [
                        {
                            "label": "Has explicit url",
                            "location": "src/a.py:10",
                            "url": "https://github.com/example-org/example-app/pull/10/files#diff-explicit",
                        },
                        {
                            "label": "No explicit url, build blob url",
                            "location": "src/b.py:20",
                        },
                    ],
                    "sources": ["self"],
                    "recommendation": "post",
                    "draft": base_draft,
                },
                {
                    "id": "E2",
                    "target": "gh-no-sha",
                    "kind": "bug",
                    "severity": "minor",
                    "title": "GH without SHA",
                    "summary": "Summary",
                    "risk": {"impact": "Impact", "likelihood": "low"},
                    "evidence": [
                        {"label": "No sha and no url", "location": "src/no_sha.py:30"},
                        {
                            "label": "No sha but has url",
                            "location": "src/with_url.py:31",
                            "url": "https://example.com/custom-evidence",
                        },
                    ],
                    "sources": ["self"],
                    "recommendation": "post",
                    "draft": base_draft,
                },
                {
                    "id": "E3",
                    "target": "gitlab-with-sha",
                    "kind": "bug",
                    "severity": "minor",
                    "title": "Non-GitHub with SHA",
                    "summary": "Summary",
                    "risk": {"impact": "Impact", "likelihood": "low"},
                    "evidence": [{"label": "GitLab no url", "location": "src/gl.py:40"}],
                    "sources": ["self"],
                    "recommendation": "post",
                    "draft": base_draft,
                },
                {
                    "id": "E4",
                    "target": "repo-fallback-with-sha",
                    "kind": "bug",
                    "severity": "minor",
                    "title": "No target.url, GitHub context.repository with SHA",
                    "summary": "Summary",
                    "risk": {"impact": "Impact", "likelihood": "low"},
                    "evidence": [{"label": "Fallback to repo", "location": "src/fb.py:50"}],
                    "sources": ["self"],
                    "recommendation": "post",
                    "draft": base_draft,
                },
            ],
        }
        in_path = self.write_json("ev.json", data)
        out_html = self.tmpdir / "ev.html"
        code, _, err = self.run_tool(["build", "--findings", str(in_path), "--out", str(out_html)])
        self.assertEqual(code, 0, err)

        proc = self.run_dom_script(
            out_html,
            r"""
mountPage(1280);
const side = findAll(rootEl, (n) => n.tagName === "ASIDE")[0];

// Open E1: src/a.py:10 must use evidence.url; src/b.py:20 must use GitHub blob URL with head_sha
findAll(rootEl, (n) => n.tagName === "TR" && n.getAttribute("data-id") === "E1")[0].dispatch("click");
const e1Links = findAll(side, (n) => n.tagName === "A");
const aLink = e1Links.find((a) => a.textContent === "src/a.py:10");
assert.ok(aLink, "src/a.py:10 must be a link");
assert.equal(aLink.href, "https://github.com/example-org/example-app/pull/10/files#diff-explicit");

const bLink = e1Links.find((a) => a.textContent === "src/b.py:20");
assert.ok(bLink, "src/b.py:20 must be a link");
assert.equal(
  bLink.href,
  "https://github.com/example-org/example-app/blob/1111111111111111111111111111111111111111/src/b.py#L20"
);

// Open E2 (no head_sha): src/no_sha.py:30 must NOT be a link; src/with_url.py:31 MUST link to evidence.url
findAll(rootEl, (n) => n.tagName === "TR" && n.getAttribute("data-id") === "E2")[0].dispatch("click");
const e2Links = findAll(side, (n) => n.tagName === "A");
assert.equal(e2Links.find((a) => a.textContent === "src/no_sha.py:30"), undefined, "without head_sha, location without url must not be a link");
assert.ok(side.textContent.includes("src/no_sha.py:30"), "location text must still be shown");
const withUrlLink = e2Links.find((a) => a.textContent === "src/with_url.py:31");
assert.ok(withUrlLink && withUrlLink.href === "https://example.com/custom-evidence");

// Open E3 (non-GitHub target.url, even with head_sha): src/gl.py:40 must NOT be a link
findAll(rootEl, (n) => n.tagName === "TR" && n.getAttribute("data-id") === "E3")[0].dispatch("click");
const e3Links = findAll(side, (n) => n.tagName === "A");
assert.equal(e3Links.find((a) => a.textContent === "src/gl.py:40"), undefined, "non-GitHub target without evidence.url must not build a GitHub blob link");
assert.ok(side.textContent.includes("src/gl.py:40"), "location text must still be shown");

// Open E4 (no target.url, context.repository is GitHub owner/name, with head_sha): builds GitHub blob link
findAll(rootEl, (n) => n.tagName === "TR" && n.getAttribute("data-id") === "E4")[0].dispatch("click");
const e4Links = findAll(side, (n) => n.tagName === "A");
const fbLink = e4Links.find((a) => a.textContent === "src/fb.py:50");
assert.ok(fbLink, "fallback to GitHub context.repository with head_sha must build a link");
assert.equal(
  fbLink.href,
  "https://github.com/example-org/example-app/blob/3333333333333333333333333333333333333333/src/fb.py#L50"
);
""",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)

    def test_decision_filter_keeps_selected_row_visible_on_toggle_on_both_widths(self) -> None:
        out_html = self.tmpdir / "state_filter.html"
        code, _, err = self.run_tool(["build", "--findings", str(SAMPLE_PATH), "--out", str(out_html)])
        self.assertEqual(code, 0, err)

        proc = self.run_dom_script(
            out_html,
            r"""
function getRow(fid) {
  return findAll(rootEl, (n) => n.tagName === "TR" && n.getAttribute("data-id") === fid)[0];
}
function getRowSwitch(fid) {
  return findAll(getRow(fid), (n) => n.getAttribute("role") === "switch")[0];
}
function setDecisionFilter(val) {
  const sel = findAll(rootEl, (n) => n.tagName === "SELECT" && n.getAttribute("aria-label") === "判断")[0];
  assert.ok(sel, "decision filter select (aria-label='判断') must exist");
  const optValues = sel.children.map((o) => o.getAttribute("value"));
  assert.deepEqual(optValues, ["all", "post", "skip"], "decision filter options must be all/post/skip only");
  sel.value = val;
  sel.dispatch("change");
}

// 1. Filter = "skip" (出さない), width = 1280 (side panel)
storage.clear();
mountPage(1280);
setDecisionFilter("skip");
assert.equal(getRow("F3").hidden, true, "F3 (prior post) must remain filtered out");
assert.equal(getRow("F1").hidden, false, "F1 (initial skip) must be visible");

scrolledElements = [];
getRowSwitch("F1").dispatch("click");
const side1 = findAll(rootEl, (n) => n.tagName === "ASIDE")[0];
assert.equal(getRow("F1").hidden, false, "skip@1280: selected F1 row must stay visible after toggling ON");
assert.equal(getRow("F3").hidden, true, "other non-matching rows must stay filtered out");
assert.equal(findAll(side1, (n) => n.getAttribute("data-detail-id") === "F1").length, 1, "skip@1280: side panel must open F1 detail");
assert.ok(scrolledElements.some((el) => el.textContent.includes("文面案")), "skip@1280: must scroll to draft");

// Moving selection to F2 via keyboard 'j' hides F1
docObj.dispatchKey("j");
assert.equal(getRow("F2").getAttribute("aria-selected"), "true");
assert.equal(getRow("F1").hidden, true, "skip@1280: F1 must disappear once selection moves away");

// 2. Filter = "skip" (出さない), width = 850 (accordion)
storage.clear();
mountPage(850);
setDecisionFilter("skip");
scrolledElements = [];
getRowSwitch("F1").dispatch("click");
assert.equal(getRow("F1").hidden, false, "skip@850: selected F1 row must stay visible after toggling ON");
const openAcc = findAll(rootEl, (n) => n.tagName === "TR" && n.className === "ft-acc-row" && !n.hidden);
assert.equal(openAcc.length, 1, "skip@850: accordion must open for F1");
assert.equal(findAll(openAcc[0], (n) => n.getAttribute("data-detail-id") === "F1").length, 1);
assert.ok(scrolledElements.some((el) => el.textContent.includes("文面案")), "skip@850: must scroll to draft");

// Moving selection via Next button hides F1
findAll(openAcc[0], (n) => n.tagName === "BUTTON" && n.textContent === "次へ")[0].dispatch("click");
assert.equal(getRow("F1").hidden, true, "skip@850: F1 must disappear once selection moves via Next");
""",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)


if __name__ == "__main__":
    unittest.main()
