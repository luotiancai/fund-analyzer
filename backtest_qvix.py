"""
回测: QVIX恐慌信号买入 + 双止损(基金回撤控制线 / 大盘回撤线)
- 买入: QVIX > 2年90分位阈值, 且资金可用(空仓, 且距上次卖出已隔 2 个交易日 ——
  场外基金 T 日赎回、T+1 确认份额、资金 T+2 才到账, 卖出当天和次日都买不进去)
  · 找不到"真正跌过"的合格候选就放弃当天, 顺延到下一个信号日
    (2026-08-12 之前这里有"改买涨幅最大"的兜底和配套的"顺延至标的换掉",
     两条都已删除, 理由见 run_backtest 里买入那段注释)
- 标的: 前一交易日近3月冠军(C类全市场, C类自身规模≥1亿), 冠军排名复用 fetcher.compute_
  metrics_asof——与基金筛选页"截至日期"筛选完全同口径(按日
  收益率连乘, 正确处理分红除权, 自带单日|收益率|>30%异常值过滤), 而非
  简化的 end_nav/anchor_nav-1(曾把 2020-07-16 算错成广发医疗保健夺冠,
  实际应为汇丰晋信智造先锋, 已交叉验证修正)
- 卖出: 基金回撤控制线(买入日阈值/5×波动率比值) 或 大盘回撤线(买入日阈值/5),
  逐交易日检查, 先到先卖(双线在买入日锁定, 与上证页复盘口径一致)
  波动率比值 = 基金日收益率std / 大盘日收益率std(纯波动对比, 不按相关系数加权)
"""
from __future__ import annotations
import sys, os, time, sqlite3, io, re, functools
import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fetcher
import qvix_calc
from fund_rules import HOLD_PERIOD_RE, MIN_FUND_AGE_MONTHS, STANDARD_MIN_AUM

# 数据分成若干独立的库(见 fetcher.DB_LAYOUT), 连接统一走 fetcher._conn():
# 它把各库 ATTACH 到一个连接上, 不带库名的表名照常解析, 所以下面的 SQL
# 一个字都不用改。

# 基金规模(AUM)过滤:规模数据(季度期末净资产,亿元)存在 fund_scale.db 的
# fund_scale_hist 表, 取数/按信号日取值的逻辑都在 fetcher(见
# fetcher.fund_aum_asof, 无未来函数——只用已披露的季报)。这里直接调它。
# 2026-11-17 起默认只看 C 类自身规模，2026-11-24 起下限为 1 亿。aum_basis="single"；
# 历史 A/C 合并口径通过 --aum-basis merged 显式复现，旧跑批记录保持原参数。

# 已核实的净值异常(直连东财源头核对过, 不是本地缓存问题, 但明显非真实
# 市场收益): 014939 同泰产业升级混合C 2025-03-31 单位净值单日 +68.7%
# (0.9630→1.6249), 累计净值同步跳升(排除分红除权), 前后走势平稳无回撤/
# 打回迹象(判断为永久性净值断层, 而非孤立坏点), 但一只普通混合型偏股
# 基金不可能真实单日上涨 68.7%。原因未知(净值更正公告或数据错误均有
# 可能), 回测中把该日跳变的比例从该日起从整条净值序列剔除, 避免虚假
# 拉高 2025-04-07 的冠军排名(未剔除时该基金显示 +88.76%近3月涨幅夺冠,
# 剔除后仅 +11.87%, 真实冠军应为鹏华碳中和主题混合C +46.64%)。
NAV_ANOMALIES = {
    "014939": [(pd.Timestamp("2025-03-31"), 1.6249 / 0.9630)],
}

