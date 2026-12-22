import re
import unicodedata
from difflib import SequenceMatcher
from urllib.parse import urlsplit

import emoji


PROMOTION = re.compile(
    r"关注大事件频道\s*[➡️→:\s]*@svip\s*投稿\s*[:：]?\s*@tx188",
    re.IGNORECASE,
)
LINK = re.compile(
    r"(?:https?://|tg://|www\.|(?:t|telegram)\.me/)[^\s<>]+"
    r"|(?<![\w@])(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+"
    r"(?:[a-z]{2,63})(?::\d+)?(?:/[^\s<>]*)?",
    re.IGNORECASE,
)
TRAILING_LINK_PUNCTUATION = ".,!?;:，。；！？）)]】"
MAP_HOSTS = {
    "maps.app.goo.gl", "goo.gl", "maps.google.com", "google.com", "www.google.com",
    "maps.apple.com", "openstreetmap.org", "www.openstreetmap.org",
    "waze.com", "www.waze.com", "ul.waze.com", "here.com", "wego.here.com",
}
MENTION = re.compile(r"(?<![\w@])@[a-z0-9_]{3,32}", re.IGNORECASE)
CONTACT_ENTITIES = {
    "MessageEntityUrl", "MessageEntityTextUrl",
    "MessageEntityMention", "MessageEntityMentionName",
}

ADVERTISEMENT = re.compile(
    r"^[\s*_\#【\[]*(?:付费广告|付費廣告|商业广告|商業廣告|广告推广|廣告推廣|广告|廣告)"
    r"(?=$|[\s*_\#】\]:：])"
)


