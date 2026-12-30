"""クラウド側のアシスタント（ミューズ）と、スタックちゃんの声で話すための窓口。

話す相手を切り替えるだけで、ふだんの返事を作る仕組みは変えない。ミューズとの
やり取りは別プロセスのブリッジが受け持ち、ここはその利用者にあたる。ブリッジの
場所は環境変数 MUSE_BRIDGE_URL で渡す。**空なら、この機能は働かない（既定）。**

  「ミューズと話す」 → それ以後の発話をミューズへ送る
  「おわり」         → ふだんの会話へ戻る

ふだんの会話で、調べても分からなかった時は、その質問だけをミューズへ送って聞く
（user 2026-12-30「わからないとき、museに確認して回答すればいいのに」）。

ミューズの返事は数十秒おくれて届くことがある。届いた返事は、送った本体が
つながっていればその場で読み、切れていれば次につながるまで預かる。

  ./.venv/bin/python test_muse_link.py
"""
import asyncio
import collections
import logging
import os
import re
import time
import unicodedata

import aiohttp

log = logging.getLogger("muse-link")

URL = os.environ.get("MUSE_BRIDGE_URL", "").rstrip("/")
# 「ミューズと話す」のまま黙っていたら、この秒数でふだんの会話へ戻す。
# 戻し忘れると、あとで話した関係のない言葉までミューズへ送ってしまう
MODE_TTL = float(os.environ.get("MUSE_MODE_TTL", "600"))
# 預かった返事を読む期限。これより古い返事は読まずに捨てる
REPLY_TTL = float(os.environ.get("MUSE_REPLY_TTL", "1800"))
# 返事を待って問い合わせを開いておく秒数（ブリッジ側の上限は 60）
POLL_WAIT = float(os.environ.get("MUSE_POLL_WAIT", "25"))
# ブリッジに届かないときに、次に試すまでの秒数
RETRY_SEC = float(os.environ.get("MUSE_RETRY_SEC", "30"))
# 話しかけられている途中だと見て、返事を読むのを待つ上限の秒数
TALK_WAIT = float(os.environ.get("MUSE_TALK_WAIT", "15"))
# 返事を読んだあと、本体から何か届くのを待つ秒数。届かなければ読めていない扱い
ACK_WAIT = float(os.environ.get("MUSE_ACK_WAIT", "6"))

SAY_ENTER = "ミューズにつなぐね。話しおわったら、おわり、と言ってね。"
SAY_OFFLINE = "いまはつながっていません。ミューズのアプリで、つなぎ直して、と頼んでね。"
SAY_QUIET = "声が小さくて送れなかったよ。スタック、と呼んでから、もう一度言ってね。"
SAY_SENT = "ミューズに伝えたよ。"
SAY_BUSY = "ミューズの返事がたまっているから、少し待ってね。"
SAY_ERROR = "うまく伝えられなかったよ。もう一度言ってみて。"
SAY_EXIT = "ミューズとの話をおわるね。"
SAY_HELD = "ミューズです。"
SAY_ASK = "ミューズに聞いてみるね。"
SAY_ASKED = "ミューズに聞いたよ。"
SAY_UNREADABLE = "ミューズの返事を読めなかったよ。"
# 黙っていなくても、「ミューズと話す」からこの秒数でふだんの会話へ戻す
MODE_MAX = float(os.environ.get("MUSE_MODE_MAX", "3600"))
# 前の読み上げが終わってから、ミューズの返事を読み始めるまでに置く秒数
SETTLE_SEC = float(os.environ.get("MUSE_SETTLE_SEC", "1.5"))
# 試験でつなぐ時の本体の番号の頭。あて先の分からない返事を、試験の接続あてにしない
TEST_DEVICE = "aa:bb:cc:dd:ee:"
# 1 台ぶんの預かりの上限
MAX_HELD = 20

