"""個別の会社の株価（日本・米国）。キー不要・無料。

- 値段: Yahoo Finance の chart API（株価指数と同じ取得先。東証は最大 20 分遅れ）
- 会社名 → 銘柄: ①手元の呼び名の表 ②東証の公式一覧（JPX・月 1 回だけ取り、手元に置く。
  公開レポには入れない）③Yahoo の検索（英語名だけ。日本語は 400 になる）
- 🔴 違う会社の株価を言うのがいちばん悪い。Yahoo の検索は「DeNA」で Denali を先頭に
  返すので、名前が合うものだけ採る。決めきれない時は値段を言わずに聞き返す
"""
import asyncio
import io
import json
import logging
import os
import re
import time
import unicodedata
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile

import aiohttp

log = logging.getLogger("stackchan")

HOSTS = ("query1.finance.yahoo.com", "query2.finance.yahoo.com")
UA = {"User-Agent": "Mozilla/5.0"}
JPX_PAGE = "https://www.jpx.co.jp/markets/statistics-equities/misc/01.html"
NAMES_PATH = os.environ.get("STOCK_NAMES_PATH", os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "cache", "jpx_names.json"))
NAMES_MAX_AGE = 30 * 86400      # 一覧は月 1 回の更新
NAMES_RETRY = 6 * 3600          # 取れなかった時、次に試すまで
PRICE_TTL = 60
# 米国の本市場（店頭 PNK や他国の写しは値が古い・通貨が違うので採らない）
US_EXCHANGES = {"NMS", "NGM", "NCM", "NYQ", "ASE", "BTS"}

# 呼び名 → (銘柄, 読む名前)。一覧の正式名と違う呼び方と、日本の別の会社に
# 当たってしまう米国の会社（アップル → アップルインターナショナル 等）
ALIASES = {
    "ホンダ": ("7267.T", "ホンダ"), "本田": ("7267.T", "ホンダ"),
    "ユニクロ": ("9983.T", "ユニクロのファーストリテイリング"),
    # 「ディーエヌエー」は「DNA」と聞こえる（合成音声で確認 2026-12-26）
    "DNA": ("2432.T", "ディーエヌエー"),
    "DENA": ("2432.T", "ディーエヌエー"), "ディーエヌエー": ("2432.T", "ディーエヌエー"),
    "パナソニック": ("6752.T", "パナソニック"),
    "三菱UFJ": ("8306.T", "三菱UFJフィナンシャルグループ"),
    "みずほ": ("8411.T", "みずほフィナンシャルグループ"),
    "三井住友": ("8316.T", "三井住友フィナンシャルグループ"),
    "三井住友銀行": ("8316.T", "三井住友フィナンシャルグループ"),
    "JR東日本": ("9020.T", "JR東日本"), "JR東海": ("9022.T", "JR東海"),
    "JR西日本": ("9021.T", "JR西日本"), "ディズニーランド": ("4661.T", "オリエンタルランド"),
    "セブンイレブン": ("3382.T", "セブンアンドアイ"), "マック": ("MCD", "マクドナルド"),
    "マクドナルド": ("MCD", "マクドナルド"),
    "日本マクドナルド": ("2702.T", "日本マクドナルド"),
    "全日空": ("9202.T", "ANA"), "ANA": ("9202.T", "ANA"),
    "日本航空": ("9201.T", "日本航空"), "JAL": ("9201.T", "日本航空"),
    "キオクシア": ("285A.T", "キオクシア"), "日産": ("7201.T", "日産自動車"),
    "京急": ("9006.T", "京急"), "京急電鉄": ("9006.T", "京急"), "小田急": ("9007.T", "小田急"),
    "京王": ("9008.T", "京王"), "東急": ("9005.T", "東急"),
    "新日鉄": ("5401.T", "日本製鉄"), "ダイハツ": ("7203.T", "ダイハツの親会社のトヨタ自動車"),
    "TSMC": ("TSM", "TSMC"), "ティーエスエムシー": ("TSM", "TSMC"),
    "アップル": ("AAPL", "アップル"), "APPLE": ("AAPL", "アップル"),
    "マイクロソフト": ("MSFT", "マイクロソフト"), "MICROSOFT": ("MSFT", "マイクロソフト"),
    "グーグル": ("GOOGL", "グーグルのアルファベット"),
    "GOOGLE": ("GOOGL", "グーグルのアルファベット"),
    "アルファベット": ("GOOGL", "グーグルのアルファベット"),
    "アマゾン": ("AMZN", "アマゾン"), "AMAZON": ("AMZN", "アマゾン"),
    "メタ": ("META", "メタ"), "META": ("META", "メタ"),
    "フェイスブック": ("META", "メタ"), "テスラ": ("TSLA", "テスラ"),
    "TESLA": ("TSLA", "テスラ"), "エヌビディア": ("NVDA", "エヌビディア"),
    "エヌヴィディア": ("NVDA", "エヌビディア"), "NVIDIA": ("NVDA", "エヌビディア"),
    "インテル": ("INTC", "インテル"), "INTEL": ("INTC", "インテル"),
    "AMD": ("AMD", "AMD"), "ネットフリックス": ("NFLX", "ネットフリックス"),
    "ディズニー": ("DIS", "ディズニー"), "コカコーラ": ("KO", "コカ・コーラ"),
    "スターバックス": ("SBUX", "スターバックス"), "オラクル": ("ORCL", "オラクル"),
    "スペースX": ("SPCX", "スペースエックス"), "SPACEX": ("SPCX", "スペースエックス"),
    "スペースエックス": ("SPCX", "スペースエックス"),
    "アンソロピック": ("ANT", "アンソロピック"), "ANTHROPIC": ("ANT", "アンソロピック"),
    "アンスロピック": ("ANT", "アンソロピック"),
}
SIZE_RANK = {"TOPIX Core30": 0, "TOPIX Large70": 1, "TOPIX Mid400": 2}
# 外しても同じ会社を指す語だけ。「電機」「自動車」を外すと「三菱」が三菱電機に決まる
_TAIL = re.compile(r"(フィナンシャルグループ|グループ|ホールディングス|HD|製作所)+$")

