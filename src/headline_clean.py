"""Shared headline hygiene for every public news surface.

Aggregator/editorial packaging titles carry no event ("小編今天精選5件
國內外重要財經大事", "懶人包", "一次看") and publisher tails
("- 日報 - 工商時報") are fragments, not part of the event.  The focus
line, the macro event list, event cards and the session-news headline
must all apply the same cleaning; 2026-12-22 the focus line was clean
while the Pages news list still showed the raw tail because only the
focus path cleaned.
"""

from __future__ import annotations

import re

JUNK_HEADLINE_RE = re.compile(
    r"小編|精選\s*\d+\s*[件則篇]|懶人包|整理包|一次看|一文看懂|"
    r"重點整理|今日大事|財經大事|必看整理|帶你看|圖文整理|"
    r"\d+\s*件國內外|國內外重要.{0,6}大事"
)
_PUBLISHERS = (
    r"工商時報|經濟日報|中央社|自由時報|聯合報|中國時報|蘋果日報|"
    r"鉅亨網|MoneyDJ|財訊|今周刊|商業周刊|天下雜誌|ETtoday|三立新聞|"
    r"TVBS|中時新聞網|Yahoo奇摩|Yahoo股市|Anue鉅亨|風傳媒|新頭殼|"
    r"Newtalk|鏡週刊|民視新聞|東森新聞|華視新聞|台視新聞|中天新聞"
)
# A tail may stack segments: "- 日報 - 工商時報", "- 日報 工商時報",
# "- 工商時報", or a bare "- 日報".  The cleaning loop strips repeatedly.
SOURCE_TAIL_RE = re.compile(
    r"\s*[-–—|｜/]\s*(?:(?:日報|晚報|晨報|即時)\s*[-–—|｜/]?\s*)?"
    r"(?:(?:" + _PUBLISHERS + r")|(?:日報|晚報|晨報|即時))\s*$"
)
SOURCE_PREFIX_RE = re.compile(r"^\s*[【\[][^】\]]{1,12}[】\]]\s*")


def clean_headline_sentence(raw: str) -> str:
    """One sentence, no publisher tail/prefix fragments."""
    sentence = re.split(r"[。；;！？!?\n]", str(raw or ""))[0].strip(" ｜|")
    sentence = SOURCE_PREFIX_RE.sub("", sentence)
    # Packaging prefix before a colon ("懶人包：台積電…") -> keep the event.
    if "：" in sentence:
        head, _, tail = sentence.partition("：")
        if JUNK_HEADLINE_RE.search(head) and len(tail.strip()) >= 6:
            sentence = tail.strip()
    previous = None
    while previous != sentence:
        previous = sentence
        sentence = SOURCE_TAIL_RE.sub("", sentence).strip(" ｜|-–—")
        sentence = re.sub(r"\s*[（(](?:來源|資料來源)[:：][^）)]*[）)]\s*$", "", sentence).strip()
        sentence = re.sub(r"\s*[【\[][^】\]]{1,12}[】\]]\s*$", "", sentence).strip()
    return sentence


def is_junk_headline(sentence: str) -> bool:
    return bool(JUNK_HEADLINE_RE.search(sentence or ""))
