import hashlib
import unittest
import uuid
from unittest.mock import patch

import customer_learning as learning


class CustomerLearningTests(unittest.TestCase):
    def test_examples_redact_accounts_and_reject_personal_details(self):
        question, answer = learning._prepare_example(
            "怎么联系 @helpdesk？",
            "请通过客服页面咨询。",
        )
        self.assertIn("[账号]", question)
        self.assertNotIn("@helpdesk", question)
        self.assertEqual(answer, "请通过客服页面咨询。")
        self.assertIsNone(learning._prepare_example(
            "我叫张三，想问一下",
            "您好，张三。",
        ))

    def test_dynamic_prices_and_attendance_are_not_learned_as_answers(self):
        self.assertIsNone(learning._prepare_example("大浪多少钱", "170💲"))
        self.assertIsNone(learning._prepare_example("谁在上班", "今天工号501在岗"))

    def test_similar_approved_example_is_retrieved_but_unrelated_question_is_not(self):
        examples = [{
            "question_text": "可以开通发票吗",
            "answer_text": "目前暂不支持开发票。",
        }]
        with patch.object(learning, "_database_call", return_value=examples):
            self.assertEqual(
                learning.find_similar_answer("可以开具发票吗"),
                "目前暂不支持开发票。",
            )
            self.assertIsNone(learning.find_similar_answer("明天去哪吃饭"))

    def test_dynamic_question_never_reads_or_reuses_learned_answer(self):
        with patch.object(learning, "_database_call") as database_call:
            self.assertIsNone(learning.find_similar_answer("大浪多少钱"))
        database_call.assert_not_called()

    def test_confirmed_admin_reply_is_stored_and_retrievable_locally(self):
        learning.ensure_tables()
        correlation_id = uuid.uuid4().hex
        admin_chat_id = -int(uuid.uuid4().hex[:8], 16)
        admin_message_id = int(uuid.uuid4().hex[8:16], 16)
        question = "怎样申请内部学习权限"
        answer = "可以提交申请，由负责人审核。"
        question_hash = hashlib.sha256(question.casefold().encode("utf-8")).hexdigest()
        answer_hash = hashlib.sha256(answer.casefold().encode("utf-8")).hexdigest()
        try:
            self.assertTrue(learning.remember_question(
                admin_chat_id, admin_message_id, correlation_id, question
            ))
            self.assertEqual(
                learning.learn_from_reply(admin_chat_id, admin_message_id, answer),
                "learned",
            )
            self.assertEqual(learning.find_similar_answer(question), answer)
        finally:
            conn = learning.get_conn()
            try:
                with conn.cursor() as cursor:
                    cursor.execute(
                        "DELETE FROM bot_ai_pending WHERE correlation_id = %s",
                        (correlation_id,),
                    )
                    cursor.execute(
                        "DELETE FROM bot_ai_examples "
                        "WHERE question_hash = %s AND answer_hash = %s",
                        (question_hash, answer_hash),
                    )
                conn.commit()
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