_names = []             # [(正規化した名前, 読む名前, コード, 規模の順位)]
_names_tried = -1e9
_names_lock = None
_prices = {}            # 銘柄 -> (取得時刻, meta)


def norm(s) -> str:
    s = unicodedata.normalize("NFKC", str(s or "")).upper()
    s = re.sub(r"(株式会社|\(株\))", "", s)
    return re.sub(r"[\s・.,、。'’\-－]", "", s)


# ---- 東証の一覧 --------------------------------------------------------------
def parse_jpx(blob) -> list:
    """data_j.xlsx → [[コード, 銘柄名, 規模区分]]（国内の会社だけ）。"""
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    z = zipfile.ZipFile(io.BytesIO(blob))
    shared = ["".join(t.text or "" for t in si.iter(ns + "t"))
              for si in ET.fromstring(z.read("xl/sharedStrings.xml")).iter(ns + "si")]
    rows, head = [], None
    for row in ET.fromstring(z.read("xl/worksheets/sheet1.xml")).iter(ns + "row"):
        cells = {}
        for c in row.iter(ns + "c"):
            v = c.find(ns + "v")
            if v is None:
                continue
            col = re.match(r"[A-Z]+", c.get("r")).group(0)
            cells[col] = shared[int(v.text)] if c.get("t") == "s" else v.text
        if head is None:
            head = {name: col for col, name in cells.items()}
            continue
        if "内国株式" in cells.get(head["市場・商品区分"], ""):
            rows.append([cells[head["コード"]], cells[head["銘柄名"]],
                         cells.get(head["規模区分"], "-")])
    return rows


def _use(rows) -> None:
    global _names
    _names = [(norm(n), unicodedata.normalize("NFKC", n), str(code),
               SIZE_RANK.get(size, 3)) for code, n, size in rows]


