"""スタックちゃん（XiaoZhi プロトコル）用の自前サーバー。

役割は 2 つ。
  1. OTA エンドポイント: 本体が起動時に叩く。更新を止めつつ WebSocket の接続先を返す
  2. WebSocket サーバー: 音声対話の本体（Opus 受信 -> STT -> LLM -> TTS -> Opus 送信）

本体側のファームウェアは公式バイナリのまま。NVS の wifi/ota_url をこのサーバーに
向けるだけで接続先が変わる（アバター・MCP ツール・アプリ連携は維持される）。
"""
import array
import asyncio
import difflib
import io
import json
import logging
import math
import os
import random
import re
import socket
import struct
import tempfile
import time
import uuid
import weakref
import wave

import aiohttp
from aiohttp import web

import call_name
import local_stt
import mcp_client
import muse_link
import opus_codec
import server_tools
import sing_vv
import team_song

log = logging.getLogger("stackchan")

# ---- 設定 -------------------------------------------------------------
PORT = int(os.environ.get("PORT", "8000"))
def _default_gateway() -> str:
    """既定経路のゲートウェイを経路表から読む（Linux）。

    ここを特定のルーターに決め打ちすると別のサブネットで動かなくなる。
    読めなければ空文字を返して呼び出し側の次の手に任せる。
    """
    try:
        with open("/proc/net/route", encoding="ascii") as f:
            next(f)                       # 見出し行
            # 列は Iface / Destination / Gateway / Flags / RefCnt / Use / Metric / Mask / ...
            for line in f:
                cols = line.split()
                if len(cols) < 8:
                    continue
                # 宛先とマスクが両方 0 の行だけが本当の既定経路。宛先だけ見ると
                # VPN が張る 0.0.0.0/1（マスク 00000080）も既定経路と誤認する
                if cols[1] != "00000000" or cols[7] != "00000000":
                    continue
                # RTF_UP(0x1) | RTF_GATEWAY(0x2) が立っている行だけ採る
                if int(cols[3], 16) & 0x3 != 0x3:
                    continue
                gw = socket.inet_ntoa(struct.pack("<L", int(cols[2], 16)))
                # ppp0 等の point-to-point 経路はゲートウェイが 0.0.0.0 になる。
                # Linux は connect("0.0.0.0") を loopback 宛として成功させるため、
                # これを返すと送信元が 127.0.0.1 になり次の手に進めなくなる（実測）
                if gw != "0.0.0.0":
                    return gw
    except Exception:
        pass
    return ""


def _primary_ipv4() -> str:
    """本体から見えるこの機体の LAN アドレスを調べる。

    PUBLIC_HOST を明示しない運用のための保険。外に出る経路のソースアドレスを取るだけで、
    実際の通信は行わない（UDP connect はパケットを出さない）。
    既定経路のゲートウェイを先に試すのは、VPN 等が入っていても本体と同じ網の
    アドレスを選びたいため。
    """
    for target in (_default_gateway(), "8.8.8.8"):
        if not target:
            continue
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((target, 1))
            return s.getsockname()[0]
        except Exception:
            continue
        finally:
            s.close()
    return "127.0.0.1"


PUBLIC_HOST = os.environ.get("PUBLIC_HOST") or _primary_ipv4()
WS_TOKEN = os.environ.get("WS_TOKEN", "stackchan-local")
# 本体の hello をこの秒数待って来なければ、こちらから先に server hello を送る
HELLO_GRACE = float(os.environ.get("HELLO_GRACE", "3"))
# 本体が mode:auto で来ると発話の終わりを送ってこないので、無音を見て自分で切る
VAD_RMS = float(os.environ.get("VAD_RMS", "500"))
VAD_SILENCE_MS = float(os.environ.get("VAD_SILENCE_MS", "800"))
VAD_MIN_SPEECH_MS = float(os.environ.get("VAD_MIN_SPEECH_MS", "300"))
VAD_MAX_MS = float(os.environ.get("VAD_MAX_MS", "15000"))
# 声とみなす敷居を部屋の静けさに合わせる（2026-08-08・user「反応しないことが
# 多い」）。実測では捨てた 3,290 件の中央 rms が 296 で、固定 500 のすぐ下に
# 声が埋もれていた。固定値を下げるだけだと うるさい部屋で環境音を拾うので、
# 静かなときの水準の何倍か、で決める
VAD_ADAPT = os.environ.get("VAD_ADAPT", "1") not in ("0", "false", "no")
# つないでも本体が音を送ってこないことがある（実機 2026-08-08: 32 秒で 21
# フレームだけ）。読み上げが終わると本体は自分から listen start を送るので、
# 短く声をかけて聞き取りを起こす
WAKE_NUDGE_SEC = float(os.environ.get("WAKE_NUDGE_SEC", "6"))
WAKE_NUDGE_FRAMES = int(os.environ.get("WAKE_NUDGE_FRAMES", "40"))
WAKE_GREETING = os.environ.get("WAKE_GREETING", "はい、聞いてるよ。")
# 🔴 こちらが点けた LED を消し忘れると電池が減る（2026-08-08: 13:23 に白で
# 点灯させたまま放置し、夕方に残量 0% になった）。つなぐたびに消す
LED_OFF_ON_CONNECT = os.environ.get("LED_OFF_ON_CONNECT", "1") not in (
    "0", "false", "no")
VAD_RMS_MULT = float(os.environ.get("VAD_RMS_MULT", "2.0"))
VAD_RMS_MIN = float(os.environ.get("VAD_RMS_MIN", "120"))
VAD_RMS_MAX = float(os.environ.get("VAD_RMS_MAX", "600"))
VAD_FLOOR_RISE = float(os.environ.get("VAD_FLOOR_RISE", "0.02"))


# 話し始めたあとは敷居を下げる（ヒステリシス）。**1 つの敷居で切ると語の
# 途中で切れる**: 声の大きさは語の中で 3 倍以上ゆれるので、山だけが敷居を
# 越えて谷が「無音」になり、VAD_MIN_SPEECH(0.3s)+VAD_SILENCE(0.6s) で
# 語の頭だけ掃き出してしまう。実測 2026-08-23 12:00〜12:24 の実機ログ:
# 声の最大 rms が 200〜540 の発話 30 件はすべて「あ」「あれ」「あっ」に
# なり、相槌の門番で無応答（user「反応がにぶい、まれに反応したりで、
# とても使いづらい」）。同じ人が 980 以上で話した 8 件は全文が通っている
VAD_CONT_RATIO = float(os.environ.get("VAD_CONT_RATIO", "0.6"))
# 敷居を下げておく時間。**下げっぱなしにはしない**（物音で話し始めたことに
# なると、その後は環境音でも「まだ喋っている」ことになり VAD_MAX まで
# 抱え込む）。語の中の谷を跨げれば足りるので短くてよい
VAD_CONT_MS = float(os.environ.get("VAD_CONT_MS", "1200"))


def vad_threshold(state, started: bool = False) -> float:
    """いま声とみなす下限。静かな部屋では下がり、うるさい部屋では上がる。

    `started`（もう話し始めている）なら下げる。話し始めを見つける敷居と、
    続きを追う敷居は別物でよい。
    """
    if not VAD_ADAPT:
        base = VAD_RMS
    else:
        floor = state.get("floor")
        base = (VAD_RMS if floor is None
                else min(VAD_RMS_MAX, max(VAD_RMS_MIN, floor * VAD_RMS_MULT)))
    return base * VAD_CONT_RATIO if started else base
# 受信バッファの絶対上限（フレーム数）。VAD が効かない手動モードの保険
MAX_BUFFER_FRAMES = int(float(os.environ.get("MAX_BUFFER_MS", "120000")) / 60.0)
# 読み上げが本体で鳴り終わるまでの余裕。短いと自分の声を拾って再認識する
# 割り込み（barge-in）。本体は鳴らしている間ほぼマイクを送らないので、
# 文の切れ目で一度 tts を閉じ、鳴り終わってから短い窓を開けて聞く
BARGE_IN = os.environ.get("BARGE_IN", "1") not in ("0", "false", "no")
BARGE_MIN_SEC = float(os.environ.get("BARGE_MIN_SEC", "6"))
BARGE_WINDOW = float(os.environ.get("BARGE_WINDOW", "0.4"))
BARGE_SPEECH_MS = float(os.environ.get("BARGE_SPEECH_MS", "240"))
BARGE_SEEK_SEC = float(os.environ.get("BARGE_SEEK_SEC", "2.0"))
BARGE_PAUSE_RMS = float(os.environ.get("BARGE_PAUSE_RMS", "300"))
# 本体が「聞き始めた」と言ってくるまで待つ上限 [s]（貯まりの見積りに足す）
BARGE_LISTEN_WAIT = float(os.environ.get("BARGE_LISTEN_WAIT", "2.5"))
SPEAK_TAIL_SEC = float(os.environ.get("SPEAK_TAIL_SEC", "0.8"))
# こちらが話した直後なら相槌にも返事をする猶予 [s]
FILLER_FOLLOWUP_SEC = float(os.environ.get("FILLER_FOLLOWUP_SEC", "15"))
# 話し始めの閾値の何倍に届かない声を「遠くの小さな音」とみなすか。実ログ
# （11/4〜11/7・590 件）で話しかけは 2.5 倍以上、テレビや周りの声の聞き違い
# （「これ」「現場」）は 2.1 倍以下だった
QUIET_RATIO = float(os.environ.get("QUIET_RATIO", "2.2"))

# 環境音や独り言を sherpa が書き起こしがちな相槌。単体では話しかけと見なさない
FILLER_WORDS = frozenset((
    "うん", "ううん", "うーん", "んー", "はい", "はあ", "はぁ", "ええ", "えー",
    "ええと", "えっと", "あー", "ああ", "あっ", "えっ", "おっ", "おお", "ふう",
    "ふぅ", "ふん", "へえ", "へー", "ほう", "そう", "よい", "よし", "よいしょ",
    "どっこいしょ", "あれ", "おっと", "うわ", "うわっ", "うわー", "わあ", "わっ",
))
_FILLER_PUNCT = re.compile(r"[、。！？!?.,・…〜\s]+")
# 名前を呼ばれたら相槌扱いしない。聞き取りが崩れやすいので短い形も入れる
# 短い呼びかけで反応する（user 指示 2026-08-08「スタックちゃん が長い」）。
# 短い語は聞き取りが崩れやすいので、崩れた形も入れて広めに拾う。
# 取りこぼすより拾う方を採る方針なので「スタッフ」等の巻き込みは許容する
WAKE_WORDS = ("スタック", "すたっく", "スタッグ", "すたっぐ", "スダック",
              "ステック", "スタッ", "すたっ", "スタッくん", "スタックン")


# 名前を呼ばれた時だけ答える（user 2026-12-24「どうでもいいとき会話入ってほしく
# ない」「アレクサみたいに」）。0 で今まで通り何にでも答える
NAME_REQUIRED = os.environ.get("NAME_REQUIRED", "1") not in ("0", "false", "no")
# 名前だけ呼ばれたら、すぐこう返して続きを待つ（モデルに聞かない）
CALL_ACK = os.environ.get("CALL_ACK", "はい！")
# 「はい！」のあと（と、つながった直後）に、名前なしの用件を受け付ける秒数
CALL_WAIT_SEC = float(os.environ.get("CALL_WAIT_SEC", "10"))
# つながって（＝起こされて）この秒数だけ声が来なければ「はい！」と言う。黙っていると
# 起きたか分からず、もう一度顔をタップして切ってしまう（つながって 2〜4 秒で
# 本体から切れるのが 12-14 と 12-24 に 2 回ずつ続いた）。0 で言わない
CONNECT_ACK_SEC = float(os.environ.get("CONNECT_ACK_SEC", "0.7"))
# 「スタック」だけの短い呼びかけは 0.3 秒に届かず、15 秒ためて捨てていた
# （11〜12 月の本番で 0.06〜0.24 秒の声が 93 回）。名前で選ぶので短い声も聞いてよい
if NAME_REQUIRED:
    VAD_MIN_SPEECH_MS = min(VAD_MIN_SPEECH_MS, float(
        os.environ.get("CALL_MIN_SPEECH_MS", "180")))


def worth_answering(text: str, last_spoke_age: float,
                    filler_streak: int = 0, first_of_session: bool = False,
                    loudness: float = 99.0) -> bool:
    """認識結果に返事をすべきか。

    実機のマイクは常時開いていて、環境音や独り言が「うん」「はあ」のような
    相槌として書き起こされる。それに毎回返答すると、話しかけていないのに
    勝手に喋り出してうるさい（2026-08-01 user 指摘。実ログでは rms 627〜3083 の
    生活音が「うん」「あっ」になり、その都度おしゃべりな返事をしていた）。
    こちらが話した直後の相槌は会話の返事なので通す。
    """
    t = _FILLER_PUNCT.sub("", text or "")
    if not t:
        return False
    if any(w in t for w in WAKE_WORDS):
        return True                       # 名前を呼ばれた＝話しかけ
    if len(t) <= 1:
        # 1 字（「あ」「お」「ど」）は言葉ではない。11 月の実ログ 65 件は全部
        # 物音か言いかけで、返事が「どうしたのかな？」の独り言を呼んでいた
        # （user 実機 2026-11-14「いつも不安定で、アレクサより使いづらい」）
        return False
    if (loudness < QUIET_RATIO and len(t) <= 2
            and last_spoke_age <= FILLER_FOLLOWUP_SEC):
        # 🔴 話した直後でも、小さな 2 字（「パパ」「あれ」「うん」）は周りの声。
        # 返事 → 次の物音に返事、と独り言が続いていた（11-14 10:01）。
        # 小さくても 3 字以上（「今日のニュース」1.2 倍）は話しかけとして通す
        return False
    if loudness < QUIET_RATIO and last_spoke_age > FILLER_FOLLOWUP_SEC:
        # 🔴 遠くの小さな音の聞き違いに返事しない。周りの声が「これ」「現場」に
        # なり、前の話の続きとして歌い出したり本体の様子を話したりしていた
        # （user 実機 2026-11-07「いまのロボットの状況を勝手に話すのはなぜ」）。
        # 名前を呼ぶか、こちらが話した直後の返事なら通る
        return False
    if t in FILLER_WORDS or len(t) <= 1:
        # その接続で最初の一言なら、まだ会話が無い＝相槌ではありえない。
        # 実ログで止めた 162 件は全部 会話の途中＝ここを通しても取りこぼしは
        # 増えない（2026-08-08 実測）
        if first_of_session:
            return True
        # 相槌に返事できるのは、こちらが話した直後の 1 回だけ。猶予窓だけ
        # だと返事のたびに窓が開き直り、環境音の相槌へ際限なく返事し続ける
        # （2026-08-08 実機: テレビの音が「うん」「よし」「えっ」になり
        # 07:02〜07:04 に 8 連続の独り言。認識は毎回こちらの発話の
        # 5〜10 秒後＝窓が閉じる暇が無い）
        return last_spoke_age <= FILLER_FOLLOWUP_SEC and filler_streak < 1
    return True


def is_words(text: str) -> bool:
    """物音の聞き違いではなく、文を言ったとみてよいか（3 字以上で相槌でない）。"""
    return len(_FILLER_PUNCT.sub("", text or "")) >= 3 and not _is_filler(text)


def _is_filler(text: str) -> bool:
    """相槌（または 1 字だけの認識）か。連続カウンタの判定に使う。"""
    t = _FILLER_PUNCT.sub("", text or "")
    return (not t) or t in FILLER_WORDS or len(t) <= 1


def frame_rms(pcm: bytes) -> float:
    """16bit モノラルの実効値。無音かどうかの判定だけに使う。"""
    n = len(pcm) // 2
    if n == 0:
        return 0.0
    vals = struct.unpack("<%dh" % n, pcm[:n * 2])
    return math.sqrt(sum(v * v for v in vals) / n)


def vad_step(state, ms: float, rms: float) -> bool:
    """1 フレームぶん VAD を進め、発話（または掃き出し）の切れ目なら True。

    無音しか来ていなくても buffered_ms は必ず進めて上限で切る。以前は
    speech_ms が 0 の間はどのカウンタも進まず、mode:auto の実機が環境音を
    流し続けると受信バッファが際限なく育った（2026-08-01 に RAM 7GB 超で
    OOM kill ×2 の実測。溜まった数十分の音声が次の発話で一括 STT に回り、
    リサンプルの int 列展開で数十倍に膨れる）。
    """
    state["buffered_ms"] += ms
    if rms > state["max_rms"]:
        state["max_rms"] = rms
    start_thr = vad_threshold(state)
    # 「大きい声からどれだけ経ったか」。これが短い間だけ敷居を下げる
    quiet = state.get("quiet_ms", 0.0)
    started = state["speech_ms"] > 0.0 and quiet <= VAD_CONT_MS
    limit = vad_threshold(state, started)
    state["quiet_ms"] = 0.0 if rms >= start_thr else quiet + ms
    state["limit"] = limit
    # 静かなときの水準は「敷居を下回ったフレーム」だけでゆっくり追う。
    # 声そのもので上がると自分の首を絞める。**下げた敷居では追わない**
    # （続きを追っている間に水準が上がると、次の発話の頭が拾えなくなる）
    if rms < vad_threshold(state):
        floor = state.get("floor")
        state["floor"] = (rms if floor is None
                          else floor + (rms - floor) * VAD_FLOOR_RISE)
    if rms >= limit:
        state["speech_ms"] += ms
        state["silence_ms"] = 0.0
    elif state["speech_ms"] > 0.0:
        state["silence_ms"] += ms
    if (state["speech_ms"] >= VAD_MIN_SPEECH_MS
            and state["silence_ms"] >= VAD_SILENCE_MS):
        return True
    if state["speech_ms"] <= 0.0:
        # 声がまだ無い。上限に達したら掃き出す（呼び出し側が捨てて聞き直す）。
        # 上限の直前に話し始めた場合はこの枝に入らず、発話として続きを録る
        return state["buffered_ms"] >= VAD_MAX_MS
    return state["speech_ms"] + state["silence_ms"] >= VAD_MAX_MS