# ── 历史标准策略回测参考快照(合并规模口径，非当前 C 类自身口径)──
# 下述统计尚未按 2026-11-17 的新规模口径重跑。
# 上面这段窗口×分位对比、以及后面出现过的"涨幅冠军+相关系数过滤"都是
# 中途淘汰的旧方案, 历史版本见 git 历史, 不再列在这里。当前标准策略是
# QVIX 2年90分位信号(window=490,pct=0.90) + 近3月跌幅最大(ret_col=
# "ret_3m",pick="bottom") + 候选波动率比值≥1.5(min_vol_ratio=1.5,
# 2026-08-13 定档, 见下面的实测) +
# 候选规模≥2亿(min_aum=2.0 于2026-08-06 从0.5亿提高; 2026-08-12 一度加过
# 10亿上限, 2026-08-13 撤掉, 见下面历史实测; 当前按 C 类自身规模计算,
# aum_basis="single") +
# 近3月跌幅不超过30%(max_drop=30.0, 2026-08-12 加, 见该参数说明) +
# 跌幅耗尽(没有真正跌过的合格候选)就放弃当天、顺延到下一个信号日 +
# 排除QDII/海外/FOF/持有期锁定基金
# (港股通/沪港深/恒生系列不再排除, 见 _HK_RE 定义处说明), 命令:
#   python3 backtest_qvix.py
# (以上全部是当前 run_backtest 的默认值, 不用额外传参——含 window=490/
# pct=0.90, 2026-07-27 起生产阈值列/通知邮件也已对齐这个口径,
# 默认值随之从 720/0.95 改过来; min_aum=0.5 于 2026-07-28 加入)
#
#   笔数  胜率       累计收益(费后复利)  平均持有  平均收益(费后)
#   9    8/9=88.9%  +922.26%          69天      +34.17%
#   (唯一亏损是012847诺安积极回报-0.10%, 基本打平; 最佳是021528财通成长
#   优选+140.43%)
#
#   ⚠️ 2026-09-04 口径变更: 卖出后隔 2 个交易日才能买(sell_cooldown=2,
#   赎回款 T+2 到账)。以前允许"当天卖完当天买", 全表只有一处被它撑着 ——
#   2024-09-26 那笔 10-09 双线止损, 旧口径 10-10 就买了海富通科技创新
#   (009024), 那天钱还在路上。改完之后同一只推迟到 10-11(那天也是信号日),
#   买得更便宜: +6.66% → +11.40%, 总数 +878.95% → +922.26%。
#   **只动了这一笔**, 其余八笔买卖日和标的一个字没变 —— 因为全历史就这一次
#   出现"卖出后两个交易日内又逢信号日"。跑批 #53 是变更后的第一条标准。
#   要复现变更前的数字: --sell-cooldown 0(实测精确回到 +878.95%)。
#
#   ⚠️ 2026-08-31 口径变更: "QVIX 算不出来的日子"现在也算信号日(那天不是
#   没数据, 是行情极端到把公式撑爆了 —— 见 qvix_calc.CHAIN_BROKEN)。84 个
#   信号日里因此多出 2022-03-15 一天, 多出的那笔 +1.95%(37天后撞大盘止损
#   出场)。变更前是 8 笔 / 7/8=87.5% / +860.22% / 73天 / +37.61%。
#   **下面那些参数扫描记录全是变更前跑的, 数字不能跟这里直接比。**
#
#   跑批 #52「信号换成沪深300波指(对照)」是 2026-08-31 那次多标的实验留下
#   的旧口径记录。同区间 300 是 +801.22%,
#   不如 50 的 +878.95%(两边都是 sell_cooldown=0 之前的口径, 可比)。
#
#   样本只有9笔、跨6年, 高胜率是"一笔小亏变成小赚"的结果, 统计上毫无
#   意义, 别当成可靠预期。
#
#   2026-08-12 修完单位净值除权 bug(见 compute_beta 说明)后, 在干净数据上
#   重验波动率门槛三档, 结论跟带 bug 时**完全相反**:
#     门槛   笔数  胜率     费后复利     平均单笔
#     1.5    8    87.5%   +654.73%    +33.91%
#     2.0    7    85.7%   +695.17%    +39.79%   ← 定档
#     2.5    6    83.3%   +481.11%    +39.91%
#   2.5 原本是 2026-08-11 定的标准, 靠的正是那笔被除权污染的 +38.07%
#   (009132 广发小盘成长, 波动率比值虚高成 2.87、真实 1.28); bug 一修它就
#   成了三档里最差的一档。1.5 和 2.0 之间只差两笔换标的(2022-04-25、
#   2024-09-26), 40 个点落在换标的的噪声量级内, 取 2.0 是因为平均单笔
#   明显更好(+39.79% vs +33.91%)且笔数居中, 不是因为 +40 个点。
#
#   2026-08-12(续) 再加规模上限 10亿(max_aum=10.0)。起因是逐笔复盘发现
#   **事后最优解的规模全部落在 2.24~6.97 亿**(见对照跑批「事后最佳上限」),
#   而标准策略选中的却有三笔在 21~24 亿 —— 10亿这条线砍不掉任何一个最优
#   解, 只改变策略实际选到什么。规模区间实测(波动门槛都是2.0):
#     规模区间      笔数  胜率     费后复利     最差单笔
#     ≥2亿无上限    7    85.7%   +695.17%    -0.10%
#     2~10亿       7    100%    +606.58%    +3.51%   ← 定档
#   三笔被换掉(22.36亿→24.57%、23.65亿→+3.51%、21.43亿→+101.79%), 前两笔
#   都换得更好(唯一那笔亏损被消除), 第三笔少赚38.6个点 —— 少的88个点全部
#   来自 2025-04-07 财通成长优选(21.43亿,+140.43%)换成同门的财通智慧成长
#   (+101.79%)。⚠️ 这说明"船大难掉头"在这个样本上并不总成立: 换过去的是
#   同一家公司、同期同赛道、规模更小的另一只, 照样跑输38个点。留这条上限
#   的理由是它跟最优解的规模分布一致、且风险特征更好(胜率100%/最差转正),
#   不是因为收益更高(收益反而更低)。
#
#   波动门槛不能低于1.5: 降到1.0(配2~10亿)是11笔/63.6%/+460.61%, 多出来的
#   4笔近3月只跌了1.5%~3.4%(其中一只015542连基金名称都查不到), 全部亏损或
#   打平。这道门槛在低位起的作用不是"要弹性", 是挡住"没真跌却排在跌幅榜
#   前面"的噪声标的 —— 真跌得深的都被规模区间刷掉之后, 榜首就剩这些跟着
#   大盘小幅回调的低波动品种了。1.5档(配2~10亿)是8笔/100%/+555.44%, 比
#   2.0档多的那笔是近3月才跌2.42%的擦边货。
#
#   2026-08-12(再续) 加近3月跌幅上限 30%(max_drop=30.0), 见该参数说明。
#   只改动 7 笔里的 1 笔: 2024-02-05 汇丰晋信时代先锋(-34.29%, 港股仓位
#   30.6%, 只落到候选池 17 百分位)换成信澳领先增长(-29.31%),
#   +12.09%→+17.96%, 累计 +606.58%→+643.58%。
#   ⚠️ 用户拍板加的; 我的保留意见记在 max_drop 说明里 —— 只影响一笔、
#   相邻档位剧烈翻转(25%档只有+498.71%, 因为会误杀 2022-10-24 那只
#   -26.93% 的全池最优), 在当前样本上近乎不可证伪。
#
#   2026-08-13 波动门槛从 2.0 退回 1.5。加了跌幅上限之后再比这两档,
#   结论跟没有上限时相反:
#     波动门槛(都配 2~10亿 + 跌幅≤30%)  笔数  胜率    费后复利     平均单笔
#     1.5                              8    100%   +699.79%    +32.61%  ← 定档
#     2.0                              7    100%   +643.58%    +36.01%
#   1.5 档多的那笔是 2024-10-10 海富通科技创新(+6.68%, 近3月才跌 2.42%
#   的擦边货, 它能进来是因为 09-26 那笔 10-09 就卖了腾出仓位); 另外
#   2022-04-25 和 2024-02-05 两笔在 1.5 档选到了跌幅更接近 -30% 的标的
#   (宝盈发展新动能 -29.71%→+36.98%、华泰柏瑞成长智选 -29.63%→+13.96%),
#   而 2.0 档分别是 +24.57% 和 +17.96%。
#   顺带一提, 跌幅上限在两个波动档上都是正贡献(1.5档 +144 个点、2.0档
#   +37 个点), 这比它单独在 #37 上那一笔的改善更有说服力 —— 至少不是
#   只在某一个参数组合下才管用。但样本仍然只有 8 笔。
#
#   2026-08-13(续) **撤掉 10亿 规模上限**(2026-08-12 才加的, 一天就撤)。
#     规模区间(其余同标准)   笔数  胜率     费后复利     最差单笔  平均单笔
#     ≥2亿(无上限)          8    87.5%   +860.22%    -0.10%   +37.61%  ← 定档
#     2~10亿               8    100%    +699.79%    +3.37%   +32.61%
#     无下限~10亿(#40)      8    100%    +474.49%    +0.62%   +27.43%
#     0.2~15亿(#41)        8    87.5%   +533.30%    -2.55%   +29.31%
#   撤掉的理由是**原始依据本身站不住**: 当初定 10亿 的观察是"事后最优解的
#   规模全部落在 2.24~6.97 亿", 但那个"最优解"是在 2~10亿 的池子里挑出来
#   的 —— 分母被上限框住了, 循环论证。后来做全市场天花板(#39)时, 最优解的
#   规模根本不受这个区间约束。
#   代价也是实的: 去掉上限后 8 笔里 3 笔换成 19~24 亿的大基金, 两胜一负 ——
#   2023-08-28 金鹰医疗健康(8.64亿,+3.37%)→诺安积极回报(23.65亿,-0.10%),
#   2024-02-05 华泰柏瑞成长智选(2.44亿,+13.96%)→博时半导体主题(19.19亿,
#   +18.82%), 2025-04-07 财通智慧成长(3.44亿,+101.79%)→财通成长优选
#   (21.43亿,+140.43%)。净赚 40 个点, 复利放大成 160 个点。
#   "船大难掉头"这个说法在这个样本上两次被证伪(19.19亿那只跑赢 2.44亿那只、
#   21.43亿那只跑赢 3.44亿那只)。换来的代价只是把 -0.10%(基本打平)变成
#   +3.37%, "100%胜率"好看但经济意义接近零。
#   ⚠️ 仍然是 8 笔样本, 而且 160 个点里绝大部分来自 2025-04-07 那一笔。
#
#   2026-08-12 删掉涨幅兜底和配套的顺延规则后重跑。上一版(带兜底)是
#   10笔/80.0%/+1326.59%/最差-3.20%。少掉的 386 个点来自丢掉北证50
#   那笔 +36.76% 以及它垫高的复利基数, 但单笔质量全面改善: 平均单笔
#   +35.35%→+45.19%, 最差 -3.20%→-0.06%, 胜率 80%→85.7%。删除理由
#   见 run_backtest 里买入那段注释。
#
#   2026-08-11 波动率门槛拆成两个分支后重跑(跑批#30, 上一版标准是#26:
#   10笔/80.0%/+897.57%, 已降级为对照)。改动只有一处: 跌幅分支门槛
#   1.5→2.5, 涨幅分支不再设门槛。三项指标同时改善(收益 +897.57%→
#   +1326.59%, 胜率维持 80%, 最差单笔维持 -3.20%), 是这一轮参数实验里
#   唯一没有 trade-off 的改动。
#   逐笔差异: 跌幅四笔换了更高弹性的标的 —— 2022-04-25 诺安创新驱动
#   (+14.19%)→广发小盘成长(+38.07%)、2022-10-24 富国港股通互联网联接
#   (+49.70%)→西部利得策略优选(+19.66%)、2024-02-05 汇丰晋信时代先锋
#   (+15.18%)→海富通科技创新(+25.49%)、2024-09-26 华富健康文娱(+17.55%)
#   →东方阿尔法优势产业(+23.20%)、2026-03-23 国融融盛(+30.83%)→鹏华
#   创新未来(+69.53%); 涨幅三笔与#26完全一致(广发医疗保健+3.55%、汇丰
#   晋信智造先锋-3.20%、广发北证50+36.76%)。
#   ⚠️ 怎么来的、以及它为什么可能是过拟合, 见 top_min_vol_ratio 说明:
#   全局2.5那版(10笔/70%/+1127.42%/最差-13.15%)的亏损**全部**落在涨幅
#   兜底那两笔上, 这个参数正是照着那个失败案例设计的 —— 同一份数据里
#   提出假设又验证假设, 样本内必然好看; 涨幅分支总共只有3笔, "涨幅兜底
#   不该要求高波动"这个结论建立在2笔的差异上; 相对#26多出的429个点也仍
#   在换标的的噪声量级内(改A/C口径那次就动了165点)。
#   不依赖回测数字的那部分理由是: 两个分支买的东西性质本就不同 —— 跌幅
#   分支要"超跌+高弹性"才有反弹空间, 涨幅兜底买的是当下最强的动量标的,
#   对它再要求高振幅只是把候选池砍小、逼着往更投机的标的走(2.5全局档下
#   2020-07-16 就从汇丰晋信换成海富通科技创新, -3.20% 变 -13.15%)。
#
#   2026-08-10 自算QVIX修了三个计算bug后重跑(跑批#26)。相对上一版
#   (#19: 11笔/81.8%/+1022.26%)的全部差异就是**少了 2022-03-15 那一笔**
#   (嘉实港股通新经济指数C, +12.50%), 其余10笔标的/买卖日/收益一个字没变,
#   只有5笔的阈值/止损线小数位微调(最大 26.33→26.16), 没挪动任何卖出日。
#   11.2226÷1.125=9.9757, 累计收益的变化精确等于这一笔复利出去, 别处没动。
#   为什么这笔消失: 那天 4 月合约的远期价 F=2.6459 掉到了最低行权价 2.65
#   以下(暴跌日 put-call parity 破了, 同一行权价上认购IV 0.263/认沽IV
#   0.397), K0 选不出来 → 近月两对候选全被跳过 → 旧代码顺延到 6月(99天)/
#   9月(197天) 外推回30天(w1=1.70), 编出一个 29.37。而当时阈值 27.47,
#   前后交易日最高才 26.74 —— 整段唯一的信号日, 完全由这个假数顶上去的。
#   补上 near_days>40 护栏后该日返回失败, 信号随之消失。
#   ⚠️ 这笔的消失是"算不出来", 不是"不该买": 那天恐慌是真的(optbbs 29.42,
#   自算3月合约剩8天的IV是38.5), 真实30天期值大概率确实在阈值之上。但那天
#   4月链最低行权价就是2.65、远期价还在它下面, **整条链一个虚值认沽都没有**
#   ——恐慌全住在左尾, 而左尾那天根本没挂出来, 任何数都只能是外推。试过用
#   parity反推的远期价替代ETF收盘价来救, 救不回来(S降下去 F 跟着降, 照样
#   低于2.65)。所以 +897.57% 是保守值, 不是"修正后的真相"。
#   附带一提, 这一笔是**来回进出过两次**的: 2026-07-31 修换月规则时它被
#   加进来(在那之前QVIX那天是空值、信号被吞掉), 2026-08-10 修外推护栏时
#   又被移除。两次都对 —— 因为 2022-03-15 自始至终就是个算不出来的日子,
#   中间那次只是换了种方式编数。
#
#   2026-08-06(晚) 规模口径改 A/C 合并后重跑(跑批#19)。同参数、只换口径的
#   对照(--aum-basis single, 跑批#20)是 11笔/81.8%/+857.12%, 精确复现改口径
#   前的#18——所以下面这 +165 个点的差异全部来自口径本身:
#     买入日        旧单份额口径                    合并口径(现标准)
#     2022-04-25   泰信鑫选(-30.69%)  →+32.64%    诺安创新驱动(-37.80%)  →+14.19%
#     2022-10-24   嘉实港股通新经济(-25.42%)→+29.28%  富国港股通互联网联接(-26.93%)→+49.70%
#     2024-02-05   中欧医疗创新(-33.52%)→+5.52%   汇丰晋信时代先锋(-34.29%)→+15.18%
#     2024-09-26   前海开源沪港深农业(-17.63%)→+6.23%  华富健康文娱(-22.41%)→+18.05%
#     2025-04-07   德邦鑫星(-13.12%)  →+148.11%   财通成长优选(-22.35%)  →+140.47%
#   另外6笔标的完全相同。规律是一致的: 合并后规模变大, 原先被2亿门槛误杀的
#   基金重新合格, 每次都选到**跌得更深**的那只(近3月跌幅一列全部更负)——旧
#   口径不是"更严格", 而是在随机踢掉"C类份额小、A类才是主力"的那批合格标的。
#   5笔里4笔改善、1笔(2025-04-07)略变差。⚠️ 但这仍是11笔的样本, +165个点
#   同样可能是换标的的噪声; 改口径的理由是口径本身对(清盘线/申赎冲击都按
#   整只基金算), 不是因为回测数字更好看。
#
#   2026-08-06 这版相对上一版(9笔/77.8%/+575.51%)的差异全部来自新加的
#   两条规则:
#     · fallback_top 带进 2020-07-06/07-16/2024-10-09 三笔(跌幅耗尽日改
#       买涨幅冠军), 这三笔本身平均只有+12.4%, 但垫高了本金基数;
#     · defer_until_different 删掉 2024-11-18 那笔追高北证50的-10.47%
#       ——止损卖出017513后它在12个连续信号日里霸榜整整一个月(近3月涨幅
#       +99.7%→+114.7%), 顺延规则一路跳过, 空仓到2025-04-07 才等到跌幅
#       分支给出德邦鑫星。这条规则的价值不在"换个标的买", 在强制空仓。
#
#   本次(2026-07-31)相对上一版快照(2026-07-28: 8笔/6-8=75%/+490.48%)的
#   全部差异, 都来自当天两处修复, 策略规则本身一个字没动:
#     ① QVIX自算换月规则改用现行版白皮书口径 + 修K0选取(见 qvix_calc
#        模块docstring)。带来: 新增2022-03-15嘉实港股通新经济指数C
#        (+12.50%, ⚠️ 已于2026-08-10 补外推护栏后再次移除, 见上面那段
#        ——那天本来就算不出来)——那天QVIX旧数据是空值、信号整个被吞掉; 2026-03-23
#        那笔从-0.37%翻成+0.44%、2025-04-07从+140.23%到+140.47%(阈值
#        微调使止损线跟着动, 卖点各提前2天/4天)。
#     ② 信号日下限护栏修好(见 _signal_floor 处注释)。上一版快照记录时
#        护栏是好的(+490.48%正是剔除2020-03-24后的值), 之后因005696
#        华安睿明两年定开混合C的2018年历史进库、把全表MIN(date)拖到
#        2018-04-23而失效, 中间一度让2020-03-24那笔假信号(近3月窗口
#        只有81天)混进结果。修好后仍然剔除, 与上一版快照口径一致。
#
#   2026-08-03: 信号阈值加 .shift(1)(比"截至昨日收盘"的分位, 见
#   run_backtest 里注释)——对齐实盘"盘中实时值比昨日阈值"的用法, 之前
#   窗口含信号日当天收盘、口径比实盘严一天。重跑后9笔交易的买卖日期和
#   收益**全部不变**, 只有记录的阈值/止损线小数位微调(最大是2026-03-23
#   那笔阈值22.51→22.02); 新增的2025-09-02信号日落在2025-04-07持仓期内,
#   不产生交易。
#
#   加规模门槛前(min_aum=None)是 +470.41%: 门槛把2026-03那笔几十万规模的
#   东方城镇消费主题C(+3.10%)换成了正常规模的广发医药创新发起式C(跌幅
#   更深、被止损兜住), 另外2022-10/2023-08两笔标的也一并升级。5000万
#   vs 1亿量级差别不大, 选5000万即可。注: 这个 +470.41% 是2026-07-28
#   旧口径下测的, 本次没有重测 min_aum=None, 只该用来看"门槛换掉了哪些
#   标的", 别拿它跟上面的 +570.36% 直接相减。
#   注: 2026-07-29 修正规模披露日口径(季报四季度都是季末后~1个月披露, 之前
#   误按半年报/年报的62/92天), 使2026-03那笔从国融融盛(+30.83%)校正为广发
#   医药创新(跌得更深且当天规模已够), 累计从+675.40%回落——这是修 bug 后的
#   真实值, 之前偏高是用了尚不该可见的更旧季度规模所致。
#
# ── 对照实验: 按大盘当日涨跌择向(pick="regime", 2026-08-05)──────────────
# 规则: 信号日看**上证当天**是红是绿(sse_day_change, 单日涨跌), 涨→选回看
# 窗口内涨幅最大的, 跌→选跌幅最大的。走"跌幅最大"分支时候选必须真的是
# 负收益(require_drop, 2026-08-05 加): 候选按跌幅从深到浅排, 走到第一个
# 非负值就当天不操作, 不买涨幅最小的凑数; 走"涨幅最大"分支不受此限。
# 回看窗口(基金排名)跟随 --lookback: 3m(默认)/1m。
# 命令: python3 backtest_qvix.py --pick regime [--lookback 1m]
#
# 中途试过用"上证比一个回看窗口前是涨是跌"来定方向, 已弃用: 那样
# 2025-04-07 这种单日 -7.34% 的暴跌日, 按截至前一日的近3月窗口反而算
# +2.44%、判成"涨"(信号恰恰就在暴跌当天触发, 却把当天那根大阴线排除在
# 方向判断外)。现在直接看当天这根K线。结果快照见下面两段。
#
# ⚠️ 下面这份明细是 2026-08-05 跑的, **用的是修 QVIX 计算 bug 之前的数据**
#    (见上面 2026-08-10 那段)。首行 2022-03-15 那个信号在新数据里已经不存在,
#    2022-04-25 起各行的阈值/回撤线也有小数位偏差。要拿它跟现在的标准策略
#    比, 得先 `python3 backtest_qvix.py --pick regime` 重跑一遍。留着只是
#    为了看"按大盘当日涨跌择向"这条规则本身换掉了哪些标的。
#
# 买入日/冠军/类型/波动率比值/阈值/回撤线/大盘线/近3月涨幅/卖出日/收益(费后)/手续费%/期间最高/最大回撤/同期上证/卖出原因
# 2022-03-15 嘉实港股通新经济指数C(006614)     指数型-股票  2.26 27.47 12.42 5.49  -37.47%  2022-04-21 +12.50%   0.0 +26.8% 11.3%  +0.5% 大盘6.2%>=5.5%
# 2022-04-25 诺安创新驱动混合C(002051)         混合型-灵活  1.73 26.33  9.11 5.27  -37.80%  2022-07-15 +14.19%   0.0 +23.2%  7.3% +10.2% 大盘5.3%>=5.3%
# 2022-10-24 富国中证港股通互联网ETF发起式联接C(014674) 指数型-股票 2.19 23.25 10.18 4.65 -26.93% 2022-12-22 +49.70% 0.0 +54.7% 8.6% +2.6% 大盘4.9%>=4.7%
# 2023-08-28 诺安积极回报混合C(012847)         混合型-灵活  3.20 22.27 14.25 4.45  -27.95%  2023-10-19 -0.06%    0.0  +8.5% 12.5% -3.0%  大盘5.4%>=4.5%
# 2024-02-05 汇丰晋信时代先锋混合C(014918)     混合型-偏股  2.11 22.28  9.40 4.46  -34.29%  2024-04-12 +15.18%   0.0 +27.6%  9.8% +11.7% 基金9.8%>=9.4%
# 2024-09-26 华富健康文娱灵活配置混合C(019200)  混合型-灵活  1.93 20.26  7.82 4.05  -22.41%  2024-10-09 +18.05%(费后+17.55%) 0.5 +32.8% 11.1% +8.6% 基金11.1%>=7.8%+大盘6.6%>=4.1%(同日双触发)
# 2024-10-10 海富通科技创新混合C(009024)       混合型-偏股  1.81 20.46  7.41 4.09   -2.42%  2024-11-14 +6.66%    0.0 +15.9%  8.0% +2.4%  基金8.0%>=7.4%
# 2025-04-07 财通成长优选混合C(021528)         混合型-灵活  3.41 21.25 14.50 4.25  -22.35%  2025-11-14 +140.47%  0.0 +181.4% 14.5% +28.9% 基金14.5%>=14.5%
# 2026-03-23 广发医药创新混合发起式C(017963)   混合型-偏股  2.68 22.02 11.80 4.40  -19.69%  2026-06-03 +0.44%    0.0 +14.2% 12.1%  +7.1% 基金12.1%>=11.8%


