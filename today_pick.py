#!/usr/bin/env python3
"""按标准选基条件挑出跌幅最大的两只，连带展示淘汰路径。供网站调用。

**只在线上页面用, 不做本地命令行入口**: 这个功能最容易出的错不是算错, 是
拿旧数据算出一个看起来很正常的答案 —— 本地跑回测习惯带 --no-sync, 净值库
停在几天前也不会报错。实测就踩过: 本地库停在 08-07, 而线上跑批早已更新到
08-12, 同一只基金的近3月差了 2.5 个百分点(-29.78% vs -27.32%), 选出来的
标的也不一样。线上页面每小时从 Release 拉最新库, 数据新鲜度由跑批保证,
再加上 data_freshness() 这道显式校验。

为什么要列出被淘汰的: 入选基金是从跌幅榜一路往下走、被波动率和规模两道门槛
筛掉一批之后才找到的。只看结果不知道"它凭什么是它",
也看不出今天这批候选整体是什么成色 —— 比如 2026-07-20 那天第一顺位是鹏华
新能源汽车(跌 29.84%、波动 2.81), 只因为规模 22.39 亿超了当时的上限被刷掉,
这种事只看最终结果完全看不见。

结果按**近3月跌幅从深到浅**排(跟策略的遍历顺序一致), **选满两只就截止**
—— 后面的候选策略根本没看过。每行标注被哪道门槛刷掉。跌幅超过上限的那批只
报个数、不进表: 它们被一条跟基金本身无关的规则一刀切掉, 逐只列会把表刷满
(实测某天有 48 只)。

"QVIX 是否触发信号"只对**历史日期**报, 当天不报: 当天页面拿到的只是昨收,
而盘中实时值由网站独立按钮查询，摆一个基于昨收的"未触发"反而
误导; 历史日期的收盘值是定局, 那天有没有信号恰恰是解读结果的前提 —— 没信号
的日子策略根本不买, 入选基金是假设触发时的候选。

scan(asof) 收任意决策日, 不是只能算今天: 口径全是 T-1, 换个日期算的就是那天
收盘后该买哪只。回测只留结果, 这里能看见完整的淘汰路径。

⚠️ 所有指标都是**信号日 T-1 口径**(基金净值当晚才公布, 决策时看不到当天),
规模用信号日当时**已披露**的最新季报(无未来函数)。今日候选出结果前检查
符合筛选条件的全部 C 类基金的近3月净值是否完整。
QVIX 用的是库里最后一个收盘值 —— 盘中实时值在网站页签上方手动查询。
"""
import inspect
import json
import os
import sys

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import backtest_qvix as B      # noqa: E402
import fetcher                 # noqa: E402
import qvix_calc               # noqa: E402
from fund_rules import MIN_FUND_AGE_MONTHS

def _std_params():
    """标准策略的参数, **直接读 run_backtest 的签名默认值**。

    不在这里抄一份字面量: 抄了就有两个真相来源, 改完策略忘了同步这边, 这个
    脚本会安安静静地按旧口径给出答案 —— 而它恰恰是拿来决定"今天买哪只"的,
    错了不会有任何报错。读签名的代价是依赖参数名不变; 万一改名, 下面的
    KeyError 会当场炸出来, 比静默用错值好。
    """
    d = {k: v.default for k, v in
         inspect.signature(B.run_backtest).parameters.items()
         if v.default is not inspect.Parameter.empty}
    return {k: d[k] for k in ("min_vol_ratio", "min_aum", "max_aum",
                              "max_drop", "dd_divisor", "aum_basis",
                              "require_sse_down", "skip_rising_start_streaks")}


STD = _std_params()
MAX_PICKS = 2
MAX_TOLERATED_INCOMPLETE_FUNDS = 5
MAX_TOLERATED_GAP_DAYS = 5


class IncompleteNavError(ValueError):
    """An eligible C-class fund's NAV window cannot be verified as complete."""