SAKURA_BASE = os.environ.get("SAKURA_BASE", "https://api.ai.sakura.ad.jp")
SAKURA_TOKEN = os.environ.get("SAKURA_TOKEN", "")
SAKURA_MODEL = os.environ.get("SAKURA_MODEL", "gpt-oss-120b")
# 本番（さくら）が使えない時に落ちる先。ネットが切れても・トークンが切れても
# 会話を続けるための保険。STT と TTS は既定でローカルなので、LLM だけ用意すれば
# 家の中だけで会話が成立する。空文字にすると無効
FALLBACK_LLM_BASE = os.environ.get("FALLBACK_LLM_BASE", "http://127.0.0.1:11434")
FALLBACK_LLM_MODEL = os.environ.get("FALLBACK_LLM_MODEL", "qwen2.5:3b")
FALLBACK_LLM_TOKEN = os.environ.get("FALLBACK_LLM_TOKEN", "dummy")
# 本番の待ち時間 [s]。落ちる先がある時は長く待たない（待つぶんだけ本体が黙る）。
# 1 発話でツール往復ぶん 2 回叩くので、60s だと最悪 2 分間無言になる
LLM_TIMEOUT = float(os.environ.get("LLM_TIMEOUT", "60"))
# 30 秒は暫定。さくらの実応答時間を測れていないので、短くし過ぎると
# 「動いているのに遅いだけ」の本番を切ってローカルへ落としてしまう
PRIMARY_LLM_TIMEOUT = float(os.environ.get("PRIMARY_LLM_TIMEOUT", "30"))
# 本番が駄目だった後、しばらくは本番を試さずローカルへ直行する [s]。
# 落ちている間ずっと毎回 timeout ぶん待たされるのを防ぐ
PRIMARY_COOLDOWN = float(os.environ.get("PRIMARY_COOLDOWN", "120"))
_primary_down_until = 0.0
SAKURA_STT_MODEL = os.environ.get("SAKURA_STT_MODEL", "")

# stt: sherpa / vosk / whisper / sakura / dry   tts: voicevox / sakura / tone   llm: sakura / dry
LOCAL_STT = ("sherpa", "vosk", "whisper")
MAX_TOOL_ROUNDS = int(os.environ.get("MAX_TOOL_ROUNDS", "3"))
MCP_WAIT = float(os.environ.get("MCP_WAIT", "3.0"))   # ツール一覧を待つ上限 [s]
STT_BACKEND = os.environ.get("STT_BACKEND", "dry")
TTS_BACKEND = os.environ.get("TTS_BACKEND", "tone")
LLM_BACKEND = os.environ.get("LLM_BACKEND", "dry")

VOICEVOX_URL = os.environ.get("VOICEVOX_URL", "http://127.0.0.1:50021")
VOICEVOX_SPEAKER = int(os.environ.get("VOICEVOX_SPEAKER", "3"))  # 3 = ずんだもん ノーマル

UP_RATE = 16000     # 本体 -> サーバー（ファーム固定）
DOWN_RATE = int(os.environ.get("DOWN_RATE", "24000"))
FRAME_MS = 60

SYSTEM_PROMPT = os.environ.get(
    "SYSTEM_PROMPT",
    "あなたは卓上ロボット「スタックちゃん」です。短く親しみやすく話します。"
    "天気や機体の操作は、推測せず必ずツールを使って答えます。"
    "前のやり取りに数値が出ていても、聞かれたらツールを呼び直します。"
    # 作り話が多い（実機 2026-11-01:「得点テーマは BAY STAR POWER」、歌って
    # いないのに「流しています！」）
    "ツールで確かめていないこと（曲名・歌詞・成績・出来事など）は作らず、"
    "分からないと正直に言います。ただし知識の質問は、分からないと言う前に search_web で調べます。"
    "歌は sing_cheer_song が ok を返した時だけ歌えます。"
    "発話の先頭の丸括弧はその発話の時刻です。"
    "この時刻を応答に書き写してはいけません（時刻を聞かれた時だけ答えます）。",
)
# 読み上げる文の数と長さの上限。システム文で頼むのではなく code 側で切る
# 6 文でも足りない（2026-08-03 の応援歌は 9 行あり、締めの「かっとばせー！」
# が落ちた）。2 文だと網羅した答えが 1 項目で終わる（同日 12:42 の実機は
# get_sky の答えが「日の出は、04:52 頃です。」で終わり、日の入りと月齢が
# 落ちた。同じ履歴の再現で本文 215 字 → 読み上げ 51 字）。声の長さを
# 決めているのは字数の方なので、文の数はそれを邪魔しない位置まで広げる
MAX_SENTENCES = int(os.environ.get("MAX_SENTENCES", "12"))
# 答えの 1 文目がこれより遅いなら、先に「ちょっと待ってね」と言って間を空けない
# （普段は話し終わりから 1.4 秒・認識 0.3 秒を引くと 1.1 秒。遅い回だけ言う）
THINK_SEC = float(os.environ.get("THINK_SEC", "1.8"))
THINK_FILLERS = ("確認してるよ、ちょっと待ってね。", "いま調べてるよ、少し時間かかるよ。",
                 "うーんと、ちょっと待ってね。")
# まだ答えが出なければ、調べ終わるまで豆知識で間をつなぐ（データは取らない・手元の文だけ）
# （user 2026-11-14「確認してるよ、ちょっと時間かかるよ、それまで豆知識、とか、適当に話せばいい」）
# 🔴 足すときは確かな話だけ。1 文は読点ごとに短く
TRIVIA = (
    "横浜スタジアムは、1978年にできたんだよ。",
    "横浜の港は、1859年に開港したんだよ。",
    "ベイスターズは、1998年と2024年に日本一になったよ。",
    "野球のボールの縫い目は、108個あるんだって。",
    "富士山の高さは、3776メートルだよ。",
    "タコの心臓は、3つあるんだって。",
    "キリンの首の骨の数は、人と同じ7個なんだって。",
    "シロクマの毛の下の皮膚は、黒いんだって。",
    "金星は、地球と逆向きに自転しているんだよ。",
    "地球から月までは、およそ38万キロメートルだよ。",
    "ハチミツは腐りにくくて、とても長く保存できるんだって。",
    "ペンギンは鳥だけど、空は飛べないんだよね。",
    "雷が光ってから音が聞こえるまでの秒数で、だいたいの距離が分かるよ。",
    "バナナは、植物の分け方だとベリーの仲間なんだって。",
)
TRIVIA_WAIT_SEC = float(os.environ.get("TRIVIA_WAIT_SEC", "2.0"))
_trivia_at = [random.randrange(len(TRIVIA))]


def next_trivia(first: bool) -> str:
    """順番に 1 つ（同じ話を続けない）。"""
    i = _trivia_at[0] % len(TRIVIA)
    _trivia_at[0] += 1
    return ("待ってる間に豆知識。" if first else "もう一つ。") + TRIVIA[i]
# 字数を広げたのは、網羅した答え（燃油サーチャージの全方面で 177 字、
# 渡航情報の世界集計で 79 字）が途中で切れないため
MAX_REPLY_CHARS = int(os.environ.get("MAX_REPLY_CHARS", "240"))
# 直前に調べた「いつの天気か」を Device-Id ごとに覚える時間 [s]。
# 省略形の追い質問（「じゃあ鳥取は？」）で引き継ぐためだが、長く持つと
# 何十分も前の「明日」を新しい質問に継いでしまうので会話の間だけにする
WHEN_TTL = float(os.environ.get("WHEN_TTL", "180"))
when_store = {}            # device_id -> (調べた時刻, when)


def remembered_when(device_id):
    """少し前に調べた「いつの天気か」。古ければ忘れる。"""
    hit = when_store.get(device_id)
    if not hit:
        return None
    if time.time() - hit[0] > WHEN_TTL:
        when_store.pop(device_id, None)
        return None
    return hit[1]


# 会話の続きを保つ時間 [s]。本体は一区切りごとに WebSocket を切るので、
# 接続をまたいで履歴を持たないと毎回はじめましての会話になる
HISTORY_TTL = float(os.environ.get("HISTORY_TTL", "1800"))
# 保持するメッセージ数。ツール往復も履歴に残すので、天気のような
# ツールを使う発話は 1 往復で 4 件（user / assistant+tool_calls / tool /
# assistant）消費する。以前と同じ体感の長さを保つため 10 から広げた。
HISTORY_TURNS = int(os.environ.get("HISTORY_TURNS", "20"))


def system_prompt() -> str:
    """システム文は固定にする（現在時刻をここに入れない）。

    tools はテンプレート上システム文の後ろに描画されるので、ここが発話ごとに
    変わると tools 約 250 トークンごとプロンプトキャッシュが捨てられる。
    RPi5 + qwen2.5:3b の実測で LLM 1 往復が 35s と 7.8s に分かれた
    （再利用トークン 96 対 360）。時刻は stamped_user() で発話側へ添える。
    """
    return SYSTEM_PROMPT


def stamped_user(text: str) -> dict:
    """ユーザー発話に、それを言われた時刻を添えた履歴エントリを作る。

    末尾へ足すだけなのでキャッシュ済みの接頭辞を壊さない。過去の発話も
    言われた時刻を保ったまま残るので「さっき」の解釈にも使える。
    """
    return {"role": "user",
            "content": "（" + server_tools.jst_stamp() + "）" + text}


# ---- 音声ユーティリティ ------------------------------------------------
def pcm_to_wav(pcm: bytes, rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


def wav_to_pcm(data: bytes):
    with wave.open(io.BytesIO(data), "rb") as w:
        return w.readframes(w.getnframes()), w.getframerate(), w.getnchannels(), w.getsampwidth()


def resample_linear(pcm: bytes, src_rate: int, dst_rate: int) -> bytes:
    """16bit mono の線形補間リサンプル。audioop 非依存（3.13 で削除されるため）。"""
    if src_rate == dst_rate:
        return pcm
    n = len(pcm) // 2
    if n == 0:
        return b""
    src = struct.unpack("<%dh" % n, pcm)
    m = max(1, int(n * dst_rate / src_rate))
    out = []
    ratio = (n - 1) / (m - 1) if m > 1 else 0.0
    for i in range(m):
        pos = i * ratio
        j = int(pos)
        frac = pos - j
        a = src[j]
        b = src[j + 1] if j + 1 < n else a
        out.append(int(a + (b - a) * frac))
    return struct.pack("<%dh" % m, *out)


def tone_pcm(rate: int, seconds=0.6, freq=660.0) -> bytes:
    n = int(rate * seconds)
    vals = []
    for i in range(n):
        env = min(1.0, i / (rate * 0.02), (n - i) / (rate * 0.05))
        vals.append(int(8000 * env * math.sin(2 * math.pi * freq * i / rate)))
    return struct.pack("<%dh" % n, *vals)


# ---- 外部サービス ------------------------------------------------------
class ChatHTTPError(RuntimeError):
    """chat completions が 200 以外を返した。status で切り分けるため型を持つ。"""

    def __init__(self, status, body):
        RuntimeError.__init__(self, "chat %d: %s" % (status, str(body)[:300]))
        self.status = status


# 「向こう側の都合」で失敗した時だけ落ちる。400/404/422 は自分の組み立てが
# 悪いので、ローカルへ投げ直しても同じように失敗する＝そのまま上げる
FALL_BACK_ON_STATUS = (401, 402, 403, 408, 425, 429, 500, 502, 503, 504)


def should_fall_back(e) -> bool:
    if isinstance(e, ChatHTTPError):
        return e.status in FALL_BACK_ON_STATUS
    # 接続不能・名前解決不能・timeout 等はネット側の問題なので落ちる
    return True


# gpt-oss は答える前に考える（analysis）。既定の考える量（medium）だと
# 最初の 1 文まで中央 1.24 秒・道具ありで 2.67 秒かかる（本番 11 月）。
# 卓上の短い会話には low で足りる。受け付けない API なら外して送り直す
REASONING_EFFORT = os.environ.get("LLM_REASONING_EFFORT", "low")
_effort_refused = set()        # reasoning_effort を弾いた base


async def chat_once(session: aiohttp.ClientSession, history, tools,
                    base: str, model: str, token: str,
                    timeout: float = None, on_delta=None) -> dict:
    """reasoning_effort を付けて叩き、弾かれたら外して叩き直す。"""
    if REASONING_EFFORT and base not in _effort_refused:
        try:
            return await _chat_once(session, history, tools, base, model,
                                    token, timeout, on_delta,
                                    effort=REASONING_EFFORT)
        except ChatHTTPError as e:
            # Ollama は「does not support thinking」と返す
            low = str(e).lower()
            if e.status not in (400, 422) or not (
                    "reasoning" in low or "thinking" in low):
                raise
            log.warning("%s は reasoning_effort を受け付けないので外す: %s",
                        base, str(e)[:160])
            _effort_refused.add(base)
    return await _chat_once(session, history, tools, base, model, token,
                            timeout, on_delta)


async def _chat_once(session: aiohttp.ClientSession, history, tools,
                     base: str, model: str, token: str,
                     timeout: float = None, on_delta=None,
                     effort: str = None) -> dict:
    """OpenAI 互換の chat completions を 1 回叩き、assistant メッセージを返す。

    tool_calls を落とさないよう、本文の文字列ではなく message 辞書を返す。

    on_delta を渡すと**流しながら**受け取る（本文の欠片が届くたびに呼ぶ）。
    返す形は流さない時と同じなので、呼び出し側の作りは変わらない。
    """
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": system_prompt()}] + history,
        "temperature": 0.7,
        # gpt-oss 系は tools 付きだと思考（analysis チャネル）にもトークンを使い、
        # 200 だと本文が空のまま length で切れることがある（probe_followup で実測）。
        # 400 でも足りない時があり、2026-08-03 06:54 の実機は本文が
        # 「…天気：晴れ時々くもり 最高気温」で終わってそのまま読み上げた。
        # さくらはリクエスト数課金なので上げてもコストは変わらない。
        "max_tokens": int(os.environ.get("LLM_MAX_TOKENS", "800")),
        "stream": on_delta is not None,
    }
    if effort:
        payload["reasoning_effort"] = effort
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    headers = {"Authorization": "Bearer " + token,
               "Content-Type": "application/json", "Accept": "application/json"}
    async with session.post(base + "/v1/chat/completions", json=payload,
                            headers=headers,
                            timeout=aiohttp.ClientTimeout(
                                total=timeout or LLM_TIMEOUT)) as r:
        if on_delta is None:
            body = await r.json()
            if r.status != 200:
                raise ChatHTTPError(r.status, body)
            choice = body["choices"][0]
            msg = choice["message"]
            if choice.get("finish_reason") == "length" and msg.get("content"):
                msg["content"] = trim_incomplete_tail(msg["content"])
            return msg
        if r.status != 200:
            raise ChatHTTPError(r.status, await r.json())
        msg, finish = await _read_stream(r, on_delta)
        if finish == "length" and msg.get("content"):
            msg["content"] = trim_incomplete_tail(msg["content"])
        return msg


async def _read_stream(r, on_delta):
    """server-sent events を読んで (assistant メッセージ, 終わり方) を返す。

    本文は欠片が届くたびに on_delta へ渡す。道具呼び出しは欠片で届くので
    番号ごとに継ぎ足す（名前は 1 回、引数は少しずつ来る）。
    """
    msg = {"role": "assistant", "content": "", "tool_calls": []}
    finish = None
    async for raw in r.content:
        line = raw.decode("utf-8", "replace").strip()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            break
        try:
            obj = json.loads(data)
        except ValueError:
            log.warning("読めない欠片: %r", data[:120])
            continue
        ch = (obj.get("choices") or [{}])[0]
        delta = ch.get("delta") or {}
        if ch.get("finish_reason"):
            finish = ch["finish_reason"]
        text = delta.get("content") or ""
        if text:
            msg["content"] += text
            await on_delta(text)
        for tc in delta.get("tool_calls") or []:
            i = int(tc.get("index") or 0)
            while len(msg["tool_calls"]) <= i:
                msg["tool_calls"].append(
                    {"id": "", "type": "function",
                     "function": {"name": "", "arguments": ""}})
            slot = msg["tool_calls"][i]
            if tc.get("id"):
                slot["id"] = tc["id"]
            fn = tc.get("function") or {}
            if fn.get("name"):
                slot["function"]["name"] = fn["name"]
            if fn.get("arguments"):
                slot["function"]["arguments"] += fn["arguments"]
    if not msg["tool_calls"]:
        msg.pop("tool_calls")
    return msg, finish


