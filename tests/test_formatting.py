import re

from app.constants import CAPTION_LIMIT, TEXT_LIMIT
from app.delivery.formatting import Post, build_html, split_post


def post(text="Привет", other=None, **kw):
    base = dict(title="Чат А", author_name="Иван Иванов", author_url="https://vk.ru/id1",
                text=text, other_types=other or [], message_url="https://vk.ru/im?sel=c1&msgid=5")
    base.update(kw)
    return Post(**base)


def test_layout_lines():
    html_text = build_html(post("Текст", ["видео", "ссылка"]))
    assert html_text.split("\n") == [
        "Чат А",
        '<a href="https://vk.ru/id1">Иван Иванов</a>',
        "Текст",
        "[вложения: видео, ссылка]",
        '<a href="https://vk.ru/im?sel=c1&amp;msgid=5">Ссылка на сообщение</a>',
    ]


def test_attachments_line_only_with_text_and_types():
    assert "[вложения" not in build_html(post("Текст", []))
    photo_only = build_html(post("", ["видео"]))
    assert "[вложения" not in photo_only
    assert photo_only.split("\n")[2].startswith('<a href="https://vk.ru/im')   # без пустой строки текста


def test_escaping_in_text_title_name_and_href():
    html_text = build_html(post(
        "a < b > c & d", title="<Чат & Ко>", author_name="<b>Имя</b>",
        author_url='https://vk.ru/id1?a=1&b="2"', message_url="https://x/?a=1&b=2"))
    assert "a &lt; b &gt; c &amp; d" in html_text
    assert "&lt;Чат &amp; Ко&gt;" in html_text
    assert ">&lt;b&gt;Имя&lt;/b&gt;</a>" in html_text
    assert 'href="https://vk.ru/id1?a=1&amp;b=&quot;2&quot;"' in html_text
    assert 'href="https://x/?a=1&amp;b=2"' in html_text
    assert "<b>" not in html_text


def test_short_post_is_single_part():
    assert split_post(post("коротко")) == [build_html(post("коротко"))]


def test_long_text_is_split_with_header_first_and_link_last():
    words = " ".join(f"слово{i}" for i in range(3000))
    p = post(words, ["видео"])
    parts = split_post(p)
    assert len(parts) >= 3
    assert all(len(x) <= TEXT_LIMIT for x in parts)
    assert parts[0].startswith("Чат А\n<a href=")
    assert all("Чат А" not in x and "<a href" not in x for x in parts[1:-1])
    assert parts[-1].endswith("Ссылка на сообщение</a>")
    assert "[вложения: видео]" in parts[-1] and not any("[вложения" in x for x in parts[:-1])
    assert "Ссылка на сообщение" not in "".join(parts[:-1])
    body = " ".join(x for x in " ".join(parts).split() if x.startswith("слово"))
    assert body.split() == words.split()          # ничего не потеряно и не разрезано


def test_split_without_boundaries_cuts_by_characters():
    p = post("я" * 10000)
    parts = split_post(p)
    assert all(len(x) <= TEXT_LIMIT for x in parts)
    assert sum(x.count("я") for x in parts) == 10000


def test_split_never_breaks_html_entities():
    parts = split_post(post("&" * 5000))
    assert all(len(x) <= TEXT_LIMIT for x in parts)
    for x in parts:
        assert not re.findall(r"&(?!amp;)", x)       # ни одной «разрезанной» сущности
    assert sum(x.count("&amp;") for x in parts) - 1 >= 5000 - 1   # +1 из href в ссылке


def test_tail_that_does_not_fit_goes_to_its_own_last_part():
    head_len = len(build_html(post("")).split("\n")[0]) + len(build_html(post("")).split("\n")[1]) + 1
    text = "x" * (TEXT_LIMIT - head_len - 1)           # шапка+текст заполняют часть до отказа
    parts = split_post(post(text, ["видео"]))
    assert all(len(x) <= TEXT_LIMIT for x in parts)
    assert parts[-1].endswith("Ссылка на сообщение</a>")


def test_caption_limit_boundary_is_measured_on_full_html():
    short = build_html(post("x" * 100))
    long = build_html(post("x" * 1500))
    assert len(short) <= CAPTION_LIMIT < len(long)
