"""Exercise the HTTP and storage paths with no provider access or API key."""

import asyncio
import json
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend import config, council, main, memory, storage


class ConversationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.seen = []

        async def members(_, messages):
            self.seen.append(messages)
            if "FINAL RANKING:" in messages[-1]["content"]:
                return {"alpha": {"content": "I prefer the cheaper bid.\nFINAL RANKING:\n1. Response B\n2. Response A"}}
            return {"alpha": {"content": "Choose the first bid."},
                    "beta": {"content": "Freight is a separate $27 charge."}}

        async def chair(_, messages):
            self.seen.append(messages)
            return {"content": "The second option is pickup."}

        async def title(_):
            return "Comparing bids"

        for obj, name, value in (
            (storage, "DATA_DIR", directory.name), (council, "query_models_parallel", members),
            (council, "query_model", chair), (main, "generate_conversation_title", title),
        ):
            p = patch.object(obj, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)

    def new_chat(self):
        response = self.client.post("/api/conversations", json={})
        self.assertEqual(response.status_code, 200)
        return "/api/conversations/" + response.json()["id"]

    def send(self, chat, question, stream):
        response = self.client.post(chat + "/message" + ("/stream" if stream else ""),
                                    json={"content": question})
        self.assertEqual(response.status_code, 200, response.text)
        if stream:
            events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
            self.assertEqual(events[-1]["type"], "complete")
            return next(e["metadata"] for e in events if "metadata" in e)
        return response.json()["metadata"]

    def test_follow_up_from_disk_reaches_every_stage_on_both_routes(self):
        for first_stream in (False, True):
            with self.subTest(first_stream=first_stream):
                self.seen.clear()
                chat = self.new_chat()
                first = "Compare two bids with a budget of $5000."
                metadata = self.send(chat, first, first_stream)
                self.assertEqual(len(self.seen), 3)
                self.assertTrue(all(len(s) == 1 for s in self.seen))
                saved = self.client.get(chat).json()
                self.assertEqual(saved["messages"][1]["metadata"], metadata)
                self.assertEqual(metadata["label_to_model"]["Response B"], "beta")

                self.seen.clear()
                correction = "Correction: the budget is now $3000."
                with patch.object(council, "shuffle", lambda choices: choices.reverse()):
                    second = self.send(chat, correction, not first_stream)
                self.assertEqual(second["label_to_model"]["Response A"], "beta")
                self.assertIn("Response A:\nFreight", self.seen[1][-1]["content"])
                self.assertNotIn("beta", self.seen[1][-1]["content"])
                self.assertIn("Response A (Model: beta):\nFreight", self.seen[2][-1]["content"])

                self.seen.clear()
                self.send(chat, "Use the new budget. What did beta say about freight?", first_stream)
                self.assertEqual(len(self.seen), 3)
                history = self.seen[0][:-1]
                self.assertEqual([m["content"] for m in history if m["role"] == "user"], [first, correction])
                self.assertEqual([m["role"] for m in history], ["user", "assistant"] * 2)
                self.assertTrue(all(s[:-1] == history for s in self.seen))
                self.assertIn("Round 1 · Response B · beta", history[1]["content"])
                self.assertIn("Freight is a separate $27 charge.", history[1]["content"])
                self.assertIn("I prefer the cheaper bid.", history[1]["content"])
                self.assertIn("The second option is pickup.", history[1]["content"])
                self.assertIn("Round 2 · Response A · beta", history[-1]["content"])
                self.assertEqual(len(self.client.get(chat).json()["messages"]), 6)

                self.seen.clear()
                self.send(self.new_chat(), "What was my budget?", first_stream)
                self.assertTrue(all(len(s) == 1 for s in self.seen))

    def test_long_chat_keeps_an_old_objection_and_a_later_correction(self):
        chat = self.new_chat()
        saved = self.client.get(chat).json()
        saved["messages"] = [
            {"role": "user", "content": "预算是 5000 元。"},
            {"role": "assistant", "stage1": [
                {"model": "alpha", "response": "建议签约。"},
                {"model": "beta", "response": "合同背景。" * 1600 + "反对理由：返运条款 Q72 未覆盖。"}],
             "stage2": [], "stage3": {"response": "选第二份报价。"}}]
        for i in range(32):
            saved["messages"].extend([
                {"role": "user", "content": "预算更正为 3000 元。" if i == 7 else f"请介绍第 {i + 1} 张配图。"},
                {"role": "assistant", "stage3": {"response": "背景资料。" * 1000}}])
        storage.save_conversation(saved)
        question = "第 1 轮 beta 的反对理由是什么？按最新预算继续。"
        with patch.object(config, "HISTORY_CHARS", 5600):
            self.send(chat, question, False)
        history = self.seen[0][:-1]
        self.assertTrue(all(s[:-1] == history for s in self.seen))
        self.assertLessEqual(sum(len(m["content"]) for m in history), 5600)
        self.assertTrue(any("Round 1 · Response B · beta" in m["content"] and "Q72" in m["content"]
                            for m in history))
        self.assertTrue(any("预算更正为 3000" in m["content"] and m["role"] == "user" for m in history))
        self.assertEqual(self.seen[0][-1], {"role": "user", "content": question})
        self.assertEqual(self.client.get(chat).json()["messages"][:-2], saved["messages"])

    def test_interrupted_run_keeps_only_its_question_and_unlocks_the_chat(self):
        chat = self.new_chat()
        chat_id = chat.rsplit("/", 1)[1]

        async def disconnect():
            run = main._local_events(chat_id, "First question", 0, [])
            try:
                self.assertEqual((await anext(run))["type"], "stage1_start")
                other = main._local_events(chat_id, "Concurrent question", 0, [])
                with self.assertRaises(main.HTTPException) as caught:
                    await anext(other)
                self.assertEqual(caught.exception.status_code, 409)
            finally:
                await run.aclose()

        asyncio.run(disconnect())
        self.assertEqual(self.client.get(chat).json()["messages"], [{"role": "user", "content": "First question"}])
        self.send(chat, "Continue", True)
        self.assertTrue(all(s[0]["content"] == "First question" for s in self.seen))

    def test_oversized_question_is_not_silently_cut_or_saved(self):
        chat = self.new_chat()
        for endpoint in ("/message", "/message/stream"):
            response = self.client.post(chat + endpoint, json={"content": "x" * (memory.MAX_ACTIVE_CHARS + 1)})
            self.assertEqual(response.status_code, 413)
        self.assertEqual(self.seen, [])
        self.assertEqual(self.client.get(chat).json()["messages"], [])
