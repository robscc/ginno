"""Conservative local checks for automatic memory. Unrecognized wording needs review."""

import re
import unicodedata

from .p1_contract import MIN_USER_QUOTE_CHARS

_OPT_OUT = re.compile(
    r"(?:别|勿|不(?:要|用|必|许|准|想|希望|需要)|无需|禁止).{0,24}?"
    r"(?:记(?!得)|存下|保存|留存|存入|写入|存储|留痕)|不入库|忘(?:记|掉)这"
    r"|\b(?:do\s+not|don['’]?t|never)\s+(?:(?:ever|automatically|please)\s+)*"
    r"(?:remember|memorize|save|store|record|retain|log|keep)\b|\boff the record\b",
    re.I,
)
_CREDENTIAL = re.compile(
    r"(?:密码|口令|密钥|pass(?:word|wd|phrase)|pwd|api[ _-]?key|secret|token)"
    r"[\s'\"`*]*(?:is\b|was\b|[:=为是])\s*\S",
    re.I,
)


def allow_input(user_text: str, assistant_text: str = "") -> bool:
    """Supplement the existing sensitive-data and injection checks before capture."""
    user, reply = (unicodedata.normalize("NFKC", s) for s in (user_text, assistant_text))
    return not (_OPT_OUT.search(user) or _CREDENTIAL.search(user) or _CREDENTIAL.search(reply))


# Check the whole message before considering the excerpt. A literal substring can
# still be a quotation, a hypothetical statement or the object of a negation.
_INDIRECT = re.compile(
    r"""[“”‘’「」『』《》"'`?？]|(?:^|\n)\s*>|翻译|译成|译为|转述|复述|改写|举例|例如|假如|假设|如果"""
    r"|据说|听说|说过|表示|提到|告诉我|说[：:]?|是否|吗[。！!\s]*$"
    r"|\b(?:translate|translation|rewrite|suppose|if|said|says|told|quote)\b",
    re.I,
)
_PREFACE = re.compile(r"^(?:以后)?(?:请遵守这个决定[，,]|请?记住[，,:：]?|再记一次[，,]?)?\s*")


def _statement(value: str) -> str:
    # Keep internal punctuation, case, numbers, subjects and negation intact.
    return _PREFACE.sub("", value.strip().rstrip("。！!")).strip()


def _canonical(value: str) -> str:
    value = re.sub(r"^以后", "", value)
    value = re.sub(r"^我(不|没)喜欢", r"用户\1喜欢", value)
    value = re.sub(r"^我喜欢", "用户偏好", value)
    if value.startswith("用户偏好"):
        value = value.replace("，", "")
    return value.replace("使用", "用")


def _correction(source: str, old: str, new: str) -> bool:
    # Require the same complete subject and relation, not just a shared prefix.
    # A reschedule can omit the previous sentence's framing and the word “安排”.
    if old.startswith("用户偏好") and new.startswith("用户偏好"):
        match = re.fullmatch(r"(.+?)安排在(.+)", old.removeprefix("用户偏好"))
        if match:
            topic, before = match.groups()
            prefix = "用户偏好" + topic + "安排在"
            after = new.removeprefix(prefix)
            if (
                new.startswith(prefix)
                and after != before
                and re.fullmatch(r"[周星期一二三四五六七日天上午下晚点时分0-9:]+", after)
            ):
                for marker in ("改到", "改至", "调整到"):
                    if source in (topic + marker + after, topic + "从" + before + marker + after):
                        return True
    match = re.fullmatch(r"(.+?)(是|在|用|为)(.+)", old)
    if not match:
        return False
    subject, relation, before = match.groups()
    prefix = subject + relation
    if not new.startswith(prefix) or old == new:
        return False
    after = new[len(prefix) :]
    if not after or re.search(r"[，,。；;\n]|不要|不用|不是|不再|并非|没有|取消", after):
        return False
    if relation == "用" and source in (new + "，不要用" + before, new + ",不要用" + before):
        return True
    for marker in ("改到", "改为", "改成", "调整到", "调整为", "改用", "改在", "改至"):
        if marker in ("改用", "改在") and marker[-1] != relation:
            continue
        for start in (subject, subject + "从" + before, subject + "由" + before, old):
            if source == start + marker + after:
                return True
    return False


def supports_fact(user_text: str, quote: str, text: str, *, previous: str | None = None) -> bool:
    """Require a verbatim quote covering the claim and explicit evidence of any edit."""
    if (
        len(quote.strip()) < MIN_USER_QUOTE_CHARS
        or quote not in user_text
        or not allow_input(user_text)
        or _INDIRECT.search(user_text)
    ):
        return False
    source = _statement(user_text)
    if not source or source != _statement(quote) or not text.strip():
        return False
    source = _canonical(source)
    new = _canonical(text.strip().rstrip("。！!"))
    # A directive may be reported as a user requirement. Do not drop the
    # subject of ordinary statements or introduce a requirement from a fact.
    if new.startswith("用户要求") and not source.startswith("用户要求"):
        # Only "use X from now on" directives, stated in the first person.
        if not re.fullmatch(r"回答一律用.+", source) or not new.startswith("用户要求回答一律用"):
            return False
        source = "用户要求回答" + source[2:]
    if previous is None:
        return source == new
    old_text = previous.strip().rstrip("。！!")
    if old_text.startswith("用户偏好") and source.startswith("用户要求"):
        # "英文回复" as a preference is the same requirement as "用英文".
        old_text = re.sub(r"^用户偏好(.+)回复$", r"用户要求回答一律用\1", old_text)
    old = _canonical(old_text)
    return _correction(source, old, new)
