"""名前を呼ばれた時だけ答えるか（user 2026-12-24）。

前半は判定だけの試験（通信なし）。後半は動いているサーバーに声を送り、
呼んでいない会話には黙り、呼べばすぐ返すかを見る。

  PORT=8003 ./.venv/bin/python test_call_name.py          # 両方
  ./.venv/bin/python test_call_name.py --unit             # 判定だけ
"""
import asyncio
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from call_name import split_call

CASES = [
    # (聞き取り, 呼ばれたか, 用件)
    ("スタックちゃん", True, ""),
    ("スタック", True, ""),
    ("スタック今日の天気", True, "今日の天気"),
    ("スタックちゃん、経済ニュース教えて", True, "経済ニュース教えて"),
    ("ねえスタックちゃん牧の応援歌歌って", True, "牧の応援歌歌って"),
    ("スタックちゃんスタックちゃん", True, ""),
    ("今日の天気教えて、スタックちゃん", True, "今日の天気教えて"),
    ("名刺スタックちゃん今日の天気", True, "今日の天気"),
    # 聞き取りが名前を崩した形（用件は作った例文）
    ("はいたくちゃん", True, ""),
    ("はい拓ちゃん音楽かけて", True, "音楽かけて"),
    ("サックちゃん", True, ""),
    ("・ちょっ拓ちゃん", True, ""),
    ("ちょっとスタックちゃん明日の天気", True, "明日の天気"),
    ("ちょっと待ってね", False, "ちょっと待ってね"),
    ("パッコちゃん明日の気温は", True, "明日の気温は"),
    ("タッポちゃん富士山の高さは", True, "富士山の高さは"),
    ("はいスタッ", True, ""),
    ("はいストックちゃん", True, ""),
    ("ナイスタックちゃん", True, ""),
    ("スタックちゃんと遊びたい", True, "スタックちゃんと遊びたい"),
    ("スタックちゃんって何歳", True, "スタックちゃんって何歳"),
    ("スタックちゃん東京の天気", True, "東京の天気"),
    ("もしもし", True, ""),
    ("もしもーし。", True, ""),
    ("もしもし、もしもし", True, ""),
    ("もしもしスタック明日の天気", True, "明日の天気"),
    # 名前を忘れて言い、名前を付けて言い直した
    ("日経平均の値段スタック日経平均の値段", True, "日経平均の値段"),
    ("明日の天気、スタックちゃん、明日の天気は", True, "明日の天気は"),
    # 呼んでいない
    ("荷物をスタックして置いてね", False, "荷物をスタックして置いてね"),
    ("雪道で車がスタックした話", False, "雪道で車がスタックした話"),
    ("もしもし、佐藤です", False, "もしもし、佐藤です"),
    ("もしも雨なら", False, "もしも雨なら"),
    ("もし", False, "もし"),
    ("今日の天気", False, "今日の天気"),
    ("はなちゃんお茶飲む", False, "はなちゃんお茶飲む"),
    ("赤ちゃんが寝てるよ", False, "赤ちゃんが寝てるよ"),
    ("さくらちゃんこっちおいで", False, "さくらちゃんこっちおいで"),
    ("スタッフの人に聞いてみて", False, "スタッフの人に聞いてみて"),
    ("スタックの人に聞いてみて", False, "スタックの人に聞いてみて"),
    ("ストック買っておいて", False, "ストック買っておいて"),
    ("スタートしたよ", False, "スタートしたよ"),
    ("たくさん食べたね", False, "たくさん食べたね"),
    ("ちゃんと片付けてね", False, "ちゃんと片付けてね"),
    ("", False, ""),
]
ng = 0


def check(name, good, got=""):
    global ng
    ng += not good
    print("%-4s %s %s" % ("OK" if good else "NG", name, got))


def unit():
    for text, called, rest in CASES:
        got = split_call(text)
        check("判定 %r" % text, got == (called, rest), got)


async def live():
    import aiohttp

    import app
    import opus_codec

    async def voice(text):
        pcm = await app.openjtalk_tts(text)
        return app.resample_linear(pcm, app.DOWN_RATE, 16000)

    said = {t: await voice(t) for t in
            ("今日の天気を教えて", "スタックちゃん", "もしもし", "今日のニュースを教えて")}
    url = "ws://%s:%s/ws" % (os.environ.get("HOST", "127.0.0.1"),
                             os.environ.get("PORT", "8000"))
    async with aiohttp.ClientSession() as s:
        async with s.ws_connect(url, headers={
                "Protocol-Version": "1", "Device-Id": "aa:bb:cc:dd:ee:24",
                "Client-Id": "call-name-test"}) as ws:
            await ws.send_str(json.dumps({
                "type": "hello", "version": 1, "features": {"mcp": False},
                "transport": "websocket",
                "audio_params": {"format": "opus", "sample_rate": 16000,
                                 "channels": 1, "frame_duration": 60}}))
            await asyncio.wait_for(ws.receive(), 15)
            enc = opus_codec.Encoder(16000, 1, 60)
            listen = json.dumps({"type": "listen", "state": "start",
                                 "mode": "auto"})
            await ws.send_str(listen)

            async def ask(text, wait):
                """声を実時間で送り、最初の読み上げの文と、話し終わりからの秒を返す。"""
                quiet = bytes(2 * int(16000 * 1.2))
                pcm = said[text] + quiet if text else quiet
                done = time.monotonic() + len(said.get(text, b"")) / 32000.0

                async def send():
                    for p in enc.encode_stream(pcm):
                        await ws.send_bytes(p)
                        await asyncio.sleep(0.06)
                task = asyncio.ensure_future(send())
                first, stopped = None, False
                end = time.monotonic() + wait
                while time.monotonic() < end and not stopped:
                    try:
                        m = await asyncio.wait_for(
                            ws.receive(), max(0.05, end - time.monotonic()))
                    except asyncio.TimeoutError:
                        break
                    if m.type != aiohttp.WSMsgType.TEXT:
                        continue
                    d = json.loads(m.data)
                    if d.get("type") == "tts":
                        if d.get("state") == "sentence_start" and not first:
                            first = (d.get("text"), time.monotonic() - done)
                        elif d.get("state") == "stop" and first:
                            stopped = True
                await task
                if first:
                    await asyncio.sleep(2.5)       # 鳴り終わって聞き直すまで
                    await ws.send_str(listen)
                return first

            got = await ask("", 5)
            check("つながったら、すぐ「%s」と言う" % app.CALL_ACK,
                  bool(got) and got[0].startswith(app.CALL_ACK[:2]), got)
            await asyncio.sleep(app.CALL_WAIT_SEC + 1)  # つながった直後の受付を過ぎる
            got = await ask("今日の天気を教えて", 5)
            check("名前を呼んでいない会話には答えない", got is None, got)
            got = await ask("スタックちゃん", 8)
            check("名前だけで、すぐ「%s」と返す" % app.CALL_ACK,
                  bool(got) and got[0].startswith(app.CALL_ACK[:2])
                  and got[1] < 2.5, got)
            await asyncio.sleep(app.CALL_WAIT_SEC + 1)
            got = await ask("もしもし", 8)
            check("「もしもし」だけでも「%s」と返す" % app.CALL_ACK,
                  bool(got) and got[0].startswith(app.CALL_ACK[:2]), got)
            got = await ask("今日のニュースを教えて", 20)
            check("そのあとは名前なしで用件に答える", bool(got), got)


if __name__ == "__main__":
    unit()
    if "--unit" not in sys.argv:
        asyncio.run(live())
    print("RESULT:", "FAIL" if ng else "PASS")
    sys.exit(1 if ng else 0)
