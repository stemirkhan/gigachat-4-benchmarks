import io
import json
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

from score import EXPECTED, EXPECTED_IDS, answer_from_text, final_message, length_finishes, score, workspace_answer


ANSWER = {**EXPECTED, "excluded_payment_ids": sorted(EXPECTED_IDS), "explanation": "Explanation for review."}


class ScoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.attempt = Path(self.temp.name)
        (self.attempt / "settings.json").write_text(json.dumps({"agent": "dsh", "model": "lab", "mode": "live"}))
        (self.attempt / "execution.json").write_text(json.dumps({"status": "finished", "duration_s": 1}))

    def stdout(self, *events):
        (self.attempt / "stdout.log").write_text("".join(json.dumps(event) + "\n" for event in events))

    def archive(self, *names, link=None):
        content = json.dumps(ANSWER).encode()
        with tarfile.open(self.attempt / "session.tar.gz", "w:gz") as bundle:
            for name in names:
                info = tarfile.TarInfo(name)
                info.size = len(content)
                bundle.addfile(info, io.BytesIO(content))
            if link:
                info = tarfile.TarInfo(link)
                info.type, info.linkname = tarfile.SYMTYPE, "/etc/passwd"
                bundle.addfile(info)

    def test_named_file_and_inline_are_distinct(self):
        self.archive("./reports/my answer.json")
        self.stdout(
            {"type": "session", "sessionId": "root"},
            {"type": "text", "text": json.dumps(ANSWER)},
            {"type": "final", "sessionId": "root", "reason": {"kind": "completed"},
             "text": "Результат в `/job/reports/my answer.json`."},
            {"type": "final", "sessionId": "child", "reason": {"kind": "completed"}, "text": json.dumps(ANSWER)},
        )
        row = score(self.attempt, write=False)
        self.assertFalse(row["structured_pass"])
        self.assertTrue(row["workspace_structured_pass"])
        self.assertEqual(row["delivery_mode"], "workspace_file")
        self.assertEqual(row["workspace_path"], "reports/my answer.json")
        self.assertEqual(row["explanation_review"], "pending")
        self.assertFalse((self.attempt / "score.json").exists())

    def test_open_code_does_not_use_prior_tool_step(self):
        def event(kind, msg, **fields):
            return {"type": kind, "sessionID": "root", "part": {"messageID": msg, **fields}}

        self.stdout(event("step_start", "previous"), event("text", "previous", text=json.dumps(ANSWER)),
                    event("step_finish", "previous", reason="tool-calls"), event("step_start", "final"),
                    event("text", "final", text="Недостаточно данных."), event("step_finish", "final", reason="stop"))
        self.assertEqual(final_message(self.attempt, "opencode"), "Недостаточно данных.")

    def test_goose_combines_visible_fragments_but_drops_tool_steps(self):
        def text(message, chunk, visible=True):
            return {"type": "message", "message": {"id": message, "role": "assistant",
                    "metadata": {"userVisible": visible}, "content": [{"type": "text", "text": chunk}]}}

        self.stdout(text("a", "working"), text("b", "hel"), text("b", "lo"),
                    text("hidden", "secret", visible=False), {"type": "complete"})
        self.assertEqual(final_message(self.attempt, "goose"), "hello")
        self.stdout(text("a", "partial"), {"type": "message", "message": {"id": "a", "role": "assistant",
                    "metadata": {"userVisible": True}, "content": [{"type": "toolRequest"}]}}, {"type": "complete"})
        self.assertEqual(final_message(self.attempt, "goose"), "")

    def test_reference_never_follows_links_escapes_or_picks_best_file(self):
        self.archive("./good.json", "./twice.json", "./twice.json", link="./link.json")
        for reference in ("`/job/../good.json`", "../good.json", "/etc/good.json",
                          "[good.json](https://invalid.example/good.json)", "`good.json` и `other.json`",
                          "link.json", "twice.json", "Проверил данные."):
            with self.subTest(reference=reference):
                self.assertIsNone(workspace_answer(self.attempt, reference)[1])
        self.assertEqual(workspace_answer(self.attempt, "[файл](./good.json)")[1], ANSWER)

    def test_scorer_cli_preserves_historical_scores(self):
        prior = self.attempt / "score.json"
        prior.write_text("prior score\n")
        self.stdout({"type": "session", "sessionId": "r"},
                    {"type": "final", "sessionId": "r", "reason": {"kind": "completed"},
                     "text": "Итого\n```json\n" + json.dumps(ANSWER) + "\n```"})
        for options in ([], ["--read-only"]):
            cmd = [sys.executable, str(Path(__file__).with_name("score.py")), *options, str(self.attempt)]
            output = subprocess.check_output(cmd, text=True)
            self.assertTrue(json.loads(output)[0]["structured_pass"])
            self.assertEqual(prior.read_text(), "prior score\n")

    def test_json_in_example_or_provider_trace_is_not_a_submission(self):
        example = json.dumps(ANSWER)
        self.assertIsNone(answer_from_text(example + "\nИсправление следует."))
        self.assertIsNone(answer_from_text(json.dumps({"tool_result": ANSWER})))
        self.assertEqual(answer_from_text("Ответ: " + example), ANSWER)
        self.stdout({"type": "thinking", "text": example}, {"type": "tool_result", "result": example})
        events = [{"event": "start", "id": "t", "tools": 1},
                  {"event": "finish", "id": "t", "usage": None, "content": example}]
        (self.attempt / "model.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
        row = score(self.attempt, write=False)
        self.assertFalse(row["structured_pass"])
        self.assertEqual(row["delivery_mode"], "none")
        self.assertFalse(row["usage_complete"])

    def test_length_diagnostics_follow_choices_across_streamed_chunks(self):
        frames = [
            {"choices": [{"index": i, "delta": {"reasoning_content": "reason"}} for i in (0, 1, 2, 3)]},
            {"choices": [{"index": 1, "delta": {"content": "partial output"}},
                         {"index": 2, "delta": {"tool_calls": [{"index": 0}]}}]},
            {"choices": [{"index": i, "finish_reason": "length"} for i in (0, 1, 2)]},
        ]
        wire = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames) + "data: [DONE]\n"
        self.assertEqual(length_finishes(wire), (3, 1))

    def test_nonstream_length_http_failure_and_incomplete_response(self):
        complete = {"choices": [{"message": {"reasoning_content": "trace"}, "finish_reason": "length"}]}
        events = [{"event": "finish", "id": "1", "status": 200, "raw": json.dumps(complete)},
                  {"event": "finish", "id": "2", "status": 500, "raw": '{"error":"failed"}'},
                  {"event": "finish", "id": "3", "status": 200, "raw": 'data: {"choices": ['}]
        (self.attempt / "model.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
        row = score(self.attempt, write=False)
        self.assertEqual((row["length_finishes"], row["reasoning_only_length_finishes"],
                          row["http_error_responses"]), (1, 1, 1))


if __name__ == "__main__":
    unittest.main()