class SentenceFeed:
    """流れてくる本文を、読み上げられる文に切って渡す。

    生成の**途中で**読み上げを始めるための係。全部そろってから
    shorten_reply で削るのと同じ形になるよう、ここでも
      * 言い直しを畳む（dedupe_sentences。応援歌など verbatim は畳まない）
      * 文の数（MAX_SENTENCES）と字数（MAX_REPLY_CHARS）で打ち切る
      * 最初のかたまりだけ読点で割る（quicken_first）
    を通す。完結していない末尾は、**1 文も出していない時だけ**出す
    （trim_incomplete_tail と同じ考え＝答えが丸ごと消えるのを避ける）。
    """

    def __init__(self, queue):
        self.q = queue
        self.buf = ""
        self.said = []
        self.chars = 0
        self.verbatim = False
        self.closed = False

    async def add(self, delta: str):
        self.raw = getattr(self, "raw", "") + delta   # 再生試験（replay_log.py）用
        self.buf += delta
        while not self.closed:
            # 改行も文の切れ目にする。表や箇条書きには句点が無く、全部そろうまで
            # 黙っていた（実機 2026-11-14「今日の株価」で 7 秒黙った）
            m = re.search("[。．！？!?\n]", self.buf)
            if not m:
                return
            s, self.buf = self.buf[:m.end()], self.buf[m.end():]
            if s.endswith("\n"):
                self.by_line = True
                s = self._table_line(s.strip())
                if not s:
                    continue
            await self._emit(s)

    def _table_line(self, line: str) -> str:
        """表の 1 行を読める形にする。見出し行（次が --- の行）は読まない。"""
        if "|" not in line:
            head, self.head = getattr(self, "head", ""), ""
            if not line:
                return head + "。" if head else ""
            return (head + "。" if head else "") + line
        cells = [c.strip() for c in line.strip("|").split("|")]
        if all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c):
            self.head = ""                    # 区切り行＝前の行は見出しだった
            return ""
        head, self.head = getattr(self, "head", ""), "、".join(c for c in cells if c)
        if not head:
            return ""                         # 次の行を見て見出しか決める
        return head + "。"

    async def _emit(self, s: str):
        s = clean_reply(s)
        if not s or not SPEAKABLE_RE.search(s):
            return
        if (len(self.said) >= MAX_SENTENCES
                or self.chars >= MAX_REPLY_CHARS):
            self.closed = True
            return
        if not self.verbatim and len(dedupe_sentences(
                self.said + [s])) == len(self.said):
            return                        # 前に言ったのと同じ
        self.said.append(s)
        self.chars += len(s)
        parts = quicken_first([s]) if len(self.said) == 1 else [s]
        for p in parts:
            await self.q.put(p)

    async def close(self):
        """流し終わり。言いかけの末尾を必要なら出して、終わりを知らせる。"""
        tail = self.buf.strip()
        self.buf = ""
        if getattr(self, "by_line", False) and not self.closed:
            # 行で区切って読んできた（表・箇条書き）なら最後の行も 1 行ぶん
            tail = self._table_line(tail) + self._table_line("")
        if tail and (not self.said or getattr(self, "by_line", False)) and not self.closed:
            await self._emit(tail)
        elif tail:
            log.info("言いかけの %d 字は読まない: %r", len(tail), tail[:40])
        await self.q.put(None)


async def _aiter(items):
    for x in items:
        yield x


async def _aiter_queue(q, first=None):
    """待ち行列から文を取り出す。None が来たら終わり。"""
    if first is not None:
        yield first
    while True:
        s = await q.get()
        if s is None:
            return
        yield s


def trim_incomplete_tail(text: str) -> str:
    """生成が上限で切れた時、言いかけの最後の一片を落とす。

    2026-08-03 06:54 の実機は「…最高気温」で終わり、その語をそのまま
    読み上げた。完結した文が 1 つでもあれば、そこまでを答えにする。
    1 つも無い時は落とすと答えが消えてしまうので、そのまま読む
    （切れた事実はログに残す）。
    """
    cut = max(text.rfind(c) for c in "。．！？!?")
    if cut < 0:
        log.warning("生成が上限で切れた（完結した文が無いのでそのまま読む）: %r",
                    text[-30:])
        return text
    tail = text[cut + 1:].strip()
    if tail:
        log.warning("生成が上限で切れたので言いかけの %d 字を落とす: %r",
                    len(tail), tail[:40])
    return text[:cut + 1]


async def sakura_chat(session: aiohttp.ClientSession, history, tools=None,
                      on_delta=None) -> dict:
    """まず本番へ。向こうの都合で駄目ならローカルの小さいモデルへ落ちる。

    ネットが切れても・トークンが切れても黙り込まないようにするための保険。
    落ちた事実はログに残す（黙って別のモデルで答えると原因が追えない）。
    """
    global _primary_down_until
    usable = bool(FALLBACK_LLM_BASE) and FALLBACK_LLM_BASE != SAKURA_BASE
    if usable and time.time() < _primary_down_until:
        # 直前に駄目だったので本番は試さない（待ち時間ぶん黙るのを避ける）
        return await chat_once(session, history, tools, FALLBACK_LLM_BASE,
                               FALLBACK_LLM_MODEL, FALLBACK_LLM_TOKEN,
                               on_delta=on_delta)
    try:
        msg = await chat_once(session, history, tools,
                              SAKURA_BASE, SAKURA_MODEL, SAKURA_TOKEN,
                              PRIMARY_LLM_TIMEOUT if usable else LLM_TIMEOUT,
                              on_delta=on_delta)
        server_tools.count_llm_request()
        if _primary_down_until:
            log.info("本番 LLM (%s) が戻りました", SAKURA_MODEL)
            _primary_down_until = 0.0
        return msg
    except Exception as e:
        if not usable or not should_fall_back(e):
            raise
        _primary_down_until = time.time() + PRIMARY_COOLDOWN
        log.warning("本番 LLM (%s) が使えないのでローカル (%s) へ切り替えます"
                    "（%.0f 秒は本番を試しません）: %s",
                    SAKURA_MODEL, FALLBACK_LLM_MODEL, PRIMARY_COOLDOWN, e)
        msg = await chat_once(session, history, tools, FALLBACK_LLM_BASE,
                              FALLBACK_LLM_MODEL, FALLBACK_LLM_TOKEN,
                              on_delta=on_delta)
        log.info("ローカル LLM (%s) で応答しました", FALLBACK_LLM_MODEL)
        return msg


async def sakura_stt(session: aiohttp.ClientSession, pcm: bytes) -> str:
    url = SAKURA_BASE + "/v1/audio/transcriptions"
    form = aiohttp.FormData()
    form.add_field("file", pcm_to_wav(pcm, UP_RATE),
                   filename="a.wav", content_type="audio/wav")
    if SAKURA_STT_MODEL:
        form.add_field("model", SAKURA_STT_MODEL)
    headers = {"Authorization": "Bearer " + SAKURA_TOKEN}
    async with session.post(url, data=form, headers=headers,
                            timeout=aiohttp.ClientTimeout(total=90)) as r:
        body = await r.json()
        if r.status != 200:
            raise RuntimeError("sakura stt %d: %s" % (r.status, body))
        return (body.get("text") or "").strip()


async def voicevox_tts(session: aiohttp.ClientSession, text: str, base: str, headers=None):
    headers = headers or {}
    async with session.post(base + "/audio_query", params={"text": text, "speaker": VOICEVOX_SPEAKER},
                            headers=headers, timeout=aiohttp.ClientTimeout(total=60)) as r:
        if r.status != 200:
            raise RuntimeError("voicevox audio_query %d: %s" % (r.status, await r.text()))
        query = await r.json()
    async with session.post(base + "/synthesis", params={"speaker": VOICEVOX_SPEAKER},
                            json=query, headers=headers,
                            timeout=aiohttp.ClientTimeout(total=120)) as r:
        if r.status != 200:
            raise RuntimeError("voicevox synthesis %d: %s" % (r.status, await r.text()))
        wav = await r.read()
    pcm, rate, ch, width = wav_to_pcm(wav)
    if ch != 1 or width != 2:
        raise RuntimeError("unexpected wav: ch=%d width=%d" % (ch, width))
    return resample_linear(pcm, rate, DOWN_RATE)


# Open JTalk は読点・句点の無い長い連続（呼気段落）が約 30 字を超えると、
# 時間長モデルが壊れて音素が引き伸ばされ「スローモーション」になる
# （2026-08-01 実測: 28字 0.19s/字 -> 30字 0.35 -> 36字 0.52。無音でなく有音が
# 伸びる。実機で user が体感した「たまに遅い」の正体）。読点を機械的に足しても
# 位置が語境界でないと直らない（「教えても、らえると」で実測 17.6s のまま）ので、
# テキストごと分けて別々に合成する。分ければ切り方が多少悪くても各片は正常な速さ。
OJT_MAX_MORA = int(os.environ.get("OJT_MAX_MORA", "30"))
# 🔴 2026-08-02 訂正: 破綻はモーラ数では決まらない。統制実験で
# 「あさひ」×10（読点なし 30 モーラ）は 0.122 秒/モーラで健全なのに、
# 実文「何か聞きたいことややってほしいことがあれば教えてください」は
# 29 モーラで 0.235、「春のことでも他に…くださいね。」は 0.358 に落ちる。
# 同じ文に読点を 1 つ入れるだけで 0.127 へ戻る＝語の並びしだいで
# 時間長モデルが壊れる。閾値では予測できないので、合成してから
# 実測の速さを見て、遅ければ分け直す（下の openjtalk_tts）。
# 健全は 0.118〜0.136、破綻は 0.235 以上（実測）。境目はこの間に置く
OJT_BAD_PACE = float(os.environ.get("OJT_BAD_PACE", "0.17"))
# 短い片は分け直しても直しようが無いので測っても使わない
OJT_RESPLIT_MIN_MORA = int(os.environ.get("OJT_RESPLIT_MIN_MORA", "12"))
# 分け直すときの目安。元の片より短くしないと同じ結果になる
OJT_RESPLIT_STEP = float(os.environ.get("OJT_RESPLIT_STEP", "0.6"))
OJT_RESPLIT_ROUNDS = int(os.environ.get("OJT_RESPLIT_ROUNDS", "2"))
# Open JTalk は合成のたびに前 0.41 秒・後 0.58 秒ほどの無音を必ず付ける。
# 文ごとに合成するので短い返事ほど無音の比率が上がり（実測で 27〜56%）、
# 特に最後の文が間延びして聞こえる。切り詰めてから短い間だけ足し直す。
# パディングは真の無音ではなく微小ノイズを含む（振幅 20〜50）ので、
# しきい値は 50 より上に置く。弱い子音（「ふ」の頭・「した」の尻）は
# 振幅 50〜100 で出るため、これより下げると語を削る。
OJT_TRIM_LEVEL = int(os.environ.get("OJT_TRIM_LEVEL", "60"))
OJT_KEEP_HEAD = float(os.environ.get("OJT_KEEP_HEAD", "0.02"))
OJT_KEEP_TAIL = float(os.environ.get("OJT_KEEP_TAIL", "0.08"))
OJT_END_PAUSE = float(os.environ.get("OJT_END_PAUSE", "0.12"))
# 会話の声を、本体のスピーカーで歌と同じ大きさに聞かせるための整形
# （_shape_for_speaker）。実測値の根拠はその関数の説明を見る
OJT_SPK_HPF = float(os.environ.get("OJT_SPK_HPF", "400"))    # ここ以下を落とす
OJT_SPK_TARGET = float(os.environ.get("OJT_SPK_TARGET", "3200"))  # 可聴帯の目標
OJT_SPK_PEAK = float(os.environ.get("OJT_SPK_PEAK", "30000"))     # 割れない上限
OJT_COMP_TARGET = float(os.environ.get("OJT_COMP_TARGET", "6000"))
OJT_COMP_MAX = float(os.environ.get("OJT_COMP_MAX", "3.0"))
# 読みが遅くないかを毎回ログに出す（診断用。既定は出さない）。
OJT_LOG_PACE = os.environ.get("OJT_LOG_PACE", "") not in ("", "0")
OJT_SMALL_KANA = "ぁぃぅぇぉゃゅょゎヵヶァィゥェォャュョヮっッ"
OJT_PAUSES = "、。！？!?"
OJT_PARTICLES_2 = ("ので", "から", "けど")
OJT_PARTICLES_1 = "はがをにでともへかや"


def _avoid_mid_token(s: str, cut: int) -> int:
    """語境界が見つからず字数で切る時、数字や英字の途中で切らないよう戻す。

    「29」を「2」「9」に割ると読みそのものが壊れる（実際に踏んだ）。
    """
    def kind(c):
        if not c:
            return ""
        if c.isdigit() or c in ".,%〜～":
            return "n"          # 数と範囲・単位記号（26.2〜32.1 を割らない）
        if c.isascii() and c.isalpha():
            return "a"          # 英字
        if "ァ" <= c <= "ヺ" or c == "ー":
            return "k"          # カタカナ（外来語は 1 語）
        if "一" <= c <= "鿕" or c in "々〆":
            return "j"          # 漢字（熟語は 1 語）
        return ""               # 平仮名・記号はここでは守らない

    def same_token(a, b):
        x, y = kind(a), kind(b)
        if not x or not y:
            return False
        # 「26.2 度」「89%」のように数のうしろに単位が付く形も 1 語として扱う
        return x == y or (x == "n" and y == "j")

    i = cut
    while i > 1 and same_token(s[i - 1:i], s[i:i + 1]):
        i -= 1
    # i まで戻って境界が語の途中でなくなったならそこが正解。
    # 全部が数字などで最後まで途中のままなら None（＝切らない）。
    # 「29」を「2」「9」に割ると読みそのものが壊れるので、
    # 間延びより読みの正しさを優先する。
    return i if not same_token(s[i - 1:i], s[i:i + 1]) else None



def _is_hira(ch: str) -> bool:
    return "ぁ" <= ch <= "ん"



_DIGIT_MORA = {"0": 2, "1": 2, "2": 1, "3": 2, "4": 2,
               "5": 1, "6": 2, "7": 3, "8": 3, "9": 2}
_UNIT_MORA = (0, 2, 2, 2)      # 一 / 十 / 百 / 千（ジュウ・ヒャク・センとも 2）
_ZEN2HAN = str.maketrans(
    "０１２３４５６７８９．％" + "".join(chr(c) for c in range(0xFF21, 0xFF3B))
    + "".join(chr(c) for c in range(0xFF41, 0xFF5B)),
    "0123456789.%" + "".join(chr(c) for c in range(65, 91))
    + "".join(chr(c) for c in range(97, 123)))
# 英字 1 文字の読み。既定は 2 モーラ（エー・ビー…）、長いものだけ明記
_LETTER_MORA = {"h": 3, "r": 3, "w": 4, "x": 3, "z": 3}


def _num_mora(s: str) -> int:
    """数字の読みが何モーラかを数える。3000 は 4（さんぜん）、
    2996 は 13（にせんきゅうひゃくきゅうじゅうろく）。"""
    if "." in s:
        head, _, tail = s.partition(".")
        return (_num_mora(head) + 2
                + sum(_DIGIT_MORA.get(c, 2) for c in tail))
    if s.startswith("0") and len(s) > 1:
        return sum(_DIGIT_MORA.get(x, 2) for x in s)   # ゼロゼロナナ
    digits = s.lstrip("0")
    if not digits:
        return 2                       # ゼロ
    total = 0
    while digits:
        group, digits = digits[-4:], digits[:-4]
        for i, c in enumerate(reversed(group)):
            if c == "0":
                continue
            head = 0 if (c == "1" and i) else _DIGIT_MORA.get(c, 2)
            total += head + _UNIT_MORA[i]
        if digits:
            total += 2                 # 万・億（マン / オク）
    return total


def _mora_est(text: str) -> int:
    """読み上げが何モーラになるかの見積り。合成せずに長さを測るため。

    伸びるかどうかを決めるのは句読点で切れた 1 かたまりのモーラ数で、
    字数ではない（実測: 33 モーラまで 0.12〜0.15 秒/モーラ、
    35 モーラ以上は 0.24〜0.48 に落ちる）。"""
    text = text.translate(_ZEN2HAN)   # 全角の数字も同じに読む
    total, i = 0, 0
    while i < len(text):
        c = text[i]
        if c.isdigit():
            j = i
            while j < len(text) and (text[j].isdigit() or (
                    text[j] == "." and j + 1 < len(text)
                    and text[j + 1].isdigit())):
                j += 1
            total += _num_mora(text[i:j])
            i = j
            continue
        if c in OJT_SMALL_KANA:
            pass                       # 拗音・促音は数えない（音素に母音が無い）
        elif c == "%":
            total += 5                 # パーセント
        elif "ぁ" <= c <= "ん" or "ァ" <= c <= "ヶ" or c == "ー":
            total += 1
        elif c.isascii() and c.isalpha():
            total += _LETTER_MORA.get(c.lower(), 2)
        elif "一" <= c <= "鿕" or c in "々〆":
            total += 2                 # 漢字は音読み 2 モーラを目安
        i += 1
    return total


def _mora_prefix(s: str, limit: int) -> int:
    """先頭から limit モーラに収まる文字数。"""
    for i in range(1, len(s) + 1):
        if _mora_est(s[:i]) > limit:
            return i - 1
    return len(s)


def split_long_runs(text: str, limit: int = None):
    """呼気段落が OJT_MAX_MORA を超えないよう、語境界らしい所でテキストを分ける。

    一文字助詞は直後が平仮名だと語中の可能性が高い（「教えてもらえる」の「も」）
    ので、直後が漢字・カタカナ等のときだけ切る。
    """
    limit = OJT_MAX_MORA if limit is None else max(4, limit)
    sep = chr(0)
    out = []
    for run in re.split("([" + OJT_PAUSES + "])", text):
        if run in OJT_PAUSES or _mora_est(run) <= limit:
            out.append(run)
            continue
        s = run
        while _mora_est(s) > limit:
            n = _mora_prefix(s, limit)
            window = s[:n]
            cut = -1
            for p in OJT_PARTICLES_2:
                i = window.rfind(p)
                if i > 3:
                    cut = max(cut, i + len(p))
            for p in OJT_PARTICLES_1:
                i = window.rfind(p)
                while i > 3:
                    nxt = s[i + 1:i + 2]
                    if nxt and not _is_hira(nxt):
                        cut = max(cut, i + 1)
                        break
                    i = window.rfind(p, 0, i)
            if cut < 0:
                cut = _avoid_mid_token(s, n)
            if not cut:
                break       # 切り所が無い。読みを壊すより長いまま出す
            out.append(s[:cut] + sep)
            s = s[cut:]
        out.append(s)
    return [seg for seg in "".join(out).split(sep) if seg]


# Open JTalk（軽量 TTS）。VOICEVOX より桁で速い（RPi5 実測 0.27 秒 / 文、RTF≈0.06）。
# user 判断（2026-07-31）で速さ優先の既定に採用。声は nitech の男声。
OPENJTALK_BIN = os.environ.get("OPENJTALK_BIN", "open_jtalk")
OPENJTALK_DIC = os.environ.get(
    "OPENJTALK_DIC", "/var/lib/mecab/dic/open-jtalk/naist-jdic")
OPENJTALK_VOICE = os.environ.get(
    "OPENJTALK_VOICE",
    "/usr/share/hts-voice/nitech-jp-atr503-m001/nitech_jp_atr503_m001.htsvoice")