def is_map_url(value):
    """Allow only known map providers so unrelated links remain filtered."""
    candidate = (value or "").rstrip(TRAILING_LINK_PUNCTUATION)
    if "\\" in candidate or any(char.isspace() or ord(char) < 32 for char in candidate):
        return False
    if "://" not in candidate:
        candidate = "https://" + candidate
    try:
        parsed = urlsplit(candidate)
        hostname = (parsed.hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"} or not hostname or parsed.username or parsed.password:
        return False
    if hostname not in MAP_HOSTS:
        return False
    if hostname == "goo.gl" and not parsed.path.startswith("/maps"):
        return False
    if hostname == "google.com" or hostname.endswith(".google.com"):
        return hostname.startswith("maps.") or parsed.path.startswith("/maps")
    return True


def extract_map_urls(text):
    """Return unique, recognized map links from plain text."""
    urls = []
    for match in LINK.finditer(text or ""):
        value = match.group(0).rstrip(TRAILING_LINK_PUNCTUATION)
        if is_map_url(value) and value not in urls:
            urls.append(value if "://" in value else f"https://{value}")
    return urls


def is_advertisement(text):
    """Only treat an explicit leading advertisement label as an opt-out."""
    return bool(ADVERTISEMENT.match((text or "").lstrip()))


def _emoji_spans(text):
    text = text or ""
    matches = emoji.emoji_list(text)
    return [(len(text[:match["match_start"]].encode("utf-16-le")) // 2,
             len(text[:match["match_end"]].encode("utf-16-le")) // 2)
            for match in matches]


def _add_emoji_span(spans, start, end):
    if not any(start < stop and end > begin for begin, stop in spans):
        spans.append((start, end))


def news_emoji_count(text, entities=()):
    spans = _emoji_spans(text)
    for entity in entities or ():
        if type(entity).__name__ != "MessageEntityCustomEmoji":
            continue
        start, end = entity.offset, entity.offset + entity.length
        _add_emoji_span(spans, start, end)
    return len(spans)


def exceeds_news_limits(text, entities=()):
    normalized = unicodedata.normalize("NFKC", text or "")
    normalized = "".join(char for char in normalized if unicodedata.category(char) != "Cf")
    return news_emoji_count(text, entities) > 5 or "soso" in normalized.casefold()


def cleaned_news_emoji_count(original, cleaned, entities=()):
    custom = [entity for entity in entities or () if type(entity).__name__ == "MessageEntityCustomEmoji"]
    if not custom:
        return news_emoji_count(cleaned)
    # Telegram offsets refer to the source; only count custom emojis surviving cleanup.
    source = (original or "").encode("utf-16-le")
    matches = SequenceMatcher(None, original or "", cleaned, autojunk=False).get_matching_blocks()
    spans = _emoji_spans(cleaned)
    for entity in custom:
        start = len(source[:entity.offset * 2].decode("utf-16-le"))
        end = len(source[:(entity.offset + entity.length) * 2].decode("utf-16-le"))
        for block in matches:
            if block.a <= start < end <= block.a + block.size:
                offset = block.b + start - block.a
                mapped_start = len(cleaned[:offset].encode("utf-16-le")) // 2
                _add_emoji_span(spans, mapped_start, mapped_start + entity.length)
                break
    return len(spans)


NEWS_BACKFILL_LABEL = "【补录】"
NEWS_CATEGORY_PREFIX = re.compile(r"^#[^\s:：]{1,20}[：:][ \t]*")


def label_news_backfill(body):
    category = NEWS_CATEGORY_PREFIX.match(body)
    offset = category.end() if category else 0
    title = body[offset:]
    if title.startswith(NEWS_BACKFILL_LABEL):
        return body
    label = f"{NEWS_BACKFILL_LABEL} {title}" if title else NEWS_BACKFILL_LABEL
    return body[:offset] + label


def strip_news_backfill_label(body):
    category = NEWS_CATEGORY_PREFIX.match(body)
    offset = category.end() if category else 0
    title = body[offset:]
    if title.startswith(NEWS_BACKFILL_LABEL):
        return body[:offset] + title.removeprefix(NEWS_BACKFILL_LABEL).lstrip()
    return body


NEWS_EXCLUDE_PHRASES = ("电报会员抽奖", "#此次活动由")


def contains_excluded_news_phrase(text):
    """Skip a news post when either designated phrase appears anywhere."""
    normalized = unicodedata.normalize("NFKC", text or "")
    normalized = "".join(char for char in normalized if unicodedata.category(char) != "Cf")
    return any(phrase in normalized for phrase in NEWS_EXCLUDE_PHRASES)


def is_news_maintenance_notice(text):
    normalized = unicodedata.normalize("NFKC", text or "")
    normalized = "".join(char for char in normalized if unicodedata.category(char) != "Cf")
    heading = next((line for line in normalized.splitlines()
                    if re.search(r"[\w\u3400-\u9fff]", line)), "")
    heading = re.sub(r"^[^\w\u3400-\u9fff]+", "", heading.strip())
    return bool(re.match(
        r"(?:(?:温馨|溫馨)?(?:提醒|提示|通知|公告)[\s:：】\]、—-]*)?"
        r"(?:(?:本|当前|當前)?(?:系[统統]|平台|机器人|機器人|收[录錄]系[统統])"
        r"\s*(?:正在|目前|暂时|暫時)?\s*[维維][护護](?:中|通知|公告)|"
        r"(?:因(?:系[统統]|平台)[维維][护護][\s,，]*)?"
        r"(?:暂时|暫時|暂|暫)(?:无法|無法|停)(?:收[录錄]|采集|採集))"
        r"(?=$|[\W_]|请|請|敬|稍|暂|暫|不便|预计|預計)", heading))


def is_news_advertisement(text):
    """Recognize promotional templates, not isolated words in news reports."""
    normalized = unicodedata.normalize("NFKC", text or "")
    normalized = "".join(char for char in normalized if unicodedata.category(char) != "Cf")
    if is_advertisement(normalized):
        return True
    lines = [line.strip() for line in normalized.splitlines()
             if re.search(r"[a-zA-Z0-9\u3400-\u9fff]", line)]
    if not lines:
        return False
    heading = re.sub(r"^[^\w\u3400-\u9fff]+|^_+", "", lines[0])
    if re.search(r"警方|警惕|警告|提醒|查处|查獲|查获|破获|曝光|被捕|诈骗|詐騙|通报|通報|报道|報道", heading):
        return False
    if re.search(r"广告位(?:招商|招租)", heading):
        return True
    if (re.match(r"购买所有广告获得优惠", heading)
            and re.search(r"绑定优惠券", normalized)
            and re.search(r"官方机器人", normalized)
            and re.search(r"广告同步展示", normalized)):
        return True
    if (re.match(r"(?:支持\s*\d+\s*倍验资|注册就送|新人首存)", heading)
            and re.search(r"注册就送|首存.{0,20}赠送", normalized)
            and re.search(r"六合彩|百家乐|娱乐城", normalized)
            and re.search(r"返水|充值.{0,12}送|存款.{0,12}赠送", normalized)
            and re.search(r"注册网址|官方客服", normalized)):
        return True
    if (re.match(r"NO\s*钱包", heading, re.IGNORECASE)
            and re.search(r"雄厚实力护航", normalized)
            and re.search(r"官网权威验证", normalized)
            and re.search(r"免费能量赞助商", normalized)):
        return True
    if (re.match(r"频道互推(?:\s|#|$)", heading)
            and re.search(r"相似推荐|获得曝光|邀请奖励", normalized)):
        return True
    if (re.match(r"(?:在\s*Telegram\s*里找内容[,，]\s*先打开\s*SOSO\s*搜搜|"
                 r"Telegram\s*必备的搜索引擎[,，]\s*极搜)", heading, re.IGNORECASE)
            and re.search(r"频道|群组", normalized)
            and re.search(r"专属邀请链接|精准找到", normalized)):
        return True
    if (re.match(r"云购(?:入口|网址)\s*[:：]", heading)
            and "一元云购" in normalized
            and re.search(r"积分抽奖|兑现成\s*USDT", normalized, re.IGNORECASE)
            and re.search(r"官方客服|官方频道", normalized)):
        return True
    return bool(
        re.search(r"联合担保", normalized)
        and re.search(r"百家乐|六合彩|电子[|｜/、]棋牌", normalized)
        and re.search(r"诚招代理|打码返佣|起步返水", normalized)
    )


def clean_text(text, entities=(), *, additional_contacts=()):
    """Remove contact spans using Telegram's UTF-16 offsets before editing text."""
    encoded = (text or "").encode("utf-16-le")
    spans = []
    for entity in entities or ():
        entity_type = type(entity).__name__
        if entity_type not in CONTACT_ENTITIES:
            continue
        start, end = entity.offset * 2, (entity.offset + entity.length) * 2
        display_text = encoded[start:end].decode("utf-16-le")
        target_url = getattr(entity, "url", None)
        if entity_type in {"MessageEntityUrl", "MessageEntityTextUrl"} and is_map_url(target_url or display_text):
            replacement = display_text
            if target_url and target_url not in display_text:
                replacement = f"{display_text} ({target_url})"
            spans.append((start, end, replacement.encode("utf-16-le")))
        else:
            spans.append((start, end, b""))
    for pattern in additional_contacts:
        for match in pattern.finditer(text or ""):
            start = len(text[:match.start()].encode("utf-16-le"))
            end = len(text[:match.end()].encode("utf-16-le"))
            remaining = []
            for begin, stop, replacement in spans:
                if start < stop and end > begin:
                    start, end = min(start, begin), max(end, stop)
                else:
                    remaining.append((begin, stop, replacement))
            spans = remaining + [(start, end, b"")]
    for start, end, replacement in sorted(spans, reverse=True):
        encoded = encoded[:start] + replacement + encoded[end:]
    text = encoded.decode("utf-16-le")
    text = PROMOTION.sub("", text)
    text = LINK.sub(lambda match: match.group(0) if is_map_url(match.group(0)) else "", text)
    text = MENTION.sub("", text)
    # Removing entities first can leave the promotion's labels behind.
    text = re.sub(r"关注大事件频道\s*[➡️→:\s]*投稿\s*[:：]?", "", text)
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def clean_news_text(text, entities=()):
    text = clean_text(text, entities)
    while True:
        previous = text
        text = re.sub(
            r"(?:^|\n)[^\w\n]*出海导航[^\w\n]*投稿招商[^\w]*"
            r"#神盾联盟广告赞助商[^\w]*$",
            "", text,
        ).strip()
        text = re.sub(
            r"(?:^|\n)[^\w\n]*订阅东南亚大事件频道[^\w\n]*(?:\n[^\w\n]*)+投稿澄清爆料\s*[:：]?\s*$",
            "", text,
        ).strip()
        inline_footer = re.search(
            r"订阅东南亚大事件频道[^\w\n]*(?:\n[^\w\n]*)*投稿澄清爆料\s*[:：]?\s*$",
            text,
        )
        if inline_footer:
            text = re.sub(r"[\s👉➡️⬇️↓]+$", "", text[:inline_footer.start()]).strip()
        if text == previous:
            return text
