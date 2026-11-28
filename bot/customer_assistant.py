import json
import logging
import os
import re
import threading
import time
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse

import requests
from telebot import types

import customer_learning
from welcome import DELIVERY_URL, VENUE_URL

VENUES_API_URL = "http://127.0.0.1:8000/webhook"
DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
DEFAULT_MODEL = "qwen3:4b"
MAX_MESSAGE_LENGTH = 500
CONTEXT_TTL_SECONDS = 600
_context = {}
_context_lock = threading.Lock()
logger = logging.getLogger(__name__)


class AssistantUnavailable(RuntimeError):
    pass


def is_enabled():
    return os.getenv("CUSTOMER_AI_ENABLED", "").strip().casefold() in {
        "1", "true", "yes", "on",
    }


def _local_ollama_url():
    base_url = os.getenv("CUSTOMER_AI_OLLAMA_URL", DEFAULT_OLLAMA_URL).strip().rstrip("/")
    try:
        parsed = urlparse(base_url)
        port = parsed.port
    except ValueError as exc:
        raise AssistantUnavailable("Ollama 必须绑定本机 11434 端口") from exc
    if (
        parsed.scheme != "http"
        or parsed.hostname not in {"127.0.0.1", "::1"}
        or port not in {None, 11434, 11435}
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise AssistantUnavailable("Ollama 必须绑定本机 11434 端口")
    return base_url


def _post_local(url, **kwargs):
    with requests.Session() as session:
        session.trust_env = False
        return session.post(url, **kwargs)


def _load_venues():
    try:
        response = _post_local(
            VENUES_API_URL,
            json={"action": "get_venues"},
            timeout=(2, 8),
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise AssistantUnavailable("无法读取本机出勤与价目数据") from exc
    venues = payload.get("venues") if isinstance(payload, dict) else None
    if not isinstance(venues, list):
        raise AssistantUnavailable("本机出勤与价目数据格式无效")
    result = [venue for venue in venues if isinstance(venue, dict)]
    for venue in result:
        for field in ("service_items", "technician_list"):
            if not isinstance(venue.get(field), list):
                raise AssistantUnavailable("本机出勤与价目数据格式无效")
        for field in ("price_catalog", "delivery_posts"):
            if field in venue and not isinstance(venue[field], list):
                raise AssistantUnavailable("本机出勤与价目数据格式无效")
    return result


def _venue_options(venues):
    result = []
    for venue in venues:
        venue_id = venue.get("id")
        name = venue.get("name")
        if not isinstance(venue_id, int) or isinstance(venue_id, bool) or not isinstance(name, str):
            continue
        labels = []
        for item in venue.get("service_items", []):
            if isinstance(item, dict):
                label = item.get("name") or item.get("category_name") or item.get("duration")
                if isinstance(label, str) and label.strip():
                    labels.append(label.strip()[:80])
        for item in venue.get("price_catalog", []):
            if isinstance(item, dict):
                label = item.get("board") or item.get("name")
                if isinstance(label, str) and label.strip():
                    labels.append(label.strip()[:80])
        result.append({
            "id": venue_id,
            "name": name[:100],
            "price_options": list(dict.fromkeys(labels))[:40],
        })
    return result


def _get_context(user_id):
    now = time.monotonic()
    with _context_lock:
        previous = _context.get(user_id)
        if previous and now - previous["updated_at"] <= CONTEXT_TTL_SECONDS:
            return {"intent": previous["intent"], "venue_id": previous["venue_id"]}
        _context.pop(user_id, None)
    return None


def _save_context(user_id, intent, venue_id):
    now = time.monotonic()
    with _context_lock:
        for stale_id, record in tuple(_context.items()):
            if now - record["updated_at"] > CONTEXT_TTL_SECONDS:
                _context.pop(stale_id, None)
        if user_id not in _context and len(_context) >= 2048:
            _context.pop(next(iter(_context)))
        _context[user_id] = {
            "intent": intent,
            "venue_id": venue_id,
            "updated_at": now,
        }


def _classify(text, venue_options, previous):
    system_context = {
        "allowed_venues": venue_options,
        "previous": previous,
        "message": text,
    }
    prompt = (
        "你是西港会所/外送机器人的本地意图识别器。只输出符合 JSON 格式的对象，"
        '字段固定为 intent、venue_id。intent 只能是 "attendance"、"price"、'
        '"navigation"、"other"；venue_id 必须是 allowed_venues 中的整数或 null。'
        "不得回答用户、不得生成价格、人员、链接或其他文本。"
        "仅依据当前消息和 previous 处理短句追问。"
        "可用信息如下：\n"
        + json.dumps(system_context, ensure_ascii=False, separators=(",", ":"))
    )
    base_url = _local_ollama_url()
    model = os.getenv("CUSTOMER_AI_MODEL", DEFAULT_MODEL).strip()
    if not model or len(model) > 80 or "cloud" in model.casefold():
        raise AssistantUnavailable("本地模型名称无效")
    try:
        response = _post_local(
            base_url + "/api/generate",
            json={
                "model": model,
                "prompt": prompt,
                "format": "json",
                "stream": False,
                "keep_alive": "5m",
                "options": {
                    "temperature": 0,
                    "num_ctx": 2048,
                    "num_predict": 120,
                },
            },
            timeout=(3, 25),
        )
        response.raise_for_status()
        body = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise AssistantUnavailable("本地意图识别服务不可用") from exc
    raw = body.get("response") if isinstance(body, dict) else None
    if not isinstance(raw, str) or len(raw) > 1000:
        raise AssistantUnavailable("本地意图识别返回格式无效")
    try:
        result = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise AssistantUnavailable("本地意图识别未返回有效 JSON") from exc
    if not isinstance(result, dict):
        raise AssistantUnavailable("本地意图识别返回格式无效")
    intent = result.get("intent")
    venue_id = result.get("venue_id")
    if not isinstance(intent, str) or intent not in {
        "attendance", "price", "navigation", "other",
    }:
        raise AssistantUnavailable("本地意图识别返回了未知意图")
    allowed_venue_ids = {venue["id"] for venue in venue_options}
    if venue_id is not None and (
        not isinstance(venue_id, int)
        or isinstance(venue_id, bool)
        or venue_id not in allowed_venue_ids
    ):
        raise AssistantUnavailable("本地意图识别返回了无效会所编号")
    return {"intent": intent, "venue_id": venue_id}


def _explicit_venue(text):
    normalized = text.casefold().replace(" ", "")
    if "名玺" in normalized or "水汇" in normalized:
        if "按摩" in normalized:
            return 1, False
        if "ktv" in normalized:
            return 3, False
        if any(word in normalized for word in ("会所", "选妃", "选小姐")):
            return 2, False
        return None, True
    if "大浪" in normalized or "凯迪" in normalized:
        return 4, False
    if "五象" in normalized or "大西洋" in normalized:
        return 5, False
    if "帝豪" in normalized:
        return 6, False
    if any(word in normalized for word in ("外送", "外卖", "送小姐")):
        for venue_id, price in ((7, "170"), (8, "180"), (9, "160")):
            if price in normalized:
                return venue_id, False
        return None, True
    if "会所" in normalized or "按摩" in normalized or "ktv" in normalized:
        return None, True
    return None, False


def _rule_intent(text):
    normalized = text.casefold()
    attendance = re.search(
        r"出勤|上班|值班|当班|在岗|谁在|谁有|人员名单|工号",
        normalized,
    )
    price = re.search(
        r"价钱|价位|价格|价目|报价|收费|怎么收|多少钱|什么价|费用|会员价|半场|"
        r"45分钟|90分钟",
        normalized,
    )
    navigation = re.search(
        r"入口|链接|在哪看|怎么查看|怎么进|去哪看|打开小程序",
        normalized,
    )
    matches = [
        intent for intent, found in (
            ("attendance", attendance),
            ("price", price),
            ("navigation", navigation),
        )
        if found
    ]
    return matches[0] if len(matches) == 1 else None


def _is_greeting(text):
    normalized = re.sub(r"[\s，。！？,.!?、]+", "", text.casefold())
    return normalized == "在吗"


def _is_delivery_price_overview(text, intent):
    normalized = re.sub(r"[\s，。！？,.!?、]+", "", text.casefold())
    if not any(term in normalized for term in ("外送", "外卖")):
        return False
    if intent in {"attendance", "navigation"}:
        return False
    if normalized in {
        "外送", "外卖", "西港外送", "我要外送", "我想要外送", "我想外送",
        "我需要外送",
    }:
        return True
    return intent == "price"


def _keyboard(*buttons):
    markup = types.InlineKeyboardMarkup()
    markup.row(*[
        types.InlineKeyboardButton(label, url=url)
        for label, url in buttons
    ])
    return markup


def _money(value):
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not amount.is_finite() or amount <= 0:
        return None
    return f"{format(amount.normalize(), 'f')}💲"


def _matches_option(text, options):
    normalized_text = re.sub(r"\s+", "", text).casefold()
    matches = []
    for option in options:
        aliases = (option.get("label", ""), *option.get("aliases", ()))
        if any(
            re.sub(r"\s+", "", alias).casefold() in normalized_text
            for alias in aliases
            if isinstance(alias, str) and alias
        ):
            matches.append(option)
    return matches[0] if len(matches) == 1 else None


def _price_options(venue):
    options = []
    for item in venue.get("service_items", []):
        if not isinstance(item, dict):
            continue
        label = item.get("name") or item.get("category_name") or item.get("duration")
        price = _money(item.get("price"))
        if isinstance(label, str) and price:
            options.append({
                "label": label.strip(),
                "aliases": tuple(
                    value.strip()
                    for value in (item.get("category_name"), item.get("duration"))
                    if isinstance(value, str) and value.strip()
                ),
                "price": price,
            })
    for item in venue.get("price_catalog", []):
        if not isinstance(item, dict):
            continue
        label = item.get("board") or item.get("name")
        if not isinstance(label, str) or not label.strip():
            continue
        prices = {}
        for field, title in (("member", "会员价"), ("half", "半场价"), ("price", "价格")):
            price = _money(item.get(field))
            if price:
                prices[title] = f"{title}{price}"
        if prices:
            options.append({
                "label": label.strip(),
                "aliases": (),
                "price": "，".join(prices.values()),
                "variants": prices,
            })
    if venue.get("id") in {7, 8, 9}:
        label = venue.get("categoryLabel")
        if isinstance(label, str) and re.fullmatch(r"\d+(?:\.\d{1,2})?💲", label):
            options.append({"label": venue.get("name", "外送"), "aliases": (), "price": label})
    return options


def _render_price(bot, message, venue):
    options = _price_options(venue)
    if not options:
        return False
    chosen = _matches_option(message.text, options)
    if chosen:
        price = chosen["price"]
        variants = chosen.get("variants", {})
        if "半场" in message.text or "45分钟" in message.text:
            price = variants.get("半场价", price)
        elif "会员" in message.text or "90分钟" in message.text:
            price = variants.get("会员价", price)
        lines = [f"{venue['name']} · {chosen['label']}：{price}"]
    else:
        lines = [f"{venue['name']} 当前可核实价目："]
        lines.extend(f"· {option['label']}：{option['price']}" for option in options)
        if len(options) > 1:
            lines.append("如需查询具体项目，请告诉我项目名或牌号。")
    url = DELIVERY_URL if venue["id"] in {7, 8, 9} else VENUE_URL
    bot.send_message(
        message.chat.id,
        "\n".join(lines),
        reply_markup=_keyboard(("查看会所 / 外送入口", url)),
    )
    return True


def _render_delivery_price_overview(bot, message, venues):
    prices = []
    for venue in venues:
        if venue.get("id") not in {7, 8, 9}:
            continue
        prices.extend(
            option["price"]
            for option in _price_options(venue)
            if option.get("price") and option["price"] not in prices
        )
    if not prices:
        return False
    bot.send_message(
        message.chat.id,
        "西港外送目前 90 分钟价位：\n"
        + "、".join(prices)
        + "\n你需要哪一个价位？",
        reply_markup=_keyboard(("查看西港外送", DELIVERY_URL)),
    )
    return True


def _render_attendance(bot, message, venue):
    venue_id = venue["id"]
    if venue_id in {7, 8, 9}:
        count = len(venue.get("delivery_posts", []))
        text = (
            f"{venue['name']}目前有 {count} 条晚班出勤内容。"
            "外送照片和具体信息请打开小程序查看。"
        )
        url = DELIVERY_URL
    else:
        codes = venue.get("technician_list")
        if not isinstance(codes, list):
            return False
        safe_codes = [str(code).strip() for code in codes if isinstance(code, (str, int))]
        safe_codes = [code for code in safe_codes if code and len(code) <= 24]
        if not safe_codes:
            text = f"{venue['name']}当前没有可核实的当班名单，请以小程序实时页面为准。"
        else:
            text = f"{venue['name']}当前出勤工号：\n" + "、".join(safe_codes)
        url = VENUE_URL
    bot.send_message(
        message.chat.id,
        text,
        reply_markup=_keyboard(("打开实时出勤", url)),
    )
    return True


def _ask_venue(bot, message, ambiguous, intent):
    if ambiguous:
        text = "你想查询哪一个入口？请说明名玺按摩、名玺会所、名玺KTV，或具体会所/外送分类。"
    else:
        text = "请告诉我具体会所或外送分类，例如大浪、五象、帝豪或西港170外送。"
    _save_context(message.from_user.id, intent, None)
    bot.send_message(
        message.chat.id,
        text,
        reply_markup=_keyboard(("会所出勤", VENUE_URL), ("西港外送", DELIVERY_URL)),
    )
    return True


def handle_message(bot, message):
    text = message.text
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_MESSAGE_LENGTH:
        return False
    if _is_greeting(text):
        bot.send_message(
            message.chat.id,
            "在的，请问你需要外送还是会所？",
        )
        return True
    intent_from_rules = _rule_intent(text)
    if intent_from_rules is None and not _is_delivery_price_overview(text, intent_from_rules):
        try:
            learned_answer = customer_learning.find_similar_answer(text)
        except customer_learning.LearningStoreError as exc:
            logger.warning("本地问答记忆暂不可用，继续普通意图识别：%s", exc)
        else:
            if learned_answer:
                bot.send_message(message.chat.id, learned_answer)
                return True
    venues = _load_venues()
    options = _venue_options(venues)
    previous = _get_context(message.from_user.id)
    if _is_delivery_price_overview(text, intent_from_rules):
        return _render_delivery_price_overview(bot, message, venues)
    classification = (
        {"intent": intent_from_rules, "venue_id": None}
        if intent_from_rules
        else _classify(text.strip(), options, previous)
    )
    intent = classification["intent"]
    explicit_id, ambiguous = _explicit_venue(text)
    if intent == "other":
        if (
            previous
            and previous.get("intent") in {"attendance", "price"}
            and explicit_id is not None
            and not ambiguous
        ):
            intent = previous["intent"]
        else:
            return False
    if intent == "navigation":
        bot.send_message(
            message.chat.id,
            "会所出勤、价目和西港外送入口都在小程序中：",
            reply_markup=_keyboard(("会所出勤 / 价目", VENUE_URL), ("西港外送", DELIVERY_URL)),
        )
        return True

    venue_id = explicit_id
    if venue_id is None and not ambiguous and previous and previous.get("venue_id"):
        venue_id = previous["venue_id"]
    if venue_id is None:
        return _ask_venue(bot, message, ambiguous, intent)

    venue = next((
        row for row in venues
        if isinstance(row.get("id"), int)
        and not isinstance(row.get("id"), bool)
        and row.get("id") == venue_id
    ), None)
    if venue is None:
        return _ask_venue(bot, message, True, intent)
    if intent == "attendance":
        handled = _render_attendance(bot, message, venue)
    else:
        handled = _render_price(bot, message, venue)
    if handled:
        _save_context(message.from_user.id, intent, venue_id)
    return handled