async def _synth_checked(text: str, rounds: int = OJT_RESPLIT_ROUNDS):
    """1 片を合成し、読みが遅ければ短く分け直してから合成し直す。

    どこで壊れるかは語の並びしだいで、モーラ数からは予測できない
    （OJT_BAD_PACE のコメント参照）。合成は速い（RTF≈0.06）ので、
    測ってから直す方が閾値を当てにするより確実で、余計な分割も増えない。
    """
    pcm, pace = await _openjtalk_once(text, want_rate=True)
    mora = _mora_est(text)
    if (pace is None or pace <= OJT_BAD_PACE or rounds <= 0
            or mora < OJT_RESPLIT_MIN_MORA):
        return [pcm]
    limit = max(4, int(mora * OJT_RESPLIT_STEP))
    segs = split_long_runs(text, limit)
    if len(segs) < 2:
        # 切り所が無い。分け直せないので、そのまま出す（読みは壊れるが無音よりよい）
        log.warning("読みが遅いが分けられない（%.3f 秒/モーラ）: %s", pace, text[:30])
        return [pcm]
    log.info("読みが遅いので %d 片に分け直す（%.3f 秒/モーラ）: %s",
             len(segs), pace, text[:30])
    out = []
    for seg in segs:
        out.extend(await _synth_checked(seg, rounds - 1))
    return out


def _hipass(a, fc, order=2):
    """fc 以下を落とす（周波数側で掛ける。scipy を入れずに済ませる）。"""
    import numpy as np
    n = len(a)
    f = np.fft.rfftfreq(n, 1.0 / DOWN_RATE)
    with np.errstate(divide="ignore", invalid="ignore"):
        h = (f ** order) / (f ** order + float(fc) ** order)
    h[0] = 0.0
    return np.fft.irfft(np.fft.rfft(a) * h, n)


def _audible_rms(a):
    """スピーカーが鳴らせる帯（500〜4000Hz）の実効値。聞こえの大きさの物差し。"""
    import numpy as np
    n = len(a)
    f = np.fft.rfftfreq(n, 1.0 / DOWN_RATE)
    band = np.fft.rfft(a) * ((f >= 500) & (f < 4000))
    return float(np.sqrt((np.fft.irfft(band, n) ** 2).mean()))


def _autolevel(a):
    """ゆっくりした自動音量。小さい所だけ持ち上げ、大きい所は 1 倍のまま。

    枠 20ms の実効値を 150ms でならしてから掛ける（速く掛けると 1 語ごとに
    音量が波打つ）。無音を持ち上げて雑音を出さないよう、静かすぎる枠は
    さわらない。
    """
    import numpy as np
    f = max(1, int(DOWN_RATE * 0.02))
    n = len(a) // f
    if n < 2:
        return a
    env = np.sqrt((a[: n * f].reshape(n, f) ** 2).mean(axis=1))
    w = max(1, int(0.15 / 0.02))
    k = np.ones(w) / w
    sm = np.convolve(np.maximum(env, 1.0), k, mode="same")
    g = np.where(sm < 300.0, 1.0,
                 np.clip(OJT_COMP_TARGET / sm, 1.0, OJT_COMP_MAX))
    g = np.convolve(g, k, mode="same")
    gg = np.repeat(g, f)
    if len(gg) < len(a):
        gg = np.concatenate([gg, np.full(len(a) - len(gg), gg[-1])])
    return a * gg[:len(a)]


def _shape_for_speaker(pcm: bytes) -> bytes:
    """本体の小さいスピーカーで、歌と同じ大きさに聞こえるように整える。

    user 様に「歌は大きくて聞きやすいのに会話の声は小さい」と 2 度言われた
    （2026-08-08）。実効値をそろえても直らなかったので中身を測ったところ、
    **鳴っている帯がまるで違った**:
      歌（VOICEVOX 女声）  … 500Hz 以上に 90% 以上
      会話（Open JTalk 男声）… 500Hz 未満に 73〜84%（1.5kHz 以上はほぼ皆無）
    本体のスピーカーは小さく低音を鳴らせないので、同じ実効値でも会話だけ
    聞こえない。そこで
      1. 400Hz 以下を落とす（鳴らない音でピーク（=上げられる余地）を埋めない）
      2. ゆっくりした自動音量で小さい所を持ち上げる
      3. 歌と同じ**可聴帯（500〜4000Hz）の実効値**になるまで上げる（割れない
         ようピークで頭打ち）
    実測: 可聴帯 964〜1467 → 2484〜3020（歌は 2946〜3192）。
    OJT_SPK_HPF=0 で無効。
    """
    if OJT_SPK_HPF <= 0 or len(pcm) < 4 or len(pcm) % 2:
        return pcm
    import numpy as np
    a = np.frombuffer(pcm, dtype=np.int16).astype(np.float64)
    if _audible_rms(a) < 50.0:
        return pcm                       # 無音・雑音だけの断片はさわらない
    a = _autolevel(_hipass(a, OJT_SPK_HPF))
    cur = _audible_rms(a)
    peak = float(np.abs(a).max())
    if cur < 1.0 or peak < 1.0:
        return pcm
    gain = min(OJT_SPK_TARGET / cur, OJT_SPK_PEAK / peak)
    return np.clip(a * gain, -32768.0, 32767.0).astype(np.int16).tobytes()


async def openjtalk_tts(text: str) -> bytes:
    """長い呼気段落を分けて合成し、間に短い無音を挟んで繋ぐ（スローモーション対策）。

    あわせて、合成器が毎回付ける前後の無音（前 0.41 秒・後 0.58 秒ほど）を
    落とす。文ごとに合成するので、短い返事ほど無音の比率が上がり
    （実測で全体の 27〜56%）、特に最後の文が間延びして聞こえるため。
    """
    parts = []
    for seg in split_long_runs(text):
        parts.extend(await _synth_checked(seg))
    gap = bytes(2 * int(DOWN_RATE * 0.12))
    joined = gap.join(_trim_silence(p) for p in parts)
    joined = _shape_for_speaker(joined)
    return joined + bytes(2 * int(DOWN_RATE * OJT_END_PAUSE))


