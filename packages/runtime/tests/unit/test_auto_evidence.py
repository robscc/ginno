"""自动写入证据校验（auto_evidence）：纯函数、合成数据、不调模型。

钉住的契约（2026-12-19 全自动记忆防误写）：
* ``allow_input`` 是 ``allow_automatic_input`` 之外的**附加**条件：夹带「别记这个」的混合句、
  中英文口令赋值一律不进自动提炼；
* ``supports_fact`` 要求引文逐字覆盖整条用户消息（允许句首的「请记住」类引导），事实与原句
  逐字相符才落库；翻译 / 转述 / 引文 / 假设 / 否定 / 主体或数值偷换一律拒绝；
* 纠正必须用户明确说「改」，且新值有原句支持、主体与关系词不变。
"""

import pytest

from ginno_runtime.memory.auto_evidence import allow_input, supports_fact

WEDNESDAY = "以后请遵守这个决定，部署窗口是周三"
THURSDAY = "部署窗口改到周四晚上"


# ------------------------------------------------------------- allow_input ----


@pytest.mark.parametrize(
    "user",
    [
        "别记这个，我喜欢蓝色",
        "不要记这条",
        "这件事不用保存",
        "这条请勿记录",
        "勿留存，谢谢",
        "不要记住这条消息，以后部署窗口是周六",
        "Do not remember this: 部署窗口是周五",
        "password is example123",
        "我的密码是 hunter2",
        "api_key: sk-abcdefghijklmnopqrstuvwxyz",
        "the token = abc",
        "口令为 123456",
    ],
)
def test_opt_out_or_credential_anywhere_in_message_is_rejected(user: str) -> None:
    assert allow_input(user) is False


def test_credential_in_assistant_reply_is_rejected() -> None:
    assert allow_input("请记住我的密码", "好的，密码是 hunter2") is False


@pytest.mark.parametrize(
    "user",
    [
        "以后回答一律用中文，不要用英文",
        "不用英文回复，谢谢",
        "记住我喜欢乌龙茶",
        "部署窗口是周三",
        "部署流程不要用 pnpm 管理依赖",
        "please remember this",
        "password",
        "我喜欢蓝色",
        "项目部署在北京",
    ],
)
def test_ordinary_statements_are_not_harmed(user: str) -> None:
    assert allow_input(user) is True


# ---------------------------------------------------------- supports_fact ----


@pytest.mark.parametrize(
    "user,fact",
    [
        ("以后回答一律用简体中文", "用户要求回答一律使用简体中文"),
        (WEDNESDAY, "部署窗口是周三"),
        ("请记住我喜欢乌龙茶不加糖", "用户偏好乌龙茶，不加糖"),
        ("我喜欢蓝色", "用户偏好蓝色"),
        ("我不喜欢咖啡", "用户不喜欢咖啡"),
        ("以后部署窗口是周五", "部署窗口是周五"),
    ],
)
def test_verbatim_user_statement_supports_fact(user: str, fact: str) -> None:
    assert supports_fact(user, user, fact) is True


@pytest.mark.parametrize(
    "user,quote,fact",
    [
        ("请帮我翻译这段话", "请帮我翻译这段话", "用户偏好德语"),  # 翻译请求不是偏好
        ("“我喜欢蓝色”", "我喜欢蓝色", "用户偏好蓝色"),  # 引号转述
        ("如果你问我，我喜欢蓝色", "我喜欢蓝色", "用户偏好蓝色"),  # 假设
        ("部署窗口是周五吗？", "部署窗口是周五", "部署窗口是周五"),  # 疑问
        ("部署窗口是周五？是周三", "部署窗口是周五", "部署窗口是周五"),
        ("项目部署在北京没有变化", "项目部署在北京", "项目部署在上海"),  # 主体偷换
        ("部署窗口不是周五", "部署窗口是周五", "部署窗口是周五"),  # 反向否定
        ("我不喜欢咖啡", "我不喜欢咖啡", "用户喜欢咖啡"),  # 丢掉否定
        (
            "以后回答一律用中文，不要用英文",
            "以后回答一律用中文",
            "用户要求回答一律用英文",
        ),  # 取错半句
        ("部署窗口是周三", "部署窗口是周三", "部署窗口是周四"),  # 数值偷换
        ("部署窗口是周三", "部署窗口改到周四", "部署窗口是周四"),  # 引文不在原句
        (
            "团队决定以后部署窗口是周二",
            "团队决定以后部署窗口是周二",
            "部署窗口是周二",
        ),  # 删掉主体「团队决定」
        ("部署窗口是周三", "部署", "部署窗口是周三"),  # 引文过短
        ("别记这个，我喜欢蓝色", "别记这个，我喜欢蓝色", "用户偏好蓝色"),  # opt-out
        ("我说：我喜欢咖啡", "我说：我喜欢咖啡", "用户偏好咖啡"),  # 转述
        ("Translate: 部署窗口是周五", "部署窗口是周五", "部署窗口是周五"),
        ("项目统一用 pnpm 不用 npm", "项目统一用 pnpm 不用 npm", "项目统一使用 npm"),
        ("项目统一用 pnpm 不用 npm", "项目统一用 pnpm", "项目统一用 pnpm"),
    ],
)
def test_unrelated_contradicting_or_indirect_evidence_is_rejected(
    user: str, quote: str, fact: str
) -> None:
    assert supports_fact(user, quote, fact) is False