# 有持有期限制的基金(买入后锁定期内不能赎回, 名称里常见"N年/N个月/N天
# 持有(期)"、"滚动持有"、"定期开放"、"封闭式/封闭运作")——策略的止损
# 逻辑要求随时能在触发回撤线那天卖出, 选到这类基金实际上赎不出来,
# 回测里的"卖出"是假的, 必须整批排除出冠军候选池。没有专门的 type
# 字段能区分, 只能从基金名称正则匹配。
#
# 2026-08-12 补第二条分支: 简称里**把"持有"两个字省掉**的那批漏网了。
# 起因是拿 2026-07-20 做假设推演时, 策略选出「中欧景气前瞻一年混合C」——
# 全称是"…一年持有期混合型证券投资基金", 但东财简称写成"景气前瞻一年混合",
# "N年"后面直接跟基金类型, 第一条分支要求紧跟"持有"就匹配不到了。这类基金
# 买了锁一年, 止损根本执行不了。实测这条分支额外命中 90 只(50 个不同基金,
# A/C 分开算), 如"交银均衡成长一年混合""南方内需增长两年股票""中欧嘉和三年
# 混合""华安添利6个月债券"。
# (?<![-\d]) 是防误伤: "嘉实彭博国开债1-5年指数""国寿安保中债1-3年指数"
# 这类是**久期区间**命名的债券指数基金, 不是持有期基金, 排除掉数字前面是
# 连字符或数字的情况后, 区间写法的误伤降到 0。类型词也不含"指数", 同理。
# 与网页筛选共用；简称中的“定开”也属于赎回受限基金。
_HOLD_PERIOD_RE = HOLD_PERIOD_RE

# 港股/沪港深/恒生指数系列基金一度被排除(理由是"跟踪境外市场,与
# QVIX/大盘恐慌-反弹逻辑脱钩",套用QDII基金的排除逻辑),2026-07-24
# 复核后撤销: 实测恒生指数与上证指数的日收益率相关系数常年在0.4~0.74
# (整体0.544),明显高于纳斯达克(0.153)、黄金(0.099)这些真正弱相关的
# 境外资产,"脱钩"这个假设本身站不住脚,不该跟QDII一视同仁。_HK_RE
# 定义留着(以后想单独分析这批基金还用得上),但不再计入 exclude_codes。
_HK_RE = re.compile(r"港股|沪港深|恒生|香港")


def _apply_nav_anomaly(code, date, nav):
    """对已知异常基金, 剔除 date 当天起的净值跳变(返回修正后的 nav)."""
    for anomaly_date, ratio in NAV_ANOMALIES.get(code, []):
        if pd.Timestamp(date) >= anomaly_date:
            nav = nav / ratio
    return nav


def get_conn():
    return fetcher._conn()


def load_cached_json(conn, key):
    row = conn.execute(
        "SELECT data FROM index_daily_cache WHERE key=?", (key,)).fetchone()
    if not row:
        return pd.DataFrame()
    df = pd.read_json(io.StringIO(row[0]), orient="split",
                      dtype=False, convert_dates=False)
    df["date"] = pd.to_datetime(df["date"])
    return df


# 净值僵化-补涨检测参数: 排名窗口内连续 STALE_MIN_RUN 天|日收益率|<
# STALE_FLAT_EPS(净值近乎不动, 不像有股票仓位的基金该有的波动), 紧接着
# 单日|收益率|>STALE_JUMP_THRESH 的补涨/补跌跳变——判断为净值长期未按
# 市值更新、事后集中补记(如 002631 2024-01-30 前连续9个交易日涨跌幅
# 全部<0.05%, 随后单日+15.66%补涨, 直连东财源头核对非缓存问题, 但该
# 基金全历史波动率其实正常, 只在这段窗口反常, 原因未知)。命中的基金
# 从冠军候选池整体剔除, 而不是像 014939 那样单点修正——这类模式此前
# 未必只出现过一次, 与 effective_daily_ret 的单日>30%硬过滤是两种不同
# 场景, 互不替代。
STALE_FLAT_EPS = 0.0005
STALE_MIN_RUN = 5
STALE_JUMP_THRESH = 0.08


def _fund_period_returns(conn, code, window):
    """Read reported daily returns after the NAV anchor through the last NAV."""
    df = pd.read_sql_query(
        "SELECT date, daily_ret_pct FROM fund_nav_daily "
        "WHERE code=? AND date>? AND date<=? ORDER BY date", conn, params=(code, *window))
    returns = pd.to_numeric(df["daily_ret_pct"], errors="coerce").to_numpy() / 100.0
    return pd.Series(returns, index=pd.to_datetime(df["date"])).dropna()


def _is_stale_catchup(returns):
    """Detect a flat run followed by a spike using dividend-adjusted daily returns."""
    run = 0
    for r in returns:
        if abs(r) < STALE_FLAT_EPS:
            run += 1
            continue
        if run >= STALE_MIN_RUN and abs(r) > STALE_JUMP_THRESH:
            return True
        run = 0
    return False


def _market_period_returns(sse_df, window):
    if sse_df.empty:
        return pd.Series(dtype=float, index=pd.DatetimeIndex([]))
    dates = sse_df["date"]
    start = dates.searchsorted(pd.Timestamp(window[0]), side="right")
    stop = dates.searchsorted(pd.Timestamp(window[1]), side="right")
    # Include the last close at or before the anchor to compute the first return.
    close = sse_df.iloc[max(start - 1, 0):stop].set_index("date")["close"]
    return pd.to_numeric(close, errors="coerce").pct_change(fill_method=None).dropna()


def _matched_returns(fund_returns, market_returns):
    return pd.DataFrame({"fund": fund_returns, "market": market_returns.reindex(fund_returns.index)}).dropna()


def _volatility_ratio(fund_returns, market_returns):
    # Exclude technical NAV jumps and measure both volatilities on the same dates.
    common = _matched_returns(fund_returns[fund_returns.abs() <= 0.35], market_returns)
    if len(common) < 20:
        return None
    std = common.std(ddof=0)
    if not np.isfinite(std["market"]) or std["market"] == 0:
        return None
    return round(float(std["fund"] / std["market"]), 2)


def _corr_with_market(fund_returns, market_returns):
    """Pearson correlation on at least 20 common trading days."""
    common = _matched_returns(fund_returns, market_returns)
    if len(common) < 20:
        return None
    c = common["fund"].corr(common["market"])
    return None if pd.isna(c) else c


# compute_metrics_asof 是整个回测最贵的一步, 一次标准回测要调 ~35 次。
# 2026-08-18 之前它是逐只 SQL + 逐只 _metrics_from_nav(单次约 9~13s, 占总耗时
# 九成), 现在只要 cols 全是区间收益列就走向量化快路(见 fetcher.
# _asof_returns_vectorized), 单次 1.3~2.3s —— 标准回测实测 257s → 40s,
# 结果一字不差。
#
# 缓存最初是为 fallback_top(涨幅兜底)加的: 那条规则会让同一个信号日调两次
# ——跌幅分支一次, 涨幅兜底再一次, 两次的 (asof, ret_col) 完全相同。规则已于
# 2026-08-12 删除, 现在标准跑批里不再有重复调用, 但 --pick regime 那类对照
# 实验仍可能连着两天问同一个 asof, 缓存留着不亏。
#
# 缓存放在回测这层而不是 fetcher 里: fetcher 那个函数 app 也在用(「基金列表」
# 页的"截至日期"筛选), 进程级缓存会在数据库刷新后继续返回陈旧结果; 而回测
# 是一次性的只读跑批, 期间净值库不会变, 缓存必然安全。
# maxsize 给 4 就够(重复调用总是紧挨着的同一天), 留点余量防以后调整顺序。
@functools.lru_cache(maxsize=4)
def _metrics_asof_cached(asof_date, ret_col):
    return fetcher.compute_metrics_asof(asof_date, cols={ret_col})


def _maturity_cutoff_date(conn, asof_date, sse_df=None):
    """核对基金成立满6个月所用的截至净值日（决策日前一交易日，与近3月净值窗口对齐）。"""
    asof_ts = pd.Timestamp(asof_date)
    if sse_df is not None and not sse_df.empty:
        prior = sse_df.loc[sse_df["date"] < asof_ts, "date"]
        return prior.max().strftime("%Y-%m-%d") if not prior.empty else None
    row = conn.execute(
        "SELECT MAX(date) FROM fund_nav_daily WHERE date < ?",
        (asof_ts.strftime("%Y-%m-%d"),)).fetchone()
    return row[0] if row and row[0] else None


