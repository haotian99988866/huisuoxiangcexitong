import json
import types
import unittest
from unittest.mock import Mock, patch

import customer_assistant as assistant


class AssistantTests(unittest.TestCase):
    def setUp(self):
        assistant._context.clear()
        self.message = types.SimpleNamespace(
            text="大浪谁在上班",
            chat=types.SimpleNamespace(id=123),
            from_user=types.SimpleNamespace(id=456),
        )
        self.venues = [
            {
                "id": 4,
                "name": "凯迪/大浪淘沙会所",
                "technician_list": ["501", "502"],
                "price_catalog": [{"name": "五牌", "price": 99}],
                "service_items": [],
            }
        ]

    def test_feature_is_disabled_unless_explicitly_enabled(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertFalse(assistant.is_enabled())
        with patch.dict("os.environ", {"CUSTOMER_AI_ENABLED": "true"}):
            self.assertTrue(assistant.is_enabled())

    def test_greeting_offers_delivery_or_venue_without_calling_model_or_api(self):
        bot = Mock()
        self.message.text = "在吗？"
        with patch.object(assistant, "_load_venues") as load_venues:
            self.assertTrue(assistant.handle_message(bot, self.message))
        load_venues.assert_not_called()
        self.assertEqual(
            bot.send_message.call_args.args[1],
            "在的，请问你需要外送还是会所？",
        )

    def test_delivery_selection_lists_current_api_price_tiers(self):
        bot = Mock()
        self.message.text = "外送有什么价位"
        delivery_venues = [
            {
                "id": venue_id,
                "name": f"西港{price}💲外送",
                "categoryLabel": f"{price}💲",
                "technician_list": [],
                "service_items": [],
                "delivery_posts": [],
            }
            for venue_id, price in ((7, 170), (8, 180), (9, 160))
        ]
        with patch.object(assistant, "_load_venues", return_value=delivery_venues):
            self.assertTrue(assistant.handle_message(bot, self.message))
        answer = bot.send_message.call_args.args[1]
        self.assertIn("90 分钟", answer)
        self.assertIn("170💲、180💲、160💲", answer)
        self.assertIn("你需要哪一个价位", answer)

    def test_rejects_non_loopback_ollama_endpoint(self):
        with patch.dict("os.environ", {"CUSTOMER_AI_OLLAMA_URL": "http://example.com:11434"}):
            with self.assertRaises(assistant.AssistantUnavailable):
                assistant._local_ollama_url()

    def test_classifier_rejects_invalid_json(self):
        response = Mock()
        response.json.return_value = {"response": "not json"}
        with patch.object(assistant, "_post_local", return_value=response):
            with self.assertRaises(assistant.AssistantUnavailable):
                assistant._classify("大浪出勤", [], None)

    def test_classification_rejects_invalid_venue_ids(self):
        for venue_id in (True, 999):
            response = Mock()
            response.json.return_value = {
                "response": json.dumps({"intent": "attendance", "venue_id": venue_id})
            }
            with self.subTest(venue_id=venue_id), \
                    patch.object(assistant, "_post_local", return_value=response):
                with self.assertRaises(assistant.AssistantUnavailable):
                    assistant._classify("出勤", [{"id": 4}], None)

    def test_attendance_answer_uses_current_api_roster(self):
        bot = Mock()
        with patch.object(assistant, "_load_venues", return_value=self.venues):
            self.assertTrue(assistant.handle_message(bot, self.message))
        sent = bot.send_message.call_args.args[1]
        self.assertIn("501、502", sent)
        self.assertNotIn("505", sent)

    def test_ambiguous_mingxi_is_clarified_instead_of_guessing(self):
        bot = Mock()
        self.message.text = "名玺多少钱"
        with patch.object(assistant, "_load_venues", return_value=self.venues), \
                patch.object(assistant, "_classify", return_value={
                    "intent": "price", "venue_id": 2,
                }):
            self.assertTrue(assistant.handle_message(bot, self.message))
        self.assertIn("名玺按摩、名玺会所、名玺KTV", bot.send_message.call_args.args[1])

    def test_followup_venue_resolves_previous_price_question(self):
        bot = Mock()
        self.message.text = "大浪多少钱"
        assistant._save_context(self.message.from_user.id, "price", None)
        with patch.object(assistant, "_load_venues", return_value=self.venues):
            self.assertTrue(assistant.handle_message(bot, self.message))
        self.assertIn("99💲", bot.send_message.call_args.args[1])

    def test_price_output_is_read_from_api_not_model(self):
        bot = Mock()
        self.message.text = "大浪五牌多少钱"
        with patch.object(assistant, "_load_venues", return_value=self.venues):
            self.assertTrue(assistant.handle_message(bot, self.message))
        self.assertIn("99💲", bot.send_message.call_args.args[1])
        self.assertNotIn("500💲", bot.send_message.call_args.args[1])

    def test_mingxi_duration_price_uses_the_matching_api_variant(self):
        bot = Mock()
        self.message.text = "名玺会所1号牌45分钟多少钱"
        venue = {
            "id": 2,
            "name": "名玺水汇会所",
            "price_catalog": [{"board": "1号牌", "member": 269, "half": 139}],
            "service_items": [],
            "technician_list": [],
        }
        with patch.object(assistant, "_load_venues", return_value=[venue]):
            self.assertTrue(assistant.handle_message(bot, self.message))
        answer = bot.send_message.call_args.args[1]
        self.assertIn("139💲", answer)
        self.assertNotIn("269💲", answer)

    def test_model_cannot_select_an_unmentioned_price_category(self):
        bot = Mock()
        self.message.text = "大浪多少钱"
        with patch.object(assistant, "_load_venues", return_value=self.venues), \
                patch.object(assistant, "_classify", return_value={
                    "intent": "price", "venue_id": 4,
                }):
            self.assertTrue(assistant.handle_message(bot, self.message))
        self.assertIn("当前可核实价目", bot.send_message.call_args.args[1])

    def test_approved_local_example_answers_a_similar_stable_question(self):
        bot = Mock()
        self.message.text = "可以开发票吗"
        with patch.object(
            assistant.customer_learning,
            "find_similar_answer",
            return_value="目前暂不支持开发票。",
        ), patch.object(assistant, "_load_venues") as load_venues:
            self.assertTrue(assistant.handle_message(bot, self.message))
        load_venues.assert_not_called()
        self.assertEqual(
            bot.send_message.call_args.args[1],
            "目前暂不支持开发票。",
        )

    def test_missing_price_data_falls_back_to_relay(self):
        bot = Mock()
        self.message.text = "大浪多少钱"
        venue = {**self.venues[0], "price_catalog": []}
        with patch.object(assistant, "_load_venues", return_value=[venue]):
            self.assertFalse(assistant.handle_message(bot, self.message))
        bot.send_message.assert_not_called()

    def test_empty_attendance_data_is_not_claimed_as_no_staff(self):
        bot = Mock()
        self.message.text = "大浪谁在上班"
        venue = {**self.venues[0], "technician_list": []}
        with patch.object(assistant, "_load_venues", return_value=[venue]):
            self.assertTrue(assistant.handle_message(bot, self.message))
        self.assertIn("没有可核实的当班名单", bot.send_message.call_args.args[1])

    def test_api_failure_is_explicit_for_main_handler_fallback(self):
        with patch.object(assistant, "_load_venues",
                          side_effect=assistant.AssistantUnavailable("offline")):
            with self.assertRaises(assistant.AssistantUnavailable):
                assistant.handle_message(Mock(), self.message)

    def test_unrelated_text_is_not_answered_by_assistant(self):
        bot = Mock()
        self.message.text = "我有其他事情想咨询"
        with patch.object(assistant, "_load_venues", return_value=self.venues), \
                patch.object(assistant.customer_learning, "find_similar_answer",
                             return_value=None), \
                patch.object(assistant, "_classify", return_value={
                    "intent": "other", "venue_id": None,
                }):
            self.assertFalse(assistant.handle_message(bot, self.message))
        bot.send_message.assert_not_called()


if __name__ == "__main__":
    unittest.main()