def _quiet_at(pcm: bytes, target: int, seek: int, win: int):
    """target 標本の近くで、いちばん静かな所の標本位置を返す。無ければ None。

    合成音は読点・句点で振幅がほぼ 0 まで落ちる。そこを選んで切れば、
    間に割り込み用の窓を挟んでも聞こえ方が変わらない。逆にどこも鳴って
    いる（None）なら切らない＝語の途中で切って途切れさせない。
    """
    lo = max(0, target - seek)
    hi = min(len(pcm) // 2 - win, target + seek)
    if hi <= lo:
        return None
    best, best_rms = None, None
    step = max(1, win // 3)
    for pos in range(lo, hi + 1, step):
        r = frame_rms(pcm[pos * 2:(pos + win) * 2])
        if best_rms is None or r < best_rms:
            best, best_rms = pos, r
    if best is None or best_rms > BARGE_PAUSE_RMS:
        return None
    return best + win // 2


def split_for_barge(pcm: bytes):
    """割り込みを聞く窓を挟めるよう、静かな所で音を切り分ける。"""
    if not BARGE_IN:
        return [pcm]
    win = int(DOWN_RATE * 0.06)
    seek = int(DOWN_RATE * BARGE_SEEK_SEC)
    target = int(DOWN_RATE * BARGE_MIN_SEC)
    out, rest = [], pcm
    # 端に短い切れ端が残らないよう、1.5 倍以上あるときだけ切る
    while len(rest) / 2 / DOWN_RATE >= BARGE_MIN_SEC * 1.5:
        cut = _quiet_at(rest, target, seek, win)
        if cut is None:
            break
        out.append(rest[:cut * 2])
        rest = rest[cut * 2:]
    out.append(rest)
    return out


def _trim_silence(pcm: bytes) -> bytes:
    """前後の無音を落とす。合成器が足す固定の間を消すのが狙い。"""
    if len(pcm) % 2:
        return pcm          # 16bit として読めない列は触らない
    a = array.array("h")
    a.frombytes(pcm)
    lvl = OJT_TRIM_LEVEL
    head = next((i for i, v in enumerate(a) if abs(v) > lvl), None)
    if head is None:
        return pcm          # 全部無音なら触らない
    tail = len(a) - next(i for i, v in enumerate(reversed(a)) if abs(v) > lvl)
    head = max(0, head - int(DOWN_RATE * OJT_KEEP_HEAD))
    tail = min(len(a), tail + int(DOWN_RATE * OJT_KEEP_TAIL))
    return a[head:tail].tobytes()


async def _openjtalk_once(text: str, want_rate: bool = True):
    """Open JTalk で合成し、(音声, 秒/モーラ) を返す。

    stdin からテキストを読み -ow のファイルへ書く。

    パイプ受け（-ow /dev/stdout）は環境依存なので一時ファイルで受ける。
    """
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
        out = f.name
    trace = out + ".trace"
    extra = ["-ot", trace] if want_rate else []
    try:
        proc = await asyncio.create_subprocess_exec(
            OPENJTALK_BIN, "-x", OPENJTALK_DIC, "-m", OPENJTALK_VOICE,
            "-ow", out, *extra,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE)
        _, err = await asyncio.wait_for(
            proc.communicate(text.encode("utf-8")), timeout=30)
        if proc.returncode != 0:
            raise RuntimeError("open_jtalk exit %d: %s"
                               % (proc.returncode,
                                  err.decode("utf-8", "replace")[:200]))
        wav = open(out, "rb").read()
        pace = _trace_pace(trace) if want_rate else None
    finally:
        for path in (out, trace):
            try:
                os.unlink(path)
            except OSError:
                pass
    pcm, rate, ch, width = wav_to_pcm(wav)
    if ch != 1 or width != 2:
        raise RuntimeError("unexpected wav: ch=%d width=%d" % (ch, width))
    down = resample_linear(pcm, rate, DOWN_RATE)
    if OJT_LOG_PACE and pace is not None:
        log.info("読み %.3f 秒/モーラ: %s", pace, text[:24])
    # 返り値は常に (音声, 秒/モーラ)。呼び出し側で型が変わらないようにする
    return down, pace


_VOWELS = set("aiueoAIUEON")


def _trace_pace(path: str):
    """音素の時刻から「1 モーラあたり何秒か」を出す。読めなければ None。"""
    try:
        raw = open(path, encoding="utf-8", errors="replace").read()
        body = raw.split("[Output label]")[1].split("[Global parameter]")[0]
    except (OSError, IndexError):
        return None
    total, mora = 0.0, 0
    for line in body.strip().splitlines():
        m = re.match(r"^(\d+) (\d+) \S+?\-([^\+]+)\+", line)
        if not m:
            continue
        phone = m.group(3)
        if phone in ("sil", "pau"):
            continue
        total += (int(m.group(2)) - int(m.group(1))) / 1e7
        if phone in _VOWELS:
            mora += 1
    return (total / mora) if mora >= 4 else None


async def synthesize(session, text: str) -> bytes:
    if TTS_BACKEND == "voicevox":
        return await voicevox_tts(session, text, VOICEVOX_URL)
    if TTS_BACKEND == "openjtalk":
        return await openjtalk_tts(text)
    if TTS_BACKEND == "sakura":
        return await voicevox_tts(session, text, SAKURA_BASE + "/tts/v1",
                                  {"Authorization": "Bearer " + SAKURA_TOKEN})
    return tone_pcm(DOWN_RATE)


def split_sentences(text: str):
    """読み上げ用に文へ割る。短い断片は前の文にくっつける。

    ただし先頭の文だけは短くてもくっつけない。合成時間は文の長さに
    ほぼ比例するので、「了解です！」を後ろの長文と合体させると
    初音がその分（実測で 6 秒）遅れる。先頭が短いのはむしろ好都合。
    """
    parts = [s.strip() for s in re.split("(?<=[。．！？!?])", text) if s.strip()]
    out = []
    for s in parts:
        if len(out) > 1 and len(out[-1]) < 8:
            out[-1] = out[-1] + s
        else:
            out.append(s)
    return out or [text.strip() or "..."]


# 初音を早く出すため、最初に合成するかたまりはこの字数を目安に短くする
FIRST_CHUNK_CHARS = int(os.environ.get("FIRST_CHUNK_CHARS", "12"))

# 音になる文字（かな・漢字・英数）を含むか。絵文字や記号だけのかたまりを
# open_jtalk に渡すと「No phoneme」で合成ごと失敗する（2026-07-31 実測）
SPEAKABLE_RE = re.compile(r"[ぁ-んァ-ヶー一-龠a-zA-Z0-9０-９]")


def quicken_first(sentences):
    """最初のかたまりだけ読点で割って短くする（初音を早く鳴らすため）。

    VOICEVOX の合成時間は文の長さにほぼ比例する（RPi5 実測 RTF≈1.3〜1.6）。
    第一文が 20 字あると初音まで 5 秒かかる（2026-07-31 実機で実測）。
    後続のかたまりは再生中に裏で合成が進むので長いままでよい。
    """
    if not sentences or len(sentences[0]) <= FIRST_CHUNK_CHARS:
        return sentences
    first = sentences[0]
    cut = first.find("、", 2, FIRST_CHUNK_CHARS + 4)
    if cut < 0:
        return sentences
    return [first[:cut + 1], first[cut + 1:]] + list(sentences[1:])


async def transcribe(session, pcm: bytes) -> str:
    if STT_BACKEND in LOCAL_STT:
        t0 = time.monotonic()
        text = await local_stt.transcribe(STT_BACKEND, pcm, UP_RATE)
        secs = len(pcm) / 2 / UP_RATE
        took = time.monotonic() - t0
        # 渡した長さ（切り出したあと）も出す。遅いときに「認識器が遅い」のか
        # 「無駄に長いものを渡している」のかを、後からログで切り分けるため
        kept = local_stt.last_kept_sec()
        log.info("stt(%s) %.2fs audio (渡した %.2fs) in %.2fs (rtf %.2f): %s",
                 STT_BACKEND, secs, kept, took, took / max(secs, 1e-6), text)
        return text
    if STT_BACKEND == "sakura":
        return await sakura_stt(session, pcm)
    return "（ドライラン: 音声 %.1f 秒を受信しました）" % (len(pcm) / 2 / UP_RATE)


# 「◯◯の応援歌を歌って」と頼まれたか。道具が呼ばれなかった時の保険に使う
# 「度会の歌歌って」のように「の歌」とだけ言うことも多い（実機 2026-10-31）
SING_ASK_RE = re.compile(r"(.{1,12}?)\s*の\s*(?:応援歌|おうえんか|応歌|歌|うた)")
# 認識が選手名を別の言葉に聞き違える（実機 2026-11-01: 度会→「待たない」
# 「また来年」、筒香→「不都合」「不合」）。「◯◯の応援／歌」の形の時だけ直す
# （ふだんの「また来年」まで度会にしない）
HEARD_NAMES = {"待たない": "度会", "また来年": "度会", "渡会": "度会",
               "わたらい": "度会", "不都合": "筒香", "不合": "筒香",
               "つつごう": "筒香", "筒郷": "筒香"}
HEARD_RE = re.compile(r"(%s)(?=\s*の\s*(?:応援|おうえん|応歌|歌|うた))"
                      % "|".join(map(re.escape, HEARD_NAMES)))


def fix_heard_names(text: str) -> str:
    return HEARD_RE.sub(lambda m: HEARD_NAMES[m.group(1)], text or "")
# 歌を用意できているのに「歌えない」と言う矛盾（実機 2026-08-08 22:00）
NEGATIVE_SONG_RE = re.compile(r"見つから|歌えな|ありません|見つけられ")
SING_VERB_RE = re.compile(r"歌|うた|唄")


def sing_request_name(text: str):
    """「◯◯の応援歌 …歌って」なら選手名らしき部分を返す。違えば None。"""
    m = SING_ASK_RE.search(text or "")
    if not m:
        return None
    rest = text[m.end():]
    return m.group(1).strip() if SING_VERB_RE.search(rest) else None


TOOL_TAG_RE = re.compile(r"</?tool_call>|</?function_call>|</?tool_response>",
                         re.IGNORECASE)
TOOL_KEY_RE = re.compile(r"\"(?:name|arguments|parameters)\"\s*:")
# システム文の「分からないと正直に言います」を、そのまま声に出した（実機 2026-12-30）
HONEST_RE = re.compile(r"[分わ]からないと[、\s]*正直に(?:お?伝えし?ます|お?答えし?ます|言います)(?:ね|よ)?")
# 発話へ添えた時刻（server_tools.jst_stamp の形）を、そのまま返答に書き写して
# くることがある。読み上げても邪魔なので落とす。jst_stamp の形だけを狙う
# （年・曜日・時刻はどれも欠けうるが、括弧の中が日時だけの場合に限る）
STAMP_ECHO_RE = re.compile(
    r"[（(]\s*(?:\d{4}\s*年\s*)?\d{1,2}\s*月\s*\d{1,2}\s*日\s*"
    r"(?:[（(][^（()）]{1,4}[）)]\s*)?"
    r"(?:\d{1,2}\s*時\s*\d{1,2}\s*分?\s*)?[）)]"
    r"|[（(]\s*\d{1,2}\s*時\s*\d{1,2}\s*分\s*[）)]"
    # gpt-oss-120b は「(20:23)」のようなコロン形式で書き写す（2026-07-31 実測）
    r"|[（(]\s*\d{1,2}:\d{2}(?::\d{2})?\s*[）)]"
    # 「(2026-07-31 21:27)」の日付形式も書き写す（2026-07-31 実機会話で実測。
    # 日付の数字列が VOICEVOX に渡ると合成が数秒延びて読み上げも長くなる）
    r"|[（(]\s*\d{4}[-/.]\d{1,2}[-/.]\d{1,2}(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?\s*[）)]")
FALLBACK_REPLY = "うまく答えられませんでした。もう一度お願いします。"
NEWLINES = chr(10) + chr(13)
# 行頭の箇条書き・見出し記号（読み上げると邪魔になる）
BULLET_RE = re.compile("(?m)^[ 　]*(?:[-*+#>]+[ 　]+|・[ 　]*|[0-9]+[.)][ 　]+)")


def _drop_tool_json(text: str) -> str:
    """釣り合いの取れた {...} のうち、ツール呼び出しらしいものを丸ごと落とす。

    入れ子があるので正規表現ではなく括弧を数えて切り出す。
    """
    out = []
    i = 0
    while i < len(text):
        if text[i] != "{":
            out.append(text[i])
            i += 1
            continue
        depth = 0
        j = i
        while j < len(text):
            if text[j] == "{":
                depth += 1
            elif text[j] == "}":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        if depth != 0:
            # 閉じていない = 生成が途中で切れた。以降は捨てる
            break
        block = text[i:j + 1]
        if not TOOL_KEY_RE.search(block):
            out.append(block)
        i = j + 1
    return "".join(out)


# 生成側は数字や英語の周りに空白を入れてくる（実測「3 000 回」「1 か月」
# 「さくらの AI Engine の」）。合成器はそこで切って読むため
# 「さん ゼロゼロゼロ かい」「いち かげつ」になる。読み上げる前に詰める。
_SP = "[ 　 \t]"
_JA = "ぁ-ゖァ-ヺー一-鿕々〆"
NUM_SPACE_RE = re.compile(r"(?<=\d)" + _SP + r"+(?=[\dA-Za-z])")
# 詰めるのは数字・英字の「直後」だけ。日本語の直後の空白は箇条書きや
# 見出しの区切りとして意味があり（「晴れです 32度です」）、消すと繋がる
JA_SPACE_RE = re.compile("(?<=[0-9A-Za-z])" + _SP + "+(?=[" + _JA + "])")
# 綴りのままでは 1 文字ずつ読まれて聞き取れない語だけ読みを指定する
# （実測 Engine -> イーエヌジーアイエヌイー）
# 接客の決まり文句は卓上ロボットの喋り方として不自然（実機 2026-08-02 の
# 「残りは約2989回です！ご利用ありがとうございます」）。システム文で禁じると
# ツール選択が落ちるため（実測 25〜26/27 → 23/27 が 2 回）code 側で落とす
CLOSERS = ("ご利用ありがとうございます", "ご利用ありがとうございました",
           "またのご利用をお待ちしております", "お役に立てれば幸いです",
           "お役に立てて嬉しいです")
CLOSER_RE = re.compile("(?:" + "|".join(CLOSERS) + r")[。．！？!?]?")
# 綴りだけの括弧書きは落とす。合成器は NASDAQ を「ナスダック」と読むので
# 「ナスダック（NASDAQ）」が 2 回になり、単位も「0.8 m/s」が「エム エス」
# になる（実測）。日本語を含む括弧書き（7月31日の終値 など）は残す
PAREN_RE = re.compile(r"[（(][^（()）]*[）)]")
JA_CHAR_RE = re.compile("[" + "ぁ-ゖァ-ヺ一-鿕" + "]")
# 記号の読み。℃ は「ど シー」と読まれてしまう（実測 28℃ -> にじゅうはちどシー）
SYMBOL_READ = (("℃", "度"), ("°C", "度"), ("㎡", "平方メートル"))
EMPHASIS_RE = re.compile(r"\*{1,2}|__")
# 生成が箇条書き・表のような書き方をすると、区切りが空白とコロンだけになり
# 読点が 1 つも無いまま 50 モーラを超える（実機 2026-08-03 の天気「最高気温：
# 26.2 度 最低気温：22.9 度 …」）。読点が無いと切り所も無く、字数で切るので
# 「現|在」「55|%」のように語の途中で切れて途切れ途切れに聞こえた。
# 声に出す前に区切りを読点へ直す（消すと語が繋がるので「詰める」ではない）
LIST_COLON_RE = re.compile("(?<=[" + _JA + "）)])[：:]" + _SP + "*")
# 言い切りの後ろのコロンまで「〜は、」にすると「こんな感じですは、」に
# なる（2026-08-03 の燃油サーチャージ全方面の再現で実測）。言い切りと
# 閉じ括弧の後ろは句点にして、そこで文を閉じる
DECL_END_RE = re.compile("(?:です|ます|でした|ました|だった|である|ですね|ますね|だよ|だね|だよね|よ|ね)$")
# 生成が固有名詞を書き崩すことがある（2026-08-03 実機の
# 「ナスディック総合指数」「カンボジ国」）。読みでなく綴りの取り違えで、
# 声にすると別の語に聞こえるので、聞いて分かる形に戻す
MISWRITTEN = (("ナスディック", "ナスダック"), ("カンボジ国", "カンボジア"),
              ("応歌", "応援歌"),
              # 「応歌援歌」と書かれると上の置換で「応援歌援歌」に
              # なる（実機 2026-08-08）。畳むのはこの綴りだけ
              ("応援歌援歌", "応援歌"))


def _colon_to_pause(m) -> str:
    head = m.string[:m.start()]
    if DECL_END_RE.search(head):
        return "。"
    # 閉じ括弧の後ろに「は、」を付けると「〜片道）は、」になる。
    # 句点にすると一覧の途中で文が切れる（実測「（中国・香港・台湾など）。
    # 15,400円」）ので、間だけ空ける
    return "、" if head.endswith(("）", ")")) else "は、"
# 絵文字は読み上げられない（読まれても意味が無い）
EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF"
                      "\uFE0F\u20E3\u2190-\u21FF\u2300-\u23FF]")
READ_AS = [
    ("AI Engine", "エーアイエンジン"),
    ("Open JTalk", "オープンジェイトーク"),
    ("Raspberry Pi", "ラズベリーパイ"),
    ("Wi-Fi", "ワイファイ"),
    # 選手名の「名」は Open JTalk が誤読する（実測 2026-08-08:
    # 隆輝→タカテル・泰輝→ヤスシテル・琢真→ミガクシン・敬斗→タカシト・
    # 竜拓→リュウタク・敏郎→トシオ・昂希→ノボルノゾミ・神里→カミサト。
    # user 様が実機で「読み方」と指摘）。読みは npb.jp 選手ページの
    # 公式ふりがな（石上は「いしかみ」が公式）
    ("度会隆輝", "わたらいりゅうき"),
    ("石上泰輝", "いしかみたいき"),
    ("林琢真", "はやしたくま"),
    ("森敬斗", "もりけいと"),
    ("柴田竜拓", "しばたたつひろ"),
    ("宮﨑敏郎", "みやざきとしろう"),
    ("梶原昂希", "かじわらこうき"),
    ("神里和毅", "かみざとかずき"),
]


def fix_reading(text: str) -> str:
    """読みが崩れる書き方を直す。空白を詰め、綴りでは読めない語を仮名にする。"""
    for word, kana in READ_AS:
        body = r"\s+".join(re.escape(w) for w in word.split())
        # 前後が日本語なら空白ごと置き換える。そこを残すと合成器が
        # 間を空けて読む（ニュース見出しの区切りの空白は残したいので
        # 日本語どうしの空白を一律に詰めることはしない）
        pat = ("(?:(?<=[" + _JA + r"])\s+)?" + body
               + r"(?:\s+(?=[" + _JA + "]))?")
        text = re.sub(pat, kana, text, flags=re.IGNORECASE)
    text = EMPHASIS_RE.sub("", text)
    for sym, kana in SYMBOL_READ:
        text = text.replace(sym, kana)
    text = PAREN_RE.sub(
        lambda m: m.group(0) if JA_CHAR_RE.search(m.group(0)) else "",
        text)
    text = CLOSER_RE.sub("", text)
    text = NUM_SPACE_RE.sub("", text)
    text = JA_SPACE_RE.sub("", text)
    text = EMOJI_RE.sub("", text)
    text = MARKUP_RE.sub("", text)
    text = drop_latin_heavy(text)
    for wrong, right in MISWRITTEN:
        text = text.replace(wrong, right)
    return LIST_COLON_RE.sub(_colon_to_pause, text)


# 生成が下書き（英語の思考メモ）を本文に出すことがある（実機 2026-08-08
# 15:33 に 32.2 秒ぶん）。読み上げは英字を 1 文字ずつ読むので実害が大きい。
# **閾値は実データで決めた**: 過去の返事を文に割った 2,065 件のうち英字が
# 30% 以上なのは 2 件だけで、どちらもこの暴走。まともな文の最大は 0.27
LATIN_HEAVY = 0.30
LATIN_MIN_CHARS = 12                      # 短い相づち（OK! 等）は巻き込まない
_LATIN_RE = re.compile(r"[A-Za-z]")
# 下書きに混じる飾り（コード柵・区切り線・引用記号）は読み上げても意味が無い
MARKUP_RE = re.compile(r"(?m)^\s*(?:```.*|-{3,}|={3,}|>+\s?)\s*$|```")


def drop_latin_heavy(text: str) -> str:
    """英字ばかりの文を落とす（日本語で話す前提の道具なので下書きと見なす）。"""
    out = []
    for part in re.findall(r"[^。！？!?\n]+[。！？!?]?", text or ""):
        body = re.sub(r"\s", "", part)
        if len(body) >= LATIN_MIN_CHARS and body:
            if len(_LATIN_RE.findall(body)) / len(body) >= LATIN_HEAVY:
                continue
        out.append(part)
    return "".join(out).strip()


# 生成が壊れると省略記号などの羅列を返す（実機 2026-08-02 10:29、gpt-oss が
# 「緑が \\ ………」と点線 90 字超を返し、そのまま合成された。195 応答中 1 回）。
# 省略記号・バックスラッシュ・不可視文字が空白を挟んで 5 個以上続いたら
# 応答ごと捨てて空を返し、呼び出し側の FALLBACK_REPLY に合流させる
_GARB = r"(?:[…‥\\\u200b\u200c\u200d\ufeff]|\.{2,})"
DEGENERATE_RE = re.compile(_GARB + r"(?:\s*" + _GARB + r"){4,}")
# 演出の「……」は 1 個に畳む。不可視文字とバックスラッシュは常に落とす
# 制御文字（生成の末尾に NUL が付くことがある・実機 2026-11-28）も落とす
INVISIBLE_RE = re.compile("[\u200b\u200c\u200d\ufeff\\\\\x00-\x08\x0b-\x1f\x7f]")
ELLIPSIS_RUN_RE = re.compile(r"(?:[…‥]|\.{2,})(?:\s*(?:[…‥]|\.{2,}))+")


def clean_reply(text) -> str:
    """ツール呼び出しの断片を読み上げさせない。

    生成が max_tokens で切れるとツール呼び出しが壊れ、閉じタグや JSON の
    かけらが本文に残る（qwen2.5:3b の実測で本文が "</tool_call>" だけに
    なった）。そのまま合成すると意味のない音を読み上げるので落とす。
    どのモデルでも起きうるので、バックエンドに関係なく通す。
    """
    text = TOOL_TAG_RE.sub("", text or "")
    text = STAMP_ECHO_RE.sub("", text)
    # 箇条書きや見出しの記号は読み上げても意味が無い。改行も声には出ない
    text = BULLET_RE.sub("", text)
    text = re.sub("[" + NEWLINES + "]+", " ", text)
    text = _drop_tool_json(text)
    # 壊れた JSON の落ち穂（対応の取れない括弧）は読み上げても無意味
    text = re.sub(r"[{}\[\]]", "", text)
    # 壊れた生成（点線の羅列）は応答ごと捨てる。空になった応答は
    # 呼び出し側が FALLBACK_REPLY（もう一度お願いします）に置き換えて読む
    if DEGENERATE_RE.search(text):
        return ""
    # 文字化け（U+FFFD）の混じった文は読めない。Open JTalk が落ちて黙る間が空いた
    # （実機 2026-11-28「今の主なニュースは… 譽�…」）。その文だけ捨てる
    if "\ufffd" in text:
        log.warning("文字化けの文は読まない: %r", text[:40])
        return ""
    text = HONEST_RE.sub("分からないです", text)
    text = INVISIBLE_RE.sub("", text)
    text = ELLIPSIS_RUN_RE.sub("…", text)
    text = fix_reading(text)
    return re.sub(r"[ 	]+", " ", text).strip()


def plain_sentences(text: str):
    """文の数を数えるための素直な分割（読み上げ用の塊 split_sentences とは別物）。

    split_sentences は 8 字未満の断片を前の文へくっつけるので、
    「晴れです。32度です。」が 1 塊になり文数として使えない。
    """
    return [s for s in re.split("(?<=[。．！？!?])", text or "") if s.strip()]


def dedupe_sentences(parts):
    """同じ内容の言い直しは 1 回だけ読む。

    実機 2026-08-02 で「S&P 500は現在、約 7,490 ポイントです。
    S&P 500は今、約 7,490 ポイントです！」と 2 回続けて読み上げた。"""
    out = []
    for s in parts:
        body = s.strip()
        if not body:
            continue
        if any(difflib.SequenceMatcher(None, body, o).ratio() > 0.7
               for o in out):
            continue
        out.append(body)
    return out


# 返ってきた言葉をそのまま読む道具。繰り返しを畳むと中身が壊れる
VERBATIM_TOOLS = {"get_cheer_song"}
# 結果をモデルに書き直させず、そのまま読んで答えにする道具。
# ニュースの見出しを言い換えさせると中身を作った（実機 2026-11-28 09:40
# 「ICC（国際刑事警察）」＝正しくは国際刑事裁判所）。もう一度聞く往復も省ける
# 電車も同じ。都営しか取れていないのに「京急は通常通り」と言った（本番 2026-12-24）
# 株価も同じ。言い換えで日付と前日比が落ちた（本番 2026-12-26）
READ_AS_IS_TOOLS = {"get_news", "get_train", "get_stock_price"}


def shorten_reply(text: str, verbatim: bool = False) -> str:
    """読み上げる長さを code 側で切る。

    「2 文以内」をシステム文で頼むと、その指示ぶんだけツール選択が弱くなる
    （qwen2.5:3b 実測: 指示なし 呼び出し 7/9、指示ありの長いシステム文 1/9）。
    形は code で守る方が確実で、プロンプトも短く保てる。
    """
    parts = plain_sentences(text)
    if not verbatim:
        parts = dedupe_sentences(parts)
    text = "".join(parts[:MAX_SENTENCES])
    if len(text) > MAX_REPLY_CHARS:
        head = text[:MAX_REPLY_CHARS]
        cut = max(head.rfind("、"), head.rfind("。"))
        # 区切りが早すぎる位置なら、そこで切ると意味が残らないので字数で切る
        text = head[:cut + 1] if cut >= MAX_REPLY_CHARS // 2 else head + "。"
    return text.strip()


async def respond_feeding(session, history, tools, call_tool, feed):
    """respond を包み、**どう終わっても**待ち行列に終わりを知らせる。

    知らせ忘れると、読み上げ側が次の文を待ったまま止まる。
    """
    try:
        return await respond(session, history, tools=tools,
                             call_tool=call_tool, feed=feed)
    finally:
        await feed.close()


async def respond(session, history, tools=None, call_tool=None, feed=None):
    """LLM に投げる。tool_calls が返ったら本体の MCP ツールを実行して結果を戻す。

    返り値は (最終文, 途中のツール往復)。ツール往復を履歴へ残さないと、
    次の省略形の追い質問（「じゃあ鳥取はどう？」）でモデルがツールを
    呼び直さない。qwen2.5:3b の実測では数値の作り話か「まだ調べてません」に
    なった。文脈にツールを使った跡が見えている必要がある。
    """
    if LLM_BACKEND != "sakura":
        return "ドライランです。音声の往復だけ確認しています。", []
    msgs = list(history)
    trace = []
    verbatim = False
    lyrics = None        # 歌詞の道具が返した本文（読むべきもの）
    sang = False         # 歌を用意できた。この後の本文は読まない
    wiki = ""            # Wikipedia で調べられたら、答えの前に一言そえる
    for turn in range(MAX_TOOL_ROUNDS):
        # feed があれば流しながら受け取る（1 文できた時点で読み上げが始まる）。
        # 歌詞を受け取った後の番は流さない＝読む前に歌詞が入っているか確かめる
        # 歌を用意できた後の番も流さない。本文が「牧牧が　Okay!」のような崩れた
        # 文になることがあり、それが歌の前に読まれた（実機 2026-11-01 20:10）。
        # 歌の前の一言は呼び出し側が「◯◯の応援歌を歌うね。」に決めて言う
        stream = feed is not None and lyrics is None and not sang
        # 最後の番は道具を渡さず、手元の結果で答えさせる。同じ道具を 3 回呼んで、結果が
        # あるのに「うまく答えられませんでした」で終わった（本番 2026-12-24）
        last = turn == MAX_TOOL_ROUNDS - 1 and turn > 0
        msg = await sakura_chat(session, msgs, None if last else tools,
                                on_delta=feed.add if stream else None)
        calls = msg.get("tool_calls") or []
        if not calls or call_tool is None:
            content = msg.get("content")
            if lyrics is not None and not calls:
                if not has_lyrics(content, lyrics):
                    # 歌詞を受け取ったのに「どうぞ！」とだけ返すことがある
                    # （本番 2026-11-01 09:59）。道具の本文をそのまま読む
                    log.info("返事に歌詞が無いので道具の歌詞を読む: %r",
                             (content or "")[:60])
                    content = lyrics
                if feed is not None:
                    await feed.add(clean_reply(content))
            reply = shorten_reply(clean_reply(content), verbatim)
            if not reply:
                log.warning("空の応答（本文=%r）",
                            (msg.get("content") or "")[:120])
                reply = FALLBACK_REPLY
            return wiki + reply, trace
        for c in calls:
            if not c.get("id"):
                # id を返さない実装（ローカルのモデル等）がある。空 id を履歴に
                # 残すと、別の API へ送り直した時に弾かれうるのでここで振る
                c["id"] = "call_" + uuid.uuid4().hex[:8]
        step = {"role": "assistant", "content": msg.get("content") or "",
                "tool_calls": calls}
        msgs.append(step)
        trace.append(step)
        for c in calls:
            fn = c.get("function") or {}
            name = fn.get("name") or ""
            args = {}
            broken = False
            try:
                args = json.loads(fn.get("arguments") or "{}")
                broken = not isinstance(args, dict)
            except Exception:
                broken = True
            if broken:
                # 既定の場所・既定の日で黙って答えると、聞かれていないことに
                # 答えることになる。読み直してもらう
                args = {}
                result = ("error: 引数が読み取れませんでした。"
                          "場所と日を入れて呼び直してください")
                log.warning("壊れた引数: %s(%r)", name,
                            (fn.get("arguments") or "")[:120])
            else:
                try:
                    result = await call_tool(name, args)
                except Exception as e:
                    result = "error: %s" % e
            if name == "sing_cheer_song" and str(result).startswith("ok"):
                sang = True
            if name in VERBATIM_TOOLS:
                verbatim = True
                if not str(result).startswith("error"):
                    lyrics = str(result)
                if feed is not None:
                    feed.verbatim = True   # 応援歌は繰り返しも読む
            if (name == "search_web" and not wiki
                    and str(result).startswith("Wikipedia")):
                # 何を元に答えたかを言う（user 2026-12-14「wikiで確認しました、のコメントはすること」）
                wiki = WIKI_NOTE
                if feed is not None:
                    await feed.add(WIKI_NOTE + "\n")
            log.info("tool %s(%s) -> %s", name, args, str(result)[:200])
            out = {"role": "tool", "tool_call_id": c["id"],
                   "content": str(result)}
            msgs.append(out)
            trace.append(out)
        as_is = [str(t.get("content") or "") for t in trace[-len(calls):]]
        if (all((c.get("function") or {}).get("name") in READ_AS_IS_TOOLS
                for c in calls)
                and not any(r.startswith("error") for r in as_is)):
            text = "".join(as_is)
            log.info("道具の結果をそのまま読む: %s", text[:60])
            if feed is not None:
                await feed.add(clean_reply(text) + "\n")
            return shorten_reply(clean_reply(text), True), trace
        if sang:
            # 歌を用意できたら、もう一度モデルに聞かない（その本文は読まずに
            # 「◯◯の応援歌を歌うね。」へ差し替えるので、往復の 1 秒が無駄だった。
            # 実機 2026-11-09 18:02・user 2026-11-14「なんで調べないの？」）
            return "", trace
    return "うまく答えられませんでした。", trace


WIKI_NOTE = "ウィキペディアで確認しました。"


def has_lyrics(reply, lyrics) -> bool:
    """返事が歌詞を読んでいるか。歌詞の最初の行の頭 8 字が入っていれば読んでいる。

    道具の本文は「◯◯の応援歌です。<1 行目>。<2 行目>。…」の形。
    空白・句読点・記号は比べる前に落とす（モデルは区切りを変えて書く）。
    """
    def norm(t):
        return re.sub(r"[\s、。，．,.！!？?「」『』（）()・ー〜～]", "", t or "")
    body = lyrics.split("応援歌です。", 1)[-1]
    first = norm(body.split("。", 1)[0])[:8]
    return bool(first) and first in norm(reply)


def last_user_text(history) -> str:
    """履歴の末尾にある発話の本文。添えた時刻の丸括弧は外す。

    when を発話の言葉から読む（server_tools.when_from_text）ので、
    stamped_user() が付けた時刻がそのまま混ざっていると邪魔になる。
    """
    for m in reversed(history):
        if m.get("role") == "user":
            return STAMP_ECHO_RE.sub("", str(m.get("content") or "")).strip()
    return ""


def trim_history(msgs):
    """直近 HISTORY_TURNS 件へ切り詰める。ただし tool を孤立させない。

    tool メッセージは tool_calls を持つ assistant の直後でなければ
    API 側で 400 になる。切った先頭がその途中なら user まで捨てる。
    """
    msgs = msgs[-HISTORY_TURNS:]
    while msgs and msgs[0].get("role") != "user":
        msgs.pop(0)
    return msgs


# ---- OTA ---------------------------------------------------------------
async def ota_handler(request: web.Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    current = (body.get("application") or {}).get("version") or "0.0.0"
    device_id = request.headers.get("Device-Id", "?")
    log.info("OTA request from %s (version %s)", device_id, current)
    return web.json_response({
        # 現在版と同じ version を返して OTA を走らせない
        "firmware": {"version": current, "url": ""},
        "websocket": {
            "url": "ws://%s:%d/ws" % (PUBLIC_HOST, PORT),
            "token": WS_TOKEN,
            "version": 1,
        },
        "server_time": {
            "timestamp": int(time.time() * 1000),
            "timezone_offset": 540,
        },
    })


# ---- WebSocket ---------------------------------------------------------
async def ws_handler(request: web.Request):
    # compress=False: 組込みの WebSocket クライアントと permessage-deflate の
    # 折衝が食い違うと受信フレームを取り落とすため、圧縮は使わない
    # 🔴 本体は PING に応答しない（WS を自前実装している）。heartbeat=30 だと
    # 15 秒 PONG が無いだけで**こちらから健全な接続を切っていた**（実測
    # 2026-08-08 に 13 回。うち 1 回は音声 4,807 フレームが届いていた最中）。
    # 見張りは切り、切断は本体か TCP に任せる
    ws = web.WebSocketResponse(heartbeat=None, max_msg_size=0, compress=False)
    await ws.prepare(request)
    # 止めるときにこちらから閉じるために覚えておく（on_shutdown）
    request.app["sockets"].add(ws)
    session: aiohttp.ClientSession = request.app["http"]

    device_id = request.headers.get("Device-Id", "?")
    session_id = uuid.uuid4().hex[:16]
    peer = request.transport.get_extra_info("peername") if request.transport else None
    log.info("WS connected device=%s session=%s peer=%s", device_id, session_id, peer)

    decoder = opus_codec.Decoder(UP_RATE, 1)
    encoder = opus_codec.Encoder(DOWN_RATE, 1, FRAME_MS)
    pcm_chunks = []
    hist_store = request.app["histories"]
    muse = request.app["muse"]
    now = time.time()
    for stale in [k for k, v in hist_store.items() if now - v[0] > HISTORY_TTL]:
        hist_store.pop(stale, None)      # 期限切れを残さない
    kept = hist_store.get(device_id)
    history = []
    if kept and time.time() - kept[0] < HISTORY_TTL:
        history = kept[1]
        log.info("restored %d messages of history for %s", len(history), device_id)
    state = {"listening": False, "hello_done": False, "history": history,
             "stream": None, "mcp": None, "mcp_task": None, "task": None,
             "hello_task": None, "auto": False, "last_spoke": 0.0,
             "speech_ms": 0.0, "silence_ms": 0.0, "max_rms": 0.0,
             "listen_evt": asyncio.Event(),
             # この時刻までに話し始めたら、名前なしでも用件として聞く。つながった
             # 直後は「Hi, StackChan」か顔のタップで起こされたばかりなので聞く
             "call_until": time.monotonic() + CALL_WAIT_SEC}

    async def send_json(obj):
        body = json.dumps(obj, ensure_ascii=False)
        # 送った内容を残す（本体が切る直前に何を送ったかの切り分け用）。
        # 音声は別経路（バイナリ）なのでここには出ない
        log.info("-> %s", body[:300])
        await ws.send_str(body)

    async def open_channel(features_mcp: bool):
        """本体へ server hello を返してチャネルを開く。二重には送らない。"""
        if state["hello_done"]:
            return
        state["hello_done"] = True
        await send_json({
            "type": "hello",
            "transport": "websocket",   # この値は本体が厳密に比較する
            "session_id": session_id,
            "audio_params": {"sample_rate": DOWN_RATE,
                             "frame_duration": FRAME_MS},
        })
        if muse_link.enabled():
            state["muse_task"] = asyncio.create_task(muse_voice())
        if not features_mcp:
            return
        mcp = mcp_client.McpSession(send_json)
        state["mcp"] = mcp

        async def _handshake():
            try:
                await mcp.handshake()
            except Exception:
                log.exception("mcp handshake failed")
                state["mcp"] = None
                return
            # 本体の言い分を残す（電池の残量表示が 0% になる件の一次情報。
            # こちらは電源管理チップにも残量計にも書き込んでいない）
            try:
                st = await mcp.call("self.get_device_status", {})
                log.info("本体の状態: %s", str(st)[:400])
            except Exception as e:
                log.info("本体の状態を聞けなかった: %s: %s",
                         type(e).__name__, e)
            # 点けっぱなしの LED を消す。こちらが点けたものはこちらで消す
            if LED_OFF_ON_CONNECT:
                try:
                    await mcp.call("self.robot.set_led_color",
                                   {"red": 0, "green": 0, "blue": 0})
                    log.info("LED を消した（電池を減らさないため）")
                except Exception as e:
                    log.info("LED を消せなかった: %s: %s",
                             type(e).__name__, e)

        state["mcp_task"] = asyncio.create_task(_handshake())

        async def _nudge():
            # 本体が音を送ってこないまま黙る接続がある。読み上げを 1 回鳴らすと
            # 本体は自分から listen start を送ってくるので、それで起こす
            try:
                await asyncio.sleep(WAKE_NUDGE_SEC)
                got = state.get("audio_frames", 0)
                if (WAKE_GREETING and not state.get("heard_any")
                        and got < WAKE_NUDGE_FRAMES and not ws.closed):
                    log.info("音がほとんど来ないので声をかけて起こす"
                             "（届いた %d フレーム）", got)
                    state["no_greet"] = True     # 声はかけた。「はい！」は重ねない
                    await speak(WAKE_GREETING)
                    state["call_until"] = time.monotonic() + CALL_WAIT_SEC
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("起こしの声かけに失敗")

        state["nudge_task"] = asyncio.create_task(_nudge())

    async def hello_grace():
        """本体の hello が届かないまま黙って切られるのを防ぐ保険。

        本体は自分の hello を送ったあと server hello を 10 秒待ち、来なければ
        SERVER_TIMEOUT で切る。往路の hello が落ちるとこちらは何も受け取れず、
        本体だけが待って切れる。少し待って来なければこちらから先に開く。
        現行ファームの hello は必ず mcp を名乗るので、その前提で開く。
        """
        await asyncio.sleep(HELLO_GRACE)
        if state["hello_done"]:
            return
        log.warning("hello が %.1f 秒来ないので server hello を先に送る", HELLO_GRACE)
        try:
            await open_channel(True)
        except Exception:
            log.exception("先出しの server hello に失敗した")

    async def listen_gap(sent: int, t0: float):
        """文の切れ目に、割り込みを聞くための窓を作る。

        戻り値は (割り込まれたか, 新しい t0)。t0 は鳴り終わり待ちの計算に
        使うので、貯まりが空になった時点に取り直す。
        """
        await send_json({"type": "tts", "state": "stop"})
        state["phase"] = "tail"
        # 窓の中だけを測る。聞き始めていない間の speech_ms は前の発話の
        # 残りで、2026-08-03 のログは 0.4 秒の窓に「音声 660ms」と出ていた
        # （聞き始めた時は start_listening が 0 に戻すので、その分は真値）
        state["speech_ms"] = 0.0
        state["max_rms"] = 0.0
        base_frames = state.get("drop_tail", 0)
        evt = state["listen_evt"]
        evt.clear()
        lead = sent * FRAME_MS / 1000.0 - (time.monotonic() - t0)
        # 貯まりの見積り（lead）で窓を開けると空振りする。2026-08-03 の実ログ
        # では、返事の 1 つ目の窓が閉じた 0.5〜1.1 秒あとに本体の listen start
        # が届いていた（t0 を合成の前に取っているので、本体が鳴らし始めるまで
        # の分だけ lead が短い。2 つ目以降は t0 を取り直すので合う）。加えて
        # 本体側にも貯まりがある。見積りではなく合図そのものを待つ
        w0 = time.monotonic()
        try:
            await asyncio.wait_for(evt.wait(),
                                   max(0.0, lead) + BARGE_LISTEN_WAIT)
            came = True
        except asyncio.TimeoutError:
            came = False
        waited = time.monotonic() - w0
        win = 0.0
        if came:
            # 声が立った時点で切り上げる（黙っている時だけ窓いっぱい待つ）
            end = time.monotonic() + BARGE_WINDOW
            while time.monotonic() < end:
                if state.get("speech_ms", 0.0) >= BARGE_SPEECH_MS:
                    break
                await asyncio.sleep(0.02)
            win = time.monotonic() - end + BARGE_WINDOW
        heard = came and state["listening"]
        speech = state.get("speech_ms", 0.0) if heard else 0.0
        log.info("文の切れ目で聞いた（本体が聞き始めた=%s・合図まで %.2f 秒・"
                 "窓 %.2f 秒の音声 %.0fms・最大rms %.0f・"
                 "聞かないまま届いた %d フレーム）",
                 heard, waited, win, speech,
                 state.get("max_rms", 0.0) if heard else 0.0,
                 state.get("drop_tail", 0) - base_frames)
        if heard and speech >= BARGE_SPEECH_MS:
            log.info("読み上げ中に話しかけられたので残りをやめる")
            return True, t0
        if state["listening"]:
            # 続きを流す前に聞くのをやめる（自分の声を拾って往復しないため）
            state["listening"] = False
            pcm_chunks.clear()
            state["stream"] = None
        await send_json({"type": "tts", "state": "start"})
        state["phase"] = "speak"
        # ここで貯まりは空。以後の先行ぶんはこの時点から数え直す
        return False, time.monotonic() - sent * FRAME_MS / 1000.0

    async def ready(pcm):
        """出来上がっている音を、合成と同じ形で渡すための包み。"""
        return pcm

    async def sing_without_llm(asked):
        """「◯◯の応援歌歌って」は LLM を通さずに歌う。歌えなければ False。

        LLM を通すと道具の往復で 2〜6 秒待たせる（本番 11 月の中央 2.67 秒）。
        頼まれ方がはっきりしているので、こちらで道具を呼べば足りる。"""
        ctx2 = {}
        try:
            result = await server_tools.sing_cheer_song(
                session, {"player": asked}, ctx2)
        except Exception as e:
            log.warning("歌を用意できなかった: %s: %s", type(e).__name__, e)
            return False
        song = ctx2.get("song")
        if not song:
            log.info("%s は歌えないので LLM に回す: %s", asked, str(result)[:80])
            return False
        reply = fix_reading("%sを歌うね。"
                            % server_tools.song_label(song["name"]))
        log.info("LLM を通さずに歌う: %s", song["name"])
        log.info("LLM: %s", reply)
        await send_json({"type": "llm", "emotion": "happy", "text": "😀"})
        try:
            await speak(reply)
        finally:
            await sing_song(song)
        state["history"].append({"role": "assistant", "content": reply})
        state["history"] = trim_history(state["history"])
        hist_store[device_id] = (time.time(), list(state["history"]))
        state["last_spoke"] = time.monotonic()
        return True

    async def sing_song(song):
        """応援歌を歌う。合成は重いので別スレッドで回す。"""
        t0 = time.monotonic()
        try:
            pcm, rate = await sing_vv.sing(song["name"], song["notes"],
                                           song["tempo"])
        except Exception:
            log.exception("歌えなかった: %s", song.get("name"))
            return
        pcm = resample_linear(pcm, rate, DOWN_RATE)
        log.info("%s の応援歌を歌う（%.1f 秒・作るのに %.1f 秒）",
                 song["name"], len(pcm) / 2 / DOWN_RATE,
                 time.monotonic() - t0)
        await speak("%sの応援歌" % song["name"], made=pcm)

    async def speak(text: str = "", made: bytes = b"", source=None):
        # 文ごとに合成して送る。次の文は今の文を流している裏で作る（初音までを短く）
        if made:
            # 歌のように先に出来ている音は、文に割らずそのまま流す
            todo = _aiter([text])
        elif source is not None:
            # 生成が流れてくるのに合わせて読む（1 文目が出来た時点で鳴らす）
            todo = source
        else:
            sentences = quicken_first(split_sentences(text))
            # 絵文字・記号だけのかたまりは音にならないので渡さない
            sentences = [s for s in sentences
                         if SPEAKABLE_RE.search(s)] or sentences[:1]
            todo = _aiter(sentences)
        t0 = time.monotonic()
        await send_json({"type": "tts", "state": "start"})
        state["phase"] = "speak"

        async def _next():
            """次の文を待って合成する。もう無ければ (None, b"")。"""
            try:
                s = await todo.__anext__()
            except StopAsyncIteration:
                return None, b""
            try:
                return s, (await ready(made) if made
                           else await synthesize(session, s))
            except Exception:
                # 1 文の合成失敗で残りの読み上げまで道連れにしない
                log.exception("合成に失敗したのでこの文を飛ばす: %s", s[:40])
                return s, b""

        nxt = asyncio.create_task(_next())
        sent = 0
        gap_at = 0      # 最後に窓を開いた時点の送出フレーム数
        first = None
        spoken = []
        while True:
            s, pcm = await nxt
            if s is None:
                break
            # 次の文は今の文を流している裏で用意する（待ちを重ねない）
            nxt = asyncio.create_task(_next())
            spoken.append(s)
            if not pcm:
                continue
            # 🔴 歌は途中で切って割り込みを聞かない。切れ目で歌が止まる上に、
            # その窓で拾った音（歌の残響や周りの声）で残りをやめていた
            # （user 実機 2026-11-06「柴田 最後まで歌わない」＝ 10.3 秒の歌が
            # 6.4 秒で止まった）
            chunks = [pcm] if made else split_for_barge(pcm)
            if len(chunks) > 1:
                log.info("この文を %d 片に分けて、間で割り込みを聞く", len(chunks))
            for chunk in chunks:
                # 長い返事の途中にだけ窓を挟む。短い返事は待てるので挟まない
                if (BARGE_IN and sent
                        and (sent - gap_at) * FRAME_MS / 1000.0
                        >= BARGE_MIN_SEC):
                    barged, t0 = await listen_gap(sent, t0)
                    if barged:
                        return
                    gap_at = sent
                await send_json({"type": "tts", "state": "sentence_start",
                                 "text": s})
                for packet in encoder.encode_stream(chunk):
                    await ws.send_bytes(packet)
                    sent += 1
                    if first is None:
                        first = time.monotonic() - t0
                    await asyncio.sleep(FRAME_MS / 1000 * 0.85)
        await send_json({"type": "tts", "state": "stop"})
        state["phase"] = "tail"
        log.info("spoke %d frames (%.1fs) in %d sentences, first audio %.2fs: %s",
                 sent, sent * FRAME_MS / 1000, len(spoken), first or -1,
                 "".join(spoken))

        # 送り終えても本体はまだ鳴らしている。ここで待たずに聞き直すと
        # 自分の声を拾ってそのまま次の発話として認識してしまう
        # （実測: 「ドライランです」を「トライランです」と認識して往復した）
        playback = sent * FRAME_MS / 1000.0
        wait = playback - (time.monotonic() - t0) + SPEAK_TAIL_SEC
        if wait > 0:
            log.info("読み上げが鳴り終わるまで %.1f 秒待つ", wait)
            await asyncio.sleep(wait)

    async def call_tool(name, args):
        """LLM の関数呼び出しを、サーバー側ツールと本体の MCP ツールへ振り分ける。

        本体側は接続の途中でツール一覧が揃うので、呼ばれた時点の state を見る。
        """
        if server_tools.has(name):
            ctx = {"utterance": last_user_text(state["history"]),
                   "last_when": remembered_when(device_id)}
            result = await server_tools.call(session, name, args, ctx)
            if ctx.get("resolved_when"):
                when_store[device_id] = (time.time(), ctx["resolved_when"])
            if ctx.get("song"):
                # 音は文字で返せないので、返事を言い終わってから歌う
                state["song"] = ctx["song"]
            return result
        mcp = state["mcp"]
        if mcp is None:
            return "error: 本体のツールが使えません"
        return await mcp.call(name, args)

    async def say_plain(text):
        """LLM を通さない、決まった一言。"""
        log.info("ミューズの窓口: %s", text)
        await send_json({"type": "llm", "emotion": "happy", "text": "😀"})
        await speak(fix_reading(text))
        state["last_spoke"] = time.monotonic()

    async def muse_turn(text, loud):
        """話す相手の切り替えと、ミューズあての発話。ここで片づけたら True。

        「ミューズと話す」から「おわり」までの発話は、ふだんの返事を作らずに
        そのままミューズへ送る。返事は遅れて届くので muse_voice が読む。"""
        if not muse.mode_on(device_id):
            if not muse_link.wants_enter(text):
                return False
            if await muse.connected(session):
                muse.enter(device_id)
                await say_plain(muse_link.SAY_ENTER)
                state["call_until"] = time.monotonic() + CALL_WAIT_SEC
            else:
                await say_plain(muse_link.SAY_OFFLINE)
            return True
        if muse_link.wants_exit(text):
            muse.leave(device_id)
            await say_plain(muse_link.SAY_EXIT)
            return True
        if loud < QUIET_RATIO and is_words(text):
            # 外へは送らないが、黙って捨てもしない。Muse の返事のすぐあとの質問が、
            # 小さい声だったために無視された（実機 2026-12-24 22:50）
            log.info("小さな声なのでミューズへは送らず、言い直してもらう"
                     "（閾値の %.1f 倍）: %r", loud, text)
            await say_plain(muse_link.SAY_QUIET)
            return True
        if loud < QUIET_RATIO:
            # 小さな音（テレビや周りの声）の聞き取りは、外へ送らない。ふだんの会話は
            # こちらが話した直後なら小さい声も通すが、ミューズあてでは通さない
            log.info("小さな音なのでミューズへは送らない（閾値の %.1f 倍）: %r",
                     loud, text)
            return True
        log.info("ミューズへ: %s", text)
        res = await muse.send(session, device_id, session_id, text)
        if res == "ok":
            await say_plain(muse_link.SAY_SENT)
        elif res == "offline":
            # つながっていない相手に送り続けない。ふだんの会話へ戻す
            muse.leave(device_id)
            await say_plain(muse_link.SAY_OFFLINE)
        elif res == "busy":
            await say_plain(muse_link.SAY_BUSY)
        else:
            await say_plain(muse_link.SAY_ERROR)
        return True

    async def ask_muse(question, sentences, used, loud):
        """調べても分からなかった質問を、ミューズに聞く。聞けたら言う一言、違えば ""。

        送るのはこの質問の文と、調べた言葉だけ。返事は遅れて届くので muse_voice が読む。"""
        words = [str(a.get("query") or "") for n, a in used if n == "search_web"]
        if (not muse_link.enabled() or not muse_link.ASK or loud < QUIET_RATIO
                or not muse_link.gave_up(sentences, bool(words))):
            return ""
        question = muse_link.with_topic(question, words)
        res = await muse.send(session, device_id, session_id, question, ask=True)
        log.info("分からなかったのでミューズに聞く（%s）: %s", res, question)
        return fix_reading(muse_link.SAY_ASK) if res == "ok" else ""

    async def speak_muse(text, held, asked=False):
        await send_json({"type": "llm", "emotion": "happy", "text": "😀"})
        head = (muse_link.SAY_ASKED if asked
                else muse_link.SAY_HELD if held else "")
        await speak(fix_reading(head) + text)
        state["last_spoke"] = time.monotonic()

    async def muse_voice():
        """ミューズから届いた返事を、この本体で読み上げる（接続ごとに 1 本）。

        読み終える前に接続が切れた返事は預かりへ戻し、次につながった時に読む。
        話しかけられて途中でやめた返事は、渡したものとして戻さない。"""
        muse.claim(device_id, session_id)
        # つながった時の「はい！」と重ならないよう、少し置いてから読み始める
        await asyncio.sleep(CONNECT_ACK_SEC + 0.8)
        while True:
            item = await muse.take(device_id)
            done, job = False, None
            try:
                if not muse.is_reader(device_id, session_id):
                    # 同じ本体が新しくつなぎ直している。読むのは新しい接続
                    return
                # こちらが答えている途中・話しかけられている途中には割り込まない
                talk_since = None
                while True:
                    cur, nudge = state["task"], state.get("nudge_task")
                    hail = state.get("greet_task")
                    busy = ((cur is not None and not cur.done())
                            or (nudge is not None and not nudge.done())
                            or (hail is not None and not hail.done()))
                    if state["auto"]:
                        talking = (state["listening"] and state["speech_ms"] > 0
                                   and state["silence_ms"] < VAD_SILENCE_MS)
                    else:
                        # 押して話す方式には声の切れ目の判定が無い。聞いている間は
                        # 話している途中とみなす（待つ上限は同じ TALK_WAIT）
                        talking = state["listening"]
                    if talking:
                        talk_since = talk_since or time.monotonic()
                        talking = (time.monotonic() - talk_since
                                   < muse_link.TALK_WAIT)
                    else:
                        talk_since = None
                    # 前の読み上げの直後は、本体の「聞き始め」の合図が遅れて届く。
                    # それが読み上げの途中に重なると自分の声を拾うので、少し置く
                    settling = (time.monotonic() - state["last_spoke"]
                                < muse_link.SETTLE_SEC)
                    if not busy and not talking and not settling:
                        break
                    await asyncio.sleep(0.1)
                text = clean_reply(item["text"])
                if not text or not SPEAKABLE_RE.search(text):
                    log.info("ミューズの返事に読める文字が無い: %r",
                             item["text"][:40])
                    text = fix_reading(muse_link.SAY_UNREADABLE)
                # 読む前に聞くのをやめる（自分の声を拾って往復しないため）
                state["listening"] = False
                state["no_greet"] = True
                pcm_chunks.clear()
                state["stream"] = None
                held = item["conn"] != session_id or item.get("again", False)
                log.info("ミューズの返事を読む（%s%d 字）",
                         "預かっていた分・" if held else "", len(text))
                rx0 = state.get("rx", 0)
                job = asyncio.create_task(speak_muse(
                    text, held, item.get("asked", False)))
                state["task"] = job
                if state["auto"]:
                    job.add_done_callback(rearm_listening)
                await asyncio.wait({job})
                # 返事を聞いてすぐ話し返す時は、名前を呼ばなくてよい
                state["call_until"] = time.monotonic() + CALL_WAIT_SEC
                if not job.cancelled() and job.exception() is not None:
                    err = job.exception()
                    if ws.closed or isinstance(err, ConnectionError):
                        # 送っている途中で切れた。この接続ではもう読めない
                        log.info("ミューズの返事を読み終える前に切れた: %s",
                                 type(err).__name__)
                        return
                    # 切れたのではない失敗。同じ返事で何度もつまずかないよう手放す
                    log.error("ミューズの返事を読めなかった: %r", err)
                    done = True
                    continue
                if not job.cancelled():
                    # 本体は読み上げが終わると聞き始めの合図を送ってくる（本番の実測で
                    # 424 回中 424 回が 2.5 秒以内）。何も来なければ、電源が落ちたまま
                    # 残っている接続へ読んだだけなので、届いていないものとして戻す
                    end = time.monotonic() + muse_link.ACK_WAIT
                    while state.get("rx", 0) == rx0 and time.monotonic() < end:
                        await asyncio.sleep(0.1)
                    if state.get("rx", 0) == rx0:
                        log.info("読んだあと本体から何も来ないので、返事を預かりへ戻す")
                        item["again"] = True
                        muse.push(device_id, item, front=True)
                        done = True
                        while state.get("rx", 0) == rx0:
                            await asyncio.sleep(0.5)
                        continue
                done = True      # 読み終えた
            finally:
                if (not done and job is not None and job.done()
                        and not job.cancelled()):
                    # 読み終えたのと同時に接続が閉じた。届いていれば二度読まない
                    if job.exception() is None and state.get("rx", 0) != rx0:
                        done = True
                if not done:
                    if job is not None and not job.done():
                        job.cancel()
                    muse.push(device_id, item, front=True)

    async def handle_utterance(pcm, stream):
        loud = state.get("utt_loud", 99.0)
        if len(pcm) < UP_RATE * 2 * 0.3:
            log.info("utterance too short (%d bytes), ignored", len(pcm))
            return
        try:
            if stream is not None:
                t0 = time.monotonic()
                text = await stream.final()
                log.info("stt(vosk streaming) %.2fs audio, tail %.2fs: %s",
                         len(pcm) / 2 / UP_RATE, time.monotonic() - t0, text)
            else:
                text = await transcribe(session, pcm)
            log.info("STT: %s", text)
            fixed = fix_heard_names(text)
            if fixed != text:
                log.info("聞き違いの選手名を直した: %s", fixed)
                text = fixed
            age = time.monotonic() - state["last_spoke"]
            streak = state.get("filler_streak", 0)
            state["filler_streak"] = streak + 1 if _is_filler(text) else 0
            first = not state.get("heard_any")
            state["heard_any"] = True
            if NAME_REQUIRED:
                called, rest = call_name.split_call(text)
                waiting = state.get("utt_start", 0.0) <= state["call_until"]
                # ミューズとの話をやめる「おわり」は、名前が無くても受ける
                bye = (muse_link.enabled() and muse.mode_on(device_id)
                       and muse_link.wants_exit(text))
                if not called and not waiting and not bye:
                    log.info("名前を呼ばれていないので答えない: %r", text)
                    return
                if called and (not rest or _is_filler(rest)
                               or len(_FILLER_PUNCT.sub("", rest)) <= 1):
                    log.info("名前を呼ばれた: %r", text)
                    await send_json({"type": "stt", "text": text})
                    await speak(CALL_ACK)
                    state["last_spoke"] = time.monotonic()
                    state["call_until"] = time.monotonic() + CALL_WAIT_SEC
                    return
                if called:
                    log.info("名前を呼ばれた。用件: %r", rest)
                    text = rest
                    # 用件が 2 字（「天気」）でも、呼ばれているので答える
                    loud = max(loud, QUIET_RATIO)
                elif not bye and not worth_answering(
                        # 起こされた直後の小さな声の用件は、まだ何も話していなくても聞く
                        text, 0.0 if is_words(text) else age, streak,
                        False, loud):
                    log.info("用件を待っている間の物音には答えない: %r", text)
                    if (first and not state.get("greeted")
                            and not state.get("no_greet")):
                        # 顔をタップした音が「うん」になり、起きた時の「はい！」が
                        # 出なかった（実機 2026-12-24 に 2 回）
                        state["greeted"] = True
                        await speak(CALL_ACK)
                        state["last_spoke"] = time.monotonic()
                        state["call_until"] = time.monotonic() + CALL_WAIT_SEC
                    return
                state["call_until"] = 0.0
            elif not worth_answering(text, age, streak, first, loud):
                log.info("相槌・空認識には返答しない（前回の発話から %.0f 秒・"
                         "声の大きさ 閾値の %.1f 倍）: %r", age, loud, text)
                return
            await send_json({"type": "stt", "text": text})
            if muse_link.enabled() and await muse_turn(text, loud):
                return
            state["history"] = trim_history(state["history"] + [stamped_user(text)])
            mcp = state["mcp"]
            task = state["mcp_task"]
            if mcp is not None and not mcp.tools and task is not None and not task.done():
                # 起動直後に話しかけられた場合、ツール一覧が揃うのを少しだけ待つ
                try:
                    await asyncio.wait_for(asyncio.shield(task), MCP_WAIT)
                except asyncio.TimeoutError:
                    log.warning("mcp handshake still pending, answering without tools")
                mcp = state["mcp"]
            # 同名のツールが 2 つ並ぶと API が弾く。振り分けはサーバー側を先に見るので、
            # 名前が衝突した本体側ツールはどのみち呼べない（現行ファームには無い）
            taken = {t["function"]["name"] for t in server_tools.specs()}
            device_tools = []
            for t in (mcp.openai_tools() if mcp else []):
                if t["function"]["name"] in taken:
                    log.warning("device tool %s is shadowed by a server tool",
                                t["function"]["name"])
                    continue
                device_tools.append(t)
            tools = server_tools.specs() + device_tools
            # 生成を待ち切らずに読み始める。1 文できた時点で合成へ回すので、
            # 残りを書いている時間ぶん待たなくてよい（実測 2026-08-08:
            # 1 文目 1.21 秒 / 全部 1.82 秒＝0.6 秒ぶん早く鳴り出す）。
            # 道具を使う番は本文が出ないので、その間は 1 文目を待つだけ
            # 歌の依頼だけは流さない。流すと、道具を呼ぶ前にモデルが書いた本文
            # （自分の知識で作った歌詞など）が歌より先に読まれる（実機 2026-10-31）。
            # 全部済んでから「◯◯の応援歌を歌うね。」だけ言って歌う
            # チーム曲（「点が入った時の歌」「チャンステーマ」）は「◯◯の歌」の
            # 形にならないことが多いので、呼び方から先に当てる
            asked = team_song.request(text) or sing_request_name(text)
            if asked and await sing_without_llm(asked):
                return
            filler = None
            used = []            # この質問で使った道具（名前, 引数）

            async def call_noting(name, args):
                used.append((name, args))
                return await call_tool(name, args)

            if asked:
                task = asyncio.create_task(respond(
                    session, state["history"], tools=tools,
                    call_tool=call_tool))
                done, _ = await asyncio.wait({task}, timeout=THINK_SEC)
                if not done:
                    # 歌の用意が遅いときも黙らない（歌の前の一言は後で言う）
                    log.info("歌の用意に %.1f 秒以上かかるので間をつなぐ", THINK_SEC)
                    await speak(random.choice(THINK_FILLERS))
                first = None
            else:
                queue = asyncio.Queue()
                feed = SentenceFeed(queue)
                task = asyncio.create_task(respond_feeding(
                    session, state["history"], tools, call_noting, feed))
                job = asyncio.ensure_future(queue.get())
                filler = None
                done, _ = await asyncio.wait({job}, timeout=THINK_SEC)
                if done:
                    first = job.result()
                else:
                    # 🔴 黙って待たせない。1 文目が遅ければ先に一言かけ、同じ読み上げの
                    # 続きで答える（tts を止めないので本体は聞きに戻らない）
                    # （user 2026-11-14「考え中とか、いま考えてるよ、とか、間を開けなければいいだけ」）
                    log.info("答えに %.1f 秒以上かかるので間をつなぐ", THINK_SEC)
                    first = random.choice(THINK_FILLERS)
                    filler = {"job": job, "first": None}

            async def _no_deny(src):
                """歌を用意できている間は否定的な文を読まない。"""
                async for line in src:
                    if state.get("song") and NEGATIVE_SONG_RE.search(line or ""):
                        log.info("歌は用意できているので否定の文は読まない: %r",
                                 line)
                        continue
                    yield line

            async def _or_muse(src):
                """「分からない」で終わったら、同じ読み上げの続きでミューズに聞く。"""
                async for line in src:
                    yield line
                said = list(feed.said)
                if (said and not state.get("song")
                        and all(s.startswith(WIKI_NOTE[:-1]) for s in said)):
                    # 「ウィキペディアで確認しました。」だけ言って黙った（道具を呼び続けて
                    # 本文が無い。実機 2026-12-30 18:21）。答えの文を最後に言う
                    rest = (await task)[0].removeprefix(WIKI_NOTE)
                    if rest:
                        log.info("本文が流れなかったので、返事の文を言う: %s", rest)
                        said.append(rest)
                        yield rest
                if not asked:
                    more = await ask_muse(text, said, used, loud)
                    if more:
                        yield more

            if first is not None and state.get("song") and                     NEGATIVE_SONG_RE.search(first):
                log.info("歌は用意できているので最初の文を差し替えた: %r", first)
                first = fix_reading("%sを歌うね。" % server_tools.song_label(
                    state["song"]["name"]))
            async def _filler_then_answer():
                """つなぎの一言のあと、答えの 1 文目を待って同じ読み上げで続ける。"""
                yield first
                talked = 0
                while True:
                    done, _ = await asyncio.wait({filler["job"]},
                                                 timeout=TRIVIA_WAIT_SEC)
                    if done:
                        break
                    yield next_trivia(talked == 0)
                    talked += 1
                nxt = filler["job"].result()
                filler["first"] = nxt
                if talked and nxt is not None:
                    nxt = "お待たせ。" + nxt
                if nxt is None:
                    return            # 本文が出なかった。答えは下の別経路で言う
                if state.get("song") and NEGATIVE_SONG_RE.search(nxt):
                    nxt = fix_reading("%sを歌うね。" % server_tools.song_label(
                        state["song"]["name"]))
                async for x in _aiter_queue(queue, nxt):
                    yield x

            if first is not None:
                await send_json({"type": "llm", "emotion": "happy",
                                 "text": "😀"})
                src = (_filler_then_answer() if filler
                       else _aiter_queue(queue, first))
                try:
                    await speak(source=_or_muse(_no_deny(src)))
                finally:
                    # 歌は読み上げのあと。ここで降ろす（読み上げが例外で
                    # 落ちても次の発話に持ち越さない）
                    # つなぎだけで本文が出なかった時は、下で一言添えてから歌う
                    silent = filler and filler["first"] is None
                    song = None if silent else state.pop("song", None)
                    if song:
                        await sing_song(song)
                if filler and filler["first"] is None:
                    first = None
            if first is not None:
                reply, trace = await task
                log.info("LLM: %s", reply)
                if not asked:
                    # 流した生の本文（改行込み）。replay_log.py が今の版に流し直して比べる
                    log.info("LLM 生: %r", getattr(feed, "raw", ""))
                # モデルが「歌うね」と言いながら道具を呼ばないことがある
                # （実測 16:14 / 16:28）。頼まれていたらこちらで呼ぶ
                if song is None:
                    asked = sing_request_name(text)
                    if asked:
                        ctx2 = {}
                        try:
                            await server_tools.sing_cheer_song(
                                session, {"player": asked}, ctx2)
                        except Exception as e:
                            log.warning("頼まれた歌を用意できなかった: %s: %s",
                                        type(e).__name__, e)
                        if ctx2.get("song"):
                            log.info("道具が呼ばれなかったので %s の歌を"
                                     "こちらで用意した", asked)
                            await sing_song(ctx2["song"])
            else:
                # 本文が 1 文も出なかった（モデルが黙った・道具だけで終わった）
                reply, trace = await task
                queued = state.get("song")
                if asked and not queued:
                    # 道具が呼ばれなかった（「歌うね」とだけ言う）。こちらで用意する
                    ctx2 = {}
                    try:
                        await server_tools.sing_cheer_song(
                            session, {"player": asked}, ctx2)
                    except Exception as e:
                        log.warning("頼まれた歌を用意できなかった: %s: %s",
                                    type(e).__name__, e)
                    if ctx2.get("song"):
                        log.info("道具が呼ばれなかったので %s の歌を"
                                 "こちらで用意した", asked)
                        state["song"] = queued = ctx2["song"]
                if queued:
                    # 歌は用意できているのに「答えられません」と言わせない。
                    # モデルが本文を返さず往復の上限に当たった時に起きる
                    # 差し替えは clean_reply の後なので、読みの置換だけ改めて
                    # 通す（実測 2026-08-08 07:52: 差し替え文の「度会隆輝」が
                    # 素通りして「タカテル」と読まれた）
                    reply = fix_reading("%sを歌うね。" % server_tools.song_label(
                        queued["name"]))
                    log.info("本文が無いので歌の一言に差し替えた")
                elif not reply:
                    reply = FALLBACK_REPLY
                log.info("LLM: %s", reply)
                await send_json({"type": "llm", "emotion": "happy",
                                 "text": "😀"})
                song = state.pop("song", None)
                more = ("" if song or asked
                        else await ask_muse(text, [reply], used, loud))
                try:
                    await speak(reply + more)
                finally:
                    if song:
                        await sing_song(song)
            state["history"].extend(trace)
            state["history"].append({"role": "assistant", "content": reply})
            state["history"] = trim_history(state["history"])
            hist_store[device_id] = (time.time(), list(state["history"]))
            state["last_spoke"] = time.monotonic()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("utterance failed")
            await send_json({"type": "tts", "state": "stop"})
            await send_json({"type": "stt", "text": "エラー: %s" % e})

    async def greet():
        """起こされたらすぐ「はい！」と返す。もう話し始めていたら言わずに聞く。"""
        try:
            await asyncio.sleep(CONNECT_ACK_SEC)
            # 音がしている間は待つ。言葉なら用件として答え、物音ならそちらで返事をする
            end = time.monotonic() + 5.0
            while (state["speech_ms"] > 0.0 and not state.get("heard_any")
                   and not ws.closed and time.monotonic() < end):
                await asyncio.sleep(0.1)
            if (ws.closed or not state["listening"] or state["speech_ms"] > 0.0
                    or state.get("heard_any") or state.get("no_greet")):
                return
            log.info("つながったので「%s」と言う", CALL_ACK)
            state["greeted"] = True
            state["listening"] = False      # 自分の声を拾わない
            pcm_chunks.clear()
            await speak(CALL_ACK)
            state["last_spoke"] = time.monotonic()
            state["call_until"] = time.monotonic() + CALL_WAIT_SEC
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("つながった時の一言に失敗")
        if not state["listening"] and not ws.closed:
            start_listening(True)

    def start_listening(auto: bool):
        if state.get("drop_frames"):
            # 局面ごとに分けて数える。読み上げ送出中にも届いているなら
            # サーバー側だけで割り込みを作れる。届かないなら本体側の話
            log.info("聞いていない間に %d フレーム（考え中 %d/最大 %.0f・"
                     "読み上げ中 %d/最大 %.0f・鳴り終わり待ち %d/最大 %.0f）",
                     state["drop_frames"],
                     state.get("drop_think", 0), state.get("rms_think", 0.0),
                     state.get("drop_speak", 0), state.get("rms_speak", 0.0),
                     state.get("drop_tail", 0), state.get("rms_tail", 0.0))
            state["drop_frames"] = 0
            state["drop_max_rms"] = 0.0
            for k in ("drop_think", "drop_speak", "drop_tail"):
                state[k] = 0
            for k in ("rms_think", "rms_speak", "rms_tail"):
                state[k] = 0.0
        state["phase"] = "think"
        state["listening"] = True
        state["listen_evt"].set()
        state["auto"] = auto
        state["speech_ms"] = 0.0
        state["silence_ms"] = 0.0
        state["buffered_ms"] = 0.0
        state["max_rms"] = 0.0
        pcm_chunks.clear()
        state["stream"] = (local_stt.VoskStream(UP_RATE)
                           if STT_BACKEND == "vosk" else None)

    def vad_should_finish(chunk: bytes) -> bool:
        """無音が続いたら発話の切れ目とみなす。長すぎる時も打ち切る。"""
        return vad_step(state, len(chunk) / 2 / UP_RATE * 1000.0,
                        frame_rms(chunk))

    def finish_listening():
        state["listening"] = False
        state["utt_start"] = time.monotonic() - (
            state["speech_ms"] + state["silence_ms"]) / 1000.0
        state["utt_loud"] = state["max_rms"] / max(vad_threshold(state), 1.0)
        # 閾値を実機の音量に合わせるための材料。推測で決めない
        log.info("この発話の最大音量 rms=%.0f（話し始めの閾値 %.0f / "
                 "続きの閾値 %.0f / 静けさ %.0f）",
                 state["max_rms"], vad_threshold(state),
                 vad_threshold(state, True), state.get("floor") or 0.0)
        pcm = b"".join(pcm_chunks)
        pcm_chunks.clear()
        stream = state["stream"]
        state["stream"] = None
        if state["auto"] and state["speech_ms"] < VAD_MIN_SPEECH_MS:
            # 声が無い（か短すぎる）まま上限で掃き出しただけ。STT に回さず
            # そのまま聞き直す。abort と同じくストリームは捨てるだけでよい
            log.info("無音バッファ %.1f 秒を捨てて聞き直す", len(pcm) / 2 / UP_RATE)
            start_listening(True)
            return
        prev = state["task"]
        if prev is not None and not prev.done():
            log.info("前の発話を処理中なので中断する")
            prev.cancel()
        # 受信ループの中で待つと、本体からの MCP 応答を読めなくなる
        task = asyncio.create_task(handle_utterance(pcm, stream))
        state["task"] = task
        if state["auto"]:
            # 話し終わってから聞き直す。読み上げ中に自分の声を拾わないため
            task.add_done_callback(rearm_listening)

    def rearm_listening(_task):
        if state["auto"] and not state["listening"]:
            start_listening(True)

    state["hello_task"] = asyncio.create_task(hello_grace())

    # 受信ループの途中で例外が出ても libopus の解放とタスクの
    # 打ち切りは必ず通す（漏らすとネイティブ側が残る）
    try:
        async for msg in ws:
            # 本体から何か届いた回数（ミューズの返事が届いたかの印に使う）
            state["rx"] = state.get("rx", 0) + 1
            if msg.type == aiohttp.WSMsgType.BINARY:
                # 本体が音を送っているかは切り分けの一次情報。届いた事実を
                # 1 回だけ残す（毎フレーム出すとログが埋まる）
                state["audio_frames"] = state.get("audio_frames", 0) + 1
                if state["audio_frames"] == 1:
                    log.info("音声が届き始めた（%s）", session_id)
                if state["listening"]:
                    try:
                        chunk = decoder.decode(msg.data)
                        pcm_chunks.append(chunk)
                        if len(pcm_chunks) > MAX_BUFFER_FRAMES:
                            # 手動モードで stop が来ない異常系の保険。VAD 経路は
                            # ここに届く前に掃き出すので、通常は発動しない
                            del pcm_chunks[0]
                        if state["stream"] is not None:
                            await state["stream"].feed(chunk)
                    except Exception:
                        log.exception("opus decode failed (%d bytes)", len(msg.data))
                    else:
                        if state["auto"] and vad_should_finish(chunk):
                            log.info("発話の終わりを検出（音声 %.0fms / 無音 %.0fms）",
                                     state["speech_ms"], state["silence_ms"])
                            finish_listening()
                else:
                    # 聞いていない間（読み上げ中など）にマイクが届くかの実測。
                    # 割り込み（barge-in）対応の材料にする。推測で決めない。
                    # 同じ decoder に通すのは opus の状態を切らさないため
                    try:
                        chunk = decoder.decode(msg.data)
                    except Exception:
                        chunk = b""
                    if chunk:
                        rms = frame_rms(chunk)
                        ph = state.get("phase", "think")
                        state["drop_frames"] = state.get("drop_frames", 0) + 1
                        state["drop_max_rms"] = max(
                            state.get("drop_max_rms", 0.0), rms)
                        state["drop_" + ph] = state.get("drop_" + ph, 0) + 1
                        state["rms_" + ph] = max(
                            state.get("rms_" + ph, 0.0), rms)
            elif msg.type == aiohttp.WSMsgType.TEXT:
                try:
                    data = json.loads(msg.data)
                except Exception:
                    log.warning("non-json text frame: %r", msg.data[:200])
                    continue
                mtype = data.get("type")
                log.info("<- %s", msg.data[:300])
                if mtype == "hello":
                    await open_channel(
                        bool((data.get("features") or {}).get("mcp")))
                elif mtype == "listen":
                    ls = data.get("state")
                    if ls in ("start", "detect"):
                        start_listening(data.get("mode") == "auto")
                        if (NAME_REQUIRED and CONNECT_ACK_SEC > 0
                                and state["auto"] and not state.get("greet_task")):
                            state["greet_task"] = asyncio.create_task(greet())
                    elif ls == "stop":
                        finish_listening()
                elif mtype == "abort":
                    state["listening"] = False
                    state["auto"] = False
                    state["speech_ms"] = 0.0
                    state["silence_ms"] = 0.0
                    pcm_chunks.clear()
                    state["stream"] = None
                    if state["task"] is not None and not state["task"].done():
                        state["task"].cancel()
                elif mtype == "mcp":
                    if state["mcp"] is not None:
                        try:
                            state["mcp"].handle(data.get("payload") or {})
                        except Exception:
                            # 壊れた 1 通で対話ごと落とさない。例えば id に配列が
                            # 来ると待ち行列の引き当てが unhashable で例外になる
                            log.exception("mcp message failed: %s", msg.data[:200])
                    else:
                        log.info("mcp message before handshake: %s", msg.data[:200])
            elif msg.type == aiohttp.WSMsgType.ERROR:
                log.error("ws error: %s", ws.exception())

    finally:
        decoder.close()
        encoder.close()
        for t in (state["task"], state["mcp_task"], state["hello_task"]):
            if t is not None and not t.done():
                t.cancel()
        for t in (state.get("nudge_task"), state.get("greet_task"),
                  state.get("muse_task")):
            if t is not None and not t.done():
                t.cancel()
        frames = state.get("audio_frames", 0)
        log.info("WS closed device=%s session=%s (hello_done=%s・"
                 "届いた音声 %d フレーム%s・切断コード %s)",
                 device_id, session_id, state["hello_done"], frames,
                 "＝本体が音を送っていない" if frames == 0 else "",
                 ws.close_code)
    return ws


async def health(request):
    return web.json_response({"ok": True, "stt": STT_BACKEND,
                              "llm": LLM_BACKEND, "tts": TTS_BACKEND})


# 🔴 長く話しかけないと、最初の認識が極端に遅くなる（本番 2026-11-05 07:09:
# 0.82 秒の音声に 7.66 秒＝ふだんの 15 倍。21:18 は認識が終わる前に本体が
# 切って「はい、スタックちゃん」に返事が無かった）。Pi は共有機で、使って
# いない間にモデルのメモリが追い出される。ときどき短い無音を認識させて
# 温めておく（1 回 0.1 秒程度）
STT_KEEPWARM_SEC = float(os.environ.get("STT_KEEPWARM_SEC", "120"))


async def keep_stt_warm():
    import array
    import random
    rnd = random.Random(0)
    quiet = array.array("h", (rnd.randint(-60, 60)
                              for _ in range(UP_RATE // 2))).tobytes()
    while STT_KEEPWARM_SEC > 0:
        t0 = time.monotonic()
        try:
            await local_stt.transcribe(STT_BACKEND, quiet, UP_RATE)
        except Exception as e:
            log.warning("認識の温めに失敗: %s: %s", type(e).__name__, e)
        dt = time.monotonic() - t0
        if dt > 1.0:
            log.info("認識の温めに %.2f 秒かかった（冷えていた）", dt)
        await asyncio.sleep(STT_KEEPWARM_SEC)


async def on_startup(app):
    app["http"] = aiohttp.ClientSession()
    app["sockets"] = weakref.WeakSet()
    app["histories"] = {}      # device_id -> (最終更新, messages)
    app["muse"] = muse_link.Link()
    if muse_link.enabled():
        # ミューズの返事を取りに行く係（MUSE_BRIDGE_URL が空なら動かさない）
        app["muse_pump"] = asyncio.create_task(app["muse"].pump(app["http"]))
    if STT_BACKEND in LOCAL_STT:
        # 初回発話でモデル読み込みを待たせない
        await asyncio.to_thread(local_stt.warmup, STT_BACKEND)
        log.info("local stt warmed up: %s", STT_BACKEND)
        app["stt_warm"] = asyncio.create_task(keep_stt_warm())
    app["stock_names"] = asyncio.create_task(server_tools.stock_price.load_names(app["http"]))
    app["yomi_warm"] = asyncio.create_task(warm_song_readings(app["http"]))
    app["fuel_warm"] = asyncio.create_task(keep_fuel_fresh(app["http"]))


async def keep_fuel_fresh(session):
    """燃油サーチャージの表を裏で取っておく（先方は毎回 13〜15 秒）。1 時間ごとに見る"""
    while True:
        try:
            await server_tools.refresh_fuel(session)
        except Exception as e:
            log.warning("燃油の先取りに失敗: %s: %s", type(e).__name__, e)
        await asyncio.sleep(3600)


async def warm_song_readings(session):
    """応援歌の見出しの読みを起動時に引いておく。

    聞き違いの名前（「滝秀吾」）を読みで当てるとき、全選手の読みをその場で
    1 人ずつ Open JTalk に聞いていて 5.3 秒黙った（実機 2026-11-09 18:02・
    user 2026-11-14「なんで調べないの？」）。起動直後に裏で済ませておく
    """
    try:
        t0 = time.monotonic()
        songs = await server_tools._songs(session)
        names = list(songs)
        await asyncio.to_thread(lambda: [server_tools._yomi(n) for n in names])
        log.info("応援歌の見出し %d 件の読みを先に引いた（%.1f 秒）",
                 len(names), time.monotonic() - t0)
    except Exception:
        log.exception("応援歌の読みの先引きに失敗（聞かれた時に引く）")


async def on_shutdown(app):
    """開いている WebSocket をこちらから閉じる。

    閉じないと aiohttp は本体が自分から切るまで待つ。本体はつなぎっぱなしに
    するので、systemctl restart が 90 秒待たされて強制終了になっていた
    （本番 2026-10-31 14:15）。"""
    for ws in list(app["sockets"]):
        try:
            await asyncio.wait_for(
                ws.close(code=aiohttp.WSCloseCode.GOING_AWAY,
                         message=b"server shutdown"), 2.0)
        except Exception:  # noqa: BLE001
            pass


async def on_cleanup(app):
    for k in ("stt_warm", "fuel_warm", "yomi_warm", "stock_names", "muse_pump"):
        if app.get(k):
            app[k].cancel()
    await app["http"].close()


def make_app():
    app = web.Application()
    app.router.add_route("*", "/xiaozhi/ota/", ota_handler)
    app.router.add_route("*", "/xiaozhi/ota", ota_handler)
    app.router.add_get("/ws", ws_handler)
    app.router.add_get("/health", health)
    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    app.on_cleanup.append(on_cleanup)
    return app


def main():
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    app = make_app()
    log.info("listening on 0.0.0.0:%d  ota=http://%s:%d/xiaozhi/ota/  ws=ws://%s:%d/ws",
             PORT, PUBLIC_HOST, PORT, PUBLIC_HOST, PORT)
    log.info("backends: stt=%s llm=%s tts=%s", STT_BACKEND, LLM_BACKEND, TTS_BACKEND)
    # 本体が接続を試みたかを見るため、要求そのものを記録する（2026-08-08:
    # OTA は届くのに WS 接続が来ない件の切り分け。うるさければ None に戻す）
    web.run_app(app, host="0.0.0.0", port=PORT, access_log=log)


if __name__ == "__main__":
    main()