def find_champion_on_date(conn, asof_date, exclude_codes=None,
                          sse_df=None, min_corr=None,
                          ret_col="ret_3m", pick="top", min_vol_ratio=None,
                          min_aum=None, require_drop=True, max_aum=None,
                          aum_basis="single", max_drop=None, maturity_dates=None):
    """找 asof_date 当天视角下排名第一的标的(排除 exclude_codes). 返回 (code, ret).

    复用 fetcher.compute_metrics_asof——按日收益率连乘计算区间收益(正确
    处理分红除权,不会像 end_nav/anchor_nav-1 那样被除权日的净值跳水拉低),
    且自带单日|收益率|>30%异常值过滤(effective_daily_ret, 已覆盖 014939
    2025-03-31 断层等已知案例)。该函数按 asof 严格早于当日截断数据
    (T日决策只能看到T-1日收盘净值), 与基金筛选页"截至日期"
    筛选完全同口径, 已用 2020-07-16 001644 vs 009163 交叉验证过。

    ret_col: 排名依据的区间收益列, "ret_1m"(近1个自然月)或"ret_3m"
    (近3个自然月)。pick="top" 选该列最高的
    (动量/冠军), pick="bottom" 选最低的(跌幅最大/反转候选)——起因:
    实测11次QVIX恐慌信号里有7次是"近3月跌幅最大的20只"反弹幅度反而
    超过"近3月涨幅最大的20只"(2026-07-24分析, 恐慌信号触发点本身就是
    刚经历过一轮下跌, 涨得最猛的常是提前跑赢、比较拥挤的仓位, 跌得
    最惨的反而容易报复性反弹), pick="bottom" 就是把这个反转假设直接
    做成候选规则去回测验证。pick="bottom" 时要求候选的 ret_col 必须
    是负数才算数(真正下跌过), 不是单纯"这批候选里排名最后一个"——
    候选按跌幅从深到浅排, 走到第一个非负值就直接判定当天没有真正
    下跌的标的, 不操作(而不是退而求其次买涨幅最小的那个凑数), 见
    下面 min_vol_ratio 说明附近的循环逻辑。

    exclude_codes 用于剔除 QDII 等跟踪境外市场的基金——策略买入逻辑
    建立在"大盘恐慌信号→买入国内标的"上, QDII 收益与 QVIX/大盘走势
    脱钩, 选入会削弱大盘回撤线对该笔仓位的意义。命中净值僵化-补涨
    模式(见 _is_stale_catchup)的基金也一并跳过, 逐个往下找下一名,
    直到选出一个数据正常的真实候选。

    sse_df/min_corr 是可选的"共振"过滤(默认不启用, 2026-07-24实测
    对当前策略已无必要, 见 run_backtest 说明): 给了 min_corr 才生效,
    要求候选与上证近3月日收益率相关系数 >= min_corr, 不够格的跳过、
    接着往下一名找。

    min_vol_ratio: 可选的振幅过滤, 给了才生效——要求候选的波动率比值
    (compute_beta, 基金日收益率std/大盘日收益率std)>= min_vol_ratio,
    不够格的跳过、接着往下一名找。起因: "跌幅最大"选出的候选有时是
    长期低波动的保守型基金(如2020-07那两笔, 全历史年化波动率只有
    2.3%~4.6%, 接近债券基金水平, 当天排名垫底只是正常噪声、根本谈不上
    "超跌"), 买这种基金既吃不到反弹弹性、回撤线又窄得动不动就止损,
    跟"跌幅最大→反转候选"的策略初衷脱节。2026-07-24 定为标准参数
    min_vol_ratio=1(候选振幅至少要跟大盘同量级, 用户原话"我是来发财
    的,不是来保本的")。
    """
    metrics = _metrics_asof_cached(asof_date, ret_col)
    if not metrics:
        return None, 0
    age_cutoff = None
    if maturity_dates is not None:
        age_cutoff = _maturity_cutoff_date(conn, asof_date, sse_df)
        if age_cutoff is None:
            return None, 0
    candidates = {
        c: m[ret_col] for c, m in metrics.items()
        if m.get(ret_col) is not None
        and (not exclude_codes or c not in exclude_codes)
        and (maturity_dates is None or (c in maturity_dates and maturity_dates[c] <= age_cutoff))
    }
    if not candidates:
        return None, 0

    for code in sorted(candidates, key=candidates.get, reverse=(pick == "top")):
        if require_drop and pick == "bottom" and candidates[code] >= 0:
            # 候选按跌幅从深到浅排, 走到这里说明真正下跌的候选(连同
            # 能同时满足 min_vol_ratio 等其他条件的)已经找完了, 剩下
            # 全是涨的——不是超跌反转的局, 今天不操作, 不退而求其次去
            # 买涨幅最小的那个(那样就不是"跌幅最大"策略了, 是变相的
            # "涨幅倒数第一", 意义不一样)。require_drop=False 时关掉这条,
            # 照买跌幅最大(涨幅最小)那个, 用于回测「去掉不操作规则」的效果。
            break
        if (max_drop is not None and pick == "bottom"
                and candidates[code] < -max_drop):
            # 跌幅深度上限: 跌得比它还狠的直接跳过(只对跌幅分支生效)。
            # 放在贵检查之前 —— 排序从最深开始, 这一段全是要跳的。
            continue
        window = fetcher.nav_period_bounds(conn, code, asof_date, fetcher.RETURN_WINDOWS[ret_col])
        if window[0] is None:
            continue
        fund_returns = _fund_period_returns(conn, code, window)
        if _is_stale_catchup(fund_returns):
            continue
        compare_market = min_corr is not None or (min_vol_ratio is not None and ret_col == "ret_3m")
        market_returns = _market_period_returns(sse_df, window) if compare_market else None
        if min_corr is not None:
            c = _corr_with_market(fund_returns, market_returns)
            if c is None or c < min_corr:
                continue
        if min_vol_ratio is not None:
            if ret_col == "ret_3m":
                ratio = _volatility_ratio(fund_returns, market_returns)
                vr = 1.0 if ratio is None else ratio
            else:
                vr = compute_beta(conn, sse_df, code, asof_date)
            if vr < min_vol_ratio:
                continue
        if min_aum is not None or max_aum is not None:
            # 规模过滤放在最后:前面便宜的DB过滤先淘汰掉大部分候选, 减少
            # 首轮抓规模的网络请求(之后走 fund_scale_hist 缓存)。规模数据
            # 缺失(None)按不达标处理——宁可跳过也不买一只连规模都查不到的
            # 基金(多是极小/新基金)。
            aum = fetcher.fund_aum_asof(code, asof_date,
                                        merge_classes=(aum_basis == "merged"))
            if aum is None:
                continue
            if min_aum is not None and aum < min_aum:
                continue
            if max_aum is not None and aum > max_aum:
                continue
        return code, round(candidates[code], 2)
    return None, 0


def sse_change_asof(sse_df, asof_date, offset=fetcher.PERIOD_OFFSETS["3m"]):
    """按自然月计算上证区间涨跌幅(%), **截至前一交易日**。

    跟 sse_day_change 是两种择向依据, 各有各的道理, 由 --regime-basis 选:
      · "window"(本函数): 跟基金排名对齐。基金排名只能是 T-1 口径(净值
        当晚才公布), 那么"大盘在这个排名窗口里是涨是跌"也用同一个窗口的
        终点, 两边口径一致;
      · "day"(sse_day_change): 跟信号对齐。QVIX 信号用的是 T 当天的实时值,
        指数也是实时的, 决策那一刻就能看见今天这根K线。
    这套系统本来就混时间轴(信号看 T、排名看 T-1), 没有唯一正确的对齐方式。

    基准点从最后一个可见交易日按 `offset` 回推，取该日或之前最近收盘。
    """
    end = pd.Timestamp(asof_date)
    hist = sse_df[sse_df["date"] < end]
    if hist.empty:
        return None
    last_date = hist.iloc[-1]["date"]
    last_close = float(hist.iloc[-1]["close"])
    ref = hist[hist["date"] <= last_date - offset]
    if ref.empty or not ref.iloc[-1]["close"]:
        return None
    ref_close = float(ref.iloc[-1]["close"])
    if not ref_close:
        return None
    return (last_close / ref_close - 1) * 100


def sse_day_change(sse_df, asof_date):
    """信号日**当天**上证的单日涨跌幅(%), 取不到返回 None.

    含当天收盘——这跟 find_champion_on_date 的基金排名口径(严格截到 T-1)
    故意不同, 因为两者可观测性不一样: 基金净值当晚才公布, 盘中决策看不到
    今天的基金收益; 而指数是实时的, 恐慌信号触发那一刻抬头就能看见上证
    今天是红是绿, 何况信号本身(QVIX)用的就是 T 当天的实时值。

    中途试过"比一个回看窗口(近1月/近3月)前是涨是跌"的版本, 已弃用: 那样
    2025-04-07 这种单日 -7.34% 的暴跌日, 按截至前一日的近3月窗口反而算
    +2.44%、判成"涨"。改回最直白的"今天这根K线是红是绿"。
    """
    end = pd.Timestamp(asof_date)
    hist = sse_df[sse_df["date"] <= end]
    if len(hist) < 2 or hist.iloc[-1]["date"] != end:
        return None
    prev_close = float(hist.iloc[-2]["close"])
    cur_close = float(hist.iloc[-1]["close"])
    if not prev_close:
        return None
    return (cur_close / prev_close - 1) * 100


def compute_beta(conn, sse_df, code, buy_date, *, window=None):
    """截至买入前一交易日的近3个自然月波动率比值(基金日收益率std / 大盘日收益率std).

    纯波动对比,不按相关系数加权——目的是衡量基金相对大盘的振幅倍数,
    而非系统性风险敞口(标准 Beta 会被低相关性拉低,弱化真实波动)。

    用 daily_ret_pct(数据源直接给的当日涨跌幅)而不是自己拿单位净值算
    pct_change —— **单位净值在分红除权日会跳水, 那不是波动**。2026-08-12
    修: 009132 广发小盘成长(LOF)C 2022-03-29 大额分红, 单位净值 2.8254→
    2.0427(-27.70%), 而当日真实涨跌只有 -0.10%(累计净值 3.0538→3.0509)。
    下面那道 35% 的技术性跳变过滤是为净值重置/份额折算设的, -27.7% 从它
    底下钻了过去, 于是这只基金 2022-04-25 的波动率比值被算成 2.87(真实
    1.28), 既让它混过了 min_vol_ratio=2.5 的门槛(不该进候选池), 又把基金
    回撤控制线从 6.70% 撑到 15.02%(该止损的没止损)。整条标准策略里
    2022-04-25 那笔 +38.07% 就是这么来的。
    排名那边(fetcher.compute_metrics_asof)一直是按日收益率连乘的, 不受
    除权影响, 所以只有这一个函数踩了坑。daily_ret_pct 全表缺失率 0%。
    """
    if window is None:
        window = fetcher.nav_period_bounds(conn, code, str(buy_date)[:10], fetcher.PERIOD_OFFSETS["3m"])
    if window[0] is None or sse_df.empty:
        return 1.0
    ratio = _volatility_ratio(_fund_period_returns(conn, code, window),
                              _market_period_returns(sse_df, window))
    return 1.0 if ratio is None else ratio


def get_fund_nav_after(conn, code, from_date):
    """从 from_date 起的**复权**净值序列 [(date, nav), ...], 供逐日止损和
    持仓损益使用(已按 NAV_ANOMALIES 修正)。

    以 from_date 当天的单位净值为起点, 之后每天按 daily_ret_pct 连乘推出来,
    而不是直接取单位净值那一列。原因是持仓期内一旦分红除权, 单位净值会
    凭空跳水一截: 逐日止损会把它当成真实回撤、当场触发基金回撤控制线把仓位
    砍掉, 收益也跟着虚记一笔亏损。用复权序列后, 除权日在序列上是平的
    (真实涨跌是多少就是多少), 卖出时的收益等于持有期日收益连乘。
    实测这两种口径在没有分红的持有期上只差舍入量级(021528 那笔 150 个交易日
    差 0.04 个点), 所以换过来不会动到已有结论, 只是把这颗雷拆掉。
    起点仍取单位净值本身: 它只当"买入价"这个水平值用, 比值才是收益。
    """
    rows = conn.execute(
        "SELECT date, nav, daily_ret_pct FROM fund_nav_daily "
        "WHERE code=? AND date>=? ORDER BY date",
        (code, from_date.strftime("%Y-%m-%d"))).fetchall()
    out, cur = [], None
    for r in rows:
        d, nav, ret = r[0], r[1], r[2]
        if cur is None:
            if not nav:
                continue                      # 还没拿到起点, 跳过空值
            cur = _apply_nav_anomaly(code, d, float(nav))
        else:
            if ret is None:
                continue                      # 当天没有涨跌幅, 沿用上一天
            cur = cur * (1 + float(ret) / 100.0)
        out.append((pd.Timestamp(d), cur))
    return out


def qvix_threshold_hits(values, thresholds, notes):
    return thresholds.notna() & ((values > thresholds) | notes.map(qvix_calc.is_chain_broken))


def sse_down_signal_days(sse, signal_days, *, skip_rising_start_streaks):
    change = sse["close"].diff()
    raw_signal = sse["date"].isin(signal_days)
    eligible = raw_signal & (change < 0)
    if skip_rising_start_streaks:
        # 先用上证交易日历划分波段：周末、假期不打断，未触发的交易日打断。
        streak = (~raw_signal).cumsum()
        rising_start = raw_signal & ~raw_signal.shift(fill_value=False) & (change > 0)
        eligible &= ~streak.isin(streak[rising_start])
    return sse.loc[eligible, "date"]