_PUNCT = re.compile(r"[\s、。．，,.!！?？「」『』・…]+")
# 後ろの 2 つは、実物の聞き取りが文頭の「ミューズ」を書いた形（2026-12-06 に合成の声で実測:
# 「ミューズと話す」→「ゆーづと話す」「ゆうづと話す」、「ミューズを呼んで」→「ニューズを読んで」）
_NAME = r"(?:ミュ[ーウ]?[ズス]|みゅ[ーう]?ず|muse|ニュ[ーウ]ズ|[ユゆ][ーウう][ズヅずづ])"
_LEAD = r"(?:ねえ|ねぇ|はい|えー|あの|じゃあ|じゃ|では|もう|これで|スタックちゃん)*"
# 「ミューズかわいいね」「ミューズとつながってる？」のような、ふつうの文では替えない
_ENTER = re.compile(
    r"^" + _LEAD + _NAME + r"(?:さん|ちゃん)?(?:"
    r"(?:と|に|を|へ)?(?:お?話(?:す|し|そ|を|が)|お?はな(?:す|し|そ)|しゃべ|喋|会話"
    r"|つない|つなげ|つなぐ|繋い|繋げ|繋ぐ|呼|よん|よぶ|読ん)"
    r"|に(?:かわ|代わ|替わ|変わ))")
_EXIT = re.compile(
    r"^" + _LEAD + r"(?:" + _NAME + r"(?:さん|ちゃん)?(?:との?|は)?(?:お?話し?|はなし|会話)?(?:は|を|も)?)?"
    + _LEAD +
    r"(?:(?:おわり|終わり|終り|おしまい|お終い)(?:です|だよ|だ|ね|にして|にする|にします|にしよう|ます)?"
    r"|(?:おわ|終わ|終)(?:る|って|ろう)|やめる|やめて|ストップ|バイバイ)ー*$")


# 調べても分からなかった時に、ミューズに聞くか
ASK = os.environ.get("MUSE_ASK", "1") not in ("0", "false", "no")

# 分からないと言い切って終わる文。「正確には分かりませんが、約 3 万人」は答えているので違う
_END = r"[^、。]{0,10}[。．！!？?…\s]*$"
_UNKNOWN = re.compile(
    r"(?:見つか(?:りません|ら(?:な|ず))|見つけられ|[分わ]か(?:りません|りかね|らな)"
    r"|確認でき(?:ません|な)|情報(?:は|が)?(?:ありません|な[いか])|載っていな"
    r"|答えられ(?:ません|な)|答えでき(?:ません|な))" + _END)
# 調べる道具を使っていなくても、ミューズなら答えられそうな断り方
_CANNOT = re.compile(
    r"(?:お?答えでき(?:ません|な)|調べられ(?:ません|な)|情報(?:は|を)?持って(?:いな|いません|な))"
    + _END)
# 聞き取れなかった・聞き返している・応援歌が無い、はミューズに聞いても仕方がない
_HEARD_BAD = re.compile(r"意味が|内容が|応援歌|の歌")
_NOT_FOR_MUSE = re.compile(_HEARD_BAD.pattern + r"|教えて(?:くれ|もらえ|くだ|ね)")


def enabled() -> bool:
    return bool(URL)


def gave_up(sentences, searched: bool) -> bool:
    """答えの文の並びが「分からない」で終わったか。

    searched は、この質問で調べる道具（search_web）を使ったか。使っていない
    「分からない」は家の中のこと（置いた場所など）もあるので、外へは聞かない。"""
    text = "".join(sentences)
    # 調べたのに見つからない時の「手がかりがあれば教えて」は、聞き返しではない
    if (_HEARD_BAD if searched else _NOT_FOR_MUSE).search(text):
        return False
    for s in re.split(r"(?<=[。．！!？?\n])", text):
        s = s.strip()
        if not s or s.startswith("ウィキペディアで確認") or re.fullmatch(
                r"(?:ごめん(?:ね|なさい)?|すみません|うーん|うん)[、。！!…\s]*", s):
            continue
        # 答えは最初の文に出る。あとの文の「分からない」は補足
        return bool((_UNKNOWN if searched else _CANNOT).search(s))
    return False


def _norm(text: str) -> str:
    return _PUNCT.sub("", unicodedata.normalize("NFKC", text or "")).lower()


def wants_enter(text: str) -> bool:
    """「ミューズと話す」「ミューズにつないで」のように、話す相手を替える頼みか。"""
    return bool(_ENTER.search(_norm(text)))