async def load_names(session) -> None:
    """一覧を用意する。起動時に呼ぶ。取れなくても米国株と呼び名の表は動く。"""
    global _names_tried, _names_lock
    if _names_lock is None:
        _names_lock = asyncio.Lock()
    async with _names_lock:
        fresh = False
        try:
            fresh = time.time() - os.path.getmtime(NAMES_PATH) < NAMES_MAX_AGE
            if not _names:
                with open(NAMES_PATH) as f:
                    _use(json.load(f))
        except (OSError, ValueError):
            fresh = False
        if (fresh and _names) or time.monotonic() - _names_tried < NAMES_RETRY:
            return
        _names_tried = time.monotonic()
        try:
            to = aiohttp.ClientTimeout(total=20)
            async with session.get(JPX_PAGE, headers=UA, timeout=to) as r:
                m = re.search(r'href="([^"]*data_j\.xlsx)"', await r.text())
            if not m:
                raise RuntimeError("一覧への link が無い")
            async with session.get(urllib.parse.urljoin(JPX_PAGE, m.group(1)),
                                   headers=UA, timeout=to) as r:
                r.raise_for_status()
                blob = await r.read()
            rows = await asyncio.get_running_loop().run_in_executor(
                None, parse_jpx, blob)
            if len(rows) < 1000:
                raise RuntimeError("一覧が短い（%d 社）" % len(rows))
            _use(rows)
            os.makedirs(os.path.dirname(NAMES_PATH), exist_ok=True)
            with open(NAMES_PATH + ".tmp", "w") as f:
                json.dump(rows, f, ensure_ascii=False)
            os.replace(NAMES_PATH + ".tmp", NAMES_PATH)
            log.info("東証の一覧: %d 社", len(rows))
        except Exception as e:  # noqa: BLE001
            log.warning("東証の一覧を取れない: %s: %s", type(e).__name__, e)


# ---- 会社名 → 銘柄 -----------------------------------------------------------
def find_local(company):
    """(銘柄, 読む名前, 確かか) / 候補の名前の list / None。"""
    q = norm(company)
    if not q:
        return None
    if q in ALIASES:
        return ALIASES[q] + (True,)
    for n, name, code, _r in _names:
        if q == n or q == code:
            return code + ".T", name, True
    base = _TAIL.sub("", q)
    if len(base) < 2:
        return None
    same = [x for x in _names if _TAIL.sub("", x[0]) == base]
    hits = same or [x for x in _names if x[0].startswith(q)]
    if not hits:
        # 途中に入っているだけでは、別の会社かもしれない。候補として聞き返す
        part = [x for x in _names if len(q) >= 3 and q in x[0]]
        return [x[1] for x in sorted(part, key=lambda x: x[3])[:3]] or None
    top = min(x[3] for x in hits)
    best = [x for x in hits if x[3] == top]
    if len(best) == 1:
        return best[0][2] + ".T", best[0][1], bool(same) or top < 3
    return [x[1] for x in best[:3]]


async def _get_json(session, path, params):
    err = None
    for host in HOSTS:
        try:
            async with session.get("https://%s%s" % (host, path), params=params, headers=UA,
                                   timeout=aiohttp.ClientTimeout(total=3)) as r:
                return await r.json()
        except Exception as e:  # noqa: BLE001
            err = e
            log.warning("stock %s %s: %s: %s", host, path, type(e).__name__, e)
    raise RuntimeError(str(err) or "unreachable")


def pick_quote(quotes, english):
    """検索結果から、名前が合う会社だけを採る。東証にもあれば東証を採る。"""
    q = norm(english)
    ok = []
    for x in quotes or []:
        name = x.get("longname") or x.get("shortname") or ""
        ex, sym = x.get("exchange"), x.get("symbol") or ""
        if x.get("quoteType") != "EQUITY" or (ex != "JPX" and ex not in US_EXCHANGES):
            continue
        words = re.findall(r"[A-Z0-9&]+", unicodedata.normalize("NFKC", name).upper())
        heads = {"".join(words[:i]) for i in range(1, len(words) + 1)}
        if re.sub(r"[^A-Z0-9&]", "", q) in heads or q == norm(sym.split(".")[0]):
            ok.append((sym, name))
    for sym, name in ok:
        if sym.endswith(".T") and name == ok[0][1]:
            return sym, name
    return ok[0] if ok else None


async def resolve(session, company, english):
    hit = find_local(company)
    if isinstance(hit, tuple) and hit[2]:
        return hit
    if isinstance(hit, list) and any(
            x[3] < 3 and x[0].startswith(norm(company)) for x in _names):
        return hit      # 「三菱」等。英語で探すと、そのうちの 1 社に勝手に決まる
    en = english if re.search(r"[A-Za-z]", english or "") else company
    if norm(en) in ALIASES:
        return ALIASES[norm(en)] + (True,)
    if re.fullmatch(r"[\x20-\x7e]+", en or ""):
        body = await _get_json(session, "/v1/finance/search",
                               {"q": en, "quotesCount": "8", "newsCount": "0"})
        got = pick_quote(body.get("quotes"), en)
        if got:
            log.info("株の検索 %r -> %s %s", en, *got)
            # 東証の会社は正式名を読む（取り違えたら聞いて分かるように）
            jp = [x[1] for x in _names if x[2] + ".T" == got[0]]
            return got[0], (jp or [company or got[1]])[0], True
    return hit


