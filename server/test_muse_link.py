"""ミューズの窓口（muse_link）の単体試験。本体も本番のブリッジも要らない。

ブリッジの代わりを試験の中で立てる。MUSE_BRIDGE_URL に何が入っていても
そちらへはつながない（Link に代わりの場所を直接渡す）。

  ./.venv/bin/python test_muse_link.py
"""
import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import aiohttp
from aiohttp import web

import muse_link

ENTER = [
    ("ミューズとしゃべりたい", True), ("ミューズと会話したい", True), ("えー、ミューズと話す", True),
    ("ミューズかわいいね", False), ("ミューズ変わったね", False), ("ミューズ代わりにやって", False),
    ("ミューズとつながってる？", False),
    ("ミューズと話す", True), ("ミューズと話す。", True), ("ミューズと話したい", True),
    ("ミューズとお話しする", True), ("ミューズにつないで", True), ("ミューズに繋いで", True),
    ("ミューズにかわって", True), ("ミューズを呼んで", True), ("ねえ、ミューズと話そう", True),
    ("みゅーずとはなす", True), ("Museと話す", True), ("ミューズさんと話したいな", True),
    ("ミューズ", False), ("ミューズって誰", False), ("今日の天気", False),
    ("ニュースを教えて", False), ("ニュースと話す", False), ("友達と話す", False),
    ("ミュージックをかけて", False), ("", False),
    # 実物の聞き取りが書いた形（probe_phrases.py・2026-12-06）
    ("ゆーづと話す", True), ("ゆうづと話す", True), ("ニューズを読んで", True), ("ミュウズと話す", True),
    ("ニュースを読んで", False), ("ユーズドの本を読んで", False), ("ゆーづ", False),
]
EXIT = [
    ("スタックちゃん、おわり", True), ("はい、おわり", True), ("じゃ終わり", True), ("おわりー", True),
    ("終わります", True), ("終わる", True), ("やめる", True), ("ストップ", True), ("バイバイ", True),
    ("終わりの時間はいつ", False), ("会議は何時に終わる", False),
    ("おわり", True), ("終わり。", True), ("おわりです", True), ("もうおわり", True),
    ("おしまい", True), ("ミューズおわり", True), ("ミューズとの話は終わり", True),
    ("これで終わりにします", True), ("じゃあ、おわりだよ", True),
    ("仕事が終わりそう", False), ("終わりのない話", False), ("夏の終わり", False),
    ("おわりに一つだけ聞きたい", False), ("映画の終わりはどうなるの", False),
    ("ミューズと話す", False), ("", False),
]

fails = []


def check(name, cond, detail=""):
    print("%-4s %s%s" % ("OK" if cond else "NG", name, ("  " + detail) if detail and not cond else ""))
    if not cond:
        fails.append(name)


class FakeBridge:
    """ブリッジの local 側と同じ 3 つの口。"""

    def __init__(self):
        self.connected = True
        self.status_code = None      # 数字を入れると /utterance がその番号で断る
        self.got = []                # 受け取った (id, text)
        self.ready = []              # 渡す返事
        self.event = asyncio.Event()
        self.polls = 0

    async def status(self, request):
        return web.json_response({"muse_connected": self.connected})

    async def utterance(self, request):
        text = (await request.json())["text"]
        if self.status_code:
            return web.json_response({"error": "x"}, status=self.status_code)
        if not self.connected:
            return web.json_response({"error": "muse_not_connected"}, status=503)
        uid = "u%d" % (len(self.got) + 1)
        self.got.append((uid, text))
        return web.json_response({"id": uid})

    async def replies(self, request):
        self.polls += 1
        wait = float(request.query.get("wait", "0"))
        if not self.ready and wait > 0:
            self.event.clear()
            try:
                await asyncio.wait_for(self.event.wait(), wait)
            except asyncio.TimeoutError:
                pass
        out, self.ready = self.ready, []
        return web.json_response({"replies": out})

    def reply(self, uid, text, age=0.0):
        self.ready.append({"id": uid, "text": text, "utterance": "", "age": age})
        self.event.set()

    async def start(self):
        app = web.Application()
        app.router.add_get("/status", self.status)
        app.router.add_post("/utterance", self.utterance)
        app.router.add_get("/replies", self.replies)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        return "http://127.0.0.1:%d" % self.port

    async def stop(self):
        await self.runner.cleanup()


