"""「スタックちゃん、〇〇」の呼びかけを見分ける。

名前を呼ばれた時だけ答える（user 2026-12-24「どうでもいいとき会話入ってほしくない」
「スタックちゃん 〇〇 みたいに、アレクサみたいに」「長いからスタックでも反応してほしい」）。

聞き取りは名前をよく崩す（「はいたくちゃん」「サックちゃん」など）ので、
音の形で当てる。「はなちゃん」「赤ちゃん」「スタッフの人」には反応しない。
"""
import difflib
import re

# 名前の頭が漢字に化ける（拓ちゃん・作ちゃん）。読みに直してから当てる
_KANJI = {"拓": "タク", "卓": "タク", "託": "タク", "宅": "タク", "琢": "タク",
          "作": "サク", "朔": "サク", "咲": "サク", "策": "サク"}
_SEP = r"[\s、。，．,.・!！?？…〜~]*"
# 前に付く呼びかけ。「Hi」「ねえ」は「はい」「ネイ」「エー」「ナイ」にも化ける
_LEAD = (r"(?:(?:モー?シモー?シ|ハイ|ヘイ|ネエ|ネェ|ネー|ネイ|ネ|ナイ|オイ|アノ|アノー|エー|エ|"
         r"メイ|レー|チョッ|チョット)[スズ]?%s)?" % _SEP)
_CHAN = r"%s(?:チャン|チャ(?!ント|ウ)|ジャン)" % _SEP
# 「ちゃん」が付いていれば、崩れた形まで広く名前とみなす
_LONG = re.compile(
    "^" + _SEP + _LEAD +
    r"(?:(?:シュ|[スシチ])[タダパナカサテ]|ス[トー]|[タダサパ])"
    r"(?:[ッー]?[クグプブポフコチツト]|[ップ])[ッァィゥェォー]?" + _CHAN)
# 「ちゃん」が無い時は、別の言葉と紛れない形だけ
_SHORT = re.compile(
    "^" + _SEP + _LEAD +
    r"(?:(?:スタック|スタッグ|スダック|シュタック|スタップ|スパック|スカック|ステック)(?:サン)?"
    # 別の言葉と同じ形は、それだけを言った時に限る（「スタッフの人」は違う）
    r"|(?:ストック|スナック|スタッフ|タックン)(?=[、。・!！?？\s]*$)"
    r"|スタッ(?=$|[^クグフツコチパピプペポ]))(?!ノ(?:人|方|皆))")
# はっきり聞こえた名前は、文の終わりでも呼びかけ（「今日の天気は、スタックちゃん」）
_TAIL = re.compile(r"スタックチャン" + _SEP + "$")
# 前の言葉が崩れても（「名刺スタックちゃん」＝「ねえ、スタックちゃん」）名前が
# はっきり聞こえていれば呼びかけ
_NEAR = re.compile(r"^.{1,6}?スタックチャン")
# 名前を忘れて言い、名前を付けて言い直した形（「日経平均、スタック、日経平均」）
_AGAIN = re.compile(r"(?:スタック|スタッグ|シュタック)(?:%s(?:チャン|サン))?" % _SEP)
_TRIM = re.compile("^" + _SEP)
_MARKS = re.compile(_SEP.rstrip("*") + "+")
# 「もしもし」だけなら、名前と同じ呼びかけ（user 2026-12-26）。用件が続く時は電話かも
# しれないので、名前が無ければ反応しない
_HELLO = re.compile("^" + _SEP + r"(?:モー*シー*%s){2,}[ッー]?" % _SEP + "$")
# 名前のすぐ後がこれなら、名前ごと 1 つの文（切ると「と遊びたい」だけが残る）
_ABOUT = re.compile(r"ト(?:話|ハナ|会話|シャベ|喋|遊|アソ)|ッテ")


def _kana(text: str):
    """片仮名に直した文と、その 1 字ごとの元の位置。"""
    out, pos = [], []
    for i, c in enumerate(text):
        s = _KANJI.get(c)
        if s is None:
            s = chr(ord(c) + 0x60) if "ぁ" <= c <= "ゖ" else c
        out.append(s)
        pos.extend([i] * len(s))
    pos.append(len(text))
    return "".join(out), pos


def split_call(text: str) -> tuple:
    """（名前を呼ばれたか, 名前を除いた用件）を返す。呼ばれていなければ元の文のまま。"""
    text = text or ""
    kana, pos = _kana(text)
    if _HELLO.match(kana):
        return True, ""
    m = _LONG.match(kana) or _SHORT.match(kana)
    if not m and not _TAIL.search(kana):
        m = _NEAR.match(kana)
    if m and _ABOUT.match(kana[m.end():]):
        return True, text             # 名前も文の一部（「スタックちゃんと遊びたい」）
    if m:
        rest = _TRIM.sub("", text[pos[m.end()]:])
        again, more = split_call(rest) if rest else (False, "")
        return True, more if again else rest       # 「スタックちゃんスタックちゃん」
    m = _TAIL.search(kana)
    if m:
        return True, text[:pos[m.start()]].rstrip(" 、。，．・")
    m = _AGAIN.search(kana)
    if m:
        # 名前が途中にあるだけでは反応しない（「荷物をスタックして置いて」）。
        # 前と後ろが同じ用件の時だけ、言い直しとみなす（実機 2026-12-30）
        before = _MARKS.sub("", kana[:m.start()])
        after = _MARKS.sub("", kana[m.end():])
        if (len(after) >= 2 and difflib.SequenceMatcher(
                None, before, after).ratio() >= 0.7):
            return True, _TRIM.sub("", text[pos[m.end()]:])
    return False, text
