#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
NFL 観戦優先度ガイド ジェネレーター
============================================
ESPN の公開データ(APIキー不要・無料)から NFL の試合を取得し、
- プレイオフ影響度 / 地区順位影響度 / 得点 / 接戦度 / 逆転数
の5要素を重み付け合成して ⭐️1〜5 を算出。
勝者・最終スコアは一切表示せず(=ネタバレ防止)、
「接戦」「撃ち合い」等のネタバレにならない特徴のみをタグ/レビューで見せる。

- 進行中シーズンをトップ、過去シーズンは折りたたみ
- preseason各week / regular各week / wildcard / divisional / conference / superbowl で分割
- 49ers(SF)の試合は評価に関わらず各セクション最上段、それ以外は⭐️(スコア)順

出力: index.html(単一ファイル・自己完結)
キャッシュ: data/games_<year>.json(確定した試合は再取得しない)
チーム詳細: data/teams/<year>/<略称>.js(略称クリック時にページが読み込む戦績・選手スタッツ)
"""

import argparse
import concurrent.futures
import datetime as dt
import json
import os
import random
import sys
import time
import urllib.request
import urllib.error

BASE = "https://site.api.espn.com/apis/site/v2/sports/football/nfl"
STATS_BASE = "https://site.web.api.espn.com/apis/site/v2/sports/football/nfl"
HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(HERE, "data")
TEAM_DIR = os.path.join(DATA_DIR, "teams")
OUT_HTML = os.path.join(HERE, "index.html")
UA = {"User-Agent": "curl/8.4.0"}  # ESPN の WAF は素っ気ない/一部の UA を弾くため curl 相当を使用

PIN_TEAM = "SF"  # 49ers を最上段固定
TEAM_PAST_SEASONS = 3  # チーム詳細で選べる過去シーズン数(今季は別途必ず含む)

# NFL 地区マップ(ESPN 略称ベース)。地区対決判定に使用。
DIVISIONS = {
    "BUF": ("AFC", "East"), "MIA": ("AFC", "East"), "NE": ("AFC", "East"), "NYJ": ("AFC", "East"),
    "BAL": ("AFC", "North"), "CIN": ("AFC", "North"), "CLE": ("AFC", "North"), "PIT": ("AFC", "North"),
    "HOU": ("AFC", "South"), "IND": ("AFC", "South"), "JAX": ("AFC", "South"), "TEN": ("AFC", "South"),
    "DEN": ("AFC", "West"), "KC": ("AFC", "West"), "LV": ("AFC", "West"), "LAC": ("AFC", "West"),
    "DAL": ("NFC", "East"), "NYG": ("NFC", "East"), "PHI": ("NFC", "East"), "WSH": ("NFC", "East"),
    "CHI": ("NFC", "North"), "DET": ("NFC", "North"), "GB": ("NFC", "North"), "MIN": ("NFC", "North"),
    "ATL": ("NFC", "South"), "CAR": ("NFC", "South"), "NO": ("NFC", "South"), "TB": ("NFC", "South"),
    "ARI": ("NFC", "West"), "LAR": ("NFC", "West"), "SF": ("NFC", "West"), "SEA": ("NFC", "West"),
}

# ⭐️ 合成の重み(調整可能)
WEIGHTS = {
    "excitement": 0.55,   # 接戦度・リード変動・逆転(watchability)
    "importance": 0.30,   # プレイオフ/地区順位への影響度(stakes)
    "scoring": 0.15,      # 得点(点の多さ)
}
# excitement 内部の内訳
EXC_WEIGHTS = {"tension": 0.35, "swing": 0.30, "leadchg": 0.20, "comeback": 0.15}

POST_ROUNDS = {1: "wildcard", 2: "divisional", 3: "conference", 5: "superbowl"}
ROUND_LABEL = {
    "wildcard": "ワイルドカード", "divisional": "ディビジョナル",
    "conference": "カンファレンス", "superbowl": "スーパーボウル",
}


# ---------------------------------------------------------------------------
# 取得
# ---------------------------------------------------------------------------
def fetch_json(url, timeout=25):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def current_pointer():
    """現在のシーズン年・種別・週を返す。週は「進行中の週」を指す。"""
    d = fetch_json(BASE + "/scoreboard")
    s = d["leagues"][0]["season"]
    wk = int((d.get("week") or {}).get("number") or 0)
    return int(s["year"]), int(s["type"]["type"]), wk


def scoreboard_events(year, seasontype, week):
    url = f"{BASE}/scoreboard?dates={year}&seasontype={seasontype}&week={week}"
    try:
        d = fetch_json(url)
    except Exception:
        return []
    return d.get("events", [])


def game_summary(event_id):
    return fetch_json(f"{BASE}/summary?event={event_id}")


# ---------------------------------------------------------------------------
# 指標の算出
# ---------------------------------------------------------------------------
def clamp(x, lo=0.0, hi=1.0):
    return max(lo, min(hi, x))


def analyze(event, summary, seasontype, week):
    """1試合の指標・⭐️・レビューを算出。勝者/スコアは戻り値に含めるが表示はしない。"""
    comp = summary.get("header", {}).get("competitions", [{}])[0]
    competitors = comp.get("competitors", [])
    home = away = None
    for c in competitors:
        team = c.get("team", {})
        info = {
            "abbr": team.get("abbreviation", "?"),
            "name": team.get("shortDisplayName") or team.get("displayName") or "",
            "logo": f"https://a.espncdn.com/i/teamlogos/nfl/500/{(team.get('abbreviation','') or '').lower()}.png",
            "score": int(c.get("score") or 0),
        }
        if c.get("homeAway") == "home":
            home = info
        else:
            away = info
    if not home or not away:
        return None

    total_points = home["score"] + away["score"]
    margin = abs(home["score"] - away["score"])

    # --- scoring plays からスコアのリード変遷 ---
    score_lead_changes = 0
    prev_sign = 0
    for sp in summary.get("scoringPlays", []):
        diff = int(sp.get("homeScore", 0)) - int(sp.get("awayScore", 0))
        sign = (diff > 0) - (diff < 0)
        if sign != 0 and prev_sign != 0 and sign != prev_sign:
            score_lead_changes += 1
        if sign != 0:
            prev_sign = sign

    # --- win probability(あれば)---
    wp = [e.get("homeWinPercentage") for e in summary.get("winprobability", [])
          if e.get("homeWinPercentage") is not None]
    has_wp = len(wp) >= 5

    if has_wp:
        # 勝者視点の勝率系列
        home_won = home["score"] > away["score"]
        win_series = wp if home_won else [1 - x for x in wp]
        # 総変動量(excitement index)
        swing_total = sum(abs(wp[i] - wp[i - 1]) for i in range(1, len(wp)))
        swing_norm = clamp(swing_total / 8.0)
        # 勝率50%を跨いだ回数
        wp_lead_changes = 0
        for i in range(1, len(wp)):
            if (wp[i] - 0.5) * (wp[i - 1] - 0.5) < 0:
                wp_lead_changes += 1
        # 緊張度: 勝率が15%〜85%に収まっていた割合
        tension = sum(1 for x in wp if 0.15 < x < 0.85) / len(wp)
        # 逆転度: 勝者が最も追い込まれた時の勝率(低いほど大逆転)
        min_winner_wp = min(win_series)
        comeback = clamp((0.5 - min_winner_wp) / 0.4) if min_winner_wp < 0.5 else 0.0
        leadchg_norm = clamp(wp_lead_changes / 6.0)
    else:
        # フォールバック(preseason 等 WP 無し): スコア主体で近似
        swing_norm = clamp(score_lead_changes / 5.0)
        tension = clamp(1.0 - margin / 21.0)
        comeback = clamp((score_lead_changes - 1) / 4.0) if score_lead_changes >= 2 else 0.0
        leadchg_norm = clamp(score_lead_changes / 4.0)
        wp_lead_changes = score_lead_changes

    scoring_norm = clamp((total_points - 24) / 44.0)

    excitement = (EXC_WEIGHTS["tension"] * tension
                  + EXC_WEIGHTS["swing"] * swing_norm
                  + EXC_WEIGHTS["leadchg"] * leadchg_norm
                  + EXC_WEIGHTS["comeback"] * comeback)

    # --- 重要度(プレイオフ影響度 + 地区順位影響度)---
    same_div = (DIVISIONS.get(home["abbr"], (None, None))
                == DIVISIONS.get(away["abbr"], (None, "x"))
                and home["abbr"] in DIVISIONS)
    if seasontype == 3:  # postseason
        round_key = POST_ROUNDS.get(week, "wildcard")
        importance = {"wildcard": 0.90, "divisional": 0.95,
                      "conference": 0.98, "superbowl": 1.0}[round_key]
    elif seasontype == 2:  # regular
        # 週の後半ほどプレイオフ影響大
        base = 0.45 + 0.40 * clamp((week - 1) / 17.0)
        if same_div:
            base += 0.15  # 地区順位への影響
        importance = clamp(base)
    else:  # preseason
        importance = 0.18

    overall = (WEIGHTS["excitement"] * excitement
               + WEIGHTS["importance"] * importance
               + WEIGHTS["scoring"] * scoring_norm)
    overall = clamp(overall)
    stars = int(round(1 + overall * 4))
    stars = max(1, min(5, stars))

    tags = build_tags(seasontype, week, same_div, tension, swing_norm,
                      wp_lead_changes, comeback, scoring_norm, total_points,
                      home["abbr"], away["abbr"])
    review = build_review(event, seasontype, week, same_div, tension, swing_norm,
                          wp_lead_changes, comeback, scoring_norm, total_points)

    return {
        "id": event["id"],
        "date": event.get("date"),
        "home": {k: home[k] for k in ("abbr", "name", "logo")},
        "away": {k: away[k] for k in ("abbr", "name", "logo")},
        "stars": stars,
        "score": round(overall, 4),  # 並び替え用の連続値
        "tags": tags,
        "review": review,
        "pinned": home["abbr"] == PIN_TEAM or away["abbr"] == PIN_TEAM,
        "final": event.get("status", {}).get("type", {}).get("name") == "STATUS_FINAL",
        # metrics(参考・非表示のものも保持)
        "_m": {"tension": round(tension, 3), "swing": round(swing_norm, 3),
               "leadchg": wp_lead_changes, "comeback": round(comeback, 3),
               "points": total_points, "importance": round(importance, 3)},
    }


# ---------------------------------------------------------------------------
# タグ / レビュー(ネタバレなし・映画評風)
# ---------------------------------------------------------------------------
def build_tags(seasontype, week, same_div, tension, swing, leadchg,
               comeback, scoring_norm, total_points, home_abbr, away_abbr):
    tags = []
    if home_abbr == PIN_TEAM or away_abbr == PIN_TEAM:
        tags.append("49ers")
    if seasontype == 3:
        tags.append(ROUND_LABEL[POST_ROUNDS.get(week, "wildcard")])
    elif seasontype == 2:
        if same_div:
            tags.append("地区対決")
        if week >= 15:
            tags.append("プレイオフ争い")
    else:
        tags.append("プレシーズン")
    if tension >= 0.6 or swing >= 0.8:
        tags.append("大接戦")
    elif tension >= 0.4:
        tags.append("接戦")
    if leadchg >= 4:
        tags.append("シーソー")
    if comeback >= 0.5:
        tags.append("劇的な巻き返し")
    if total_points >= 55:
        tags.append("撃ち合い")
    elif total_points <= 30:
        tags.append("守備戦")
    return tags


def build_review(event, seasontype, week, same_div, tension, swing, leadchg,
                 comeback, scoring_norm, total_points):
    rnd = random.Random(event["id"])  # 試合ごとに決定的(毎回同じ文)

    # ステークス前置き
    if seasontype == 3:
        rk = POST_ROUNDS.get(week, "wildcard")
        stakes = {
            "wildcard": ["負けられないポストシーズン初戦。", "一発勝負のワイルドカード。"],
            "divisional": ["勝てば残り2、負ければ終わりの一戦。", "頂点が見えてくるディビジョナル。"],
            "conference": ["カンファレンス制覇をかけた大一番。", "スーパーボウルへの最後の関門。"],
            "superbowl": ["シーズンの頂点を決める頂上決戦。", "全てがかかった最終決戦。"],
        }[rk]
    elif seasontype == 2:
        if week >= 15:
            stakes = ["プレイオフ争いに直結する終盤戦。", "順位に大きく響く重要局面。"]
        elif same_div:
            stakes = ["地区の順位を左右するライバル対決。", "意地がぶつかる地区対決。"]
        else:
            stakes = ["レギュラーシーズンの一戦。", "各チームの現在地が見える一戦。"]
    else:
        stakes = ["本番前の調整ゲーム。", "若手の見どころ中心のプレシーズン。"]

    # テンション本文
    if tension >= 0.6 or swing >= 0.85:
        body = ["最後の1プレーまで先が読めない、心臓に悪い展開。",
                "終始どちらに転んでもおかしくない緊張感が続く。",
                "手に汗握る攻防が最後まで途切れない。"]
    elif tension >= 0.4 or swing >= 0.6:
        body = ["終盤までもつれ込み、目が離せない。",
                "一進一退でじわじわ盛り上がる展開。",
                "要所に山場があり見応え十分。"]
    elif tension >= 0.2:
        body = ["中盤に見どころのある手堅い試合。",
                "落ち着いて観られる、ほどよい緊張感。"]
    else:
        body = ["流れが読みやすく、気楽に流し観できる一戦。",
                "波乱は少なめ、結果を気にせず楽しめる。"]

    parts = [rnd.choice(stakes), rnd.choice(body)]

    # スパイス(重複しすぎないよう最大1つ)
    spice = []
    if comeback >= 0.5:
        spice.append("劣勢からの巻き返しの気配あり。")
    if leadchg >= 4:
        spice.append("リードが何度も入れ替わるシーソーゲーム。")
    if total_points >= 55:
        spice.append("攻撃陣が躍動する点の取り合い。")
    elif total_points <= 30 and seasontype != 1:
        spice.append("締まった守備戦、ロースコアの妙。")
    if spice:
        parts.append(rnd.choice(spice))

    return "".join(parts)


# ---------------------------------------------------------------------------
# シーズン収集(キャッシュ利用)
# ---------------------------------------------------------------------------
def cache_path(year):
    return os.path.join(DATA_DIR, f"games_{year}.json")


def load_cache(year):
    p = cache_path(year)
    if os.path.exists(p):
        try:
            with open(p, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_cache(year, cache):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(cache_path(year), "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False)


def phase_weeks(seasontype):
    if seasontype == 1:
        return list(range(1, 5))          # preseason wk1-4
    if seasontype == 2:
        return list(range(1, 19))         # regular wk1-18
    return [1, 2, 3, 5]                    # postseason(4=Pro Bowl は除外)


def collect_season(year, max_workers=8, verbose=True, live=None):
    """1シーズン分を集めて {phase: {...}} を返す。確定済みはキャッシュから。

    表示方針: **終了(STATUS_FINAL)した試合を1つずつ採用**する。
    週の全試合が揃うのを待たず、終わった試合から順に表示される。
    進行中・予定の試合は結果が出ないため除外(レビュー・採点ができないため)。
    ESPN の現在週ポインタ(不安定・端境期にリセットされる)には依存しない。
    (live 引数は後方互換のため受け取るが、除外には使用しない)
    """
    cache = load_cache(year)  # id -> analyzed dict
    # 収集対象イベント: (seasontype, week, event)
    jobs = []
    for st in (1, 2, 3):
        for wk in phase_weeks(st):
            evs = scoreboard_events(year, st, wk)
            if not evs:
                continue  # まだ試合が組まれていない週
            for ev in evs:
                status = ev.get("status", {}).get("type", {}).get("name")
                if status != "STATUS_FINAL":
                    continue  # 終わった試合だけ(進行中/予定は除外)
                jobs.append((st, wk, ev))

    to_fetch = [(st, wk, ev) for (st, wk, ev) in jobs if ev["id"] not in cache]
    if verbose:
        print(f"[{year}] final games: {len(jobs)}  (cached: {len(jobs)-len(to_fetch)}, "
              f"fetching: {len(to_fetch)})", file=sys.stderr)

    def work(item):
        st, wk, ev = item
        try:
            s = game_summary(ev["id"])
            res = analyze(ev, s, st, wk)
            return ev["id"], res
        except Exception as e:
            if verbose:
                print(f"  ! {ev.get('name','?')} 取得失敗: {e}", file=sys.stderr)
            return ev["id"], None

    if to_fetch:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as ex:
            for eid, res in ex.map(work, to_fetch):
                if res:
                    cache[eid] = res
        save_cache(year, cache)

    # phase 構造へ整理
    id_to_meta = {ev["id"]: (st, wk) for (st, wk, ev) in jobs}
    phases = {"pre": {}, "reg": {}, "post": {}}
    for eid, g in cache.items():
        if eid not in id_to_meta:
            continue  # 今回対象外(別シーズン等)
        st, wk = id_to_meta[eid]
        if st == 1:
            phases["pre"].setdefault(str(wk), []).append(g)
        elif st == 2:
            phases["reg"].setdefault(str(wk), []).append(g)
        else:
            phases["post"].setdefault(POST_ROUNDS.get(wk, "wildcard"), []).append(g)

    # 並び替え: 49ers 最上段固定 → スコア降順
    def sort_games(lst):
        lst.sort(key=lambda g: (not g["pinned"], -g["score"]))
        return lst

    for wk in phases["pre"]:
        sort_games(phases["pre"][wk])
    for wk in phases["reg"]:
        sort_games(phases["reg"][wk])
    for rk in phases["post"]:
        sort_games(phases["post"][rk])

    return phases


# ---------------------------------------------------------------------------
# チーム詳細(戦績・選手スタッツ)
# ---------------------------------------------------------------------------
# (ESPN のグループ名, タブ名, 初期ソート列, [(ESPN のカテゴリ.項目, 列名, 説明), ...])
TEAM_CATS = [
    ("passing", "パス", "YDS", [
        ("general.gamesPlayed", "GP", "出場試合"), ("passing.completions", "CMP", "パス成功"),
        ("passing.passingAttempts", "ATT", "パス試投"), ("passing.completionPct", "CMP%", "成功率"),
        ("passing.passingYards", "YDS", "獲得ヤード"), ("passing.yardsPerPassAttempt", "AVG", "1試投平均"),
        ("passing.passingYardsPerGame", "YDS/G", "1試合平均"), ("passing.longPassing", "LNG", "最長"),
        ("passing.passingTouchdowns", "TD", "タッチダウン"), ("passing.interceptions", "INT", "被インターセプト"),
        ("passing.sacks", "SACK", "被サック"), ("passing.adjQBR", "QBR", "ESPN QBR"),
        ("passing.QBRating", "RTG", "パサーレーティング")]),
    ("rushing", "ラン", "YDS", [
        ("general.gamesPlayed", "GP", "出場試合"), ("rushing.rushingAttempts", "CAR", "ラン回数"),
        ("rushing.rushingYards", "YDS", "獲得ヤード"), ("rushing.yardsPerRushAttempt", "AVG", "1回平均"),
        ("rushing.rushingYardsPerGame", "YDS/G", "1試合平均"), ("rushing.longRushing", "LNG", "最長"),
        ("rushing.rushingBigPlays", "20+", "20ヤード以上"), ("rushing.rushingTouchdowns", "TD", "タッチダウン"),
        ("rushing.rushingFumbles", "FUM", "ファンブル"), ("rushing.rushingFumblesLost", "LST", "ファンブルロスト"),
        ("rushing.rushingFirstDowns", "FD", "ファーストダウン")]),
    ("receiving", "レシーブ", "YDS", [
        ("general.gamesPlayed", "GP", "出場試合"), ("receiving.receptions", "REC", "捕球"),
        ("receiving.receivingTargets", "TGT", "ターゲット"), ("receiving.receivingYards", "YDS", "獲得ヤード"),
        ("receiving.yardsPerReception", "AVG", "1捕球平均"), ("receiving.receivingYardsPerGame", "YDS/G", "1試合平均"),
        ("receiving.longReception", "LNG", "最長"), ("receiving.receivingBigPlays", "20+", "20ヤード以上"),
        ("receiving.receivingTouchdowns", "TD", "タッチダウン"),
        ("receiving.receivingYardsAfterCatch", "YAC", "捕球後ヤード"),
        ("receiving.receivingFirstDowns", "FD", "ファーストダウン")]),
    ("defensive", "守備", "TOT", [
        ("general.gamesPlayed", "GP", "出場試合"), ("defensive.totalTackles", "TOT", "タックル計"),
        ("defensive.soloTackles", "SOLO", "単独タックル"), ("defensive.assistTackles", "AST", "アシストタックル"),
        ("defensive.sacks", "SACK", "サック"), ("defensive.tacklesForLoss", "TFL", "ロスタックル"),
        ("defensive.passesDefended", "PD", "パスディフェンス"),
        ("defensiveInterceptions.interceptions", "INT", "インターセプト"),
        ("defensiveInterceptions.interceptionTouchdowns", "INT TD", "インターセプトTD"),
        ("general.fumblesForced", "FF", "ファンブルフォース"), ("general.fumblesRecovered", "FR", "ファンブルリカバー")]),
    ("kicking", "キック", "FGM", [
        ("general.gamesPlayed", "GP", "出場試合"), ("kicking.fieldGoalsMade", "FGM", "FG成功"),
        ("kicking.fieldGoalAttempts", "FGA", "FG試投"), ("kicking.fieldGoalPct", "FG%", "FG成功率"),
        ("kicking.longFieldGoalMade", "LNG", "最長FG"), ("kicking.fieldGoalsMade50", "50+", "50ヤード以上のFG成功"),
        ("kicking.extraPointsMade", "XPM", "PAT成功"), ("kicking.extraPointAttempts", "XPA", "PAT試投"),
        ("kicking.totalKickingPoints", "PTS", "得点")]),
    ("punting", "パント", "YDS", [
        ("general.gamesPlayed", "GP", "出場試合"), ("punting.punts", "PUNTS", "パント回数"),
        ("punting.puntYards", "YDS", "ヤード"), ("punting.grossAvgPuntYards", "AVG", "平均"),
        ("punting.netAvgPuntYards", "NET", "ネット平均"), ("punting.longPunt", "LNG", "最長"),
        ("punting.puntsInside20", "IN20", "敵陣20ヤード以内"), ("punting.touchbacks", "TB", "タッチバック")]),
    ("returning", "リターン", "KR YDS", [
        ("general.gamesPlayed", "GP", "出場試合"), ("returning.kickReturns", "KR", "キックオフリターン"),
        ("returning.kickReturnYards", "KR YDS", "KRヤード"), ("returning.yardsPerKickReturn", "KR AVG", "KR平均"),
        ("returning.longKickReturn", "KR LNG", "KR最長"), ("returning.kickReturnTouchdowns", "KR TD", "KRタッチダウン"),
        ("returning.puntReturns", "PR", "パントリターン"), ("returning.puntReturnYards", "PR YDS", "PRヤード"),
        ("returning.yardsPerPuntReturn", "PR AVG", "PR平均"), ("returning.longPuntReturn", "PR LNG", "PR最長"),
        ("returning.puntReturnTouchdowns", "PR TD", "PRタッチダウン")]),
]


def fetch_retry(url, tries=4):
    """ESPN のスタッツ API は一時的に 500 を返すことがあるため再試行する。"""
    for i in range(tries):
        try:
            return fetch_json(url)
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(1.5 * (i + 1))


def team_games(abbr, schedule, seasontype):
    """スケジュールから [{t, w, date, ha, opp, res, pf, pa}] を作る。未消化の試合は res=None。"""
    games = []
    for ev in schedule.get("events", []):
        if int((ev.get("seasonType") or {}).get("type") or 0) != seasontype:
            continue
        comp = ev["competitions"][0]
        me = opp = None
        for c in comp["competitors"]:
            if c["team"].get("abbreviation") == abbr:
                me = c
            else:
                opp = c
        if not me or not opp or opp["team"].get("abbreviation") not in DIVISIONS:
            continue  # プロボウル・対戦相手未定など
        wk = int(ev["week"]["number"])
        g = {"t": seasontype, "w": POST_ROUNDS.get(wk, "wildcard") if seasontype == 3 else wk,
             "date": ev.get("date"), "tbd": not ev.get("timeValid", True),
             "ha": "N" if comp.get("neutralSite") else ("H" if me.get("homeAway") == "home" else "A"),
             "opp": opp["team"]["abbreviation"], "res": None}
        if comp["status"]["type"].get("name") == "STATUS_FINAL":
            pf, pa = int(me["score"]["value"]), int(opp["score"]["value"])
            g.update(res="W" if pf > pa else "L" if pf < pa else "T", pf=pf, pa=pa)
        games.append(g)
    return games


def team_players(stats):
    groups = {g["name"]: g.get("leaders", []) for g in stats["results"]}
    out = {}
    for name, _label, _sort, cols in TEAM_CATS:
        rows = []
        for p in groups.get(name, []):
            vals = {f"{c['name']}.{x['name']}": x.get("displayValue")
                    for c in p.get("statistics", []) for x in c.get("stats", [])}
            a = p["athlete"]
            rows.append([a["id"], a["displayName"], (a.get("position") or {}).get("abbreviation", ""),
                         [vals.get(k) for k, _l, _d in cols]])
        out[name] = rows
    return out


def fetch_team(abbr, year):
    key = abbr.lower()
    sched = f"{BASE}/teams/{key}/schedule?season={year}&seasontype="
    reg, post = fetch_retry(sched + "2"), fetch_retry(sched + "3")
    stats = fetch_retry(f"{STATS_BASE}/teams/{key}/athletes/statistics?season={year}&seasontype=2")
    if int(stats["requestedSeason"]["year"]) != year:
        raise ValueError("要求と異なるシーズンが返された")
    return {"abbr": abbr, "year": year, "name": stats["team"]["displayName"],
            "standing": stats["team"].get("standingSummary") or "",
            "games": team_games(abbr, reg, 2) + team_games(abbr, post, 3),
            "players": team_players(stats)}


def collect_teams(cur_year, max_workers=6):
    """今季 + 過去3季のチーム詳細を書き出し、選択可能な年を返す。

    過去シーズンは "final" 付きで保存済みなら再取得しない。取得に失敗したチームは前回のファイルを残す。
    """
    years = [cur_year - i for i in range(TEAM_PAST_SEASONS + 1)]

    def path(abbr, year):
        return os.path.join(TEAM_DIR, str(year), f"{abbr}.js")

    def is_final(p):
        if not os.path.exists(p):
            return False
        with open(p, encoding="utf-8") as f:
            return '"final": true' in f.read()

    jobs = [(a, y) for y in years for a in DIVISIONS
            if y == cur_year or not is_final(path(a, y))]
    print(f"[teams] {years}: fetching {len(jobs)}", file=sys.stderr)

    def work(job):
        abbr, year = job
        try:
            d = fetch_team(abbr, year)
        except Exception as e:
            print(f"  ! {year} {abbr} チーム詳細の取得失敗: {e}", file=sys.stderr)
            return
        d["final"] = year < cur_year
        p = path(abbr, year)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write("__nflTeam(" + json.dumps(d, ensure_ascii=False) + ");\n")

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as ex:
        list(ex.map(work, jobs))
    return years


# ---------------------------------------------------------------------------
# HTML 生成
# ---------------------------------------------------------------------------
def build_data(seasons, current_year, current_type, live=None):
    out = {"generatedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
           "currentSeason": current_year, "currentType": current_type,
           "seasons": []}
    for year in seasons:
        phases = collect_season(year, live=live)
        out["seasons"].append({"year": year, "phases": phases})
    return out


def render_html(data):
    payload = json.dumps(data, ensure_ascii=False)
    cats = [{"key": k, "label": label, "sort": sort, "cols": [[c, desc] for _k, c, desc in cols]}
            for k, label, sort, cols in TEAM_CATS]
    return (HTML_TEMPLATE.replace("__TEAM_CATS__", json.dumps(cats, ensure_ascii=False))
            .replace("__DATA__", payload))


HTML_TEMPLATE = r"""<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>NFL 観戦ガイド</title>
<style>
:root{
  --bg:#0b0f1a; --panel:#131a2b; --panel2:#0f1524; --line:#24304a;
  --txt:#e7ecf5; --muted:#93a0b8; --accent:#3ea6ff; --gold:#ffcf4d;
  --pin:#d4302f; --chip:#1d2740; --chip-txt:#b9c6e0;
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--txt);
  font-family:-apple-system,"Segoe UI",Roboto,"Helvetica Neue","Noto Sans JP",sans-serif;
  line-height:1.6;-webkit-font-smoothing:antialiased}
