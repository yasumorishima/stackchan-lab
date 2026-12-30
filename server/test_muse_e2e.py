"""「ミューズと話す」から「おわり」までを、本体のふりをしたクライアントで通す。

サーバーはこの試験の中で立てる（空いている番号・127.0.0.1 だけ）。本番にも、
試験用の写し（8003 番）にも、本番のブリッジにもつながない。
  - ブリッジは試験の中の代わり（test_muse_link.FakeBridge）
  - 聞き取りは台本どおりの文を返す（音は「声があった」と分かる大きさの音だけ送る）
  - ふだんの返事を作るところも代わり（LLM を呼ばない）
読み上げの合成（Open JTalk）と、音の送り受け・聞き始めと聞き終わりの判定は本物。

4 分かかるので、反映のたびの試験（deploy_tests.txt）には入れていない。muse_link.py か
ミューズまわりの app.py を変えたら手で走らせる。

  ./.venv/bin/python test_muse_e2e.py
"""
import asyncio
import json
import logging
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import aiohttp
import numpy as np
from aiohttp import web

import app
import muse_link
import opus_codec
from test_muse_link import FakeBridge

UP_RATE, FRAME_MS = 16000, 60
DEVICE_ID = "aa:bb:cc:dd:ee:07"
NORMAL = "ふつうの返事だよ。"
UNKNOWN = "ごめんね、それは見つかりませんでした。"

fails = []


def check(name, cond, detail=""):
    print("%-4s %s%s" % ("OK" if cond else "NG", name, ("  " + str(detail)) if not cond else ""))
    if not cond:
        fails.append(name)


