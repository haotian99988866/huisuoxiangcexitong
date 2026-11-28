import hashlib
import re
from difflib import SequenceMatcher

import pymysql

from db import get_conn

PENDING_RETENTION_DAYS = 30
EXAMPLE_RETENTION_DAYS = 180
MAX_EXAMPLES = 500
MIN_SIMILARITY = 0.84

PENDING_SQL = """
CREATE TABLE IF NOT EXISTS bot_ai_pending (
    admin_chat_id BIGINT NOT NULL,
    admin_message_id BIGINT NOT NULL,
    correlation_id CHAR(32) NOT NULL,
    question_text VARCHAR(500) NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (admin_chat_id, admin_message_id),
    INDEX idx_bot_ai_pending_correlation (correlation_id),
    INDEX idx_bot_ai_pending_created (created_at)
)
"""
EXAMPLES_SQL = """
CREATE TABLE IF NOT EXISTS bot_ai_examples (
    id BIGINT NOT NULL AUTO_INCREMENT,
    question_hash CHAR(64) NOT NULL,
    answer_hash CHAR(64) NOT NULL,
    question_text VARCHAR(500) NOT NULL,
    answer_text TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uniq_bot_ai_example (question_hash, answer_hash),
    INDEX idx_bot_ai_example_created (created_at)
)
"""

_EMAIL = re.compile(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b")
_URL = re.compile(r"(?:https?://|www\.|t\.me/)\S+", re.IGNORECASE)
_HANDLE = re.compile(r"(?<![\w])@[A-Za-z0-9_]{3,}")
_PHONE = re.compile(r"(?<!\d)(?:\+?86[\s-]?)?1[3-9](?:[\s-]?\d){9}(?!\d)")
_LONG_NUMBER = re.compile(r"(?<!\d)\+?\d[\d -]{6,}\d(?!\d)")
_PERSONAL_MARKER = re.compile(
    r"我叫|我的名字是|姓名\s*[:：]|身份证|银行卡|手机号|手机号码|"
    r"联系电话|微信号?|QQ号?|住址|家庭住址|定位",
    re.IGNORECASE,
)
_DYNAMIC_FACT = re.compile(
    r"价|价格|价位|价目|收费|费用|多少钱|出勤|上班|值班|当班|工号|"
    r"人员名单|今晚|今天|明天|后天|星期[一二三四五六日天]|"
    r"周[一二三四五六日天]|[¥￥$💲]|美金|美元|\bUSD\b|"
    r"https?://|www\.|t\.me/|\d{3,}",
    re.IGNORECASE,
)


class LearningStoreError(RuntimeError):
    pass


def _database_call(operation):
    try:
        return operation()
    except pymysql.MySQLError as exc:
        raise LearningStoreError("本机问答记忆数据库操作失败") from exc


def ensure_tables():
    def create():
        conn = get_conn()
        try:
            with conn.cursor() as cursor:
                cursor.execute(PENDING_SQL)
                cursor.execute(EXAMPLES_SQL)
                cursor.execute(
                    "DELETE FROM bot_ai_pending WHERE created_at < "
                    "DATE_SUB(NOW(), INTERVAL %s DAY)",
                    (PENDING_RETENTION_DAYS,),
                )
                cursor.execute(
                    "DELETE FROM bot_ai_examples WHERE created_at < "
                    "DATE_SUB(NOW(), INTERVAL %s DAY)",
                    (EXAMPLE_RETENTION_DAYS,),
                )
            conn.commit()
        finally:
            conn.close()
    _database_call(create)


def _clean_text(text, max_length):
    if not isinstance(text, str):
        return None
    text = " ".join(text.split())
    if not text or len(text) > max_length or _PERSONAL_MARKER.search(text):
        return None
    text = _EMAIL.sub("[邮箱]", text)
    text = _URL.sub("[链接]", text)
    text = _HANDLE.sub("[账号]", text)
    text = _PHONE.sub("[电话]", text)
    text = _LONG_NUMBER.sub("[号码]", text)
    return text[:max_length]


def _prepare_example(question, answer):
    if not isinstance(question, str) or not isinstance(answer, str):
        return None
    if (
        _DYNAMIC_FACT.search(question)
        or _DYNAMIC_FACT.search(answer)
        or _EMAIL.search(answer)
        or _HANDLE.search(answer)
        or _PHONE.search(answer)
    ):
        return None
    question = _clean_text(question, 500)
    answer = _clean_text(answer, 1000)
    if not question or not answer or len(answer) < 4:
        return None
    return question, answer


def remember_question(admin_chat_id, admin_message_id, correlation_id, question):
    if not isinstance(question, str) or _DYNAMIC_FACT.search(question):
        return False
    question = _clean_text(question, 500)
    if not question:
        return False

    def save():
        conn = get_conn()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "DELETE FROM bot_ai_pending WHERE created_at < "
                    "DATE_SUB(NOW(), INTERVAL %s DAY)",
                    (PENDING_RETENTION_DAYS,),
                )
                cursor.execute(
                    """
                    INSERT IGNORE INTO bot_ai_pending
                        (admin_chat_id, admin_message_id, correlation_id, question_text)
                    VALUES (%s, %s, %s, %s)
                    """,
                    (admin_chat_id, admin_message_id, correlation_id, question),
                )
                inserted = cursor.rowcount > 0
            conn.commit()
            return inserted
        finally:
            conn.close()
    return _database_call(save)