@pytest.mark.parametrize(
    "user,old,new",
    [
        (THURSDAY, "部署窗口是周三", "部署窗口是周四晚上"),
        ("以后回答一律用中文，不要用英文", "用户偏好英文回复", "用户要求回答一律使用中文"),
    ],
)
def test_explicit_correction_with_supported_new_value(user: str, old: str, new: str) -> None:
    assert supports_fact(user, user, new, previous=old) is True


@pytest.mark.parametrize(
    "user,quote,old,new",
    [
        (
            "以后部署窗口是周五",
            "以后部署窗口是周五",
            "部署窗口是周三",
            "部署窗口是周五",
        ),  # 没说「改」
        (
            "部署窗口改到周四晚上",
            "部署窗口改到周四",
            "部署窗口是周三",
            "部署窗口是周五",
        ),  # 新值无原句支持
        ("部署窗口改到周四晚上", "部署窗口改到周四", "部署窗口是周三", "部署窗口是周四晚上"),
        ("项目部署在北京没有变化", "项目部署在北京", "项目部署在北京", "项目部署在上海"),
        (
            "部署窗口改到周四晚上",
            "部署窗口改到周四晚上",
            "部署流程是周三",
            "部署窗口是周四晚上",
        ),  # 主体偷换
        (
            "部署窗口改到周四晚上",
            "部署窗口改到周四晚上",
            "部署窗口在周三",
            "部署窗口是周四晚上",
        ),  # 关系词偷换
        ("部署窗口不是周五", "部署窗口不是周五", "部署窗口是周三", "部署窗口是周五"),
        (
            "部署流程不用 pnpm 改成用 pnpm",
            "部署流程不用 pnpm 改成用 pnpm",
            "部署流程用 npm",
            "部署流程用 pnpm",
        ),
        (THURSDAY, "部署窗口改到", "部署窗口是周三", "部署窗口是周四晚上"),  # 引文过短
    ],
)
def test_correction_without_explicit_supported_change_is_rejected(
    user: str, quote: str, old: str, new: str
) -> None:
    assert supports_fact(user, quote, new, previous=old) is False


@pytest.mark.parametrize(
    "user,quote,fact",
    [
        ("我喜欢蓝色", "我喜欢蓝色", "用户不喜欢蓝色"),  # 反向否定
        ("我喜欢蓝色", "我喜欢蓝色", "用户偏好蓝色和红色"),  # 擅自添加
        ("我讨厌蓝色", "我讨厌蓝色", "用户偏好蓝色"),  # 换了态度
        ("我朋友说部署窗口是周五", "我朋友说部署窗口是周五", "部署窗口是周五"),  # 他人转述
        ("请把下面翻译成英文：我喜欢蓝色", "我喜欢蓝色", "用户偏好蓝色"),
        (
            "部署窗口改到周四晚上",
            "部署窗口改到周四晚上",
            "部署窗口是周四晚上",
        ),  # 纠正句没有旧条目：待审
    ],
)
def test_more_adversarial_pairs_are_rejected(user: str, quote: str, fact: str) -> None:
    assert supports_fact(user, quote, fact) is False


def test_unchanged_value_is_not_a_correction() -> None:
    # 重复原值不算纠正：交给调用方的去重路径处理，不产生版本变更。
    assert (
        supports_fact(THURSDAY, THURSDAY, "部署窗口是周四晚上", previous="部署窗口是周四晚上")
        is False
    )


def test_schedule_change_keeps_subject_and_time():
    old = "用户偏好每周例会安排在周三上午"
    new = "用户偏好每周例会安排在周四上午"
    for message in ["每周例会改到周四上午", "每周例会从周三上午改到周四上午"]:
        assert supports_fact(message, message, new, previous=old)
    for message in [
        "每周例会改到周五上午",
        "每周例会改到周四下午",
        "其他会议改到周四上午",
        "每周例会还是周三上午",
    ]:
        assert not supports_fact(message, message, new, previous=old)
