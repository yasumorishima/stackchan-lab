# 調べもの（search_web）を、入れ替え後の本番のコードで呼んで確かめる。読むだけ・LLM には投げない。
# 1 回目は「徳川家康」で江戸幕府を拾い、「ブラックホール」は中身が無かった（2026-12-22）。
set -u
nice -n 10 ./.venv/bin/python - <<'PY'
import asyncio, time
import aiohttp
import server_tools

async def main():
    async with aiohttp.ClientSession() as s:
        for q in ("徳川家康", "ブラックホール", "オーロラ", "相対性理論", "アインシュタイン"):
            t = time.monotonic()
            text = await server_tools.search_web(s, {"query": q})
            print("%s: %.2f 秒: %s" % (q, time.monotonic() - t, text[:110]))
            await asyncio.sleep(2)

asyncio.run(main())
PY