def learn_from_reply(admin_chat_id, admin_message_id, answer):
    if not isinstance(answer, str) or not answer.strip():
        return "skipped"

    def save():
        conn = get_conn()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT correlation_id, question_text
                    FROM bot_ai_pending
                    WHERE admin_chat_id = %s AND admin_message_id = %s
                    """,
                    (admin_chat_id, admin_message_id),
                )
                pending = cursor.fetchone()
                if not pending:
                    return "missing"

                example = _prepare_example(pending["question_text"], answer)
                status = "skipped"
                if example:
                    question, answer_text = example
                    question_hash = hashlib.sha256(
                        question.casefold().encode("utf-8")
                    ).hexdigest()
                    answer_hash = hashlib.sha256(
                        answer_text.casefold().encode("utf-8")
                    ).hexdigest()
                    cursor.execute(
                        """
                        INSERT IGNORE INTO bot_ai_examples
                            (question_hash, answer_hash, question_text, answer_text)
                        VALUES (%s, %s, %s, %s)
                        """,
                        (question_hash, answer_hash, question, answer_text),
                    )
                    status = "learned" if cursor.rowcount else "duplicate"
                    cursor.execute(
                        """
                        SELECT id FROM bot_ai_examples
                        ORDER BY id DESC LIMIT 1 OFFSET %s
                        """,
                        (MAX_EXAMPLES,),
                    )
                    oldest = cursor.fetchone()
                    if oldest:
                        cursor.execute(
                            "DELETE FROM bot_ai_examples WHERE id <= %s",
                            (oldest["id"],),
                        )

                cursor.execute(
                    "DELETE FROM bot_ai_pending WHERE correlation_id = %s",
                    (pending["correlation_id"],),
                )
            conn.commit()
            return status
        finally:
            conn.close()
    return _database_call(save)


def _match_text(text):
    return re.sub(r"[\W_]+", "", text.casefold(), flags=re.UNICODE)


def _similarity(left, right):
    left = _match_text(left)
    right = _match_text(right)
    if left == right:
        return 1.0
    if min(len(left), len(right)) < 6:
        return 0.0
    sequence_score = SequenceMatcher(None, left, right).ratio()
    left_pairs = {left[index:index + 2] for index in range(len(left) - 1)}
    right_pairs = {right[index:index + 2] for index in range(len(right) - 1)}
    overlap = len(left_pairs & right_pairs) / len(left_pairs | right_pairs)
    return max(sequence_score, overlap)


def _best_answer(question, examples):
    best_answer = None
    best_score = 0.0
    for example in examples:
        score = _similarity(question, example["question_text"])
        if score > best_score:
            best_score = score
            best_answer = example["answer_text"]
    return best_answer if best_score >= MIN_SIMILARITY else None


def find_similar_answer(question):
    if not isinstance(question, str) or _DYNAMIC_FACT.search(question):
        return None
    question = _clean_text(question, 500)
    if not question:
        return None

    def load():
        conn = get_conn()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT question_text, answer_text
                    FROM bot_ai_examples
                    WHERE created_at >= DATE_SUB(NOW(), INTERVAL %s DAY)
                    ORDER BY created_at DESC
                    LIMIT %s
                    """,
                    (EXAMPLE_RETENTION_DAYS, MAX_EXAMPLES),
                )
                return cursor.fetchall()
        finally:
            conn.close()

    examples = _database_call(load)
    return _best_answer(question, examples)