def _qvix_status(asof: pd.Timestamp, sse):
    """用截至决策日的 QVIX 历史判断阈值触发和策略入场信号。"""
    status = dict(qdate=None, qvix=None, thr=None, broken=False, qvix_hit=False, hit=False)
    q = fetcher.load_qvix_self_history()
    if q is None or q.empty:
        return status
    q["date"] = pd.to_datetime(q["date"])
    q = q.loc[q["date"] <= asof, ["date", "qvix", "note"]].reset_index(drop=True)
    if q.empty:
        return status
    r = q.iloc[-1]
    if r["date"] != asof:
        q.loc[len(q)] = [asof, float("nan"), None]
    thresholds = fetcher.qvix_rolling_thresholds(q, sse["date"], before=True)
    status.update(qdate=r["date"], qvix=r["qvix"], thr=thresholds.iat[-1],
                  broken=qvix_calc.is_chain_broken(r["note"]))
    if r["date"] != asof:
        return status
    hits = B.qvix_threshold_hits(q["qvix"], thresholds, q["note"])
    status["qvix_hit"] = status["hit"] = bool(hits.iat[-1])
    if status["qvix_hit"] and STD["require_sse_down"]:
        eligible_days = B.sse_down_signal_days(
            sse, q.loc[hits, "date"], skip_rising_start_streaks=STD["skip_rising_start_streaks"])
        status["hit"] = bool(eligible_days.eq(asof).any())
    return status


def data_freshness(conn, asof=None, nav_max=None):
    """(净值库最新日, 上证最新日, 落后几个交易日, 该决策日要的最后净值日, 缺几个交易日)。

    这个功能最容易出的错不是算错, 是**拿旧数据算出一个看起来很正常的答案**
    —— 本地跑回测习惯带 --no-sync, 净值库停在几天前也不会报错。所以调用方
    必须先看这个。

    两个数不是一回事, 别拿 behind 当判据:
      · behind = 净值库落后上证多少个交易日, 只说明**库本身**新不新;
      · missing = 这个 asof **能不能算准**。T-1 口径要的是早于 asof 的最后
        一个交易日(need_date)的净值, 库到了 need_date 就够 —— 上证多出
        今天这根 K 线不影响昨天的答案。

    回看历史日期时两者会彻底分家: 库停在上周而你在算 2026-06 那天, behind
    说"不新"是对的, 但那天要的净值早就齐了, 拿 behind 判会天天报一个假警;
    反过来 asof=今天、库停在几天前, missing 才会如实报出缺几天。
    """
    if nav_max is None:
        nav_max = conn.execute(
            "SELECT MAX(date) d FROM fund_nav_daily").fetchone()["d"]
    sse = B.load_cached_json(conn, "sse")
    sse_max = sse["date"].max()
    if not nav_max:
        return None, sse_max, None, None, None
    nav_max = pd.Timestamp(nav_max)
    behind = int((sse["date"] > nav_max).sum())
    need_date = missing = None
    if asof is not None:
        prior = sse.loc[sse["date"] < pd.Timestamp(asof), "date"]
        if not prior.empty:
            need_date = prior.max()
            missing = int(((sse["date"] > nav_max)
                           & (sse["date"] <= need_date)).sum())
    return nav_max, sse_max, behind, need_date, missing


def _ret3m_window(conn, code: str, asof_s: str):
    """取决策前最后一个净值日及该日往回3个自然月的净值锚点。"""
    return fetcher.nav_period_bounds(conn, code, asof_s, fetcher.PERIOD_OFFSETS["3m"])


def _row(code, name, r3, beta, aum, why, role, win_a, win_e, rank):
    """遍历路径/代码查询共用的一行。两边必须同结构, 页面才能用同一张表渲染
    —— 查一个代码的意义就是"把它摆到今天这批候选里比", 表长得不一样就没法比。
    """
    return {"code": code, "name": name, "ret3m": r3, "beta": beta, "aum": aum,
            "why": why, "role": role, "win_start": win_a, "win_end": win_e,
            "rank": rank}


def _gates(conn, sse, code, asof_s, aum, window):
    """三道门槛(窗口完整/波动率/规模)+净值僵化, 按策略的短路顺序判。
    → (淘汰原因 or None, 波动率比值 or None, 规模 or None)。

    僵化-补涨这道排在最后: 前面几道全是便宜的库内判断, 它要扫一段净值。"""
    if window[0] is None:
        return "回看窗口不完整", None, aum
    beta = B.compute_beta(conn, sse, code, asof_s, window=window)
    if beta < STD["min_vol_ratio"]:
        return f"波动{beta:.2f}<{STD['min_vol_ratio']}", beta, aum
    if aum is None:
        return "规模查不到", beta, aum
    if aum < STD["min_aum"]:
        return f"规模{aum:.2f}亿<{STD['min_aum']}", beta, aum
    if STD["max_aum"] and aum > STD["max_aum"]:
        return f"规模{aum:.2f}亿>{STD['max_aum']}", beta, aum
    if B._is_stale_catchup(B._fund_period_returns(conn, code, window)):
        return "净值僵化-补涨", beta, aum
    return None, beta, aum


