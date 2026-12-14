# 調べもの（search_web・Wikipedia 検索）が家の Pi から届くかを 1 回だけ確かめる。
# クラウドの共有 IP は回数制限で弾かれたので、本番の回線で見る。結果は 3 語ぶんの冒頭だけ出す。
set -u
for q in オーロラ 徳川家康 ブラックホール; do
  enc=$(python3 -c 'import sys,urllib.parse;print(urllib.parse.quote(sys.argv[1]))' "$q")
  url="https://ja.wikipedia.org/w/api.php?action=query&generator=search&gsrsearch=$enc&gsrlimit=3&prop=extracts&exintro=1&explaintext=1&exsentences=2&redirects=1&format=json&formatversion=2"
  out=$(curl -s -m 6 -w '\n%{http_code} %{time_total}' -A "stackchan-server/1.0 (https://github.com/yasumorishima/stackchan-lab)" "$url")
  meta=$(printf '%s' "$out" | tail -1)
  body=$(printf '%s' "$out" | sed '$d' | python3 -c 'import sys,json
try:
  p=json.load(sys.stdin)["query"]["pages"]; p.sort(key=lambda x:x.get("index",99)); print(p[0]["title"], "|", p[0].get("extract","")[:60].replace("\n"," "))
except Exception as e: print("読めない:", type(e).__name__)')
  echo "$q: HTTP/秒 $meta: $body"
done