def run_backtest(window: int | None = None, pct: float = fetcher.QVIX_THR_PCT,
                 minp_ratio: float = fetcher.QVIX_THR_COVERAGE,
                 min_corr: float = None, ret_col: str = "ret_3m", pick: str = "bottom",
                 min_vol_ratio: float = 1.5, dd_divisor: float = 5.0,
                 min_aum: float = STANDARD_MIN_AUM, require_drop: bool = True,
                 regime_basis: str = "day", no_same_day_rebuy: bool = False,
                 sell_cooldown: int = 2,
                 max_aum: float = None,
                 aum_basis: str = "single",
                 min_signal_date: str = None,
                 top_min_vol_ratio=None,
                 signal_mode: str = "threshold",
                 jump_days: int = 3, jump_pct: float = 0.20,
                 max_drop: float = 30.0, require_sse_down: bool = True,
                 require_fund_age: bool = True, qvix_series: str = "50",
                 skip_rising_start_streaks: bool = True):
    """阈值默认取前一交易日前的滚动自然两年 90% 分位（含前一交易日）。
    window 可显式指定交易日数量以复现旧口径。minp_ratio 为窗口有效数据比例。
    默认按买入信号日前一交易日（最后可用净值日）核对份额成立满6个自然月，未查到成立日的份额不参选。
    skip_rising_start_streaks: 在 require_sse_down 启用时，连续触发的首个交易日
    若上证收涨，排除整个波段。首日收平时只排除当天。

    min_corr: 冠军候选与上证指数近3月相关系数门槛, 见
    find_champion_on_date 的 sse_df/min_corr 说明。2026-07-24 起默认
    改回 None(不过滤)——之前用2年90%实测0.5/0.6/0.7三档定过0.6, 但
    后面被 ret_col/pick 这条反转策略取代, 相关系数过滤对新逻辑没有
    实测过、也没有继续保留的理由, 显式关掉。仍保留参数只是为了不删掉
    这条已验证过有效的机制, 以后想重新启用可以传 0.6。

    sell_cooldown(2026-09-04 加, 默认 2=标准): 卖出后隔几个交易日才允许下一次
    买入。场外基金赎回是 T 日申请 / T+1 确认份额 / 资金 T+2 到账, 所以卖出
    当天和次日手上根本没有钱, 最早能申购的是 T+2。在这条规则之前, 回测允许
    "当天卖完当天就买"(甚至买回同一只), 那是**做不到的交易** —— 标准策略里
    2024-10-10 买海富通科技创新(009024)就是这么来的: 前一交易日 2024-10-09
    刚双线止损卖掉华富健康文娱, 资金要到 10-11 才到账。传 0 恢复旧口径(只用来
    跟历史跑批对齐, 别拿它当策略)。
    注意 no_same_day_rebuy 在 sell_cooldown>=1 时已经无事可做: 卖出当天连买
    别的都不行, 更不用说买回同一只。

    ret_col/pick: 排名依据("ret_1m"近1月/"ret_3m"近3月)和方向
    ("top"=选最高即冠军/动量, "bottom"=选最低即跌幅最大/反转候选,
    "regime"=按大盘状态逐信号日择向)。

    pick="regime"(2026-08-05 加): 信号日看上证指数比3个月前是涨是跌
    (sse_3m_change, 只用T-1及更早收盘, 无未来函数)——涨就选近3月涨幅
    最大的(顺势/动量), 跌就选近3月跌幅最大的(超跌反转), 并强制关掉
    require_drop(不再要求候选自身必须真的跌过, 涨市里买的就是涨得最凶
    那只)。回测结果见文件头的对照快照。
    2026-07-24 起标准策略定为 ret_col="ret_3m"+pick="bottom"(近3月
    跌幅最大)——用2年90%信号实测: 冠军/动量(相关系数≥0.6版本)11笔
    最大亏损-9.40%/平均亏损-5.37%; 近3月跌幅最大12笔最大亏损仅
    -4.81%/平均亏损-1.72%, 亏损明显更可控, 不依赖某一笔运气好的极端
    案例(该案例是021528财通成长优选混合C+140.23%, 剔除它后累计收益
    仍不差, 亏损可控这个结论不受影响)。

    max_drop(2026-08-12 定为标准=30, 只对 pick="bottom" 生效): 跌幅深度上限,
    传正数百分比, 近3月跌得比它还狠的候选直接跳过 —— 选中的是"跌幅落在
    [-max_drop, 0) 这条带子里最深的那只", 而不是全市场跌得最惨的那只。
    依据: 逐笔复盘里事后最优解的近3月跌幅**没有一只超过 -27%**(-22.85/
    -26.93/-14.26/-12.68/-11.59/-9.44/-8.56), 最优区间从来不在深跌尾部;
    而 2024-02-05 那笔跌了 -34.29% 的汇丰晋信时代先锋只落到候选池 17 百分位
    (随机抽5只均值 +25.20%, 它只有 +12.09%) —— 它重仓 30.6% 港股, 跌得深是
    因为港股+新能源被杀估值, 而那波反弹发生在 A 股小微盘, **跌的市场和反弹
    的市场不是同一个**。
    实测(其余参数同标准): 无上限 +606.58%, 30% 上限 +643.58%, 25% 上限
    +498.71%。30% 只改动 7 笔里的 1 笔(2024-02-05 换成信澳领先增长,
    +12.09%→+17.96%), 其余 6 笔一字不动。
    ⚠️ 这条规则在当前样本上**近乎不可证伪**: 只影响一笔, 而那一笔正是被
    单独诊断过的失败案例; 相邻档位剧烈翻转(30%→+643.58%, 25%→+498.71%,
    差145个点), 因为 25% 会把 2022-10-24 富国港股通互联网(-26.93%, 全池
    100百分位、随机抽5只全亏的那次)一起误杀。也就是说它现在的表现取决于
    "-26.93% 和 -34.29% 之间恰好有条缝"。真正想抓的机制其实是"跌幅来源与
    这次恐慌是否同源", 在跌幅数值上划线只是它的粗糙代理。

    signal_mode / jump_days / jump_pct(2026-08-12 加): 买入信号从哪来。
    "threshold"(默认, 线上口径)=QVIX 高过 window/pct 那条滚动分位线;
    "jump"=QVIX 比 jump_days 个交易日前涨了 jump_pct 以上(相对跳升,
    不看绝对水平)。起因是绝对阈值有个结构性盲区: 熊市里波动率整体下移、
    分位阈值跟着降得慢, 于是真跌的时候反而够不到线 —— 2021-07 双减、
    2022-03 俄乌、2022-08、2023-10 破3000、2024-01 小微盘、2024-08 日元
    套息平仓这些真事件, 阈值口径一个都没抓到, 跳升口径能抓到。
    ⚠️ 跳升口径本身有两个已知毛病: ①不分方向, 暴涨也会推高波动率(2024-10-08
    上证 +4.59% 那天 QVIX 翻倍); ②低波动区噪声大(20%档里有一批 QVIX 只有
    16~18 的假信号, 从 13~15 跳上来的, 绝对水平谈不上恐慌)。
    **止损线仍然按当天的分位阈值定宽度**(基金线=阈值/dd_divisor×波动率比值,
    大盘线=阈值/dd_divisor), 不随信号来源改 —— 这样两种口径的差异只隔离在
    "哪天是信号日"上, 别的完全可比。

    top_min_vol_ratio(2026-08-11 加): **涨幅分支专用**的波动率比值下限,
    默认 "same"=跟 min_vol_ratio 用同一个数(即原行为), 传 None 表示涨幅
    分支不做波动过滤。起因是 min_vol_ratio=2.5 那次对照(10笔/70%/+1127%):
    相对标准策略(1.5档)多出来的 230 个点全部来自跌幅分支的四笔换标的,
    而**代价全部落在 2020 年那两笔涨幅兜底上**——2.5 的门槛把涨幅分支
    从 +3.55%/-3.20% 换成了 -0.70%/-13.15%, 最差单笔和胜率的恶化就是
    这两笔造成的。两个分支买的东西性质本就不同: 跌幅分支要的是"超跌+
    高弹性"才有反弹空间, 涨幅兜底买的是当下最强的动量标的, 对它再要求
    高振幅只是把候选池砍小、逼着往更投机的标的上走。这个参数就是把两
    条分支的门槛拆开。

    min_vol_ratio: 候选波动率比值(compute_beta)下限, 见
    find_champion_on_date 同名参数说明。2026-07-24 定为标准参数=1.5
    (用户原话"我是来发财的,不是来保本的",要求候选振幅要明显强于大盘)
    ——之前不设这道过滤时, "跌幅最大"选出过两只长期低波动的保守型
    基金(如2020-07那两笔, 全历史年化波动率只有2.3%~4.6%, 当天排名
    垫底只是正常噪声、根本谈不上"超跌"); 只提高门槛到1.0/1.5、仍退而
    求其次买涨幅最小(甚至微涨)的候选时胜率反而下降(1.0档11笔跌到
    46.2%); 配合 pick="bottom" 的"跌幅耗尽即不操作"逻辑(候选按跌幅从
    深到浅排, 走到第一个非负值就直接放弃当天, 不买涨幅最小的那个凑
    数)之后, min_vol_ratio=1.5 才真正起效: 2年90%信号下从79个信号日
    里只挑出8笔真正"深跌+高波动"的交易, 胜率87.5%(7/8), 累计收益(费后
    复利)+470.41%, 剔除单笔运气(021528财通成长优选混合C+140.23%)后
    仍有+137.45%, 明显优于不设"跌幅耗尽即放弃"时的版本。另外这批候选
    只排除 QDII/海外(见 exclude_codes 里的 qdii_codes)——曾经额外
    排除过港股通/沪港深/恒生系列(理由是"跟踪境外市场,跟QVIX/大盘
    恐慌-反弹逻辑脱钩", 套用QDII的逻辑), 2026-07-24复核后撤销: 实测
    恒生指数跟上证指数的日收益率相关系数常年0.4~0.74(整体0.544), 明显
    高于纳斯达克(0.153)、黄金(0.099)这些真正弱相关的境外资产,"脱钩"
    假设不成立。之前排除港股通时漏选(其实是漏排除)的"国泰中证港股通
    科技ETF发起联接C"(2022年10-12月港股互联网超跌反弹段选中, +31.54%)
    现在正常保留在候选池里, 也是这版收益明显更好的原因之一。
    见 find_champion_on_date 同名参数说明。

    dd_divisor: 回撤线除数——基金回撤控制线=阈值/dd_divisor×波动率比值,
    大盘回撤线=阈值/dd_divisor。默认5.0(线上在用口径), 可传4/6等回测
    更宽/更窄的止损带对效果的影响。

    min_aum: 候选基金规模下限(亿元), 2026-11-24 起默认 1 亿。规模来自
    fetcher.fund_aum_asof(信号日当时能看到的最新
    一期季报, 无未来函数——季报有披露滞后, 只用已披露的)。低于门槛、或那天
    还查不到任何已披露季报(多是成立太新的迷你基金)的候选跳过、往下一名找。
    最初加这道门槛(2026-07-28, 0.5亿)是因为"跌幅最大"排在最前面的常是几十万~
    几千万规模的迷你/僵尸基金, 净值容易被单笔申赎搅动失真。

    aum_basis: 默认 single，只看 C 类自身规模；merged 显式使用历史合并口径。
    2026-11-17 改为单份额默认后，下面的历史回测统计尚未重跑。

    历史口径变更(2026-08-06): 规模曾改为 A/C 份额**合并**。同一个
    数字在新口径下宽松得多——C 类通常只占整只基金的一小部分。下面那张四档表
    是**旧的单份额口径**下测的, 只能当历史记录看, 不能拿来给合并口径定档;
    合并口径的重测结果见文件头的快照。

    2026-08-06 四档实测(旧·单份额口径, 其余参数全默认, 各9笔, 买卖日期完全
    相同, 只换标的):
      门槛     胜率     复利      单笔几何均值  剔最佳后   亏损笔数
      0.5亿   88.9%   +570.36%   +23.54%     +178.77%    1
      1.5亿   88.9%   +426.82%   +20.28%     +161.07%    1
      2亿     77.8%   +575.51%   +23.65%     +172.26%    2
      3亿     66.7%   +436.21%   +20.51%     +116.12%    3
    总复利在四档间上下弹跳(570→427→576→436)、没有趋势, 主要是换标的的
    噪声; 真正单调的是亏损笔数(1→1→2→3)和胜率(88.9→88.9→77.8→66.7),
    方向都是门槛越高越差。剔除最佳一笔后也是 0.5亿 最优。
    **但这组对比不构成证据**: 9笔样本、每档只差1~2只标的, 换一只标的就能
    翻转排序(2亿 的复利优势 +5个点全部来自 2025-04-07 德邦鑫星 +148.11% 那
    一笔)。它既不能说明 0.5亿 更好, 也不能说明 2亿 更好——回测在这个样本量
    上对规模门槛没有区分力, 别拿这张表当调参依据。

    2026-08-06 定 2亿 的理由不在回测里, 在两条回测**看不到**的地方:
      ① 幸存者偏差: 规模连续60个工作日低于5000万可触发清盘, 而净值库里
         只有活下来的基金, 被清盘的根本不在候选池。min_aum=0.5 的历史表现
         天然被高估, 且这个偏差跑多少次回测都不会暴露;
      ② 常理: 2亿的基金比5000万的基金在流动性、抗单笔申赎冲击、运作稳定性
         上都更健康——这正是当初(2026-07-28)加规模门槛想要的东西, 只是当时
         把线画在了0.5亿。
    上面那张四档表留着, 是为了记录"提高门槛没有可见的收益代价", 不是为了
    支持某一档。

    传 None 关掉过滤。

    max_aum: 候选规模上限(亿元), 默认 None(不设上限)。用来验证"大基金船大
    难掉头、超跌反弹弹性被摊薄"这个猜测——2026-08-06 的四档下限实测里,
    规模最大的那笔(2024-02-05 中欧医疗创新 45.45亿)恰好是全表跑输大盘最多
    的一笔(+5.52% vs 同期上证+12.8%)。设了上限就能把这类超大盘基金挡在
    候选池外, 单独看剩下的中小盘表现如何。"""
    conn = get_conn()

    # Load fund names and types from JSON cache
    fund_names = {}
    fund_types = {}
    raw = conn.execute("SELECT data FROM fund_list").fetchone()
    if raw and raw[0]:
        import json as _json
        items = _json.loads(raw[0])
        for item in items:
            c = item.get("code", "")
            # 用 `or` 而不是 .get 的默认值:新上市基金的 type/name 会以
            # null 出现在榜单里(键存在、值为 None),.get(k, "") 这时返回的
            # 是 None 不是 "",下面 "QDII" in t 直接 TypeError 整个回测挂掉。
            fund_names[c] = item.get("name") or c
            fund_types[c] = item.get("type") or ""

    # QDII/海外指数型跟踪境外市场, 与 QVIX/大盘恐慌-反弹逻辑脱钩, 排除出
    # 冠军候选池(如"指数型-海外股票"的广发道琼斯石油指数C, 之前只过滤
    # "QDII"字样漏掉了这类, 类型字符串里没有QDII三个字但同样跟踪境外)
    qdii_codes = {c for c, t in fund_types.items() if ("QDII" in t or "海外" in t)}
    # 港股通/沪港深/恒生系列不再排除(见 _HK_RE 定义处说明: 实测恒生指数
    # 跟上证相关系数常年0.4~0.74,"脱钩"假设不成立,2026-07-24撤销这条)
    # 有持有期锁定的基金也排除(见 _HOLD_PERIOD_RE 定义处说明)
    hold_codes = {c for c, n in fund_names.items() if _HOLD_PERIOD_RE.search(n)}
    fof_codes = {c for c, t in fund_types.items() if fetcher.is_fof(t, fund_names[c])}
    exclude_codes = qdii_codes | hold_codes | fof_codes
    maturity_dates = fetcher.fund_maturity_dates(conn) if require_fund_age else None
    if require_fund_age and not maturity_dates:
        raise ValueError("缺少基金份额成立日期，请同步榜单库后再回测。")

    # Load QVIX —— 自算(qvix_self_history,上交所逐合约收盘价,
    # 不再是 optbbs 的 index_daily_cache)。按信号日前可见的历史计算阈值。
    window_name = f"{fetcher.QVIX_THR_YEARS}个自然年" if window is None else f"{window}个交易日"
    print(f"加载数据... (QVIX={qvix_series}ETF, 窗口={window_name}, 分位={pct}, 排名依据={ret_col}, "
          f"方向={pick}, 相关系数门槛={min_corr}, 波动率比值下限={min_vol_ratio}, "
          f"回撤线除数={dd_divisor})")
    qvix = fetcher.load_qvix_self_history(series=qvix_series)
    if qvix is None:
        raise ValueError(f"缺少 {qvix_series}ETF 日线 QVIX 历史，请先同步或回填。")
    qvix = qvix.rename(columns={"qvix": "close"})
    qvix["date"] = pd.to_datetime(qvix["date"])
    qvix["close"] = pd.to_numeric(qvix["close"], errors="coerce")
    qvix = qvix.sort_values("date").reset_index(drop=True)
    sse = load_cached_json(conn, "sse")
    sse["close"] = pd.to_numeric(sse["close"], errors="coerce")
    sse = sse.sort_values("date").reset_index(drop=True)
    if window is None:
        qvix["thr"] = fetcher.qvix_rolling_thresholds(qvix.rename(columns={"close": "qvix"}),
                                                     sse["date"], before=True, pct=pct,
                                                     minp_ratio=minp_ratio)
    else:
        qvix["thr"] = qvix["close"].rolling(window, min_periods=int(window * minp_ratio)).quantile(pct).shift(1)

    # 候选池须覆盖所选自然月窗口。净值库主批历史始于 2020-01-02。
    # 起点取"每只基金最早净值日"的1%分位, 而不是全表 MIN(date)。全表 MIN
    # 会被极个别离群基金拉到很早: 实测 005696 华安睿明两年定开混合C 有
    # 2018-04-23 的数据(定开基金, 全程仅488条), 而其余5681只**全部**始于
    # 2020-01-02。一只基金就把下限拖前近两年(2018-07-23), 这条护栏彻底
    # 失效, 上面那段注释里点名要剔除的 2020-03-24 一直照常混在回测里,
    # 用的是近3月窗口只有81天的假排名。分位数对这种离群点免疫(0.05%~2%
    # 分位算出来都是 2020-01-02), 取1%留足余量。
    # ⚠️ 这条护栏历来是被"别的数据进库"搞失效的: 第一次是 005696 那只定开
    # 基金(见下面), 第二次是 2026-08-10 试场内 ETF 时把 1500 多只带 2018 年
    # 数据的 ETF 抓进了同一张表, 把 1% 分位从 2020-01-02 拖到 2018-01-02。
    # 往 fund_nav_daily 里灌新一批标的之前, 先想想这里。
    _firsts = pd.to_datetime(pd.read_sql(
        "SELECT MIN(date) AS f FROM fund_nav_daily GROUP BY code", conn)["f"])
    _nav_floor = _firsts.quantile(0.01)
    _signal_floor = _nav_floor + fetcher.RETURN_WINDOWS[ret_col]
    # 显式下限优先: 场内和场外要横向比较时必须锁到同一个起点, 否则两边
    # 各按自己的数据起点算, 比的是不同的时间段。
    if min_signal_date:
        _forced = pd.Timestamp(min_signal_date)
        print(f"净值库起点 {_nav_floor.date()}(1%分位), 自动下限 "
              f"{_signal_floor.date()}; **显式锁定到 {_forced.date()}**")
        _signal_floor = max(_signal_floor, _forced)
    else:
        print(f"净值库起点 {_nav_floor.date()}(1%分位; 全表最早 "
              f"{_firsts.min().date()}, 离群不采信), "
              f"{ret_col} 最早可信信号日 {_signal_floor.date()}")

    # Signal days: 两种来源(见 signal_mode 说明)。两种都要求 thr 有值 ——
    # 不是因为 thr 决定信号(jump 模式下不决定), 而是止损线的宽度要用它。
    if signal_mode == "jump":
        _jump = qvix["close"] / qvix["close"].shift(jump_days) - 1
        signals = qvix[(_jump >= jump_pct) & (qvix["thr"].notna())]
        print(f"信号口径: QVIX 比 {jump_days} 个交易日前涨 ≥{jump_pct:.0%}")
    else:
        # 「链失效」日一并算信号。那天没有 QVIX 值不是"数据缺失", 是行情极端
        # 到把公式撑爆了 —— 标的暴跌, 远期价掉到最低挂牌行权价以下, K0 选不
        # 出来, 月份接连被跳过。详见 qvix_calc.CHAIN_BROKEN 那段: 2018 年至今
        # 两条序列一共 3 天, 上证分别 -7.72%/-4.95%/-7.34%, 零误报。没有值可
        # 跟阈值比, 直接判定为信号。
        # 只在 threshold 口径下这么判: jump 口径比的是 QVIX 自身的涨幅, 那天
        # 根本没有值可比, 强行塞进去等于换了个定义。
        signals = qvix[qvix_threshold_hits(qvix["close"], qvix["thr"], qvix["note"])]
    if require_sse_down:
        eligible_days = sse_down_signal_days(
            sse, signals["date"], skip_rising_start_streaks=skip_rising_start_streaks)
        signals = signals[signals["date"].isin(eligible_days)]
        print("入场条件: 上证当日收跌")
        if skip_rising_start_streaks:
            print("连续信号首日上证收涨，整段排除")
    signals = signals[signals["date"] >= _signal_floor]
    _n_broken = (0 if signal_mode == "jump"
                 else int(signals["note"].map(qvix_calc.is_chain_broken).sum()))
    print(f"信号日(QVIX > 阈值): {len(signals)} 天"
          + (f"(其中 {_n_broken} 天是链失效日: 算不出值, 但那本身就是极端行情)"
             if _n_broken else ""))
    signal_map = {row["date"]: row["thr"] for _, row in signals.iterrows()}

    trades = []
    position = None

    # 逐交易日走: 持仓时每天检查双止损线, 空仓且资金已到账时遇信号日则买入
    all_days = sse[sse["date"] >= _signal_floor]

    # 赎回款到账前不能买: 卖出日的下标 + sell_cooldown 才解冻(见该参数说明)。
    # 用下标而不是日历天数, 因为"后天"要的是下下个**交易日**。
    unlocked_i = 0

    for i, (_, day_row) in enumerate(all_days.iterrows()):
        day = day_row["date"]
        day_str = day.strftime("%Y-%m-%d")
        sse_close = float(day_row["close"])

        sold_today = None      # 今天止损卖出的代码(供 no_same_day_rebuy 用)

        # ── Step 1: 持仓时逐日检查双止损 ──
        if position is not None:
            nav_series = position["nav_map"]
            current_nav = nav_series.get(day, position.get("last_nav"))
            if current_nav is None:
                continue
            position["last_nav"] = current_nav

            position["peak_nav"] = max(position["peak_nav"], current_nav)
            position["min_nav"] = min(position["min_nav"], current_nav)
            position["peak_sse"] = max(position["peak_sse"], sse_close)
            sse_dd = (position["peak_sse"] - sse_close) / position["peak_sse"] * 100
            fund_dd = (position["peak_nav"] - current_nav) / position["peak_nav"] * 100
            position["max_dd"] = max(position.get("max_dd", 0.0), fund_dd)

            # 两条线各自独立判断:同一天可能都破(此前用 if/elif 只记基金那条,
            # 会漏掉"大盘线同日也触发"的事实)。both=同日双触发。
            _fund_hit = fund_dd >= position["fund_dd_limit"]
            _sse_hit = sse_dd >= position["sse_dd_limit"]
            _fund_txt = f"基金{fund_dd:.1f}%>={position['fund_dd_limit']:.1f}%"
            _sse_txt = f"大盘{sse_dd:.1f}%>={position['sse_dd_limit']:.1f}%"
            sell_reason = None
            if _fund_hit and _sse_hit:
                sell_reason = f"{_fund_txt}+{_sse_txt}(同日双触发)"
            elif _fund_hit:
                sell_reason = _fund_txt
            elif _sse_hit:
                sell_reason = _sse_txt

            if sell_reason:
                ret_pct = (current_nav / position["buy_nav"] - 1) * 100
                hold_days = (day - position["buy_date"]).days
                # 同期上证
                sse_ret = (sse_close / position["buy_sse"] - 1) * 100 \
                    if position["buy_sse"] else 0
                # 期间最大回撤(逐日沿途峰值口径)
                max_dd = position.get("max_dd", 0.0)
                code = position["code"]
                name = fund_names.get(code, code)
                trades.append({
                    "买入日": position["buy_date"].strftime("%Y-%m-%d"),
                    "冠军(C类全市场,按前一交易日榜单)": f"{name} ({code})",
                    "类型": fund_types.get(code, ""),
                    "买入时规模(亿)": position.get("buy_aum"),
                    "波动率比值(近3月)": position["beta"],
                    "恐慌阈值": round(position["threshold"], 2),
                    "回撤控制线(%)": round(position["fund_dd_limit"], 2),
                    "大盘回撤线(%)": round(position["sse_dd_limit"], 2),
                    "冠军近3月涨幅(前日口径)": f"{position['ret_3m']:+.2f}%",
                    "上证当日涨跌": (f"{position['sse_chg']:+.1f}%"
                                if position.get("sse_chg") is not None else "—"),
                    "选向": {"top": "涨幅最大", "bottom": "跌幅最大"}.get(
                        position.get("pick_dir"), position.get("pick_dir")),
                    "卖出日": day.strftime("%Y-%m-%d"),
                    "期间最高": f"+{(position['peak_nav']/position['buy_nav']-1)*100:.1f}%",
                    "期间最大回撤": f"{max_dd:.1f}%",
                    "同期上证": f"{sse_ret:+.1f}%",
                    "持有天数": hold_days,
                    "卖出原因": sell_reason,
                    "_code": code,
                    "_buy_date": position["buy_date"],
                    "_sell_date": day,
                    "_ret_pct": ret_pct,
                })
                sold_today = code
                position = None
                unlocked_i = i + sell_cooldown

        # ── Step 2: 空仓、赎回款已到账、且为信号日时买入 ──
        if position is None and day in signal_map and i >= unlocked_i:
            threshold = signal_map[day]
            # pick="regime": 方向由大盘状态决定, 依据看 regime_basis
            # ("day"=信号日当天单日涨跌 / "window"=比一个回看窗口前、截至
            # 前一交易日, 见两个函数的 docstring)。收涨买涨幅最大, 收跌买
            # 跌幅最大; require_drop 照常传下去(走"跌幅最大"分支时要不要求
            # 候选真的是负收益, 由参数定, 不在这里硬写)。
            _pick, _req_drop = pick, require_drop
            # 波动率门槛按分支取: 涨幅分支用 top_min_vol_ratio("same"=沿用
            # 同一个数, 即原行为), 跌幅分支用 min_vol_ratio。见 docstring。
            _top_vr = (min_vol_ratio if top_min_vol_ratio == "same"
                       else top_min_vol_ratio)
            if regime_basis == "window":
                sse_chg = sse_change_asof(sse, day_str,
                                          fetcher.RETURN_WINDOWS[ret_col])
            else:
                sse_chg = sse_day_change(sse, day_str)
            if pick == "regime":
                if sse_chg is None:
                    continue
                _pick = "top" if sse_chg > 0 else "bottom"
            # 止损卖出当天不许再买回同一只:双止损刚喊撤退就原地买回,
            # 等于止损白做(#6 的 2024-11-18 就是这样, 卖出 017513 当天
            # 又买回 017513, 接着亏 10.47%)。开关默认关, 保持旧行为。
            # 2026-09-04 起 sell_cooldown(默认2)已经把"卖出当天买入"整个
            # 堵死了, 这个开关只在显式 --sell-cooldown 0 时还有意义。
            _excl = exclude_codes
            if no_same_day_rebuy and sold_today:
                _excl = (set(exclude_codes) if exclude_codes else set()) | {sold_today}
            code, ret_3m = find_champion_on_date(conn, day_str, _excl,
                                                 sse_df=sse, min_corr=min_corr,
                                                 ret_col=ret_col, pick=_pick,
                                                 min_vol_ratio=(
                                                     _top_vr if _pick == "top"
                                                     else min_vol_ratio),
                                                 min_aum=min_aum,
                                                 require_drop=_req_drop,
                                                 max_aum=max_aum,
                                                 aum_basis=aum_basis,
                                                 max_drop=max_drop,
                                                 maturity_dates=maturity_dates)
            # 跌幅耗尽(没有真正跌过的合格候选)就放弃这一天, 顺延到下一个
            # 信号日。2026-08-12 之前这里有一条 fallback_top 兜底: 改买涨幅
            # 最大的那只。删掉的理由是它跟入场信号自相矛盾——阈值信号的前提
            # 是"恐慌到位→超跌反弹", 唯一指向"买跌得最惨的"; 而"跌幅耗尽"
            # 本身就说明这次恐慌没制造出超跌标的、前提不成立, 这时正确的动作
            # 是不操作, 而不是掉头用动量逻辑硬买一只。实测三笔兜底交易是
            # +3.55%/-3.20%/+36.76%, 除了北证50那笔全部接近零, 而那笔的
            # +36.76% 恰恰能证明是运气: 同一只基金在 2024-11-18 止损后连续
            # 12 个信号日都是涨幅冠军(近3月+99.7%→+114.7%), 照规则买回去是
            # -10.47%(当时靠另一条 defer_until_different 才躲掉)。删掉后
            # 10笔→7笔, 累计 +1326.59%→+940.67%, 但胜率 80%→85.7%、最差单笔
            # -3.20%→-0.06%、平均单笔 +35.35%→+45.19% —— 少掉的收益来自
            # 丢掉一次运气和它垫高的复利基数, 不是丢掉一个 edge。
            if code is None:
                continue

            # 获取当天买入净值
            row = conn.execute(
                "SELECT nav FROM fund_nav_daily WHERE code=? AND date=?",
                (code, day_str)).fetchone()
            if not row or not row[0]:
                # 取之后最近的
                row2 = conn.execute(
                    "SELECT date, nav FROM fund_nav_daily WHERE code=? AND date>=? ORDER BY date LIMIT 1",
                    (code, day_str)).fetchone()
                if not row2:
                    continue
                buy_nav = _apply_nav_anomaly(code, row2[0], float(row2[1]))
                actual_buy_date = pd.Timestamp(row2[0])
            else:
                buy_nav = _apply_nav_anomaly(code, day, float(row[0]))
                actual_buy_date = day

            beta = compute_beta(conn, sse, code, day_str)
            fund_dd_limit = threshold / dd_divisor * beta

            # SSE peak at buy (从买入日开始追踪, 不是历史最高)
            sse_on_buy = sse[sse["date"] <= actual_buy_date]
            sse_peak = float(sse_on_buy["close"].iloc[-1]) if not sse_on_buy.empty else 3000.0

            # 预载基金净值序列, 供逐日止损检查
            nav_map = dict(get_fund_nav_after(conn, code, actual_buy_date))

            position = {
                "code": code,
                "buy_date": actual_buy_date,
                "buy_nav": buy_nav,
                "peak_nav": buy_nav,
                "min_nav": buy_nav,
                "last_nav": buy_nav,
                "peak_sse": sse_peak,
                "buy_sse": sse_peak,
                "ret_3m": ret_3m,
                "sse_chg": sse_chg,
                "pick_dir": _pick,
                "beta": beta,
                "fund_dd_limit": fund_dd_limit,
                "sse_dd_limit": threshold / dd_divisor,
                "threshold": threshold,
                "nav_map": nav_map,
                # 买入日当时已披露的最新一期季报规模(as-of, 无未来函数),
                # 即策略选基那天实际能看到的规模。选基环节已经查过一次,
                # 这里走 fund_scale_hist 缓存, 不产生额外网络请求。
                "buy_aum": fetcher.fund_aum_asof(
                    code, day_str, merge_classes=(aum_basis == "merged")),
            }

    # Close open position
    if position is not None:
        row = conn.execute(
            "SELECT date, nav FROM fund_nav_daily WHERE code=? ORDER BY date DESC LIMIT 1",
            (position["code"],)).fetchone()
        if row and row[1]:
            last_date = pd.Timestamp(row[0])
            last_nav = _apply_nav_anomaly(position["code"], row[0], float(row[1]))
            ret_pct = (last_nav / position["buy_nav"] - 1) * 100
            hold_days = (last_date - position["buy_date"]).days
            # 同期上证
            sse_last = sse.iloc[-1]["close"] if not sse.empty else 3000
            sse_ret = (float(sse_last) / position["buy_sse"] - 1) * 100 \
                if position["buy_sse"] else 0
            max_dd = position.get("max_dd", 0.0)
            code = position["code"]
            name = fund_names.get(code, code)
            trades.append({
                "买入日": position["buy_date"].strftime("%Y-%m-%d"),
                "冠军(C类全市场,按前一交易日榜单)": f"{name} ({code})",
                "类型": fund_types.get(code, ""),
                "买入时规模(亿)": position.get("buy_aum"),
                "波动率比值(近3月)": position["beta"],
                "恐慌阈值": round(position["threshold"], 2),
                "回撤控制线(%)": round(position["fund_dd_limit"], 2),
                "大盘回撤线(%)": round(position["sse_dd_limit"], 2),
                "冠军近3月涨幅(前日口径)": f"{position['ret_3m']:+.2f}%",
                "上证当日涨跌": (f"{position['sse_chg']:+.1f}%"
                            if position.get("sse_chg") is not None else "—"),
                "选向": {"top": "涨幅最大", "bottom": "跌幅最大"}.get(
                    position.get("pick_dir"), position.get("pick_dir")),
                "卖出日": f"{last_date.strftime('%Y-%m-%d')}(持仓中)",
                "期间最高": f"+{(position['peak_nav']/position['buy_nav']-1)*100:.1f}%",
                "期间最大回撤": f"{max_dd:.1f}%",
                "同期上证": f"{sse_ret:+.1f}%",
                "持有天数": hold_days,
                "卖出原因": "未触发",
                "_code": code,
                "_buy_date": position["buy_date"],
                "_sell_date": last_date,
                "_ret_pct": ret_pct,
            })

    _apply_chain_fees(trades)
    conn.close()
    return trades


