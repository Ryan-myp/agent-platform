"""屏幕文字清洗规则的单元测试。

真实事故：镜头任务把「字幕淡入（后期叠加）：「周六的下午」居中偏下…」写进 screen_text，
合成时原样烧进了画面。清洗规则必须只放行字面文本。
"""
from app.services import screen_text


def test_quoted_literal_is_extracted():
    assert screen_text.display_text(
        "字幕淡入（后期叠加）：「周六的下午」居中偏下，0.5s起淡入"
    ) == ("周六的下午", "")


def test_colon_prefix_is_stripped():
    assert screen_text.display_text("画面文字：周六的下午") == ("周六的下午", "")


def test_pure_direction_is_skipped():
    text, reason = screen_text.display_text("字幕在画面底部居中淡入，白字暖灰底，2 秒后淡出")
    assert text == "" and "制作说明" in reason


def test_plain_short_text_is_kept():
    assert screen_text.display_text("限时 8 折") == ("限时 8 折", "")


def test_long_text_without_quotes_is_skipped():
    text, _reason = screen_text.display_text(
        "这是一段很长的屏幕文字说明用于测试长度超过二十四字的判断逻辑是否生效"
    )
    assert text == ""


def test_text_core_normalizes_punctuation_and_emoji():
    assert screen_text.text_core("……可以用来浪费时间。☕️") == "可以用来浪费时间"
    assert screen_text.text_core("周六的下午……") == "周六的下午"


def test_warnings_for_shots_flags_notes_and_literals():
    warnings = screen_text.warnings_for_shots([
        {"shot_id": "S01", "screen_text": "字幕淡入（后期叠加）：「限时 8 折」居中偏下"},
        {"shot_id": "S02", "screen_text": "限时 8 折"},
        {"shot_id": "S03", "screen_text": ""},
    ])
    assert len(warnings) == 1
    assert "S01" in warnings[0] and "限时 8 折" in warnings[0]


def test_empty_text_is_fine():
    assert screen_text.display_text("") == ("", "")


def test_time_like_text_is_not_mistaken_for_a_field_prefix():
    # 回归：字段前缀规则曾把屏幕文字「01:17」剥成「17」
    assert screen_text.display_text("01:17") == ("01:17", "")


def test_cta_with_quoted_keyword_keeps_whole_sentence():
    # 回归：真实流程里 CTA「评论区留言「手冲」预约 📍」曾被抽成只剩「手冲」
    assert screen_text.display_text("评论区留言「手冲」预约 📍") == ("评论区留言「手冲」预约 📍", "")


def test_single_weak_hint_copy_is_kept():
    # 「字幕」单独出现可能只是正常文案，不能整条丢弃
    assert screen_text.display_text("字幕级翻译体验") == ("字幕级翻译体验", "")


def test_weak_hint_with_parenthetical_note_is_direction():
    text, reason = screen_text.display_text("字幕（后期叠加）限时八折")
    assert text == "" and "制作说明" in reason


def test_two_weak_hints_mark_direction():
    text, _reason = screen_text.display_text("字幕叠加后期处理")
    assert text == ""


def test_multiline_literal_copy_is_kept_line_by_line():
    # 回归：合并短镜头后屏幕文字会变成「A / B / C」多条，整体长度超标曾被整条丢弃
    text = "却得到了残玉简？ / 他的故事，才刚刚开始 / 《凡人问道》第1集\n持续更新中 →"
    assert screen_text.looks_like_direction(text) is False
    assert screen_text.display_text(text) == (
        "却得到了残玉简？\n他的故事，才刚刚开始\n《凡人问道》第1集\n持续更新中 →",
        "",
    )


def test_multiline_with_direction_segment_is_still_direction():
    text = "他只是一个凡人 / 字幕淡入 0.5 秒后淡出"
    assert screen_text.looks_like_direction(text) is True
    cleaned, reason = screen_text.display_text(text)
    assert cleaned == "" and "制作说明" in reason