def _mature_codes(conn, codes, need_date):
    """按 T-1 最后可用净值日核对基金是否成立满 6 个自然月，与近 3 个月窗口对齐。"""
    dates = fetcher.fund_maturity_dates(conn)
    if any(code not in dates for code in codes):
        raise IncompleteNavError("基金成立日期尚未同步完整，已停止本次选基。")
    cutoff_s = pd.Timestamp(need_date).strftime("%Y-%m-%d")
    return {code for code in codes if dates[code] <= cutoff_s}


def _require_complete_nav(conn, trading_dates, need_date, codes, names=None):
    """按 T-1 对齐校验近3个月净值完整性。

    少量基金缺少少量交易日净值时，不阻塞选基：跳过这些基金并返回缺失明细供页面展示；
    若缺失基金数或单只缺失天数超过上限，仍抛出 IncompleteNavError 停止本次选基。
    """
    start_limit = need_date - fetcher.PERIOD_OFFSETS["3m"]
    anchor = trading_dates[trading_dates <= start_limit].max()
    if pd.isna(anchor):
        raise IncompleteNavError("交易日历未覆盖完整的近3个月窗口，已停止本次选基。")
    required = set(trading_dates[trading_dates.between(anchor, need_date)].dt.strftime("%Y-%m-%d"))
    start_s, end_s = anchor.date().isoformat(), need_date.date().isoformat()
    eligible = set()
    incomplete = []
    for code in codes:
        # 进入此处的基金已成立满6个月，窗口不足也属于缺失，不能静默跳过。
        available = {row["date"] for row in conn.execute(
            "SELECT date FROM fund_nav_daily WHERE code=? AND date BETWEEN ? AND ? AND nav IS NOT NULL",
            (code, start_s, end_s))}
        gaps = sorted(required - available)
        if gaps:
            incomplete.append({
                "code": code,
                "name": (names or {}).get(code, code),
                "missing_dates": gaps,
            })
        else:
            eligible.add(code)
    if incomplete and (
        len(incomplete) > MAX_TOLERATED_INCOMPLETE_FUNDS
        or any(len(item["missing_dates"]) > MAX_TOLERATED_GAP_DAYS for item in incomplete)
    ):
        worst = max(incomplete, key=lambda item: (len(item["missing_dates"]), item["code"]))
        raise IncompleteNavError(
            f"基金近3个月净值不完整（共 {len(incomplete)} 只，如 {worst['code']} {worst['name']} "
            f"缺少 {worst['missing_dates'][0]} 等 {len(worst['missing_dates'])} 个交易日），已停止本次选基。")
    return eligible, incomplete


