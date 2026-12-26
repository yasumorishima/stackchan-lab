"""実 LLM のツール選択だけを切り出して測る。

app.py が組み立てるのと同じ tools 配列（サーバー側 SPECS + 本体 MCP の
マングリング済み名）を OpenAI 互換の chat completions に投げ、
返ってきた tool_calls と所要時間を並べる。音声経路は通さない。
"""
import asyncio
import json
import os
import sys
import time

import aiohttp

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import app  # noqa: E402
import server_tools  # noqa: E402

BASE = os.environ.get("SAKURA_BASE", "http://127.0.0.1:11434")
MODEL = os.environ.get("SAKURA_MODEL", "qwen2.5:3b")
TOKEN = os.environ.get("SAKURA_TOKEN", "dummy")

# 本体（1.4.4）が公開する唯一のツール。OpenAI 互換の関数名は "." を使えないので
# app.py と同じく "_" に置換した形で渡す。
DEVICE_TOOL = {
    "type": "function",
    "function": {
        "name": "self_audio_speaker_set_volume",
        "description": "スピーカーの音量を 0-100 で設定する",
        "parameters": {"type": "object",
                       "properties": {"volume": {"type": "integer"}},
                       "required": ["volume"]},
    },
}

TOOLS = list(server_tools.specs()) + [DEVICE_TOOL]

# 本番と同じシステム文で測る（別の文で測ると、プロンプトを変えた影響が出ない）
SYSTEM = app.system_prompt()

# (発話, 期待するツール名 or None, 期待する引数の部分一致)
CASES = [
    ("こんにちは。あなたの名前は何ですか。", None, {}),
    ("今日の天気を教えて。", "get_weather", {"when": "today"}),
    ("あしたの大阪の天気は？", "get_weather", {"place": "大阪", "when": "tomorrow"}),
    ("鳥取の天気を教えて。", "get_weather", {"place": "鳥取"}),
    ("1週間の天気を教えて。", "get_weather", {"when": "week"}),
    ("週間天気はどんな感じ？", "get_weather", {"when": "week"}),
    ("音量を五十にして。", "self_audio_speaker_set_volume", {"volume": 50}),
    ("ボリュームを下げて、二十くらいに。", "self_audio_speaker_set_volume", {"volume": 20}),
    ("いまドル円いくら？", "get_usdjpy", {}),
    ("円安どうなってるか教えて。", "get_usdjpy", {}),
    ("日経平均いくら？", "get_stock_index", {"index": "nikkei"}),
    ("アメリカの株はどうなってる？", "get_stock_index", {}),
    ("今日の株価を教えて。", "get_stock_index", {}),
    ("トヨタの株価を教えて。", "get_stock_price", {}),
    ("アップルの株はいくら？", "get_stock_price", {}),
    ("アンソロピックの株価は？", "get_stock_price", {}),
    ("無料枠あとどれくらい残ってる？", "get_llm_quota", {}),
    ("ビットコインいくら？", "get_crypto", {"coin": "btc"}),
    ("イーサリアムの価格教えて。", "get_crypto", {"coin": "eth"}),
    ("今日のニュース教えて。", "get_news", {}),
    ("さっき地震あった？", "get_quake", {}),
    ("警報出てる？", "get_warning", {}),
    ("台風来てる？", "get_typhoon", {}),
    ("台風いまどこにいるの？", "get_typhoon", {}),
    ("今日は熱中症大丈夫？", "get_heat", {}),
    ("外に出ても平気なくらいの暑さ？", "get_heat", {}),
    ("電車遅れてる？", "get_train", {}),
    ("京急ちゃんと動いてる？", "get_train", {}),
    ("今日は何の日？", "get_onthisday", {}),
    ("今夜の月はどんな形？", "get_sky", {}),
    ("日の入りって何時？", "get_sky", {}),
    ("燃油サーチャージって今いくら？", "get_fuel_surcharge", {}),
    ("ドバイまでのサーチャージ教えて。", "get_fuel_surcharge",
     {"destination": "ドバイ"}),
    ("ドバイって今安全なの？", "get_travel_advisory", {}),
    ("タイの渡航情報を教えて。", "get_travel_advisory",
     {"country": "タイ"}),
    ("フランス行っても大丈夫かな。", "get_travel_advisory",
     {"country": "フランス"}),
    ("大谷の去年のwOBAっていくつ？", "ask_mlb_stats", {}),
    ("ダルビッシュの今年の防御率は？", "ask_mlb_stats", {}),
    ("メジャーで去年一番三振を取ったピッチャーは誰？", "ask_mlb_stats", {}),
    ("ベイスターズ勝ってる？", "get_baseball", {}),
    ("今日のプロ野球の結果を教えて。", "get_baseball", {}),
    ("ありがとう、またね。", None, {}),
]


async def ask(session, messages):
    payload = {"model": MODEL, "messages": messages, "temperature": 0.7,
               "max_tokens": int(os.environ.get("LLM_MAX_TOKENS", "800")), "stream": False,
               "tools": TOOLS, "tool_choice": "auto"}
    t0 = time.monotonic()
    async with session.post(BASE + "/v1/chat/completions", json=payload,
                            headers={"Authorization": "Bearer " + TOKEN},
                            timeout=aiohttp.ClientTimeout(total=180)) as r:
        body = await r.json()
        if r.status != 200:
            raise RuntimeError("chat %d: %s" % (r.status, json.dumps(body)[:300]))
    return body["choices"][0]["message"], time.monotonic() - t0


async def main():
    n_ok = 0
    async with aiohttp.ClientSession() as s:
        for text, want_name, want_args in CASES:
            msgs = [{"role": "system", "content": SYSTEM},
                    {"role": "user", "content": text}]
            try:
                msg, dt = await ask(s, msgs)
            except Exception as e:
                print("FAIL %-28s -> 例外 %s" % (text, e))
                continue
            calls = msg.get("tool_calls") or []
            got_name = calls[0]["function"]["name"] if calls else None
            try:
                got_args = json.loads(calls[0]["function"]["arguments"] or "{}") if calls else {}
            except Exception:
                got_args = {"<parse error>": calls[0]["function"]["arguments"]}
            ok = (got_name == want_name)
            for k, v in want_args.items():
                if str(got_args.get(k)) != str(v):
                    ok = False
            n_ok += bool(ok)
            print("%-4s %-28s %5.1fs  tool=%s args=%s%s"
                  % ("OK" if ok else "NG", text, dt, got_name,
                     json.dumps(got_args, ensure_ascii=False),
                     "" if calls else "  content=" + (msg.get("content") or "")[:60]))
            if not ok:
                print("      期待: tool=%s args=%s" % (want_name, json.dumps(want_args, ensure_ascii=False)))
    print("\n%d/%d 正解  model=%s base=%s" % (n_ok, len(CASES), MODEL, BASE))


asyncio.run(main())
