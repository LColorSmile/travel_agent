"""Chat integration uses mocked model output, no paid external calls."""
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from main import ChatRequest, chat, _grounded_reply
from planning_core import verify_place, Expense


class ChatIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_destination_is_template_only(self):
        with tempfile.TemporaryDirectory() as tmp, patch("main.SESSIONS_FILE", os.path.join(tmp, "sessions.json")):
            async def pretend_model(*args, **kwargs):
                return SimpleNamespace(final_output="推荐虚构乐园和一条假路线", new_items=[], raw_responses=[1])
            with patch("main.Runner.run", side_effect=pretend_model):
                result = await chat(ChatRequest(message="请规划旅游行程"))
            self.assertIn("请提供目的地", result["reply"])
            self.assertNotIn("虚构乐园", result["reply"])
            self.assertEqual(result["metrics"]["model_calls"], 1)
        template=_grounded_reply("默认去虚构城市",[],[],[],"请规划三天行程，预算500元")
        self.assertIn("预算500元",template)
        self.assertNotIn("虚构城市",template)

    async def test_same_verified_data_under_different_model_text(self):
        place = verify_place(dict(id="id-1", name="公园", cityname="泉州市",
                                  location="118,24", type="景点"), "泉州", "景点")
        first = _grounded_reply("去虚构乐园", [place], [], [], "泉州景点推荐")
        second = _grounded_reply("去另一家虚构餐厅", [place], [], [], "泉州景点推荐")
        self.assertEqual(first, second)

    async def test_budget_from_text_cannot_claim_unknown_price_is_free(self):
        with tempfile.TemporaryDirectory() as tmp, patch("main.SESSIONS_FILE", os.path.join(tmp, "sessions.json")):
            async def pretend_model(*args, **kwargs):
                return SimpleNamespace(final_output="泉州值得游玩", new_items=[], raw_responses=[1])
            with patch("main.Runner.run", side_effect=pretend_model):
                result = await chat(ChatRequest(message="泉州旅游，总预算500元"))
            self.assertEqual(result["budget"]["status"], "费用待确认")
            self.assertEqual(result["budget"]["known_total"], 0)
            self.assertIn("价格未知", result["reply"])


if __name__ == "__main__":
    unittest.main()