def _apply_chain_fees(trades):
    """连续接力同一只基金(上一笔卖出日=下一笔买入日且代码相同)不算真实
    离场, 中间腿不收手续费; 只有链条最后一腿按"链条首次买入→该腿卖出"的
    累计持有天数收一次手续费(按实际持有时长计, 而非单腿天数)。

    sell_cooldown>=1(2026-09-04 起的默认)下卖出日和下一笔买入日之间必然
    隔着交易日, 接力链条根本组不出来, 这段等于恒走"每笔各收各的";
    保留是因为 --sell-cooldown 0 还能复现旧口径。
    """
    n = len(trades)
    chain_start = None
    for i, t in enumerate(trades):
        prev = trades[i - 1] if i > 0 else None
        is_continuation = (prev is not None and
                           prev["_code"] == t["_code"] and
                           prev["_sell_date"] == t["_buy_date"])
        chain_start = t["_buy_date"] if not is_continuation else chain_start
        nxt = trades[i + 1] if i + 1 < n else None
        is_last_of_chain = not (nxt is not None and
                                nxt["_code"] == t["_code"] and
                                nxt["_buy_date"] == t["_sell_date"])

        if is_last_of_chain:
            total_days = (t["_sell_date"] - chain_start).days
            fee = 1.5 if total_days < 7 else (0.5 if total_days < 30 else 0)
        else:
            fee = 0.0

        ret_pct = t["_ret_pct"]
        ret_after_fee = ret_pct - fee
        ret_str = (f"{ret_pct:+.2f}% (费后{ret_after_fee:+.2f}%)"
                   if fee > 0 else f"{ret_pct:+.2f}%")
        t["手续费%"] = fee
        t["费后收益"] = round(ret_after_fee, 2)
        t["持有收益"] = ret_str

    for t in trades:
        for k in ("_code", "_buy_date", "_sell_date", "_ret_pct"):
            del t[k]