def wants_exit(text: str) -> bool:
    """「おわり」だけを言ったか。文の中に「終わり」が出てくるだけなら違う。"""
    return bool(_EXIT.search(_norm(text)))


def is_test(device) -> bool:
    return str(device).lower().startswith(TEST_DEVICE)


def with_topic(question: str, words) -> str:
    """「もっと教えて」のように何の話か分からない質問へ、調べた言葉を添える。

    ミューズは前のやり取りを知らないので、質問の文だけでは答えられない。"""
    topic = next((w.strip() for w in words if w and w.strip()), "")
    if not topic or all(p in question for p in topic.split()):
        return question
    return "%sについて。%s" % (topic, question)


class Link:
    """話す相手の切り替えと、ミューズの返事の預かり。アプリに 1 つ。"""

    def __init__(self, url: str = None):
        self.url = URL if url is None else url.rstrip("/")
        self.mode = {}       # 本体 -> 最後にミューズあてのやり取りをした時刻
        self.sent = {}       # 発話の id -> (本体, 送った接続, 時刻)
        self.asked = set()   # 分からなくて聞いた発話の id（返事の前に一言そえる）
        self.held = {}       # 本体 -> deque[{"text","got","conn","id"}]
        self.bell = {}       # 本体 -> asyncio.Event（返事が入ったら鳴る）
        self.reader = {}     # 本体 -> 返事を読む接続（いちばん新しいもの）
        self.since = {}      # 本体 -> 「ミューズと話す」と言った時刻
        self.last_device = None
        self.down = False    # ブリッジに届かない状態か（同じ知らせを繰り返さない）

    # ---- 話す相手 ------------------------------------------------------
    def mode_on(self, device) -> bool:
        at = self.mode.get(device)
        if at is None:
            return False
        if time.time() - at > MODE_TTL:
            log.info("ミューズあてのまま %.0f 秒たったので、ふだんの会話へ戻す", MODE_TTL)
            del self.mode[device]
            return False
        if time.time() - self.since.get(device, at) > MODE_MAX:
            log.info("ミューズあてが %.0f 秒続いたので、ふだんの会話へ戻す", MODE_MAX)
            del self.mode[device]
            return False
        return True

    def enter(self, device):
        self.mode[device] = self.since[device] = time.time()

    def leave(self, device):
        self.mode.pop(device, None)

    def touch(self, device):
        if device in self.mode:
            self.mode[device] = time.time()

    # ---- 読み手 --------------------------------------------------------
    def claim(self, device, conn):
        """この本体あての返事を読むのは、いちばん新しい接続。"""
        self.reader[device] = conn

    def is_reader(self, device, conn) -> bool:
        return self.reader.get(device) == conn

    # ---- ブリッジとのやり取り ------------------------------------------
    async def connected(self, session) -> bool:
        """ミューズがいまつながっているか。ブリッジに届かなければ False。"""
        try:
            async with session.get(self.url + "/status",
                                   timeout=aiohttp.ClientTimeout(total=3)) as r:
                if r.status != 200:
                    return False
                return bool((await r.json()).get("muse_connected"))
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            log.info("ブリッジに聞けなかった: %s", type(e).__name__)
            return False

    async def send(self, session, device, conn, text: str, ask: bool = False) -> str:
        """発話をミューズへ送る。戻り値は ok / offline / busy / error。

        ask は、ふだんの会話で分からなかった質問を聞く時。"""
        try:
            async with session.post(self.url + "/utterance", json={"text": text},
                                    timeout=aiohttp.ClientTimeout(total=5)) as r:
                if r.status == 200:
                    body = await r.json()
                    uid = body.get("id") if isinstance(body, dict) else None
                    if not isinstance(uid, str):
                        return "error"
                    now = time.time()
                    for old in [k for k, v in self.sent.items() if now - v[2] > REPLY_TTL]:
                        del self.sent[old]
                        self.asked.discard(old)
                    self.sent[uid] = (device, conn, now)
                    if ask:
                        self.asked.add(uid)
                    self.touch(device)
                    return "ok"
                if r.status == 503:
                    return "offline"
                if r.status == 429:
                    return "busy"
                log.warning("ブリッジが発話を受け取らなかった（%d）", r.status)
                return "error"
        except aiohttp.ClientConnectorError:
            log.info("ブリッジが動いていない")
            return "offline"
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            # 途中で切れた・遅い、は「つながっていない」とは限らない
            log.info("ブリッジへ送れなかった: %s", type(e).__name__)
            return "error"

    async def pump(self, session):
        """ブリッジに届いたミューズの返事を取りに行き続ける（アプリに 1 本）。"""
        while True:
            t0 = time.monotonic()
            try:
                async with session.get(
                        self.url + "/replies", params={"wait": "%g" % POLL_WAIT},
                        timeout=aiohttp.ClientTimeout(total=POLL_WAIT + 10)) as r:
                    if r.status != 200:
                        raise aiohttp.ClientError("status %d" % r.status)
                    body = await r.json()
                replies = body.get("replies") if isinstance(body, dict) else None
                if not isinstance(replies, list):
                    replies = []
                if self.down:
                    log.info("ブリッジに届くようになった")
                    self.down = False
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001  この係は何があっても止めない
                if not self.down:
                    log.info("ブリッジに届かない（%s）。%.0f 秒おきに試す",
                             type(e).__name__, RETRY_SEC)
                    self.down = True
                await asyncio.sleep(RETRY_SEC)
                continue
            for rep in replies:
                try:
                    self.deliver(rep)
                except Exception:  # noqa: BLE001  1 通の形が変でも残りは預かる
                    log.exception("ミューズの返事を 1 通預かれなかった")
            if not replies and time.monotonic() - t0 < POLL_WAIT / 2:
                await asyncio.sleep(1.0)     # すぐ空で返ってくる時に回り続けない

    def deliver(self, rep):
        """届いた返事 1 つを、送った本体の預かりへ入れる。"""
        text = rep.get("text") if isinstance(rep, dict) else None
        if not isinstance(text, str) or not text.strip():
            return
        # あて先や古さの形が変でも、文は捨てない（あて先不明・いま届いた扱いにする）
        uid = rep.get("id")
        if not isinstance(uid, str):
            uid = None
        device, conn, _ = self.sent.pop(uid, (self.last_device, None, 0))
        try:
            age = max(0.0, float(rep.get("age") or 0.0))
        except (TypeError, ValueError):
            age = 0.0
        self.push(device, {"text": text.strip(), "got": time.time() - age,
                           "conn": conn, "id": uid, "asked": uid in self.asked})
        self.asked.discard(uid)
        log.info("ミューズから（%d 字・預かり %d 件）: %s", len(text),
                 len(self.held.get(device, ())), text.strip())

    # ---- 返事の預かり --------------------------------------------------
    def push(self, device, item, front: bool = False):
        box = self.held.setdefault(device, collections.deque())
        if front:
            box.appendleft(item)
        else:
            box.append(item)
        while len(box) > MAX_HELD:
            box.popleft()                    # 取りに来ない本体の分をためこまない
        if device is None:
            # 送り主が分からない返事は、いま待っている本体のどれかが引き取る
            for bell in self.bell.values():
                bell.set()
        else:
            self.bell.setdefault(device, asyncio.Event()).set()

    def _pop(self, device):
        """読む返事を 1 つ取り出す。送り主が分からない返事（None）も引き取る
        （試験の接続は引き取らず、本体のために残す）。"""
        for key in (device,) if is_test(device) else (device, None):
            box = self.held.get(key)
            while box:
                item = box.popleft()
                old = time.time() - item["got"]
                if old > REPLY_TTL:
                    log.info("ミューズの返事が古いので読まない（%.0f 秒前）", old)
                    continue
                return item
        return None

    async def take(self, device):
        """この本体あての返事を 1 つ受け取る（無ければ届くまで待つ）。"""
        if not is_test(device):
            self.last_device = device
        bell = self.bell.setdefault(device, asyncio.Event())
        while True:
            item = self._pop(device)
            if item is not None:
                return item
            bell.clear()
            await bell.wait()