# (答え, 調べる道具を使ったか, ミューズに聞くか)
GAVE_UP = [
    ("ウィキペディアで確認しました。すみません、山田の丸焼きに関する情報は見つかりませんでした。", True, True),
    ("ごめんね。それは分からないです。", True, True),
    ("ごめんね、リアルタイムの飲食店情報は持っていないので、今はお答えできないです。", False, True),
    ("うまく答えられませんでした。", True, True),
    # 答えている
    ("オーロラは空が光る現象だよ。いつ見られるかは分からないよ。", True, False),
    ("正確には分かりませんが、約3万人です。", True, False),
    # 家の中のこと・聞き取れなかった・聞き返し・応援歌
    ("ごめんね、置いた場所はわからないよ。", False, False),
    ("すみません、ちょっと意味が分かりませんでした。", True, False),
    ("ちょっと分からないです。もう少し教えてくれる？", False, False),
    ("ごめんね、今の情報では「山田の丸焼き」は見つけられませんでした。"
     "手がかりがあれば教えてくれると助かります！", True, True),
    ("山田選手の応援歌は見つかりませんでした。", True, False),
    ("", True, False),
]


async def main():
    for text, want in ENTER:
        check("話す相手を替える頼みか %r -> %s" % (text, want), muse_link.wants_enter(text) == want)
    for text, want in EXIT:
        check("「おわり」か %r -> %s" % (text, want), muse_link.wants_exit(text) == want)

    for text, searched, want in GAVE_UP:
        check("分からないで終わったか %r（調べた=%s）-> %s" % (text, searched, want),
              muse_link.gave_up([text], searched) == want)

    for q, words, want in (("オーロラって何", ["オーロラ"], "オーロラって何"),
                           ("もっと教えて", ["オーロラ", "オーロラ 仕組み"], "オーロラについて。もっと教えて"),
                           ("これは何", [""], "これは何")):
        got = muse_link.with_topic(q, words)
        check("何の話か分からない質問には調べた言葉を添える %r" % q, got == want, got)

    fb = FakeBridge()
    url = await fb.start()
    link = muse_link.Link(url)
    async with aiohttp.ClientSession() as s:
        # --- つながっているか ---
        check("つながっていれば True", await link.connected(s) is True)
        fb.connected = False
        check("つながっていなければ False", await link.connected(s) is False)
        dead = muse_link.Link("http://127.0.0.1:9")
        check("ブリッジに届かなければ False", await dead.connected(s) is False)
        check("ブリッジに届かない時に送ると offline",
              await dead.send(s, "d", "c", "x") == "offline")

        # --- 送る ---
        check("ミューズがいない時に送ると offline", await link.send(s, "dev", "c1", "やあ") == "offline")
        check("断られた発話は覚えない", link.sent == {})
        fb.connected = True
        link.enter("dev")
        check("送れたら ok", await link.send(s, "dev", "c1", "こんにちは") == "ok")
        check("文はそのまま届く", fb.got == [("u1", "こんにちは")], repr(fb.got))
        check("送り主を覚える", link.sent.get("u1", (None,))[:2] == ("dev", "c1"))
        fb.status_code = 429
        check("たまっている時は busy", await link.send(s, "dev", "c1", "x") == "busy")
        fb.status_code = 500
        check("その他の失敗は error", await link.send(s, "dev", "c1", "x") == "error")
        fb.status_code = None

        # --- 返事を取りに行く係 ---
        old_wait, old_retry = muse_link.POLL_WAIT, muse_link.RETRY_SEC
        muse_link.POLL_WAIT, muse_link.RETRY_SEC = 2.0, 0.3
        pump = asyncio.create_task(link.pump(s))
        fb.reply("u1", "  はい、ミューズです。 ")
        item = await asyncio.wait_for(link.take("dev"), 5)
        check("返事が送り主の本体へ届く", item["text"] == "はい、ミューズです。", repr(item))
        check("送った接続が付いてくる", item["conn"] == "c1")
        check("渡した発話は覚えから消す", "u1" not in link.sent)
        fb.reply("zz", "だれあてか分からない返事")
        item = await asyncio.wait_for(link.take("dev"), 5)
        check("送り主が分からない返事は、最後に待っていた本体へ",
              item["text"] == "だれあてか分からない返事" and item["conn"] is None)
        fb.reply("u9", "")
        fb.reply("u9", "   ")
        fb.reply("u10", "中身のある返事")       # 係は順に処理するので、これが届けば前の 2 通は処理済み
        item = await asyncio.wait_for(link.take("dev"), 5)
        check("中身の無い返事は預からない",
              item["text"] == "中身のある返事" and not link.held.get("dev"), repr(item))

        # 形の変な返事が混じっても、係は止まらず、読める分は預かる
        def flaky(rep):
            if isinstance(rep, dict) and rep.get("text") == "預かる途中で失敗する返事":
                raise RuntimeError("試験用の失敗")
            return muse_link.Link.deliver(link, rep)

        link.deliver = flaky
        fb.ready.append({"id": ["x"], "text": "あて先も古さも形が変な返事", "age": "abc"})
        fb.ready.append("文字だけの返事")
        fb.ready.append({"id": "m0", "text": "預かる途中で失敗する返事"})
        fb.reply("m2", "変な返事のあとの返事")
        got = []
        for _ in range(2):
            try:
                got.append(await asyncio.wait_for(link.take("dev"), 5))
            except asyncio.TimeoutError:
                got.append({"text": "（届かなかった）", "id": "-"})
        del link.deliver
        check("あて先や古さの形が変でも、文は預かる（あて先不明の扱い）",
              got[0]["text"] == "あて先も古さも形が変な返事" and got[0]["id"] is None, repr(got[0]))
        check("預かれない 1 通があっても、残りは届く", got[1]["text"] == "変な返事のあとの返事", repr(got[1]))
        check("形の変な返事で係が止まらない", not pump.done() and not link.held.get("dev"))

        # 預かった返事は、取りに来るまで順番どおりに残る
        fb.reply("a", "一つめ")
        fb.reply("b", "二つめ")
        await asyncio.sleep(0.5)
        first = await asyncio.wait_for(link.take("dev"), 2)
        link.push("dev", first, front=True)        # 読み終える前に切れた時の戻し
        again = await asyncio.wait_for(link.take("dev"), 2)
        second = await asyncio.wait_for(link.take("dev"), 2)
        check("戻した返事が先頭に戻る", (again["text"], second["text"]) == ("一つめ", "二つめ"))

        # 古い返事は読まない
        fb.reply("c", "古い返事", age=muse_link.REPLY_TTL + 5)
        fb.reply("d", "新しい返事", age=3)
        item = await asyncio.wait_for(link.take("dev"), 5)
        check("期限を過ぎた返事は捨て、新しい方を渡す", item["text"] == "新しい返事", repr(item))

        # 待っている間に届いた返事で起きる
        waiter = asyncio.create_task(link.take("dev"))
        await asyncio.sleep(0.2)
        check("返事が無ければ待つ", not waiter.done())
        fb.reply("e", "待っていた返事")
        item = await asyncio.wait_for(waiter, 5)
        check("届いたら起きる", item["text"] == "待っていた返事")

        # ブリッジが落ちても、戻れば続きを取る
        await fb.stop()
        await asyncio.sleep(1.0)
        check("届かない間は係が生きたまま待つ", not pump.done() and link.down)
        fb2 = FakeBridge()
        app = web.Application()
        app.router.add_get("/replies", fb2.replies)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", fb.port).start()
        fb2.reply("f", "戻ってからの返事")
        item = await asyncio.wait_for(link.take("dev"), 5)
        check("ブリッジが戻れば続きを取る", item["text"] == "戻ってからの返事" and not link.down)
        pump.cancel()
        await runner.cleanup()
        muse_link.POLL_WAIT, muse_link.RETRY_SEC = old_wait, old_retry

    # --- 送り主が分からない返事（まだどの本体も待ったことが無い時に届いた分） ---
    link3 = muse_link.Link("http://127.0.0.1:9")
    link3.deliver({"id": "q", "text": "起動の前に送った発話への返事", "age": 1})
    check("待っている本体が無ければ、あて先なしで預かる", len(link3.held.get(None, ())) == 1)
    item = await asyncio.wait_for(link3.take("dev"), 2)
    check("次に待った本体が引き取る", item["text"] == "起動の前に送った発話への返事")
    waiter = asyncio.create_task(link3.take("dev"))
    await asyncio.sleep(0.1)
    link3.push(None, {"text": "あて先なしで後から届いた返事", "got": time.time(), "conn": None, "id": "r"})
    try:
        item = await asyncio.wait_for(waiter, 2)
    except asyncio.TimeoutError:
        item = {"text": "（起きなかった）"}
    check("待っている最中にあて先なしで届いても起きる", item["text"] == "あて先なしで後から届いた返事", item)

    # 本体が待っている間に試験の接続が来ても、あて先の分からない返事は本体へ
    link4 = muse_link.Link("http://127.0.0.1:9")
    real = asyncio.create_task(link4.take("dev"))
    await asyncio.sleep(0.05)
    fake = asyncio.create_task(link4.take("AA:BB:CC:DD:EE:02"))
    await asyncio.sleep(0.05)
    link4.deliver({"id": "say-1", "text": "ミューズから直接の文", "age": 0})
    done, _ = await asyncio.wait({real, fake}, timeout=2, return_when=asyncio.FIRST_COMPLETED)
    check("試験の接続が後から来ても、本体へ届く", done == {real}, repr(done))
    for t in (real, fake):
        t.cancel()

    # 本体がまだ一度もつながっていない時に試験の接続が待っていても、引き取らずに残す
    link5 = muse_link.Link("http://127.0.0.1:9")
    fake = asyncio.create_task(link5.take("aa:bb:cc:dd:ee:02"))
    await asyncio.sleep(0.05)
    link5.deliver({"id": "say-2", "text": "本体が来る前の文", "age": 0})
    await asyncio.sleep(0.1)
    check("本体がまだ来ていなくても、試験の接続は引き取らない", not fake.done())
    fake.cancel()
    try:
        item = await asyncio.wait_for(link5.take("dev"), 1)
    except asyncio.TimeoutError:
        item = {"text": "（届かなかった）"}
    check("後から来た本体が受け取る", item["text"] == "本体が来る前の文", repr(item))

    # --- 話す相手の期限 ---
    link2 = muse_link.Link("http://127.0.0.1:9")
    check("はじめはふだんの会話", not link2.mode_on("dev"))
    link2.enter("dev")
    check("切り替えたらミューズあて", link2.mode_on("dev"))
    check("ほかの本体は変わらない", not link2.mode_on("other"))
    link2.mode["dev"] = time.time() - muse_link.MODE_TTL - 1
    check("黙ったまま期限を過ぎたら戻る", not link2.mode_on("dev"))
    link2.enter("dev")
    link2.mode["dev"] = time.time() - muse_link.MODE_TTL + 30
    link2.touch("dev")
    check("やり取りがあれば期限が延びる", time.time() - link2.mode["dev"] < 2)
    link2.leave("dev")
    link2.touch("dev")
    check("「おわり」の後に延ばしても戻らない", not link2.mode_on("dev"))

    print("RESULT:", "PASS" if not fails else "FAIL %s" % fails)
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