def scan(asof) -> dict:
    """按标准策略走一遍当天的候选, 返回结构化结果(CLI 和页面共用)。

    rows 是**实际遍历路径**: 从跌幅最深处往下, 每行一个 dict(见 _row)。
    选满两只就截止；未选满时走完全部下跌候选，不按数量截断。
    跌幅超上限的那批只计数(too_deep), 不进 rows。

    想知道某只具体基金在今天这批候选里的位置, 用 probe() 单查, 不要把这条
    遍历路径拉长: 路径的意义就是"策略实际看过哪些", 多列的部分不属于它。"""
    conn = B.get_conn()
    names, types = {}, {}
    for it in json.loads(conn.execute(
            "SELECT data FROM fund_list").fetchone()[0]):
        c = it.get("code", "")
        names[c] = it.get("name") or c
        types[c] = it.get("type") or ""
    exclude = ({c for c, t in types.items() if ("QDII" in t or "海外" in t)}
               | {c for c, t in types.items() if fetcher.is_fof(t, names[c])}
               | {c for c, n in names.items() if B._HOLD_PERIOD_RE.search(n)})

    sse = B.load_cached_json(conn, "sse")
    sse["close"] = pd.to_numeric(sse["close"], errors="coerce")
    sse = sse.sort_values("date").reset_index(drop=True)

    asof = pd.Timestamp(asof)
    signal = _qvix_status(asof, sse)
    thr = signal["thr"]
    nav_max, sse_max, behind, need_date, missing = data_freshness(conn, asof)
    sse_change = B.sse_day_change(sse, asof)
    out = {"asof": asof, **signal, "sse_change": sse_change,
           "nav_max": nav_max, "sse_max": sse_max, "behind": behind,
           "need_date": need_date, "missing": missing,
           "std": STD, "rows": [], "too_deep": 0, "selections": [], "chosen": None,
           "min_age_months": MIN_FUND_AGE_MONTHS, "incomplete_nav": [],
           "fund_line": None, "sse_line": None, "names": names}
    if need_date is None or missing:
        return out

    # 按现有筛选口径检查全部 C 类基金，不依赖收益是否可算、是否下跌。
    codes = sorted(c for c, n in names.items()
                   if c not in exclude and fetcher.is_c_class(n)
                   and not fetcher.is_overseas_equity(types[c])
                   and not fetcher.is_bond(types[c]))
    mature = _mature_codes(conn, codes, need_date)
    out["excluded_young"] = len(codes) - len(mature)
    eligible, incomplete = _require_complete_nav(conn, sse["date"], need_date, sorted(mature), names)
    out["incomplete_nav"] = incomplete
    if thr is None or pd.isna(thr):
        return out

    asof_s = asof.strftime("%Y-%m-%d")
    metrics = fetcher.compute_metrics_asof(asof_s, cols={"ret_3m"})
    cand = {c: m["ret_3m"] for c, m in metrics.items()
            if m.get("ret_3m") is not None and c in eligible}
    if not cand:
        return out
    # 跌幅榜名次: 分母是「真跌」的那批(跟策略的遍历顺序同一个序列), 不含
    # 涨的 —— 涨的根本不在这条路径上, 混进分母只会让名次看起来更靠前。
    order = sorted((c for c in cand if cand[c] < 0), key=cand.get)
    aums = fetcher.funds_aum_asof(sorted(cand), asof_s,
                                merge_classes=(STD["aum_basis"] == "merged"))
    ranks = {c: i + 1 for i, c in enumerate(order)}
    out["n_drop"] = len(order)

    rows, selections, too_deep = [], [], 0
    sse_line = thr / STD["dd_divisor"]
    for code in order:                              # 跌幅从深到浅
        r3 = cand[code]
        if r3 < -STD["max_drop"]:
            too_deep += 1
            continue
        window = _ret3m_window(conn, code, asof_s)
        why, beta, aum = _gates(conn, sse, code, asof_s, aums.get(code), window)
        name = names.get(code, code)
        row = _row(code, name, r3, beta, aum, why, "★ 选中" if why is None else "",
                   *window, ranks.get(code))
        if why is None:
            rank = len(selections) + 1
            row["selection_rank"] = rank
            selections.append(dict(code=code, name=name, rank=rank,
                                   weight_pct=100 / MAX_PICKS, fund_line=sse_line * beta))
        rows.append(row)
        if len(selections) == MAX_PICKS:
            break

    out.update(rows=rows, too_deep=too_deep, selections=selections, cand=cand,
               ranks=ranks)
    if selections:
        first = selections[0]
        out.update(chosen=first["code"], fund_line=first["fund_line"], sse_line=sse_line)
    return out