class Device:
    """本体のふり。読み上げが終わったら聞き始める。"""

    def __init__(self, session, url, device_id=DEVICE_ID):
        self.session, self.url, self.device_id = session, url, device_id
        self.said = []        # 読み上げられた文（sentence_start）
        self.tts = []         # tts の start / stop の並び
        self.stts = []
        self.frames = 0
        self.stopped = asyncio.Event()
        self.enc = opus_codec.Encoder(UP_RATE, 1, FRAME_MS)

    async def connect(self):
        self.ws = await self.session.ws_connect(self.url, headers={
            "Protocol-Version": "1", "Device-Id": self.device_id, "Client-Id": "muse-e2e"})
        await self.ws.send_str(json.dumps({
            "type": "hello", "version": 1, "features": {"mcp": True}, "transport": "websocket",
            "audio_params": {"format": "opus", "sample_rate": UP_RATE, "channels": 1,
                             "frame_duration": FRAME_MS}}))
        self.reader = asyncio.create_task(self._read())

    async def _read(self):
        async for msg in self.ws:
            if msg.type == aiohttp.WSMsgType.BINARY:
                self.frames += 1
                continue
            if msg.type != aiohttp.WSMsgType.TEXT:
                break
            d = json.loads(msg.data)
            if d.get("type") == "mcp":
                p = d["payload"]
                res = {"tools": []} if p.get("method") == "tools/list" else {
                    "content": [{"type": "text", "text": "{}"}]}
                await self.ws.send_str(json.dumps({"type": "mcp", "payload": {
                    "jsonrpc": "2.0", "id": p.get("id"), "result": res}}))
            elif d.get("type") == "stt":
                self.stts.append(d.get("text"))
            elif d.get("type") == "tts":
                if d.get("state") == "sentence_start":
                    self.said.append(d.get("text", ""))
                elif d.get("state") in ("start", "stop"):
                    self.tts.append(d["state"])
                    if d["state"] == "stop":
                        self.stopped.set()
                        # 実機と同じく、読み上げが終わったら自分から聞き始める。
                        # dead は「電源が落ちたのに接続だけ残っている本体」＝何も送らない
                        if not getattr(self, "dead", False):
                            await self.listen()
                    else:
                        self.stopped.clear()

    async def listen(self, mode="auto"):
        await self.ws.send_str(json.dumps({"type": "listen", "state": "start", "mode": mode}))

    async def speak(self, rms=None):
        """声があったと分かる音を 1 秒、続けて静けさを 1.5 秒（実時間で）。"""
        tone = np.frombuffer(app.tone_pcm(UP_RATE, 1.0, 440.0), dtype=np.int16)
        if rms:                              # 小さな声
            tone = tone * (rms / np.sqrt(np.mean(tone.astype(float) ** 2)))
        pcm = tone.astype(np.int16).tobytes() + bytes(2 * int(UP_RATE * 1.5))
        for p in self.enc.encode_stream(pcm):
            await self.ws.send_bytes(p)
            await asyncio.sleep(FRAME_MS / 1000.0)

    async def wait_said(self, part, timeout, since=0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if any(part in s for s in self.said[since:]):
                return True
            await asyncio.sleep(0.05)
        return False

    async def quiet(self, timeout=30):
        """読み上げが終わるまで待つ。"""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.tts and self.tts[-1] == "stop":
                await asyncio.sleep(1.2)       # 鳴り終わり待ちのぶん
                if self.tts[-1] == "stop":
                    return
            await asyncio.sleep(0.05)

    async def close(self):
        self.reader.cancel()
        await self.ws.close()


def text_of(said, since=0):
    return "".join(said[since:])


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                        filename=os.environ.get("MUSE_E2E_LOG", os.devnull))
    fb = FakeBridge()
    muse_link.URL = await fb.start()
    # 聞き取りは台本どおり・ふだんの返事は代わり・外へ取りに行く裏の仕事は止める
    script, llm_calls = [], []

    async def heard(session, pcm):
        return script.pop(0) if script else ""

    async def answer(session, history, tools, call_tool, feed):
        llm_calls.append(app.last_user_text(history))
        try:
            if "黙る言葉" in llm_calls[-1]:
                # 道具を呼び続けて本文が出なかった時（実機 2026-12-30）
                await call_tool("search_web", {"query": ""})
                await feed.add(app.WIKI_NOTE + "\n")
                return "うまく答えられませんでした。", []
            if "謎の言葉" in llm_calls[-1]:
                await call_tool("search_web", {"query": ""})     # 空なので外へは出ない
                await feed.add(UNKNOWN)
                return UNKNOWN, []
            await feed.add(NORMAL)
            return NORMAL, []
        finally:
            await feed.close()

    async def idle(*_a):
        await asyncio.sleep(3600)

    app.STT_BACKEND = "台本"
    app.transcribe = heard
    app.respond_feeding = answer
    app.warm_song_readings = idle
    app.keep_fuel_fresh = idle
    web_app = app.make_app()
    runner = web.AppRunner(web_app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    url = "ws://127.0.0.1:%d/ws" % port
    link = web_app["muse"]
    greet = app.WAKE_GREETING

    async def greeted(d):
        """つないだ直後の「起こしの声かけ」が終わるまで待つ。"""
        if greet:
            await d.wait_said(greet, 10)
        else:
            await asyncio.sleep(2.0)
        await d.quiet()

    async with aiohttp.ClientSession() as s:
        dev = Device(s, url)
        await dev.connect()
        await dev.listen()

        async def say(text, call="スタックちゃん、"):
            """名前を呼んでから話す（呼ばない時は call を空にする）。"""
            n = len(dev.said)
            script.append(call + text)
            await dev.speak()
            return n

        # 1. ミューズがいない時
        fb.connected = False
        n = await say("ミューズと話す")
        check("いない時は「いまはつながっていません」と言う",
              await dev.wait_said("いまはつながっていません", 15, n), dev.said[n:])
        await dev.quiet()
        check("いない時は話す相手を替えない", not link.mode_on(DEVICE_ID))
        n = await say("今日はいい天気だね")
        check("替わっていないので、ふだんの返事をする", await dev.wait_said("ふつうの返事", 15, n), dev.said[n:])
        await dev.quiet()
        check("ミューズへは何も送っていない", fb.got == [], fb.got)
        check("ふだんの返事を 1 回作った", llm_calls == ["今日はいい天気だね"], llm_calls)

        # 2. つなぐ
        fb.connected = True
        n = await say("ミューズと話す。")
        check("つながっていれば「ミューズにつなぐね」と言う",
              await dev.wait_said("ミューズにつなぐね", 15, n), dev.said[n:])
        await dev.quiet()
        check("話す相手がミューズになった", link.mode_on(DEVICE_ID))
        check("つなぐ頼み自体は送らない", fb.got == [], fb.got)

        # 2b. 名前を呼んでいない会話は、外へ送らない
        link_wait = app.CALL_WAIT_SEC
        await asyncio.sleep(link_wait + 0.5)
        n = await say("これは家族どうしの話だよ", call="")
        await asyncio.sleep(2.0)
        check("名前を呼んでいない会話はミューズへ送らない",
              fb.got == [] and dev.said[n:] == [], (fb.got, dev.said[n:]))

        # 3. 発話がそのまま届き、返事がこの本体で読まれる
        n = await say("明日の予定を教えて")
        check("「ミューズに伝えたよ」と言う", await dev.wait_said("ミューズに伝えたよ", 15, n), dev.said[n:])
        check("発話がそのままブリッジへ届く", [t for _, t in fb.got] == ["明日の予定を教えて"], fb.got)
        check("ふだんの返事は作らない", len(llm_calls) == 1, llm_calls)
        # 「伝えたよ」を読んでいる最中に返事が届いても、重ねて読まない
        m = len(dev.said)
        fb.reply(fb.got[-1][0], "明日は十時から会議です。そのあと、お昼に打ち合わせがあります。")
        check("ミューズの返事を読む", await dev.wait_said("会議", 20, m), dev.said[m:])
        # 読み上げ中にマイクへ入った音（自分の声）は、発話として扱わない
        script.append("聞こえてはいけない文")
        await dev.speak()
        await dev.quiet()
        check("返事を最後まで読む", "打ち合わせ" in text_of(dev.said, m), dev.said[m:])
        check("読み上げ中の音を発話として拾わない",
              script == ["聞こえてはいけない文"] and len(fb.got) == 1, (script, fb.got))
        script.clear()
        check("すぐ届いた返事には前置きを付けない",
              muse_link.SAY_HELD[:6] not in text_of(dev.said, m), dev.said[m:])

        # 3b. 返事のすぐあとの小さな声は、送らないが黙って捨てない（実機 2026-12-24）
        n = len(dev.said)
        script.append("おすすめの本はある")
        await dev.speak(rms=190)
        check("小さな声は、言い直してもらう",
              await dev.wait_said("声が小さくて", 10, n), dev.said[n:])
        check("小さな声は送らない", len(fb.got) == 1, fb.got)
        await dev.quiet()

        # 4. 返事の前に切れたら預かり、つなぎ直した時に読む
        n = await say("もう一つ聞くよ")
        check("2 つめも届く", await dev.wait_said("ミューズに伝えたよ", 15, n)
              and [t for _, t in fb.got][-1] == "もう一つ聞くよ", fb.got)
        await dev.quiet()
        first_tts = list(dev.tts)
        first_stts = list(dev.stts)
        await dev.close()
        fb.reply(fb.got[-1][0], "預かってもらった返事です。")
        await asyncio.sleep(1.5)
        check("切れている間は預かる", len(link.held.get(DEVICE_ID, ())) == 1, link.held)
        left = [t for t in asyncio.all_tasks() if "muse_voice" in repr(t.get_coro())]
        check("切れた接続の読み上げ係は残らない", not left, left)
        # つなぎ直した本体が黙っている時の「起こしの声かけ」と重ならないことも見る
        # （本番は 6 秒。待ち時間を縮めるだけで、順番は同じ）
        app.WAKE_NUDGE_SEC = 1.0
        dev = Device(s, url)
        await dev.connect()
        check("つなぎ直したら預かった返事を読む", await dev.wait_said("預かってもらった返事", 25), dev.said)
        await dev.quiet()
        check("預かった返事には前置きを付ける", muse_link.SAY_HELD[:6] in text_of(dev.said), dev.said)
        # 声かけの文は server.conf で替えられるので、決め打ちにしない
        check("起こしの声かけの後に読む", not greet or dev.said[:1] == [greet], dev.said)
        check("預かった返事は 1 回だけ読む",
              sum("預かってもらった返事" in x for x in dev.said) == 1, dev.said)
        check("読んだら預かりは空", not link.held.get(DEVICE_ID), link.held)

        # 4b. 読んでいる途中で切れた返事は、つなぎ直した時にはじめから読む
        n = await say("三つめを聞くよ")
        await dev.wait_said("ミューズに伝えたよ", 15, n)
        await dev.quiet()
        m = len(dev.said)
        fb.reply(fb.got[-1][0], "これは長い返事です。途中で切れても、もう一度はじめから読みます。")
        check("長い返事を読み始める", await dev.wait_said("長い返事", 20, m), dev.said[m:])
        second_tts = list(dev.tts)
        await dev.close()
        await asyncio.sleep(1.5)
        check("読み終える前に切れた返事は預かりへ戻る",
              len(link.held.get(DEVICE_ID, ())) == 1, link.held)
        dev = Device(s, url)
        await dev.connect()
        check("つなぎ直したら、はじめから読む",
              await dev.wait_said("もう一度はじめから", 25)
              and any("長い返事" in x for x in dev.said), dev.said)
        await dev.quiet()
        check("戻した返事も 1 回だけ読む",
              sum("もう一度はじめから" in x for x in dev.said) == 1
              and not link.held.get(DEVICE_ID), (dev.said, link.held))

        # 4c. 電源が落ちたのに接続だけ残っている本体へ読んでも、届いたことにしない
        muse_link.ACK_WAIT = 2.0
        n = await say("四つめを聞くよ")
        await dev.wait_said("ミューズに伝えたよ", 15, n)
        await dev.quiet()
        dev.dead = True
        m = len(dev.said)
        fb.reply(fb.got[-1][0], "これは届かなかったはずの返事です。")
        await dev.wait_said("届かなかったはず", 20, m)
        end = time.monotonic() + 12
        while time.monotonic() < end and not link.held.get(DEVICE_ID):
            await asyncio.sleep(0.2)
        check("読んだあと本体から何も来なければ預かりへ戻す",
              len(link.held.get(DEVICE_ID, ())) == 1, link.held)
        # 本体がまた何か送ってきたら、同じ接続で読み直す
        dev.dead = False
        m = len(dev.said)
        await dev.listen()
        check("本体が動き出したら読み直す", await dev.wait_said("届かなかったはず", 20, m), dev.said[m:])
        await dev.quiet()
        await asyncio.sleep(2.5)
        check("読み直しには前置きを付け、今度は届いたことにする",
              muse_link.SAY_HELD[:6] in text_of(dev.said, m)
              and sum("届かなかったはず" in x for x in dev.said[m:]) == 1
              and not link.held.get(DEVICE_ID), (dev.said[m:], link.held))

        # 4d. 残っている古い接続には読ませない（読むのはいちばん新しい接続）
        dev.dead = True
        dead1 = dev
        dev = Device(s, url)                 # 古い接続は開いたまま、新しくつなぐ
        await dev.connect()
        await greeted(dev)
        n = await say("五つめを聞くよ")
        await dev.wait_said("ミューズに伝えたよ", 15, n)
        fb.reply(fb.got[-1][0], "新しい接続だけが読む返事です。")
        check("新しい接続が読む", await dev.wait_said("新しい接続だけ", 20, n), dev.said[n:])
        await dev.quiet()
        check("古い接続には読ませない",
              not any("新しい接続だけ" in x for x in dead1.said), dead1.said[-2:])
        await dead1.close()

        # 4e. 送った本体だけが読む（ほかの本体がつながっていても、そちらでは読まない）
        other = Device(s, url, "aa:bb:cc:dd:ee:08")
        await other.connect()
        await greeted(other)
        n = await say("六つめを聞くよ")
        await dev.wait_said("ミューズに伝えたよ", 15, n)
        fb.reply(fb.got[-1][0], "送った本体だけが読む返事です。")
        check("送った本体が読む", await dev.wait_said("送った本体だけ", 20, n), dev.said[n:])
        await dev.quiet()
        check("ほかの本体には読ませない",
              not any("送った本体だけ" in x for x in other.said), other.said)
        check("ほかの本体は、ふだんの会話のまま", not link.mode_on("aa:bb:cc:dd:ee:08"))
        await other.close()

        # 4f. 押して話す方式で聞いている間は、返事を読み始めない
        n = await say("七つめを聞くよ")
        await dev.wait_said("ミューズに伝えたよ", 15, n)
        await dev.quiet()
        await dev.listen("manual")           # ボタンを押した
        m = len(dev.said)
        fb.reply(fb.got[-1][0], "押している間は待つ返事です。")
        await asyncio.sleep(4.0)
        check("押して話している間は読み始めない",
              not any("押している間" in x for x in dev.said[m:]), dev.said[m:])
        await dev.ws.send_str(json.dumps({"type": "listen", "state": "stop"}))   # 離した
        check("離したら読む", await dev.wait_said("押している間", 20, m), dev.said[m:])
        await dev.quiet()
        await asyncio.sleep(2.5)
        check("離したあとの返事も 1 回だけ読む",
              sum("押している間" in x for x in dev.said[m:]) == 1
              and not link.held.get(DEVICE_ID), (dev.said[m:], link.held))

        # 4g. ブリッジが断った時は知らせて、話す相手はミューズのまま
        fb.status_code = 429
        n = await say("たまっている時の発話")
        check("たまっている時は「少し待ってね」と言う",
              await dev.wait_said("たまっている", 15, n), dev.said[n:])
        await dev.quiet()
        fb.status_code = 500
        n = await say("失敗する時の発話")
        check("送れなかった時は「もう一度言ってみて」と言う",
              await dev.wait_said("もう一度言ってみて", 15, n), dev.said[n:])
        await dev.quiet()
        fb.status_code = None
        check("断られても話す相手はミューズのまま", link.mode_on(DEVICE_ID))
        check("断られた発話は、ふだんの返事にも回さない", len(llm_calls) == 1, llm_calls)

        # 4h. 読んでいる途中で本体が止めた返事は、読み直さない
        n = await say("八つめを聞くよ")
        await dev.wait_said("ミューズに伝えたよ", 15, n)
        await dev.quiet()
        m = len(dev.said)
        fb.reply(fb.got[-1][0], "これは途中で止められる返事です。止めたあとは、もう読みません。"
                                "続きの文も、まだまだあります。最後まで読むと長くかかります。")
        await dev.wait_said("途中で止められる", 20, m)
        await dev.ws.send_str(json.dumps({"type": "abort", "reason": "wake_word_detected"}))
        await asyncio.sleep(muse_link.ACK_WAIT + 2.5)
        check("止められた返事は預かりへ戻さない", not link.held.get(DEVICE_ID), link.held)
        check("止められた返事は最後まで読まない",
              not any("長くかかります" in x for x in dev.said[m:]), dev.said[m:])
        abort_tts = list(dev.tts)
        await dev.close()                    # 止めた接続は終わりの合図が無いので、つなぎ直す
        dev = Device(s, url)
        await dev.connect()
        await greeted(dev)
        await asyncio.sleep(2.0)
        check("つなぎ直しても、止められた返事は読まない",
              not any("途中で止められる" in x for x in dev.said), dev.said)

        # 5. 「おわり」でふだんの会話へ戻る（名前が無くても受ける）
        await asyncio.sleep(app.CALL_WAIT_SEC + 0.5)
        n = await say("おわり", call="")
        check("「ミューズとの話をおわるね」と言う", await dev.wait_said("おわるね", 15, n), dev.said[n:])
        await dev.quiet()
        sent_before = len(fb.got)
        n = await say("ふつうの話をしよう")
        check("戻ったあとは、ふだんの返事をする", await dev.wait_said("ふつうの返事", 15, n), dev.said[n:])
        await dev.quiet()
        check("戻ったあとはミューズへ送らない", len(fb.got) == sent_before, fb.got)
        check("ふだんの返事を作った", llm_calls[-1] == "ふつうの話をしよう", llm_calls)

        # 5b. 黙ったまま期限を過ぎたら、次の発話はふだんの返事になる
        n = await say("ミューズと話す")
        await dev.wait_said("ミューズにつなぐね", 15, n)
        await dev.quiet()
        link.mode[DEVICE_ID] = time.time() - muse_link.MODE_TTL - 1
        sent_before = len(fb.got)
        n = await say("期限のあとの話")
        check("期限を過ぎたら、ふだんの返事をする", await dev.wait_said("ふつうの返事", 15, n), dev.said[n:])
        await dev.quiet()
        check("期限を過ぎたらミューズへ送らない",
              len(fb.got) == sent_before and llm_calls[-1] == "期限のあとの話", (fb.got, llm_calls))

        # 5c. ふだんの会話で、調べても分からなければミューズに聞く
        sent_before = len(fb.got)
        n = await say("謎の言葉って何")
        check("分からなければ「ミューズに聞いてみるね」と続ける",
              await dev.wait_said("ミューズに聞いてみるね", 15, n)
              and "見つかりませんでした" in text_of(dev.said, n), dev.said[n:])
        await dev.quiet()
        check("送るのはその質問だけ",
              [t for _, t in fb.got[sent_before:]] == ["謎の言葉って何"], fb.got[sent_before:])
        check("話す相手は、ふだんの会話のまま", not link.mode_on(DEVICE_ID))
        m = len(dev.said)
        fb.reply(fb.got[-1][0], "それは昔の合言葉です。")
        check("返事が届いたら「ミューズに聞いたよ」と言って読む",
              await dev.wait_said("合言葉", 20, m)
              and "ミューズに聞いたよ" in text_of(dev.said, m), dev.said[m:])
        await dev.quiet()
        n = await say("黙る言葉って何")
        check("本文が出なくても黙らず、ミューズに聞く",
              await dev.wait_said("ミューズに聞いてみるね", 15, n)
              and "うまく答えられませんでした" in text_of(dev.said, n)
              and fb.got[-1][1] == "黙る言葉って何", dev.said[n:])
        await dev.quiet()
        fb.connected = False
        sent_before = len(fb.got)
        n = await say("謎の言葉をもう一度")
        await dev.wait_said("見つかりませんでした", 15, n)
        await dev.quiet()
        check("ミューズがいなければ、分からないとだけ言う",
              "ミューズ" not in text_of(dev.said, n) and len(fb.got) == sent_before, dev.said[n:])
        fb.connected = True

        # 6. 話している途中でミューズがいなくなったら、知らせて戻る
        n = await say("ミューズにつないで")
        await dev.wait_said("ミューズにつなぐね", 15, n)
        await dev.quiet()
        fb.connected = False
        n = await say("聞こえてる？")
        check("いなくなったら「いまはつながっていません」と言う",
              await dev.wait_said("いまはつながっていません", 15, n), dev.said[n:])
        await dev.quiet()
        check("いなくなったら、ふだんの会話へ戻す", not link.mode_on(DEVICE_ID))

        # 7. 読み上げが重なっていない（start と stop が交互）
        # （2 本めは読み上げの途中で切ったので、最後の start に対の stop が無い）
        for name, seq in (("1 本めの接続", first_tts), ("2 本めの接続", second_tts),
                          ("3 本めの接続", dead1.tts), ("途中で止めた接続", abort_tts),
                          ("最後の接続", dev.tts)):
            bad = [i for i in range(len(seq)) if seq[i] != ("start", "stop")[i % 2]]
            check("%sで読み上げが重なっていない（%d 回）" % (name, len(seq) // 2), not bad and seq, seq)
        check("音が届いている", dev.frames > 50, dev.frames)
        check("聞き取った文を本体へ知らせている",
              first_stts == ["ミューズと話す", "今日はいい天気だね", "ミューズと話す。",
                             "明日の予定を教えて", "おすすめの本はある",
                             "もう一つ聞くよ"], first_stts)
        # 7b. 顔をタップした音が「うん」になっても、起きた時の「はい！」を言う
        app.WAKE_NUDGE_SEC = 6.0             # 上で縮めた待ち時間を本番と同じに戻す
        tap = Device(s, url, "aa:bb:cc:dd:ee:0a")
        await tap.connect()
        await tap.listen()
        script.append("うわ")
        await tap.speak()
        await asyncio.sleep(3.0)
        check("タップの音のあとに「はい！」を 1 回だけ言う",
              tap.said == [app.CALL_ACK], tap.said)
        await tap.close()
        await dev.close()

    await runner.cleanup()

    # 8. MUSE_BRIDGE_URL が空なら何も動かない（ふだんのサーバーのまま）
    await asyncio.sleep(0.5)
    polls_before = fb.polls
    muse_link.URL = ""
    web_app2 = app.make_app()
    runner2 = web.AppRunner(web_app2, access_log=None)
    await runner2.setup()
    site2 = web.TCPSite(runner2, "127.0.0.1", 0)
    await site2.start()
    url2 = "ws://127.0.0.1:%d/ws" % site2._server.sockets[0].getsockname()[1]
    async with aiohttp.ClientSession() as s:
        dev = Device(s, url2, "aa:bb:cc:dd:ee:09")
        await dev.connect()
        await dev.listen()
        n = len(dev.said)
        script.append("スタックちゃん、ミューズと話す")
        await dev.speak()
        check("空なら「ミューズと話す」もふだんの返事になる",
              await dev.wait_said("ふつうの返事", 15, n) and llm_calls[-1] == "ミューズと話す",
              (dev.said[n:], llm_calls[-1:]))
        await dev.quiet()
        workers = [t for t in asyncio.all_tasks()
                   if "muse_voice" in repr(t.get_coro()) or "Link.pump" in repr(t.get_coro())]
        check("空なら読み上げ係も、返事を取りに行く係も作らない",
              not workers and web_app2.get("muse_pump") is None, workers)
        check("空ならブリッジへ何も聞きに行かない", fb.polls == polls_before, (fb.polls, polls_before))
        await dev.close()
    await runner2.cleanup()
    await fb.stop()
    print("RESULT:", "PASS" if not fails else "FAIL %s" % fails)
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
