# 名前を優先して聞く設定（hotwords）が Pi の sherpa-onnx で効くかと、かかる時間を見る。
# 作った音声だけを使う。設定ファイルは読まない・LLM には投げない。
set -u
nice -n 10 ./.venv/bin/python - <<'PY'
import asyncio, time
import sherpa_onnx
import app, call_name, local_stt
print("sherpa_onnx", sherpa_onnx.__version__)
rec = local_stt._load_sherpa()
async def main():
    for t in ("スタックちゃん", "スタックちゃん", "スタック", "スタック、今日の天気"):
        pcm = app.resample_linear(await app.openjtalk_tts(t), app.DOWN_RATE, 16000)
        t0 = time.monotonic()
        got = local_stt._sherpa_sync(pcm, 16000)
        print("%s -> %s %s %.2f 秒" % (t, got, call_name.split_call(got), time.monotonic() - t0))
asyncio.run(main())
PY
