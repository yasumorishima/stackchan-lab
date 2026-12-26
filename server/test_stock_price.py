"""個別株（stock_price.py）の試験。通信しない（取得先の応答は手元の形で代用）。

いちばん見たいのは、**違う会社の株価を言わない**こと。

  ./.venv/bin/python test_stock_price.py
"""
import asyncio
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["STOCK_NAMES_PATH"] = os.path.join(tempfile.mkdtemp(), "names.json")

import app
import server_tools
import stock_price as sp

NG = []


def check(name, ok, got=""):
    print("%s %s %s" % ("OK  " if ok else "NG  ", name, "" if ok else repr(got)))
    if not ok:
        NG.append(name)


sp._use([["7203", "トヨタ自動車", "TOPIX Core30"], ["3116", "トヨタ紡織", "TOPIX Mid400"],
         ["6758", "ソニーグループ", "TOPIX Core30"],
         ["8729", "ソニーフィナンシャルグループ", "TOPIX Mid400"],
         ["8058", "三菱商事", "TOPIX Core30"], ["7011", "三菱重工業", "TOPIX Core30"],
         ["6503", "三菱電機", "TOPIX Core30"], ["7211", "三菱自動車工業", "TOPIX Mid400"],
         ["6501", "日立製作所", "TOPIX Core30"], ["6305", "日立建機", "TOPIX Mid400"],
         ["9434", "ソフトバンク", "TOPIX Core30"], ["9984", "ソフトバンクグループ", "TOPIX Core30"],
         ["2788", "アップルインターナショナル", "-"], ["3350", "メタプラネット", "-"],
         ["9433", "ＫＤＤＩ", "TOPIX Core30"]])

for said, want in (("トヨタ", "7203.T"), ("ソニー", "6758.T"), ("日立", "6501.T"),
                   ("ソフトバンク", "9434.T"), ("ソフトバンクグループ", "9984.T"),
                   ("三菱電機", "6503.T"), ("KDDI", "9433.T"), ("kddi", "9433.T"),
                   ("7203", "7203.T"), ("アップル", "AAPL"), ("メタ", "META"),
                   ("ホンダ", "7267.T"), ("コカ・コーラ", "KO"), ("スペースX", "SPCX"),
                   ("アンソロピック", "ANT")):
    got = sp.find_local(said)
    check("「%s」→ %s" % (said, want), isinstance(got, tuple) and got[0] == want, got)
check("「三菱」は決めつけず聞き返す", isinstance(sp.find_local("三菱"), list), sp.find_local("三菱"))
check("途中に入っているだけの会社に決めない",
      sp.find_local("プラネット") == ["メタプラネット"], sp.find_local("プラネット"))
check("無い会社は None", sp.find_local("ぬるぽ商店") is None)


def quote(sym, ex, name, kind="EQUITY"):
    return {"symbol": sym, "exchange": ex, "longname": name, "quoteType": kind}


check("DeNA で Denali を採らない", sp.pick_quote(
    [quote("DNLI", "NMS", "Denali Therapeutics Inc."),
     quote("2432.T", "JPX", "DeNA Co., Ltd.")], "DeNA") == ("2432.T", "DeNA Co., Ltd."))
check("東証にもある会社は東証を採る", (sp.pick_quote(
    [quote("TM", "NYQ", "Toyota Motor Corporation"),
     quote("7203.T", "JPX", "Toyota Motor Corporation")], "Toyota") or [""])[0] == "7203.T")
check("会社の名前が入った投信は採らない", sp.pick_quote(
    [quote("AAA", "NMS", "Direxion Daily Example Bull 2X ETF"),
     quote("BBB", "PCX", "Example Fund", "ETF")], "Example") is None)
check("店頭の写しは採らない", sp.pick_quote([quote("NTDOY", "PNK", "Nintendo Co., Ltd.")],
                                   "Nintendo") is None)

for said, want in (("トヨタの株価教えて", "トヨタ"), ("スタック、ソニーの株いくら", "ソニー"),
                   ("株式会社って何", ""), ("今日は暑い", "")):
    check("発話「%s」の会社名" % said, sp.company_from_text(said) == want,
          sp.company_from_text(said))

NOW = 1_800_000_000
JP = {"currency": "JPY", "regularMarketPrice": 3540.0, "chartPreviousClose": 3551.0,
      "regularMarketTime": NOW - 60, "gmtoffset": 32400,
      "currentTradingPeriod": {"regular": {"start": NOW - 3600, "end": NOW + 3600}}}
t = time.gmtime(NOW - 60 + 32400)
check("取引中は時刻を言う", sp.line("トヨタ", JP, NOW)
      == "トヨタの株価は、%d時%d分の時点で3540円です。前の日より11円、0.3パーセント安いです。"
      % (t.tm_hour, t.tm_min), sp.line("トヨタ", JP, NOW))
check("閉まっていれば終値と言う", "日の終値で3540円" in sp.line("トヨタ", JP, NOW + 7200))
US = dict(JP, currency="USD", regularMarketPrice=26.7, chartPreviousClose=26.7, gmtoffset=-18000)
s = sp.line("ファイザー", US, NOW + 7200)
check("米国はドルと現地の日付", "現地" in s and "26.7ドル" in s and "ほぼ同じ" in s, s)
said = "".join(app.plain_sentences(app.clean_reply(sp.line("トヨタ", dict(JP, regularMarketPrice=606.4), NOW))))
check("小数点で文が切れない", "606.4円" in said and "パーセント" in said, said)


class Down:
    def get(self, *a, **k):
        raise OSError("down")


async def main():
    sp._names_tried = time.monotonic()
    got = await server_tools.call(Down(), "get_stock_price", {"company": "トヨタ", "english_name": "Toyota"})
    check("取得先が落ちていたら値段を言わない", "調べられませんでした" in got, got)
    got = await server_tools.call(Down(), "get_stock_price", {})
    check("会社名が無ければ聞き返す", "会社の名前" in got, got)
    got = await server_tools.call(Down(), "get_stock_price", {"company": "三菱の株価", "english_name": "Mitsubishi"})
    check("決めきれない時は候補を言う", "三菱商事" in got and "名前を言ってね" in got, got)
    names = [s["function"]["name"] for s in server_tools.specs()]
    check("道具として渡る・そのまま読む", "get_stock_price" in names
          and "get_stock_price" in app.READ_AS_IS_TOOLS)


asyncio.run(main())
print("RESULT:", "PASS" if not NG else "FAIL %s" % NG)
sys.exit(1 if NG else 0)