def probe(asof, codes, res: dict = None) -> list:
    """指定基金代码在**今天这套口径**下的诊断行, 结构与 scan 的 rows 一致。

    res 传上一次 scan 的返回值就直接复用它的 cand/ranks(全市场重算近3月要
    ~10秒, 查个代码没必要再跑一遍); 不传就自己算一遍。

    跟 scan 的差别只有两处, 都是故意的:
      · 跌幅超上限的照样出行(why 写明超了多少), 不像 scan 那样并进 too_deep
        计数 —— 查一个具体代码时"它为什么没被选"正是要问的;
      · 涨的(近3月为正)也出行, why="没真跌"。策略遍历到这就收工了, 但用户
        手上拿着的那只未必在跌幅带里。
    """
    conn = B.get_conn()
    names, types = {}, {}
    for it in json.loads(conn.execute(
            "SELECT data FROM fund_list").fetchone()[0]):
        c = it.get("code", "")
        names[c] = it.get("name") or c
        types[c] = it.get("type") or ""
    sse = B.load_cached_json(conn, "sse")
    sse["close"] = pd.to_numeric(sse["close"], errors="coerce")
    sse = sse.sort_values("date").reset_index(drop=True)

    asof_s = pd.Timestamp(asof).strftime("%Y-%m-%d")
    need_date = (res or {}).get("need_date")
    if need_date is not None:
        age_cutoff = pd.Timestamp(need_date).strftime("%Y-%m-%d")
    else:
        age_cutoff = B._maturity_cutoff_date(conn, asof_s, sse)
    maturity_dates = fetcher.fund_maturity_dates(conn)
    mature = ({code for code, date in maturity_dates.items() if date <= age_cutoff}
              if age_cutoff is not None else set())
    cand = (res or {}).get("cand")
    ranks = (res or {}).get("ranks")
    if cand is None:
        metrics = fetcher.compute_metrics_asof(asof_s, cols={"ret_3m"})
        cand = {c: m["ret_3m"] for c, m in metrics.items()
                if m.get("ret_3m") is not None
                and c in mature
                and not fetcher.is_fof(types.get(c), names.get(c))
                and not B._HOLD_PERIOD_RE.search(names.get(c, ""))}
        ranks = {c: i + 1 for i, c in enumerate(
            sorted((c for c in cand if cand[c] < 0), key=cand.get))}

    selected_rows = {row["code"]: row for row in (res or {}).get("rows", [])
                     if row.get("selection_rank")}
    incomplete_map = {item["code"]: item["missing_dates"]
                      for item in (res or {}).get("incomplete_nav", [])}
    codes = [c.strip() for c in codes if c and c.strip()]
    aum_codes = [code for code in codes if fetcher.is_c_class(names.get(code))]
    aums = fetcher.funds_aum_asof(aum_codes, asof_s,
                                merge_classes=(STD["aum_basis"] == "merged"))
    out = []
    for code in codes:
        if code in selected_rows:
            out.append(selected_rows[code])
            continue
        if fetcher.is_fof(types.get(code), names.get(code)):
            out.append(_row(code, names.get(code, code), None, None, aums.get(code),
                            "规则排除: FOF基金", "", None, None, None))
            continue
        if B._HOLD_PERIOD_RE.search(names.get(code, "")):
            out.append(_row(code, names.get(code, code), None, None, aums.get(code),
                            "规则排除: 定开或持有期锁定基金", "", None, None, None))
            continue
        if code in maturity_dates and code not in mature:
            out.append(_row(code, names.get(code, code), None, None, aums.get(code),
                            "成立未满6个月，暂不参与选基", "", None, None, None))
            continue
        if code in incomplete_map:
            missing_s = "、".join(incomplete_map[code])
            out.append(_row(code, names.get(code, code), None, None, aums.get(code),
                            f"近3个月净值缺少 {missing_s}，已跳过不参与本次选基", "", None, None, None))
            continue
        r3 = cand.get(code)
        if r3 is None:
            # 「没进池子」要说清是哪一种 —— 这个功能是拿来跟支付宝对账的,
            # 一句笼统的"不在候选池"没法判断到底是规则排掉的还是数据漏了。
            t, n = types.get(code), names.get(code)
            if n is None:
                miss = "榜单里没有这个代码(不是C类/已清盘/代码敲错)"
            elif t and ("QDII" in t or "海外" in t):
                miss = f"规则排除: {t}(跟踪境外市场)"
            elif fetcher.is_bond(t or ""):
                miss = f"规则排除: 债券类({t})"
            else:
                _last = conn.execute(
                    "SELECT MAX(date) d, COUNT(*) n FROM fund_nav_daily "
                    "WHERE code=? AND date<?", (code, asof_s)).fetchone()
                miss = (f"净值库里只有 {_last['n']} 条(最新 {_last['d']}),"
                        "算不出近3月" if _last and _last["n"]
                        else "净值库里没有这只的任何净值(候选池是**C类**"
                        "全市场, A/E 等别的份额类别不在库里 —— 支付宝上"
                        "拿到的常是 A 类代码, 换成同一只的 C 类再查)")
            out.append(_row(code, n or code, None, None, aums.get(code),
                            miss, "", None, None, None))
            continue
        window = _ret3m_window(conn, code, asof_s)
        if r3 >= 0:
            why, beta, aum = "没真跌(近3月为正)", None, aums.get(code)
        elif r3 < -STD["max_drop"]:
            # 门槛照样跑一遍再把跌幅上限写在最前面: 用户要知道的是"除了跌太多
            # 之外它还差在哪", 只报一条最先短路的没用。
            _w, beta, aum = _gates(conn, sse, code, asof_s, aums.get(code), window)
            why = f"跌幅{r3:.2f}%超上限{STD['max_drop']:.0f}%" + (f" + {_w}" if _w else "")
        else:
            why, beta, aum = _gates(conn, sse, code, asof_s, aums.get(code), window)
        role = "过了全部门槛，排在入选基金之后" if len(selected_rows) == MAX_PICKS else "过了全部门槛"
        out.append(_row(code, names.get(code, code), r3, beta, aum, why,
                        "" if why else role, *window, ranks.get(code)))
    return out
