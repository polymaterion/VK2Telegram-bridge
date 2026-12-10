from app.pipeline.normalize import normalize
from app.vk.models import parse_message
from tests.helpers import fwd_dict, msg, photo


def test_three_level_forwards_collected_in_document_order():
    level3 = fwd_dict("третий", [photo(("p3.jpg", 10, 10))])
    level2 = fwd_dict("второй", [photo(("p2.jpg", 10, 10))], fwd=[level3])
    level1 = fwd_dict("первый", [photo(("p1.jpg", 10, 10))], fwd=[level2])
    top = parse_message({
        "id": 1, "conversation_message_id": 5, "peer_id": 2000000001, "from_id": 9, "out": 0,
        "text": "верх", "attachments": [photo(("p0.jpg", 10, 10))], "fwd_messages": [level1],
    })
    result = normalize(top)
    assert result.combined_text == "верх\nпервый\nвторой\nтретий"
    assert [p.variants[0][0] for p in result.photos] == ["p0.jpg", "p1.jpg", "p2.jpg", "p3.jpg"]


def test_empty_texts_are_skipped_and_stripped():
    inner = fwd_dict("  ", [])
    top = msg(1, " привет ", fwd=[inner, fwd_dict("мир")])
    assert normalize(top).combined_text == "привет\nмир"


def test_other_attachment_types_are_named_unique_and_ordered():
    atts = [
        {"type": "video", "video": {}}, {"type": "doc", "doc": {}}, {"type": "video", "video": {}},
        {"type": "audio_message", "audio_message": {}}, {"type": "sticker", "sticker": {}},
        {"type": "wall", "wall": {}}, {"type": "unknown_kind", "unknown_kind": {}},
        {"type": "link", "link": {}}, {"type": "poll", "poll": {}}, {"type": "market", "market": {}},
        {"type": "graffiti", "graffiti": {}}, {"type": "audio", "audio": {}},
    ]
    result = normalize(msg(1, "t", attachments=atts))
    assert result.other_types == [
        "видео", "документ", "голосовое", "стикер", "запись", "unknown_kind",
        "ссылка", "опрос", "товар", "граффити", "аудио",
    ]


def test_photo_variants_sorted_by_area_descending():
    result = normalize(msg(1, "", attachments=[photo(("s", 72, 96), ("big", 1920, 2560), ("m", 160, 213))]))
    assert [v[0] for v in result.photos[0].variants] == ["big", "m", "s"]


def test_reply_message_is_not_parsed():
    m = parse_message({
        "id": 1, "conversation_message_id": 1, "peer_id": 2000000001, "from_id": 1, "text": "ответ",
        "attachments": [], "fwd_messages": [],
        "reply_message": {"text": "чужой текст", "attachments": [photo(("x", 1, 1))]},
    })
    result = normalize(m)
    assert result.combined_text == "ответ" and result.photos == []


def test_video_only_message_has_no_text_and_no_photos():
    result = normalize(msg(1, "", attachments=[{"type": "video", "video": {}}]))
    assert result.combined_text == "" and result.photos == [] and result.other_types == ["видео"]