def _sync_before_run():
    """跑之前先跟云端对一下数据, 有更新就拉。

    为什么要自动做而不是靠人记得敲 sync_down.py: 回测结果会写进
    strategy_runs, 默认参数那次还会被标成**线上标准策略**。拿比线上旧几天
    的净值跑出一个"标准策略"推上线, 是个不出声的错误 —— 2026-08-06 本地就
    正好比线上少 23,266 行净值而没人察觉。

    代价很小: 远端没变时只有一次 `gh release view`(几百字节、约 1 秒), 零
    下载。断网/gh 没登录不阻断回测, 只提示一句然后用本地数据跑。
    """
    import sync_down
    try:
        pulled = sync_down.sync(sync_down.ALL)
    except Exception as e:
        print(f"⚠️  跳过云端同步({e}), 用本地现有数据跑。"
              "\n   本地可能比线上旧 —— 这次结果别当标准策略推上线。")
        return
    if pulled:
        print(f"已从云端更新: {', '.join(pulled)}")
    else:
        print("本地数据已是云端最新。")


def main():
    import argparse
    parser = argparse.ArgumentParser(description="QVIX恐慌信号回测")
    parser.add_argument("--qvix-series", choices=qvix_calc.UNDERLYINGS, default="50",
                        help="期权标的：50=上证50ETF，300=沪深300ETF")
    parser.add_argument("--window", type=int, help="以固定交易日数复现旧阈值，默认按自然年")
    parser.add_argument("--pct", type=float, default=fetcher.QVIX_THR_PCT, help="分位数，默认0.90")
    parser.add_argument("--min-corr", type=lambda s: None if s.lower() == "none" else float(s),
                        default=None,
                        help="冠军候选与上证指数近3月相关系数门槛,默认不启用"
                             "(2026-07-24起改回默认关闭,见 run_backtest 说明);"
                             "传具体数值(如0.6)启用")
    parser.add_argument("--lookback", choices=["1m", "3m"], default="3m",
                        help="按自然月排名，默认3m(近3个月)，1m=近1个月")
    sse_rules = parser.add_mutually_exclusive_group()
    sse_rules.add_argument("--any-sse-direction", action="store_true",
                           help="允许上证上涨或收平时入场，默认只允许当日收跌时入场")
    sse_rules.add_argument("--skip-rising-start-streaks", action=argparse.BooleanOptionalAction,
                           default=True, help="连续触发的首日上证收涨时，排除整个波段（默认开启）")
    parser.add_argument("--no-fund-age", action="store_true",
                        help="对照实验可关闭成立满6个自然月的门槛")
    parser.add_argument("--pick", choices=["top", "bottom", "regime"], default="bottom",
                        help="默认bottom=选区间跌幅最大(反转候选,"
                             "2026-07-24定为标准策略);"
                             "top=选区间涨幅最高(冠军/动量,旧逻辑);"
                             "regime=按大盘状态择向(上证比3个月前涨则选涨幅"
                             "最大、跌则选跌幅最大, 自动关掉「必须下跌」规则)")
    parser.add_argument("--min-vol-ratio",
                        type=lambda s: None if s.lower() == "none" else float(s),
                        default=1.5,
                        help="**跌幅分支**候选的波动率比值下限,默认1.5"
                             "(2026-08-13 定档, 见 run_backtest 说明);"
                             "传 none 关掉过滤。涨幅分支另看 --top-min-vol-ratio")
    parser.add_argument("--max-drop",
                        type=lambda s: None if s.lower() == "none" else float(s),
                        default=30.0,
                        help="跌幅深度上限(正数百分比), 只对跌幅分支生效。"
                             "默认30(2026-08-12 定档, 见 run_backtest 说明);"
                             "传 none 取消上限")
    parser.add_argument("--signal-mode", choices=["threshold", "jump"],
                        default="threshold",
                        help="买入信号来源: threshold(默认,线上口径)=QVIX高过"
                             "滚动分位阈值; jump=QVIX比N个交易日前涨了X%%以上"
                             "(相对跳升)。见 run_backtest 同名参数说明")
    parser.add_argument("--jump-days", type=int, default=3,
                        help="--signal-mode jump 时的回看交易日数, 默认3")
    parser.add_argument("--jump-pct", type=float, default=0.20,
                        help="--signal-mode jump 时的跳升幅度门槛(小数), 默认0.20")
    parser.add_argument("--top-min-vol-ratio",
                        type=lambda s: (None if s.lower() == "none"
                                        else ("same" if s.lower() == "same"
                                              else float(s))),
                        default=None,
                        help="涨幅分支(含跌幅耗尽时的兜底)专用的波动率比值下限。"
                             "默认 none=涨幅分支**不过滤**波动率(2026-08-11 起的"
                             "标准); same=跟 --min-vol-ratio 用同一个数(旧行为)。"
                             "见 run_backtest 同名参数说明")
    parser.add_argument("--dd-divisor", type=float, default=5.0,
                        help="回撤线除数,默认5.0(线上口径:基金线=阈值/除数×"
                             "波动率比值,大盘线=阈值/除数);传4=更宽止损带,"
                             "6=更窄止损带")
    parser.add_argument("--min-aum",
                        type=lambda s: None if s.lower() == "none" else float(s),
                        default=STANDARD_MIN_AUM,
                        help="基金规模下限(亿元,信号日当时能看到的最新季报口径),"
                             f"默认{STANDARD_MIN_AUM:g}亿。"
                             "传none关闭。"
                             "低于门槛或查不到规模的候选跳过、往下一名找")
    parser.add_argument("--no-require-drop", action="store_true",
                        help="关掉「跌幅耗尽即不操作」规则:信号日即便所有候选都"
                             "是正收益也照买跌幅最大(涨幅最小)那个。默认保留该"
                             "规则(标准策略:没有真正下跌的标的当天就不买)")
    parser.add_argument("--aum-basis", choices=["merged", "single"], default="single",
                        help="规模口径: single(默认)=只看 C 类自身规模; "
                             "merged=合并 A/C 等份额，用于复现历史跑批。"
                             "同一个 --min-aum 数值在两种口径下松紧差很多。")
    parser.add_argument("--max-aum",
                        type=lambda s: None if s.lower() == "none" else float(s),
                        default=None,
                        help="基金规模上限(亿元, 同 --min-aum 的季报口径),"
                             "默认不设上限(2026-08-13 撤掉原来的10亿, 见 "
                             "run_backtest 说明)。配合 --min-aum 构成规模区间")
    parser.add_argument("--regime-basis", choices=["day", "window"], default="day",
                        help="pick=regime 时的择向依据: day(默认)=信号日当天"
                             "单日涨跌; window=比一个回看窗口前(截至前一交易日,"
                             "跟基金排名同口径)")
    parser.add_argument("--no-same-day-rebuy", action="store_true",
                        help="止损卖出当天不许再买回同一只基金(默认允许)。"
                             "注: --sell-cooldown 默认2已经禁掉了卖出当天的"
                             "一切买入, 这个开关只在 --sell-cooldown 0 下有用")
    parser.add_argument("--sell-cooldown", type=int, default=2,
                        help="卖出后隔几个交易日才允许买入, 默认2(赎回款"
                             "T+2到账, 卖出当天和次日买不进去)。传0=旧口径"
                             "(卖出当天就能买), 只用来跟历史跑批对齐")
    parser.add_argument("--no-save", action="store_true",
                        help="这次不落库。默认每跑一次都追加一条到策略库"
                             "(strategy.strategy_runs), 页面能翻到历史每一跑;"
                             "默认参数那次额外标记为线上标准策略")
    parser.add_argument("--label", default=None,
                        help="给这次跑批起个名字(页面上显示)。不给就按参数"
                             "自动拼一个, 见 fetcher.describe_run")
    parser.add_argument("--min-signal-date", default=None,
                        help="显式锁定最早信号日(如 2020-04-01)。默认按候选池"
                             "净值起点的1%%分位自动算; 场内/场外横向比较时必须"
                             "锁到同一天, 否则两边比的是不同时间段。")
    parser.add_argument("--no-sync", action="store_true",
                        help="跳过启动时的云端数据同步(离线跑时用)")
    args = parser.parse_args()
    if args.window is not None and args.window < 1:
        parser.error("--window 须为正数")

    if not args.no_sync:
        _sync_before_run()

    _ret_col = "ret_1m" if args.lookback == "1m" else "ret_3m"
    skip_rising_start_streaks = args.skip_rising_start_streaks and not args.any_sse_direction
    t0 = time.time()
    trades = run_backtest(window=args.window, pct=args.pct, min_corr=args.min_corr,
                          ret_col=_ret_col, pick=args.pick,
                          min_vol_ratio=args.min_vol_ratio,
                          dd_divisor=args.dd_divisor,
                          min_aum=args.min_aum,
                          max_aum=args.max_aum,
                          require_drop=not args.no_require_drop,
                          regime_basis=args.regime_basis,
                          no_same_day_rebuy=args.no_same_day_rebuy,
                          sell_cooldown=args.sell_cooldown,
                          aum_basis=args.aum_basis,
                          min_signal_date=args.min_signal_date,
                          top_min_vol_ratio=args.top_min_vol_ratio,
                          max_drop=args.max_drop,
                          signal_mode=args.signal_mode,
                          jump_days=args.jump_days, jump_pct=args.jump_pct,
                          require_sse_down=not args.any_sse_direction,
                          require_fund_age=not args.no_fund_age, qvix_series=args.qvix_series,
                          skip_rising_start_streaks=skip_rising_start_streaks)
    elapsed = time.time() - t0

    if not trades:
        print("无交易记录")
        return

    # 落库供 app「策略复盘」区读取(页面不再硬编码这张表, 见
    # fetcher.save_strategy_run 说明)。每跑一次都追加一条, 不覆盖历史;
    # 跑默认参数那次额外标记 is_standard, 主复盘表读最新的标准跑批。
    # 策略库是独立文件(fund_strategy.db), 跟行情主库分开发布。
    _is_standard = (args.window is None and args.pct == fetcher.QVIX_THR_PCT
                    and args.min_corr is None and args.lookback == "3m"
                    and args.pick == "bottom" and args.min_vol_ratio == 1.5
                    and args.dd_divisor == 5.0 and args.min_aum == STANDARD_MIN_AUM
                    and args.max_aum is None
                    and args.aum_basis == "single"
                    # 候选池也得是标准的那个 —— 场内 ETF 版参数可以全默认,
                    # 但它是另一个市场的对照实验, 绝不能顶掉主复盘表。
                    and args.min_signal_date is None and args.qvix_series == "50"
                    and args.top_min_vol_ratio is None
                    and args.signal_mode == "threshold"
                    and args.max_drop == 30.0
                    and args.sell_cooldown == 2
                    and not args.any_sse_direction
                    and skip_rising_start_streaks
                    and not args.no_fund_age
                    and not args.no_require_drop)
    _params = {
        "window": args.window, "pct": args.pct, "ret_col": _ret_col,
        "qvix_series": args.qvix_series,
        "threshold_years": fetcher.QVIX_THR_YEARS if args.window is None else None,
        "lookback_basis": "calendar_months",
        "lookback_months": int(args.lookback[:-1]),
        "min_fund_age_months": 0 if args.no_fund_age else MIN_FUND_AGE_MONTHS,
        "require_sse_down": not args.any_sse_direction,
        "skip_rising_start_streaks": skip_rising_start_streaks,
        "pick": args.pick, "min_vol_ratio": args.min_vol_ratio,
        "dd_divisor": args.dd_divisor, "min_aum": args.min_aum,
        "max_aum": args.max_aum,
        "require_drop": not args.no_require_drop,
        # 择向依据("day"=当天单日涨跌 / "window"=比回看窗口前、截至前一日),
        # 只对 pick="regime" 有意义。页面按它描述规则, 不同跑批各说各的。
        "regime_basis": args.regime_basis if args.pick == "regime" else None,
        "no_same_day_rebuy": args.no_same_day_rebuy,
        # 卖出→下次买入的冻结交易日数。2026-09-04 之前的跑批没有这个键,
        # 等同于 0(卖出当天就能买回), 跟之后的跑批比较时必须先看这一项。
        "sell_cooldown": args.sell_cooldown,
        # 规模口径。2026-11-17 起默认回到 "single"；历史跑批按记录的
        # "single" 或 "merged" 复现。同一个 min_aum 数值
        # 在两种口径下松紧完全不同, 历史跑批之间比较时必须先看这一项。
        "aum_basis": args.aum_basis,
        "min_signal_date": args.min_signal_date,
        # 涨幅分支专用的波动率门槛; "same"=与 min_vol_ratio 同值(原行为)
        "top_min_vol_ratio": args.top_min_vol_ratio,
        # 信号来源; jump 时才看 jump_days/jump_pct
        "max_drop": args.max_drop,
        "signal_mode": args.signal_mode,
        "jump_days": args.jump_days if args.signal_mode == "jump" else None,
        "jump_pct": args.jump_pct if args.signal_mode == "jump" else None,
    }
    if _is_standard:
        _params["pool_min_aum"] = None
    if args.no_save:
        print("--no-save: 这次不落库")
    else:
        conn = fetcher._conn()
        _params["data_asof"] = conn.execute("SELECT MAX(last_date) FROM fund_nav_meta").fetchone()[0]
        conn.close()
        _rid = fetcher.save_strategy_run(trades, _params, label=args.label,
                                         is_standard=_is_standard)
        _lbl = args.label or fetcher.describe_run(_params)
        print(f"已存为策略跑批 #{_rid}「{_lbl}」"
              + ("(默认参数, 标记为线上标准策略, 主复盘表读它)"
                 if _is_standard else "(对照实验, 页面历史列表里可翻到)"))
        # 「可买池分位」那一列是 pct_rank.py 另外算好写回 trades 的, 回测
        # 本身不产出。换了标准策略只重跑这个脚本, 复盘表上那一列会整列变空
        # (2026-09-04 加 sell_cooldown 那次就是这样), 所以标准跑批落库后
        # 直接把下一条命令打出来, 别指望人记得。
        if _is_standard:
            print(f"⚠️  接着跑 `python3 pct_rank.py {_rid}` 补「可买池分位」"
                  f"(约15分钟), 否则复盘表上那一列是空的; 两步都做完再 "
                  f"`python3 push_dbs.py strategy`。")

    df = pd.DataFrame(trades)
    window_name = (f"{fetcher.QVIX_THR_YEARS}个自然年" if args.window is None
                   else f"{args.window}个交易日")
    print(f"\n{'='*110}")
    print(f"回测结果(窗口={window_name} 分位={args.pct}): {len(df)} 笔交易, 耗时 {elapsed:.0f}s")
    print(f"{'='*110}\n")

    # 未平仓那笔的标记在「卖出日」上("YYYY-MM-DD(持仓中)"), 不在「卖出原因」
    # 里(那里写的是"未触发")——原来按卖出原因过滤等于没过滤, 会把浮盈浮亏
    # 当成已实现收益算进胜率和累计收益。当前区间恰好没有未平仓的笔, 所以
    # 一直没暴露。
    completed = df[~df["卖出日"].astype(str).str.contains("持仓中")]
    if not completed.empty:
        rets = completed["费后收益"]
        days = completed["持有天数"]
        wins = rets[rets > 0]
        total_ret = ((1 + rets / 100).prod() - 1) * 100
        total_fee = completed["手续费%"].sum()
        print(f"已完成: {len(completed)} 笔")
        print(f"  胜率: {len(wins)}/{len(completed)} = {len(wins)/len(completed)*100:.1f}%")
        print(f"  累计收益(费后复利): {total_ret:+.2f}%")
        print(f"  累计手续费: {total_fee:.1f}%")
        print(f"  平均持有: {days.mean():.0f} 天")
        print(f"  平均收益(费后): {rets.mean():+.2f}%")
        print(f"  最佳: {rets.max():+.2f}%")
        print(f"  最差: {rets.min():+.2f}%")

    # 输出表格
    display_cols = ["买入日", "冠军(C类全市场,按前一交易日榜单)", "类型",
                    "波动率比值(近3月)", "恐慌阈值", "回撤控制线(%)", "大盘回撤线(%)",
                    "冠军近3月涨幅(前日口径)", "上证当日涨跌", "选向", "卖出日", "持有收益",
                    "手续费%", "期间最高", "期间最大回撤", "同期上证", "卖出原因"]
    print(f"\n{df[display_cols].to_string(index=False)}")


if __name__ == "__main__":
    main()