header{padding:22px 18px 10px;border-bottom:1px solid var(--line);
  background:linear-gradient(180deg,#0e1524,#0b0f1a)}
h1{margin:0;font-size:1.35rem;letter-spacing:.02em}
.sub{color:var(--muted);font-size:.82rem;margin-top:4px}
.wrap{max-width:1080px;margin:0 auto;padding:0 14px 60px}
.controls{position:sticky;top:0;z-index:5;background:rgba(11,15,26,.94);
  backdrop-filter:blur(8px);padding:12px 0 8px;border-bottom:1px solid var(--line)}
.row{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin:5px 0}
.row .lbl{color:var(--muted);font-size:.72rem;width:56px;flex:none}
button.seg{background:var(--chip);color:var(--chip-txt);border:1px solid var(--line);
  border-radius:999px;padding:5px 12px;font-size:.8rem;cursor:pointer;transition:.15s}
button.seg:hover{border-color:var(--accent)}
button.seg.on{background:var(--accent);color:#04121f;border-color:var(--accent);font-weight:700}
button.seg.pin{border-color:var(--pin)}
.season-past{color:var(--muted);font-size:.72rem;margin:14px 0 2px;
  text-transform:uppercase;letter-spacing:.12em}
.cards{display:grid;grid-template-columns:1fr;gap:10px;margin-top:14px}
@media(min-width:720px){.cards{grid-template-columns:1fr 1fr}}
.card{background:var(--panel);border:1px solid var(--line);border-radius:14px;
  padding:14px 15px;display:flex;flex-direction:column;gap:9px;position:relative;overflow:hidden}
.card.pinned{border-color:var(--pin);box-shadow:0 0 0 1px rgba(212,48,47,.35) inset}
.pinflag{position:absolute;top:0;right:0;background:var(--pin);color:#fff;
  font-size:.62rem;font-weight:700;padding:3px 9px;border-bottom-left-radius:10px;letter-spacing:.05em}
.match{display:flex;align-items:center;gap:10px}
.team{display:flex;align-items:center;gap:7px;min-width:0}
.team img{width:30px;height:30px;object-fit:contain;flex:none}
.team .ab{font-weight:700;font-size:.98rem}
button.ab{background:none;border:0;padding:4px 2px;margin:-4px 0;color:inherit;font-family:inherit;cursor:pointer;
  text-decoration:underline;text-decoration-color:var(--muted);text-decoration-thickness:1px;text-underline-offset:4px}
button.ab:hover{color:var(--accent);text-decoration-color:currentColor}
button:focus-visible,a:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.vs{color:var(--muted);font-size:.72rem;padding:0 2px}
.date{color:var(--muted);font-size:.72rem;margin-left:auto;text-align:right}
.stars{font-size:1.02rem;letter-spacing:1px;color:var(--gold)}
.stars .off{color:#39435c}
.review{font-size:.86rem;color:#d6deec}
.tags{display:flex;flex-wrap:wrap;gap:5px}
.tag{background:var(--chip);color:var(--chip-txt);border:1px solid var(--line);
  border-radius:6px;padding:2px 8px;font-size:.68rem}
.tag.t49{background:rgba(212,48,47,.16);color:#ff9b9a;border-color:rgba(212,48,47,.5)}
.tag.tplay{background:rgba(255,207,77,.14);color:#ffdd80;border-color:rgba(255,207,77,.4)}
.empty{color:var(--muted);text-align:center;padding:40px 0;font-size:.9rem}
.foot{color:var(--muted);font-size:.72rem;margin-top:26px;border-top:1px solid var(--line);padding-top:12px}
.legend{color:var(--muted);font-size:.72rem;margin-top:6px}
body:has(dialog[open]){overflow:hidden}
#team{width:min(1000px,100vw - 28px);max-width:none;height:min(860px,100dvh - 40px);max-height:none;padding:0;
  background:var(--panel2);color:var(--txt);border:1px solid var(--line);border-radius:14px;overflow:hidden}
#team::backdrop{background:rgba(4,7,14,.72)}
.tbox{height:100%;display:flex;flex-direction:column}
.thead{display:flex;align-items:center;gap:12px;padding:14px 16px;border-bottom:1px solid var(--line)}
.thead img{width:44px;height:44px;object-fit:contain}
.thead h2{margin:0;font-size:1.1rem;line-height:1.3}
.tclose{margin-left:auto;flex:none;background:var(--chip);color:var(--txt);border:1px solid var(--line);
  border-radius:8px;padding:7px 12px;font:inherit;font-size:.8rem;cursor:pointer}
.tbody{overflow-y:auto;padding:12px 16px 28px;flex:1}
.tbody h3{font-size:.95rem;margin:22px 0 8px}
.segs{display:flex;flex-wrap:wrap;gap:6px}
.sum{display:flex;flex-wrap:wrap;gap:8px 26px;margin:16px 0 0}
.sum dt{color:var(--muted);font-size:.72rem}
.sum dd{margin:0;font-size:1.15rem;font-weight:700;font-variant-numeric:tabular-nums}
.glist{display:grid;grid-template-columns:1fr;column-gap:28px}
@media(min-width:720px){.glist{grid-template-columns:1fr 1fr}}
.g{display:grid;grid-template-columns:5.6em 3em 1fr auto;gap:8px;align-items:center;padding:5px 0;
  border-bottom:1px solid var(--line);font-size:.84rem;font-variant-numeric:tabular-nums}
.g .m{color:var(--muted);font-size:.74rem}
.g b{display:inline-block;width:1.4em}
.g .W{color:#5fd39a}.g .L{color:#ff9b9a}.g .T{color:var(--gold)}
.tscroll{overflow-x:auto;margin-top:10px;border:1px solid var(--line);border-radius:10px}
.tscroll table{border-collapse:separate;border-spacing:0;width:100%;font-size:.82rem;font-variant-numeric:tabular-nums}
.tscroll th,.tscroll td{padding:6px 10px;text-align:right;white-space:nowrap;border-bottom:1px solid var(--line)}
.tscroll tr:last-child td{border-bottom:0}
.tscroll th:first-child,.tscroll td:first-child{text-align:left;position:sticky;left:0;background:var(--panel2)}
.tscroll thead th{background:var(--panel);color:var(--muted);font-weight:600}
.tscroll thead th:first-child{background:var(--panel);padding-left:10px}
.tscroll th button{background:none;border:0;padding:0;color:inherit;font:inherit;cursor:pointer}
.tscroll th[aria-sort] button{color:var(--accent)}
.tscroll td a{color:var(--txt);text-decoration:none}
.tscroll td a:hover{color:var(--accent);text-decoration:underline}
.pos{color:var(--muted);font-size:.72rem;margin-left:6px}
.gloss{color:var(--muted);font-size:.72rem;margin-top:8px}
@media(max-width:600px){#team{width:100vw;height:100dvh;border:0;border-radius:0;margin:0}
  .tscroll td:first-child{max-width:150px;overflow:hidden;text-overflow:ellipsis}}
</style>
</head>
<body>
<header>
  <div class="wrap" style="padding-bottom:0">
    <h1>🏈 NFL 観戦ガイド</h1>
    <div class="sub" id="subtitle"></div>
  </div>
</header>
<div class="wrap">
  <div class="controls">
    <div class="row"><span class="lbl">シーズン</span><span id="seasonBtns"></span></div>
    <div class="row"><span class="lbl">フェーズ</span><span id="phaseBtns"></span></div>
    <div class="row"><span class="lbl">週/ラウンド</span><span id="weekBtns"></span></div>
  </div>
  <div class="legend">⭐️=総合おすすめ度(プレイオフ影響度・地区順位・得点・接戦度・逆転を合成)。
    <span style="color:#ff9b9a">赤枠</span>=49ers は評価に関わらず最上段固定。勝敗・スコアは表示していません(ネタバレ防止)。<br>
    チーム略称をクリックすると、そのチームの戦績と選手スタッツを表示します(<b>勝敗・スコアのネタバレを含みます</b>)。</div>
  <div class="cards" id="cards"></div>
  <div class="foot" id="foot"></div>
</div>
<dialog id="team" aria-labelledby="tname"><div class="tbox">
  <div class="thead"><img id="tlogo" alt=""><h2 id="tname"></h2>
    <button class="tclose" id="tclose">閉じる</button></div>
  <div class="tbody" id="tbody"></div>
</div></dialog>

<script>
const DATA = __DATA__;
const PHASE_LABEL = {pre:"プレシーズン", reg:"レギュラー", post:"ポストシーズン"};
const ROUND_LABEL = {wildcard:"ワイルドカード", divisional:"ディビジョナル",
  conference:"カンファレンス", superbowl:"スーパーボウル"};
const ROUND_ORDER = ["wildcard","divisional","conference","superbowl"];
const PLAY_TAGS = new Set(["ワイルドカード","ディビジョナル","カンファレンス","スーパーボウル","プレイオフ争い"]);

const state = {season:null, phase:null, week:null};

function seasonObj(y){ return DATA.seasons.find(s=>s.year===y); }

function availablePhases(y){
  const s=seasonObj(y); const out=[];
  if(s){
    if(Object.keys(s.phases.pre||{}).length) out.push("pre");
    if(Object.keys(s.phases.reg||{}).length) out.push("reg");
    if(Object.keys(s.phases.post||{}).length) out.push("post");
  }
  return out;
}
function availableWeeks(y,phase){
  const s=seasonObj(y); if(!s) return [];
  if(phase==="post"){
    return ROUND_ORDER.filter(r=>(s.phases.post||{})[r]);
  }
  return Object.keys(s.phases[phase]||{}).map(Number).sort((a,b)=>a-b).map(String);
}
function gamesFor(y,phase,week){
  const s=seasonObj(y); if(!s) return [];
  return (s.phases[phase]||{})[week] || [];
}

function starStr(n){
  let s="";
  for(let i=0;i<5;i++) s+= i<n ? "★" : "<span class='off'>★</span>";
  return s;
}
function fmtDate(iso){
  if(!iso) return "";
  const d=new Date(iso);
  return (d.getMonth()+1)+"/"+d.getDate();
}

function render(){
  // subtitle
  const gen=new Date(DATA.generatedAt);
  document.getElementById("subtitle").textContent =
    "最終更新: "+gen.toLocaleString("ja-JP",{timeZone:"Asia/Tokyo"})+" (JST) ・ 更新: 毎日 14:00";

  // season buttons: current first, past grouped
  const cur=DATA.currentSeason;
  const years=DATA.seasons.map(s=>s.year);
  const past=years.filter(y=>y!==cur).sort((a,b)=>b-a);
  const sb=document.getElementById("seasonBtns"); sb.innerHTML="";
  const mk=(y)=>{const b=document.createElement("button");b.className="seg"+(y===state.season?" on":"");
    b.textContent=y+(y===cur?" ★今季":"");b.onclick=()=>{selectSeason(y)};return b;};
  if(years.includes(cur)) sb.appendChild(mk(cur));
  if(past.length){
    const lab=document.createElement("span");lab.className="season-past";lab.textContent="過去のシーズン ▾";
    sb.appendChild(document.createElement("br"));sb.appendChild(lab);sb.appendChild(document.createElement("br"));
    past.forEach(y=>sb.appendChild(mk(y)));
  }

  // phase buttons
  const pb=document.getElementById("phaseBtns"); pb.innerHTML="";
  availablePhases(state.season).forEach(p=>{
    const b=document.createElement("button");b.className="seg"+(p===state.phase?" on":"");
    b.textContent=PHASE_LABEL[p];b.onclick=()=>{state.phase=p;fixWeek();render()};pb.appendChild(b);
  });

  // week buttons
  const wb=document.getElementById("weekBtns"); wb.innerHTML="";
  availableWeeks(state.season,state.phase).forEach(w=>{
    const b=document.createElement("button");b.className="seg"+(w===state.week?" on":"");
    b.textContent = state.phase==="post" ? ROUND_LABEL[w] : ("Week "+w);
    b.onclick=()=>{state.week=w;render()};wb.appendChild(b);
  });

  // cards
  const cont=document.getElementById("cards"); cont.innerHTML="";
  const games=gamesFor(state.season,state.phase,state.week);
  if(!games.length){
    cont.innerHTML='<div class="empty">この週の確定した試合はまだありません。</div>';
  } else {
    games.forEach(g=>cont.appendChild(cardEl(g)));
  }
  document.getElementById("foot").textContent =
    "データ: ESPN 公開データより算出 ・ 試合数 "+games.length+" 件表示中。";
}

function cardEl(g){
  const c=document.createElement("div");
  c.className="card"+(g.pinned?" pinned":"");
  if(g.pinned){const f=document.createElement("div");f.className="pinflag";f.textContent="49ers";c.appendChild(f);}
  const match=document.createElement("div");match.className="match";
  match.innerHTML =
    '<div class="team"><img src="'+g.away.logo+'" onerror="this.style.display=\'none\'">'+teamBtn(g.away.abbr)+'</div>'+
    '<span class="vs">@</span>'+
    '<div class="team"><img src="'+g.home.logo+'" onerror="this.style.display=\'none\'">'+teamBtn(g.home.abbr)+'</div>'+
    '<span class="date">'+fmtDate(g.date)+'</span>';
  c.appendChild(match);
  const st=document.createElement("div");st.className="stars";st.innerHTML=starStr(g.stars);c.appendChild(st);
  const rv=document.createElement("div");rv.className="review";rv.textContent=g.review;c.appendChild(rv);
  if(g.tags&&g.tags.length){
    const t=document.createElement("div");t.className="tags";
    g.tags.forEach(tag=>{
      const s=document.createElement("span");
      s.className="tag"+(tag==="49ers"?" t49":"")+(PLAY_TAGS.has(tag)?" tplay":"");
      s.textContent=tag;t.appendChild(s);
    });
    c.appendChild(t);
  }
  return c;
}

function fixWeek(){
  const ws=availableWeeks(state.season,state.phase);
  if(!ws.includes(state.week)) state.week = ws.length ? ws[ws.length-1] : null;
}
function selectSeason(y){
  state.season=y;
  const ph=availablePhases(y);
  // 今季なら最新フェーズ、それ以外はポスト>レギュラー>プレの優先
  state.phase = ph.length ? ph[ph.length-1] : null;
  fixWeek();
  render();
}

// ---- チーム詳細(戦績・選手スタッツ) ----
const TEAM_CATS = __TEAM_CATS__;
const teamStore = {};   // "2026/SF" -> data(data/teams/ 以下の各ファイルが __nflTeam() で登録)
window.__nflTeam = d => { teamStore[d.year+"/"+d.abbr]=d; };
const tstate = {abbr:null, year:null, cat:"passing", sort:null, desc:true};
const dlg = document.getElementById("team");

function el(tag,cls,text){
  const e=document.createElement(tag); if(cls) e.className=cls;
  if(text!=null) e.textContent=text; return e;
}
function teamBtn(abbr){
  return '<button class="ab" data-team="'+abbr+'" aria-haspopup="dialog" title="'+abbr+' の戦績・スタッツを見る(ネタバレあり)">'+abbr+'</button>';
}
function loadTeam(year,abbr){
  const key=year+"/"+abbr;
  if(teamStore[key]) return Promise.resolve(teamStore[key]);
  return new Promise((ok,ng)=>{
    const s=document.createElement("script");
    s.src="data/teams/"+key+".js?v="+encodeURIComponent(DATA.generatedAt);
    s.onload=()=>{s.remove(); teamStore[key]?ok(teamStore[key]):ng();};
    s.onerror=()=>{s.remove(); ng();};
    document.head.appendChild(s);
  });
}
function openTeam(abbr){
  tstate.abbr=abbr; tstate.year=DATA.currentSeason;
  if(!dlg.open) dlg.showModal();
  showTeam();
  document.getElementById("tbody").scrollTop=0;
}
async function showTeam(){
  const {abbr,year}=tstate, body=document.getElementById("tbody");
  const logo=document.getElementById("tlogo");
  logo.src="https://a.espncdn.com/i/teamlogos/nfl/500/"+abbr.toLowerCase()+".png";
  document.getElementById("tname").textContent=abbr;
  let d=null;
  try{ d=await loadTeam(year,abbr); }catch(e){}
  if(tstate.abbr!==abbr||tstate.year!==year) return;  // 読み込み中に別のチーム・年へ切り替わった
  body.replaceChildren(seasonSegs());
  if(!d){ body.append(el("div","empty",year+" シーズンのデータを読み込めませんでした。")); return; }
  document.getElementById("tname").textContent=d.name;
  body.append(summaryEl(d), el("h3",null,year+" シーズンの試合"), gamesEl(d),
    el("h3",null,"選手スタッツ(レギュラーシーズン)"), statsEl(d));
}
function segBtn(label,on,fn){
  const b=el("button","seg"+(on?" on":""),label); b.setAttribute("aria-pressed",on); b.onclick=fn; return b;
}
function seasonSegs(){
  const w=el("div","segs");
  DATA.teamSeasons.forEach(y=>w.append(segBtn(y+(y===DATA.currentSeason?" 今季":""), y===tstate.year,
    ()=>{tstate.year=y; showTeam();})));
  return w;
}
function record(gs){
  const n=r=>gs.filter(g=>g.res===r).length;
  return n("W")+"-"+n("L")+(n("T")?"-"+n("T"):"");
}
function summaryEl(d){
  const reg=d.games.filter(g=>g.t===2&&g.res), post=d.games.filter(g=>g.t===3&&g.res);
  const sum=k=>reg.reduce((a,g)=>a+g[k],0);
  const st=d.standing.match(/^(\d+)\w+ in (.+)$/);
  const items=[["成績",record(reg)], ["地区順位", st?st[2]+" "+st[1]+"位":d.standing||"-"],
    ["ホーム",record(reg.filter(g=>g.ha==="H"))], ["アウェイ",record(reg.filter(g=>g.ha==="A"))],
    ["総得点",sum("pf")], ["総失点",sum("pa")]];
  const neutral=reg.filter(g=>g.ha==="N");
  if(neutral.length) items.splice(4,0,["中立地",record(neutral)]);
  if(post.length) items.push(["ポストシーズン",record(post)]);
  const dl=el("dl","sum");
  items.forEach(([k,v])=>{const x=el("div"); x.append(el("dt",null,k),el("dd",null,v)); dl.append(x);});
  return dl;
}
function gamesEl(d){
  const w=el("div","glist");
  d.games.forEach(g=>{
    const r=el("div","g");
    r.append(el("span","m",g.t===3?ROUND_LABEL[g.w]:"Week "+g.w), el("span","m",g.tbd?"未定":fmtDate(g.date)));
    const o=el("span"); o.append(el("span","m",g.ha==="A"?"@ ":"vs "));
    o.insertAdjacentHTML("beforeend",teamBtn(g.opp));
    if(g.ha==="N") o.append(el("span","m"," 中立地"));
    const s=el("span");
    if(g.res) s.append(el("b",g.res,g.res), g.pf+"-"+g.pa); else {s.className="m"; s.textContent="予定";}
    r.append(o,s); w.append(r);
  });
  return w;
}
function statsEl(d){
  const box=el("div"), cat=TEAM_CATS.find(c=>c.key===tstate.cat);
  const redraw=()=>box.replaceWith(statsEl(d));
  const segs=el("div","segs");
  TEAM_CATS.forEach(c=>segs.append(segBtn(c.label,c===cat,()=>{tstate.cat=c.key;tstate.sort=null;tstate.desc=true;redraw();})));
  box.append(segs);
  const rows=(d.players[cat.key]||[]).slice();
  if(!rows.length){ box.append(el("div","empty","記録がありません。")); return box; }
  const sort=tstate.sort||cat.sort, si=cat.cols.findIndex(c=>c[0]===sort);
  const num=r=>{const v=parseFloat(String(r[3][si]??"").replace(/,/g,"")); return isNaN(v)?-Infinity:v;};
  rows.sort((a,b)=>{const x=num(a),y=num(b); return x===y?0:(tstate.desc?y-x:x-y);});
  const table=el("table"), hr=el("tr"), tb=el("tbody"), th=el("thead");
  hr.append(el("th",null,"選手"));
  cat.cols.forEach(([c,desc])=>{
    const h=el("th"), b=el("button",null,c+(c===sort?(tstate.desc?" ▼":" ▲"):"")); b.title=desc;
    if(c===sort) h.setAttribute("aria-sort",tstate.desc?"descending":"ascending");
    b.onclick=()=>{tstate.desc = c===sort ? !tstate.desc : true; tstate.sort=c; redraw();};
    h.append(b); hr.append(h);
  });
  rows.forEach(([id,name,pos,vals])=>{
    const tr=el("tr"), td=el("td"), a=el("a",null,name);
    a.href="https://www.espn.com/nfl/player/_/id/"+id; a.target="_blank"; a.rel="noopener";
    td.append(a,el("span","pos",pos)); tr.append(td);
    vals.forEach(v=>tr.append(el("td",null,v??"-")));
    tb.append(tr);
  });
  th.append(hr); table.append(th,tb);
  const sc=el("div","tscroll"); sc.append(table);
  box.append(sc, el("div","gloss",cat.cols.map(([c,desc])=>c+"="+desc).join(" / ")));
  return box;
}
document.addEventListener("click",e=>{
  const b=e.target.closest("[data-team]"); if(b) openTeam(b.dataset.team);
});
document.getElementById("tclose").onclick=()=>dlg.close();
dlg.addEventListener("click",e=>{ if(e.target===dlg) dlg.close(); });  // 背景クリックで閉じる

// 初期表示: 今季の最新週
(function init(){
  const cur=DATA.currentSeason;
  const start = DATA.seasons.find(s=>s.year===cur) ? cur : (DATA.seasons[0]||{}).year;
  selectSeason(start);
})();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seasons", default="", help="対象シーズン(カンマ区切り)。未指定なら 今季と前季")
    ap.add_argument("--workers", type=int, default=8)
    args = ap.parse_args()

    cur_year, cur_type, cur_week = current_pointer()
    if args.seasons.strip():
        seasons = [int(x) for x in args.seasons.split(",") if x.strip()]
    else:
        seasons = [cur_year, cur_year - 1]
    print(f"current: season={cur_year} type={cur_type} week={cur_week} / targets={seasons}",
          file=sys.stderr)

    data = build_data(seasons, cur_year, cur_type, live=(cur_year, cur_type, cur_week))
    data["teamSeasons"] = collect_teams(cur_year)
    html = render_html(data)
    with open(OUT_HTML, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"wrote {OUT_HTML}", file=sys.stderr)


if __name__ == "__main__":
    main()