# ---- 値段 --------------------------------------------------------------------
def _money(v, cur) -> str:
    v = abs(float(v))
    unit = {"JPY": "円", "USD": "ドル"}.get(cur, cur or "")
    s = "%.1f" % v if v < 1000 else "%.0f" % v
    return (s[:-2] if s.endswith(".0") else s) + unit


def line(name, meta, now=None) -> str:
    now = time.time() if now is None else now
    cur, price = meta.get("currency"), float(meta["regularMarketPrice"])
    reg = (meta.get("currentTradingPeriod") or {}).get("regular") or {}
    mt = meta.get("regularMarketTime") or 0
    is_open = bool(reg.get("start") and reg["start"] <= now < reg.get("end", 0)
                   and mt >= reg["start"])
    if is_open:
        t = time.gmtime(mt + 32400)     # 日本時間
        when = "%d時%d分の時点で" % (t.tm_hour, t.tm_min)
    else:
        t = time.gmtime(mt + (meta.get("gmtoffset") or 0))   # 取引所の日付
        when = "%s%d月%d日の終値で" % (
            "" if cur == "JPY" else "現地", t.tm_mon, t.tm_mday)
    out = "%sの株価は、%s%sです。" % (name, when, _money(price, cur))
    prev = meta.get("chartPreviousClose")
    if prev:
        d = price - float(prev)
        amount = _money(d, cur)
        if abs(d) / float(prev) < 0.0005:
            out += "前の日とほぼ同じです。"
        else:
            out += "前の日より%s、%.1fパーセント%sです。" % (
                amount, abs(d) / float(prev) * 100, "高い" if d > 0 else "安い")
    return out


async def _meta(session, symbol):
    hit = _prices.get(symbol)
    if hit and time.monotonic() - hit[0] < PRICE_TTL:
        return hit[1]
    body = await _get_json(session, "/v8/finance/chart/" + urllib.parse.quote(symbol),
                           {"interval": "1d", "range": "1d"})
    res = (body.get("chart") or {}).get("result") or []
    meta = res[0].get("meta") if res else None
    if not meta or not meta.get("regularMarketPrice"):
        return None
    if len(_prices) > 100:
        _prices.clear()
    _prices[symbol] = (time.monotonic(), meta)
    return meta


# 「トヨタの株価」「ソニーの株いくら」から会社名を取る
_ASK = re.compile(r"(?:^|[、。\s])([^、。\s]{2,20}?)(?:の|って)?\s*(?:株価|株)(?!式|主)")


def company_from_text(text) -> str:
    m = _ASK.search(text or "")
    return m.group(1) if m else ""


async def get_stock_price(session, args, ctx=None) -> str:
    """そのまま読む文を返す（app.READ_AS_IS_TOOLS）。分からない時も error にしない
    ＝モデルに渡すと、Wikipedia で調べ直して別の会社の話をした（本番 2026-12-26）。"""
    company = str((args or {}).get("company") or "").strip()
    english = str((args or {}).get("english_name") or "").strip()
    company = re.sub(r"の?(株価|株)$", "", company)
    if not company and not english:
        company = company_from_text((ctx or {}).get("utterance"))
    if not company and not english:
        return "どの会社の株価か、会社の名前を言ってね。"
    try:
        if not _names:
            await load_names(session)
        hit = await resolve(session, company, english)
        if isinstance(hit, list):
            if len(hit) == 1:
                return "%sのことかな？会社の名前で、もう一度聞いてね。" % hit[0]
            return "%sは、%sなどがあります。どの会社か、名前を言ってね。" % (
                company, "、".join(hit))
        if not hit:
            return ("%sの株価は見つかりませんでした。上場していない会社か、"
                    "名前を聞きまちがえたかもしれません。" % (company or english))
        meta = await _meta(session, hit[0])
        if meta is None:
            return "%sの株価は見つかりませんでした。" % hit[1]
        return line(hit[1], meta)
    except Exception as e:  # noqa: BLE001
        log.warning("stock price %r: %s: %s", company, type(e).__name__, e)
        return "いま%sの株価を調べられませんでした。少したってから聞いてね。" % (
            company or english)
