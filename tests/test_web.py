"""Migration checks: unchanged financial math, immutable data, real HTTP jobs."""
import contextlib
import asyncio
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

TMP = tempfile.TemporaryDirectory(prefix="fund-web-test-")
ROOT = Path(TMP.name)
os.environ["FUND_WEB_ROOT"] = str(ROOT)
os.environ["FUND_WEB_CACHE"] = str(ROOT / "cache")
os.environ["FUND_ANALYZER_DATA"] = str(ROOT / "snapshots" / "fixture")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import numpy as np
import pandas as pd
import fetcher
from web_common import FILES, write_json, today

# Other test modules may have imported fetcher before this module set its env.
# Explicit paths keep the fixture isolated regardless of discovery order.
Path(os.environ["FUND_ANALYZER_DATA"]).mkdir(parents=True, exist_ok=True)
fetcher._DATA_DIR = os.environ["FUND_ANALYZER_DATA"]
fetcher.DB_PATH = {name: str(Path(fetcher._DATA_DIR) / filename)
                   for name, filename, _ in fetcher.DB_LAYOUT}
fetcher._schema_ready = False


def fixture():
    fetcher.init_db()
    dates = pd.bdate_range(end=pd.Timestamp(today()) - pd.Timedelta(days=1), periods=650)
    funds = []
    c = fetcher._conn()
    for i, code in enumerate(("000002", "000003", "000004", "000005")):
        days = dates if code != "000005" else dates[-30:]
        returns = 0.004 * np.sin(np.arange(len(days)) / 5) - (0.001 if i % 2 == 0 else -0.001)
        nav = np.cumprod(1 + returns)
        rows = [(code, d.strftime("%Y-%m-%d"), float(n), float(r * 100), float(n))
                for d, n, r in zip(days, nav, returns)]
        c.executemany("INSERT INTO fund_nav_daily VALUES (?,?,?,?,?)", rows)
        c.execute("INSERT INTO fund_nav_meta VALUES (?,?,?)", (code, time.time(), days[-1].strftime("%Y-%m-%d")))
        c.execute("INSERT INTO fund_inception VALUES (?,?,?,?)",
                  (code, days[0].strftime("%Y-%m-%d"), "fixture", time.time()))
        funds.append(dict(code=code, name=f"测试{i}混合C", type="债券型" if i == 2 else "混合型",
                          nav=float(nav[-1]), nav_date=dates[-1].strftime("%Y-%m-%d"),
                          ret_1m=2, ret_3m=3, ret_6m=4, ret_1y=5))
        c.execute("INSERT INTO fund_scale_hist VALUES (?,?,?,?,?)", (code, "2025-12-31", 5, "2026-01-22", time.time()))
    c.execute("INSERT INTO fund_list VALUES (1,?,?)", (json.dumps(funds), time.time()))
    sse = pd.DataFrame(dict(date=dates.strftime("%Y-%m-%d"),
                            close=3000 * np.cumprod(1 + .002 * np.sin(np.arange(len(dates)) / 5)),
                            pct=.2 * np.sin(np.arange(len(dates)) / 5)))
    c.execute("INSERT INTO index_daily_cache VALUES ('sse',?,?)", (sse.to_json(orient="split"), time.time()))
    c.executemany("INSERT INTO qvix_self_history(date,qvix,note) VALUES (?,?,?)",
                  [(d.strftime("%Y-%m-%d"), 20.0 + float(np.sin(i)), "ok") for i, d in enumerate(dates)])
    c.commit()
    c.close()
    fetcher.recompute_all()
    path = ROOT / "snapshots" / "fixture"
    write_json(path / "manifest.json", dict(version="fixture", summary=dict(
        nav_date=dates[-1].strftime("%Y-%m-%d"), sse_date=dates[-1].strftime("%Y-%m-%d"),
        qvix_date=dates[-1].strftime("%Y-%m-%d"), nav_funds=4, funds=4, synced_at=time.time())))
    (ROOT / "current").symlink_to("snapshots/fixture")
    return path


PATH = fixture()


class CalculationTests(unittest.TestCase):
    def test_pick_continues_after_more_than_40_rejections(self):
        path = ROOT / "snapshots" / "long-pick-path"
        path.mkdir()
        for filename in FILES.values():
            shutil.copyfile(PATH / filename, path / filename)
        with contextlib.closing(sqlite3.connect(":memory:")) as c:
            for name, filename in FILES.items():
                c.execute(f"ATTACH DATABASE ? AS {name}", (str(path / filename),))
            dates = [r[0] for r in c.execute(
                "SELECT date FROM fund_nav_daily WHERE code='000002' ORDER BY date")]
            returns = -.004 + .0001 * np.sin(np.arange(len(dates)) / 5)
            nav = np.cumprod(1 + returns)
            funds = json.loads(c.execute("SELECT data FROM fund_list").fetchone()[0])
            rejected = {f"{100000 + i:06d}" for i in range(41)}
            # All 41 precede the genuine candidate by loss depth, but fail volatility.
            for code in sorted(rejected):
                funds.append(dict(code=code, name=f"低波动混合{code}C", type="混合型"))
                c.executemany("INSERT INTO fund_nav_daily VALUES (?,?,?,?,?)", [
                    (code, d, float(n), float(r * 100), float(n))
                    for d, n, r in zip(dates, nav, returns)])
                c.execute("INSERT INTO fund_nav_meta VALUES (?,?,?)",
                          (code, time.time(), dates[-1]))
                c.execute("INSERT INTO fund_inception VALUES (?,?,?,?)",
                          (code, dates[0], "fixture", time.time()))
                c.execute("INSERT INTO fund_scale_hist VALUES (?,?,?,?,?)",
                          (code, "2025-12-31", 5., "2026-01-22", time.time()))
            c.execute("UPDATE fund_list SET data=?", (json.dumps(funds),))
            c.commit()
        request, output = ROOT / "long-pick-request.json", ROOT / "long-pick-result.json"
        write_json(request, dict(snapshot=str(path), operation="pick",
                                 args={"asof": today().isoformat()}))
        subprocess.run([sys.executable, "web_tasks.py", str(request), str(output)],
                       check=True, capture_output=True, timeout=15,
                       cwd=Path(__file__).resolve().parents[1])
        result = json.loads(output.read_text())
        self.assertEqual(result["chosen"], "000002")
        self.assertEqual(len(result["rows"]), 42)
        self.assertEqual({r["code"] for r in result["rows"][:-1]}, rejected)
        self.assertTrue(all(r["why"].startswith("波动") for r in result["rows"][:-1]))
        self.assertEqual(result["rows"][-1]["role"], "★ 选中")
        self.assertEqual([(p["code"], p["weight_pct"]) for p in result["selections"]], [("000002", 50)])

    def test_pick_selects_two_in_order_and_probe_reports_their_slots(self):
        path = ROOT / "snapshots" / "paired-pick"
        path.mkdir()
        for filename in FILES.values():
            shutil.copyfile(PATH / filename, path / filename)
        with contextlib.closing(sqlite3.connect(":memory:")) as c:
            for name, filename in FILES.items():
                c.execute(f"ATTACH DATABASE ? AS {name}", (str(path / filename),))
            dates = [r[0] for r in c.execute(
                "SELECT date FROM fund_nav_daily WHERE code='000002' ORDER BY date")]
            funds = json.loads(c.execute("SELECT data FROM fund_list").fetchone()[0])
            for code, drift in (("000006", -.002), ("000007", -.0006)):
                returns = .006 * np.sin(np.arange(len(dates)) / 5) + drift
                nav = np.cumprod(1 + returns)
                funds.append(dict(code=code, name=f"测试{code}混合C", type="混合型"))
                c.executemany("INSERT INTO fund_nav_daily VALUES (?,?,?,?,?)", [
                    (code, d, float(n), float(r * 100), float(n))
                    for d, n, r in zip(dates, nav, returns)])
                c.execute("INSERT INTO fund_nav_meta VALUES (?,?,?)",
                          (code, time.time(), dates[-1]))
                c.execute("INSERT INTO fund_inception VALUES (?,?,?,?)",
                          (code, dates[0], "fixture", time.time()))
                c.execute("INSERT INTO fund_scale_hist VALUES (?,?,?,?,?)",
                          (code, "2025-12-31", 5., "2026-01-22", time.time()))
            c.execute("UPDATE fund_list SET data=?", (json.dumps(funds),))
            c.commit()

        asof = today().isoformat()
        codes = ["000006", "000002", "000007"]
        request, output = ROOT / "paired-request.json", ROOT / "paired-result.json"
        for operation, args in (("pick", {"asof": asof}), ("probe", {"asof": asof, "codes": codes})):
            write_json(request, dict(snapshot=str(path), operation=operation, args=args))
            subprocess.run([sys.executable, "web_tasks.py", str(request), str(output)],
                           check=True, capture_output=True, timeout=15,
                           cwd=Path(__file__).resolve().parents[1])
            result = json.loads(output.read_text())
            self.assertEqual([row.get("selection_rank") for row in result["rows"][:2]], [1, 2])
            if operation == "pick":
                self.assertEqual([row["code"] for row in result["rows"]], codes[:2])
                self.assertEqual([p["code"] for p in result["selections"]], codes[:2])
                self.assertEqual([p["weight_pct"] for p in result["selections"]], [50, 50])
                self.assertNotEqual(*[p["fund_line"] for p in result["selections"]])
            else:
                self.assertEqual([row["code"] for row in result["rows"]], codes)
                self.assertIn("排在入选基金之后", result["rows"][2]["role"])

    def test_pick_probe_and_filter_use_c_share_aum_and_ignore_large_a_sibling(self):
        for aum in (None, .99, 1.0):
            with self.subTest(c_aum=aum):
                path = ROOT / "snapshots" / f"own-c-aum-{aum}"
                path.mkdir()
                for filename in FILES.values():
                    shutil.copyfile(PATH / filename, path / filename)
                with contextlib.closing(sqlite3.connect(path / FILES["rank"])) as c:
                    funds = json.loads(c.execute("SELECT data FROM fund_list").fetchone()[0])
                    sibling = {**funds[0], "code": "990001", "name": "测试0混合A"}
                    funds.append(sibling)
                    c.execute("UPDATE fund_list SET data=?", (json.dumps(funds),))
                    c.commit()
                with contextlib.closing(sqlite3.connect(path / FILES["scale"])) as c:
                    if aum is None:
                        c.execute("DELETE FROM fund_scale_hist WHERE code='000002'")
                    else:
                        c.execute("UPDATE fund_scale_hist SET aum=? WHERE code='000002'", (aum,))
                    c.execute("INSERT INTO fund_scale_hist VALUES (?,?,?,?,?)",
                              ("990001", "2025-12-31", 20., "2026-01-22", time.time()))
                    c.commit()
                day = today().isoformat()
                cases = [("pick", dict(asof=day)),
                         ("probe", dict(asof=day, codes=["000002"])),
                         ("filter", dict(asof=day, period="3m", types=[],
                                         min_ret=None, max_dd=None, min_aum=1.0))]
                for operation, args in cases:
                    request = ROOT / f"own-c-aum-{aum}-{operation}.json"
                    output = ROOT / f"own-c-aum-{aum}-{operation}-result.json"
                    write_json(request, dict(snapshot=str(path), operation=operation, args=args))
                    subprocess.run([sys.executable, "web_tasks.py", str(request), str(output)],
                                   check=True, capture_output=True, timeout=15,
                                   cwd=Path(__file__).resolve().parents[1])
                    result = json.loads(output.read_text())
                    if operation == "pick":
                        self.assertEqual(result["std"]["aum_basis"], "single")
                        self.assertEqual(result["chosen"], "000002" if aum == 1.0 else None)
                        row = next(r for r in result["rows"] if r["code"] == "000002")
                        self.assertEqual(row["aum"], aum)
                    elif operation == "probe":
                        self.assertEqual(result["rows"][0]["aum"], aum)
                    else:
                        codes = {r["code"] for r in result["rows"]}
                        self.assertNotIn("990001", codes)
                        self.assertEqual("000002" in codes, aum == 1.0)

    def test_upstream_holdings_cache_survives_code_and_data_generations(self):
        from web_cache import lookup_cache
        cached = lookup_cache(PATH)
        row = {"quarter": f"{today().year}Q1", "kind": "股票", "代码": "600001", "名称": "测试持仓",
               "占净值比例": 5., "持股数": 1., "持仓市值": 2.}
        with contextlib.closing(sqlite3.connect(cached)) as c:
            c.execute("INSERT OR REPLACE INTO fund_holdings VALUES (?,?,?,?)",
                      ("000002", str(today().year), json.dumps([row]), time.time()))
            c.commit()
        for version in ("first-code", "second-code"):
            request = ROOT / f"holding-{version}.json"
            output = ROOT / f"holding-{version}-result.json"
            write_json(request, dict(snapshot=str(PATH), code_version=version, operation="holdings",
                                     args=dict(code="000002", start_year=today().year)))
            subprocess.run([sys.executable, "web_tasks.py", str(request), str(output)],
                           check=True, capture_output=True, timeout=15,
                           cwd=Path(__file__).resolve().parents[1])
            self.assertEqual(json.loads(output.read_text())["rows"][0]["名称"], "测试持仓")
        self.assertEqual(lookup_cache(ROOT / "snapshots" / "new-generation"), cached)
    def test_low_memory_matches_original_returns_and_boundaries(self):
        for asof in (today().isoformat(), "2026-06-15", "2025-01-01"):
            for cols in ({"ret_3m"}, {"ret_1m", "ret_1y"}):
                vector = fetcher.compute_metrics_asof(asof, cols=cols)
                sequential = fetcher.compute_metrics_asof(asof, cols=cols, low_memory=True)
                self.assertEqual(set(vector), set(sequential))
                for code in vector:
                    for col in cols:
                        a, b = vector[code].get(col), sequential[code].get(col)
                        if a is None or b is None:
                            self.assertIs(a, b)
                        else:
                            self.assertAlmostEqual(a, b, places=9)

    def test_worker_never_writes_authoritative_snapshots(self):
        before = {name: hashlib.sha256((PATH / filename).read_bytes()).hexdigest()
                  for name, filename in FILES.items()}
        request = ROOT / "detail-request.json"
        output = ROOT / "detail-result.json"
        write_json(request, dict(snapshot=str(PATH), operation="detail", args={"code": "000002"}))
        subprocess.run([sys.executable, "web_tasks.py", str(request), str(output)],
                       check=True, capture_output=True, timeout=15,
                       cwd=Path(__file__).resolve().parents[1])
        result = json.loads(output.read_text())
        self.assertEqual(result["info"]["code"], "000002")
        self.assertEqual(len(result["nav"]), 650)
        for name, filename in FILES.items():
            self.assertEqual(before[name], hashlib.sha256((PATH / filename).read_bytes()).hexdigest())

    def test_precomputed_date_index_preserves_freshness_and_first_dates(self):
        import web_sync
        import today_pick
        web_sync.build_meta(PATH)
        with contextlib.closing(sqlite3.connect(PATH / "web_meta.db")) as meta:
            indexed = meta.execute("SELECT code,first_date FROM nav_dates ORDER BY code").fetchall()
            last = meta.execute("SELECT MAX(last_date) FROM nav_dates").fetchone()[0]
        original = fetcher.nav_first_dates().sort_values("code")
        self.assertEqual(indexed, [(r.code, r.first_nav_date.strftime("%Y-%m-%d")) for r in original.itertuples()])
        with contextlib.closing(fetcher._conn()) as c:
            before = today_pick.data_freshness(c, today().isoformat())
            after = today_pick.data_freshness(c, today().isoformat(), nav_max=last)
        self.assertEqual(before, after)

    def test_stale_nav_is_rejected_instead_of_calculated(self):
        stale = ROOT / "snapshots" / "stale"
        stale.mkdir()
        for filename in FILES.values():
            shutil.copyfile(PATH / filename, stale / filename)
        c = sqlite3.connect(stale / FILES["nav"])
        date = c.execute("SELECT DISTINCT date FROM fund_nav_daily ORDER BY date DESC LIMIT 1 OFFSET 2").fetchone()[0]
        c.execute("DELETE FROM fund_nav_daily WHERE date>?", (date,))
        c.commit()
        c.close()
        request = ROOT / "stale-request.json"
        output = ROOT / "stale-result.json"
        write_json(request, dict(snapshot=str(stale), operation="pick", args={"asof": today().isoformat()}))
        process = subprocess.run([sys.executable, "web_tasks.py", str(request), str(output)],
                                 capture_output=True, text=True, timeout=15,
                                 cwd=Path(__file__).resolve().parents[1])
        self.assertNotEqual(process.returncode, 0)
        self.assertIn("数据尚未同步", process.stderr)
        self.assertFalse(output.exists())

    def test_pick_reports_small_missing_nav_and_stops_for_large_gaps(self):
        from web_cache import prepared_result
        import web_sync

        asof = today().isoformat()
        cases = [(kind, offset) for kind in ("negative", "positive")
                 for offset in (0, 20)] + [("too-many-days", 0), ("no-return", 0), ("no-history", 0)]
        for kind, offset in cases:
            with self.subTest(kind=kind, offset=offset):
                label = f"{kind}-{offset}"
                code = "000003"
                path = ROOT / "snapshots" / f"partial-nav-{label}"
                path.mkdir()
                for filename in FILES.values():
                    shutil.copyfile(PATH / filename, path / filename)
                with contextlib.closing(sqlite3.connect(path / FILES["nav"])) as c:
                    if kind == "negative":
                        # Give a fund beyond the first candidate a negative return.
                        c.execute("INSERT OR REPLACE INTO fund_nav_daily "
                                  "SELECT '000003',date,nav,daily_ret_pct+0.04,acc_nav "
                                  "FROM fund_nav_daily WHERE code='000002'")
                    gap = c.execute("SELECT date FROM fund_nav_daily WHERE code=? "
                                    "ORDER BY date DESC LIMIT 1 OFFSET ?", (code, offset)).fetchone()[0]
                    if kind == "no-history":
                        c.execute("DELETE FROM fund_nav_daily WHERE code=?", (code,))
                    elif kind == "no-return":
                        # Old enough for the window, but too sparse to calculate.
                        c.execute("DELETE FROM fund_nav_daily WHERE code=? AND date NOT IN "
                                  "(SELECT date FROM fund_nav_daily WHERE code=? ORDER BY date LIMIT 19)",
                                  (code, code))
                    elif kind == "too-many-days":
                        # Exceed MAX_TOLERATED_GAP_DAYS (5) with 6 missing days.
                        gaps = [r[0] for r in c.execute(
                            "SELECT date FROM fund_nav_daily WHERE code=? "
                            "ORDER BY date DESC LIMIT 6 OFFSET 5", (code,))]
                        gap = min(gaps)
                        c.executemany("DELETE FROM fund_nav_daily WHERE code=? AND date=?",
                                      [(code, d) for d in gaps])
                    else:
                        c.execute("DELETE FROM fund_nav_daily WHERE code=? AND date=?", (code, gap))
                    c.commit()
                if kind == "no-history":
                    with contextlib.closing(sqlite3.connect(path / FILES["rank"])) as c:
                        c.execute("DELETE FROM fund_nav_meta WHERE code=?", (code,))
                        c.commit()
                web_sync.build_meta(path)

                operation = "prepare" if offset == 0 else "pick"
                request = ROOT / f"partial-nav-{label}-request.json"
                output = ROOT / f"partial-nav-{label}-result.json"
                version = "partial-nav-test"
                write_json(request, dict(snapshot=str(path), code_version=version,
                                         operation=operation, args={"asof": asof}))
                process = subprocess.run([sys.executable, "web_tasks.py", str(request), str(output)],
                                         capture_output=True, text=True, timeout=15,
                                         cwd=Path(__file__).resolve().parents[1])
                if kind in ("negative", "positive"):
                    self.assertEqual(process.returncode, 0, process.stderr)
                    if operation == "prepare":
                        result = prepared_result(path, version, "pick", {"asof": asof})
                        probe_res = prepared_result(path, version, "probe",
                                                    {"asof": asof, "codes": [code]})
                    else:
                        result = json.loads(output.read_text())
                        probe_req = ROOT / f"partial-nav-{label}-probe.json"
                        probe_out = ROOT / f"partial-nav-{label}-probe-out.json"
                        write_json(probe_req, dict(snapshot=str(path), code_version=version,
                                                   operation="probe",
                                                   args={"asof": asof, "codes": [code]}))
                        subprocess.run([sys.executable, "web_tasks.py", str(probe_req), str(probe_out)],
                                       check=True, capture_output=True, text=True, timeout=15,
                                       cwd=Path(__file__).resolve().parents[1])
                        probe_res = json.loads(probe_out.read_text())
                    self.assertEqual(result["chosen"], "000002")
                    self.assertNotIn(code, {r["code"] for r in result["rows"]})
                    self.assertEqual(result["incomplete_nav"], [
                        {"code": code, "name": "测试1混合C", "missing_dates": [gap]}])
                    self.assertIn(f"近3个月净值缺少 {gap}", probe_res["rows"][0]["why"])
                    self.assertIsNone(probe_res["rows"][0]["rank"])
                else:
                    self.assertNotEqual(process.returncode, 0)
                    error = process.stderr.strip().splitlines()[-1]
                    self.assertIn("基金近3个月净值不完整", error)
                    if kind == "too-many-days":
                        self.assertIn(f"缺少 {gap}", error)
                    self.assertFalse(output.exists())
                    self.assertIsNone(prepared_result(path, version, "pick", {"asof": asof}))
                    self.assertIsNone(prepared_result(path, version, "probe",
                                                      {"asof": asof, "codes": [code]}))

    def test_pick_stops_when_too_many_funds_have_missing_nav(self):
        path = ROOT / "snapshots" / "many-incomplete-funds"
        path.mkdir()
        for filename in FILES.values():
            shutil.copyfile(PATH / filename, path / filename)
        with contextlib.closing(sqlite3.connect(":memory:")) as c:
            for name, filename in FILES.items():
                c.execute(f"ATTACH DATABASE ? AS {name}", (str(path / filename),))
            rows = c.execute(
                "SELECT date, nav, daily_ret_pct, acc_nav FROM fund_nav_daily "
                "WHERE code='000003' ORDER BY date").fetchall()
            gap = rows[-10][0]
            funds = json.loads(c.execute("SELECT data FROM fund_list").fetchone()[0])
            for i in range(6):
                code = f"{200000 + i:06d}"
                funds.append(dict(code=code, name=f"缺数测试{i}C", type="混合型",
                                  nav=rows[-1][1], nav_date=rows[-1][0],
                                  ret_1m=1, ret_3m=1, ret_6m=1, ret_1y=1))
                c.executemany(
                    "INSERT INTO fund_nav_daily VALUES (?,?,?,?,?)",
                    [(code, d, n, r, a) for d, n, r, a in rows if d != gap])
                c.execute("INSERT INTO fund_nav_meta VALUES (?,?,?)", (code, time.time(), rows[-1][0]))
                c.execute("INSERT INTO fund_inception VALUES (?,?,?,?)",
                          (code, rows[0][0], "fixture", time.time()))
            c.execute("UPDATE fund_list SET data=? WHERE id=1", (json.dumps(funds),))
            c.commit()
        request, output = ROOT / "many-gap-req.json", ROOT / "many-gap-out.json"
        write_json(request, dict(snapshot=str(path), operation="pick",
                                 args={"asof": today().isoformat()}))
        process = subprocess.run([sys.executable, "web_tasks.py", str(request), str(output)],
                                 capture_output=True, text=True, timeout=15,
                                 cwd=Path(__file__).resolve().parents[1])
        self.assertNotEqual(process.returncode, 0)
        self.assertIn("共 6 只", process.stderr)
        self.assertFalse(output.exists())

    def test_short_history_does_not_block_or_enter_pick_ranking(self):
        path = ROOT / "snapshots" / "short-nav"
        path.mkdir()
        for filename in FILES.values():
            shutil.copyfile(PATH / filename, path / filename)
        with contextlib.closing(sqlite3.connect(path / FILES["nav"])) as c:
            end = pd.Timestamp(c.execute("SELECT MAX(date) FROM fund_nav_daily").fetchone()[0])
            start = (end - pd.Timedelta(days=85)).strftime("%Y-%m-%d")
            c.execute("DELETE FROM fund_nav_daily WHERE code='000003' AND date<?", (start,))
            c.execute("UPDATE fund_nav_daily SET daily_ret_pct=-0.2 WHERE code='000003'")
            c.commit()
        with contextlib.closing(sqlite3.connect(path / FILES["rank"])) as c:
            c.execute("UPDATE fund_inception SET inception_date=? WHERE code='000003'", (start,))
            c.commit()
        args = {"asof": today().isoformat()}
        request, output = ROOT / "short-nav-request.json", ROOT / "short-nav-result.json"
        write_json(request, dict(snapshot=str(path), operation="probe", args={**args, "codes": ["000003"]}))
        subprocess.run([sys.executable, "web_tasks.py", str(request), str(output)],
                       check=True, capture_output=True, timeout=15,
                       cwd=Path(__file__).resolve().parents[1])
        row = json.loads(output.read_text())["rows"][0]
        self.assertIsNone(row["rank"])
        self.assertIsNone(row["ret3m"])
        # The 30-point young fixture is skipped even when it has a missing day.
        with contextlib.closing(sqlite3.connect(path / FILES["nav"])) as c:
            c.execute("DELETE FROM fund_nav_daily WHERE code='000005' AND date=?", (end.strftime("%Y-%m-%d"),))
            c.commit()
        write_json(request, dict(snapshot=str(path), operation="pick", args=args))
        subprocess.run([sys.executable, "web_tasks.py", str(request), str(output)],
                       check=True, capture_output=True, timeout=15,
                       cwd=Path(__file__).resolve().parents[1])
        result = json.loads(output.read_text())
        self.assertEqual(result["chosen"], "000002")
        self.assertNotIn("000003", {r["code"] for r in result["rows"]})

    def test_age_filter_uses_inception_before_checking_nav_and_keeps_errors_for_mature_funds(self):
        from fund_rules import fund_maturity_date
        asof = today().isoformat()
        with contextlib.closing(sqlite3.connect(PATH / FILES["nav"])) as c:
            last_nav_s = c.execute(
                "SELECT MAX(date) FROM fund_nav_daily WHERE code='000002' AND date<?",
                (asof,)).fetchone()[0]
        last_nav = pd.Timestamp(last_nav_s)
        mature_inception = last_nav - pd.DateOffset(months=6)
        young_inception = mature_inception + pd.Timedelta(days=1)
        while fund_maturity_date(young_inception.strftime("%Y-%m-%d")) <= last_nav_s:
            young_inception += pd.Timedelta(days=1)
        for kind in ("young", "mature-small", "mature-large", "unknown"):
            with self.subTest(kind=kind):
                path = ROOT / "snapshots" / ("age-" + kind)
                path.mkdir()
                for filename in FILES.values():
                    shutil.copyfile(PATH / filename, path / filename)
                with contextlib.closing(sqlite3.connect(path / FILES["rank"])) as c:
                    if kind == "unknown":
                        c.execute("DELETE FROM fund_inception WHERE code='000003'")
                    else:
                        inception = young_inception if kind == "young" else mature_inception
                        c.execute("UPDATE fund_inception SET inception_date=? WHERE code='000003'",
                                  (inception.strftime("%Y-%m-%d"),))
                    c.commit()
                with contextlib.closing(sqlite3.connect(path / FILES["nav"])) as c:
                    n_del = 6 if kind == "mature-large" else 1
                    gaps = [r[0] for r in c.execute(
                        "SELECT date FROM fund_nav_daily WHERE code='000003' "
                        "ORDER BY date DESC LIMIT ? OFFSET 20", (n_del,))]
                    gap = min(gaps)
                    c.executemany("DELETE FROM fund_nav_daily WHERE code='000003' AND date=?",
                                  [(d,) for d in gaps])
                    c.commit()
                request, output = ROOT / f"age-{kind}.json", ROOT / f"age-{kind}-out.json"
                write_json(request, dict(snapshot=str(path), operation="pick", args={"asof": asof}))
                process = subprocess.run([sys.executable, "web_tasks.py", str(request), str(output)],
                                         capture_output=True, text=True, timeout=15,
                                         cwd=Path(__file__).resolve().parents[1])
                if kind in ("young", "mature-small"):
                    self.assertEqual(process.returncode, 0, process.stderr)
                    result = json.loads(output.read_text())
                    self.assertEqual(result["chosen"], "000002")
                    self.assertEqual(result["min_age_months"], 6)
                    self.assertNotIn("000003", {r["code"] for r in result["rows"]})
                    if kind == "young":
                        self.assertEqual(result["incomplete_nav"], [])
                    else:
                        self.assertEqual(result["incomplete_nav"], [
                            {"code": "000003", "name": "测试1混合C", "missing_dates": [gap]}])
                else:
                    self.assertNotEqual(process.returncode, 0)
                    self.assertFalse(output.exists())
                    self.assertIn("成立日期尚未同步" if kind == "unknown" else f"缺少 {gap}",
                                  process.stderr)

    def test_maturity_boundary_aligns_with_last_nav_date_not_decision_date(self):
        path = ROOT / "snapshots" / "age-t1-boundary"
        path.mkdir()
        for filename in FILES.values():
            shutil.copyfile(PATH / filename, path / filename)
        with contextlib.closing(sqlite3.connect(path / FILES["nav"])) as c:
            dates = [r[0] for r in c.execute(
                "SELECT date FROM fund_nav_daily WHERE code='000002' ORDER BY date")]
        # Pick a decision day with day <= 27 so maturity_date == asof > need_date cleanly.
        idx = next(i for i in range(len(dates) - 1, 10, -1) if int(dates[i][8:10]) <= 27)
        asof = dates[idx]
        need_date = pd.Timestamp(dates[idx - 1])
        inception = (pd.Timestamp(asof) - pd.DateOffset(months=6)).strftime("%Y-%m-%d")
        anchor = (need_date - pd.DateOffset(months=3)).strftime("%Y-%m-%d")
        with contextlib.closing(sqlite3.connect(path / FILES["rank"])) as c:
            c.execute("UPDATE fund_inception SET inception_date=? WHERE code='000003'", (inception,))
            c.commit()
        with contextlib.closing(sqlite3.connect(path / FILES["nav"])) as c:
            # Missing anchor day (like a fund still in its 3-month closed period on T-1-3m)
            # must not block pick when the fund is not yet 6 months old as of T-1.
            c.execute("DELETE FROM fund_nav_daily WHERE code='000003' AND date<=?", (anchor,))
            c.commit()
        request, output = ROOT / "age-t1-pick.json", ROOT / "age-t1-pick-out.json"
        write_json(request, dict(snapshot=str(path), operation="pick", args={"asof": asof}))
        subprocess.run([sys.executable, "web_tasks.py", str(request), str(output)],
                       check=True, capture_output=True, text=True, timeout=15,
                       cwd=Path(__file__).resolve().parents[1])
        result = json.loads(output.read_text())
        self.assertNotIn("000003", {r["code"] for r in result["rows"]})
        write_json(request, dict(snapshot=str(path), operation="probe",
                                 args={"asof": asof, "codes": ["000003"]}))
        subprocess.run([sys.executable, "web_tasks.py", str(request), str(output)],
                       check=True, capture_output=True, text=True, timeout=15,
                       cwd=Path(__file__).resolve().parents[1])
        row = json.loads(output.read_text())["rows"][0]
        self.assertEqual(row["why"], "成立未满6个月，暂不参与选基")

    def test_pick_only_checks_eligible_c_class_funds(self):
        for name, fund_type in (("测试混合A", "混合型"), ("测试债券C", "债券型"),
                                ("测试海外C", "QDII-普通股票"),
                                ("嘉实领航资产配置混合C", "FOF-稳健型"),
                                ("测试混合(FOF-LOF)C", "未知"),
                                ("红土创新科技创新3个月定开混合C", "混合型-偏股"),
                                ("测试定期开放混合C", "混合型"),
                                ("测试一年持有混合C", "混合型")):
            with self.subTest(name=name):
                path = ROOT / "snapshots" / name
                path.mkdir()
                for filename in FILES.values():
                    shutil.copyfile(PATH / filename, path / filename)
                with contextlib.closing(sqlite3.connect(path / FILES["rank"])) as c:
                    funds = json.loads(c.execute("SELECT data FROM fund_list").fetchone()[0])
                    for fund in funds:
                        if fund["code"] == "000003":
                            fund.update(name=name, type=fund_type)
                    c.execute("UPDATE fund_list SET data=?", (json.dumps(funds),))
                    c.execute("DELETE FROM fund_nav_meta WHERE code='000003'")
                    c.commit()
                with contextlib.closing(sqlite3.connect(path / FILES["nav"])) as c:
                    c.execute("DELETE FROM fund_nav_daily WHERE code='000003'")
                    c.commit()
                request, output = ROOT / "scope-request.json", ROOT / "scope-result.json"
                write_json(request, dict(snapshot=str(path), operation="pick",
                                         args={"asof": today().isoformat()}))
                subprocess.run([sys.executable, "web_tasks.py", str(request), str(output)],
                               check=True, capture_output=True, timeout=15,
                               cwd=Path(__file__).resolve().parents[1])
                self.assertEqual(json.loads(output.read_text())["chosen"], "000002")

    def test_fof_cannot_be_picked_or_filtered_and_probe_explains_exclusion(self):
        self._assert_fund_excluded("嘉实领航资产配置混合C", "FOF-稳健型", "规则排除: FOF基金")

    def test_periodic_fund_cannot_be_picked_or_filtered_and_probe_explains_exclusion(self):
        self._assert_fund_excluded("红土创新科技创新3个月定开混合C", "混合型-偏股",
                                   "规则排除: 定开或持有期锁定基金")

    def _assert_fund_excluded(self, name, fund_type, reason):
        path = ROOT / "snapshots" / ("excluded-" + name)
        path.mkdir()
        for filename in FILES.values():
            shutil.copyfile(PATH / filename, path / filename)
        with contextlib.closing(sqlite3.connect(path / FILES["rank"])) as c:
            funds = json.loads(c.execute("SELECT data FROM fund_list").fetchone()[0])
            for fund in funds:
                if fund["code"] == "000002":
                    fund.update(name=name, type=fund_type)
            c.execute("UPDATE fund_list SET data=?", (json.dumps(funds),))
            c.commit()
        asof = today().isoformat()
        cases = [("pick", {"asof": asof}),
                 ("probe", {"asof": asof, "codes": ["000002"]})]
        for day in (asof, (today() - pd.Timedelta(days=7)).isoformat()):
            cases.append(("filter", dict(asof=day, period="3m", types=[],
                                         min_ret=None, max_dd=None, min_aum=0)))
        for i, (operation, args) in enumerate(cases):
            with self.subTest(operation=operation, asof=args["asof"]):
                request, output = ROOT / f"fof-{i}-request.json", ROOT / f"fof-{i}-result.json"
                write_json(request, dict(snapshot=str(path), operation=operation, args=args))
                subprocess.run([sys.executable, "web_tasks.py", str(request), str(output)],
                               check=True, capture_output=True, timeout=15,
                               cwd=Path(__file__).resolve().parents[1])
                result = json.loads(output.read_text())
                if operation == "probe":
                    self.assertEqual(result["rows"][0]["why"], reason)
                    self.assertIsNone(result["rows"][0]["rank"])
                else:
                    self.assertNotIn("000002", {r["code"] for r in result["rows"]})
                    if operation == "pick":
                        self.assertNotEqual(result["chosen"], "000002")

    def test_download_failure_preserves_current_generation(self):
        import web_sync
        current = (ROOT / "current").resolve()
        remote = {f + ".gz": {"updated": "new", "size": 1024} for f in FILES.values()}
        failure = subprocess.CalledProcessError(1, ["gh"])
        with patch.object(web_sync, "assets", return_value=remote), \
                patch.object(web_sync.subprocess, "run", side_effect=failure):
            with self.assertRaises(subprocess.CalledProcessError):
                web_sync.sync()
        self.assertEqual((ROOT / "current").resolve(), current)
        self.assertFalse(list((ROOT / "snapshots").glob(".staging-*")))


class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from fastapi.testclient import TestClient
        import web_service
        abandoned = ROOT / "cache" / "jobs" / ("0" * 64)
        abandoned.mkdir(parents=True)
        write_json(abandoned / "state.json", dict(id="0" * 64, status="queued",
                   operation="pick", updated_at=time.time()))
        cls.client = TestClient(web_service.app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)

    def wait(self, task):
        r = self.client.post("/api/v1/jobs", json=task)
        self.assertEqual(r.status_code, 202, r.text)
        job_id = r.json()["id"]
        for _ in range(100):
            r = self.client.get("/api/v1/jobs/" + job_id)
            state = r.json()
            if state["status"] in ("completed", "error"):
                self.assertEqual(state["status"], "completed", state)
                return job_id, state["result"]
            time.sleep(.05)
        self.fail("job did not finish")

    def test_static_status_and_validation(self):
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.client.get("/api/v1/health").json(), {"ok": True})
        self.assertEqual(self.client.get("/api/v1/status").json()["nav_funds"], 4)
        for task in [dict(operation="detail", code="' OR 1"),
                     dict(operation="pick", asof="2099-01-01"),
                     dict(operation="probe", codes=["bad"]),
                     dict(operation="filter", min_ret="nan")]:
            self.assertEqual(self.client.post("/api/v1/jobs", json=task).status_code, 422)
        self.assertEqual(self.client.get("/api/v1/jobs/anything").status_code, 404)

    def test_restart_does_not_leave_pollers_pending(self):
        state = self.client.get("/api/v1/jobs/" + "0" * 64).json()
        self.assertEqual(state["status"], "error")
        self.assertIn("服务已更新", state["error"])

    def test_qvix_only_runs_on_manual_post_and_returns_clear_failure(self):
        from unittest.mock import AsyncMock
        import web_service
        result = dict(qvix=22.5, phase="live", threshold=22., hit=True)
        with patch.object(web_service.live_qvix, "get", new_callable=AsyncMock) as lookup:
            lookup.return_value = result
            self.client.get("/")
            self.client.get("/api/v1/status")
            lookup.assert_not_called()
            response = self.client.post("/api/v1/qvix/now")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), result)
            lookup.assert_awaited_once_with(PATH.resolve())
            lookup.side_effect = ValueError("实时 QVIX 查询超时，请稍后重试。")
            response = self.client.post("/api/v1/qvix/now")
            self.assertEqual(response.status_code, 503)
            self.assertIn("超时", response.json()["detail"])

    def test_filter_pagination_cache_and_csv(self):
        task = dict(operation="filter", period="3m", min_ret=None, max_dd=None)
        job_id, result = self.wait(task)
        # Bond funds and the 30-day-old fund cannot pass the 3-month screen.
        self.assertEqual({r["code"] for r in result["rows"]}, {"000002", "000003"})
        self.assertEqual(self.client.get(f"/api/v1/jobs/{job_id}?page_size=1&page=2").json()["result"]["rows"][0]["code"], result["rows"][1]["code"])
        again = self.client.post("/api/v1/jobs", json=task).json()
        self.assertTrue(again["cached"])
        self.assertEqual(again["id"], job_id)
        csv = self.client.get(f"/api/v1/jobs/{job_id}/download")
        self.assertIn("000002", csv.text)
        self.assertEqual(csv.status_code, 200)

    def test_pick_and_probe_share_the_same_calculation(self):
        _, selected = self.wait(dict(operation="pick"))
        _, probe = self.wait(dict(operation="probe", codes=["000002"]))
        row = next(r for r in selected["rows"] if r["code"] == "000002")
        self.assertAlmostEqual(probe["rows"][0]["ret3m"], row["ret3m"], places=9)

    def test_prepared_probes_bypass_full_analysis_queue_and_slow_holdings(self):
        import web_service
        self.wait(dict(operation="prepare"))
        before = web_service.jobs.queue.qsize()
        with patch.object(web_service.jobs.queue, "full", return_value=True), \
                patch.object(web_service.jobs, "network_current", object()):
            r = self.client.post("/api/v1/jobs", json=dict(
                operation="probe", codes=["000003", "000002", "999999"]))
        self.assertEqual(r.status_code, 202)
        self.assertEqual(r.json()["status"], "completed")
        self.assertTrue(r.json()["cached"])
        result = self.client.get("/api/v1/jobs/" + r.json()["id"]).json()["result"]
        self.assertEqual([row["code"] for row in result["rows"]], ["000003", "000002", "999999"])
        self.assertIn("榜单里没有", result["rows"][2]["why"])
        self.assertEqual(web_service.jobs.queue.qsize(), before)

    def test_holding_request_uses_separate_queue_when_analysis_is_full(self):
        import web_service
        async def submit():
            isolated = web_service.Jobs()
            for i in range(8):
                isolated.queue.put_nowait(str(i))
            result = await isolated.submit(web_service.Task(operation="holdings", code="000003"))
            self.assertEqual(isolated.network_queue.qsize(), 1)
            self.assertEqual(isolated.queue.qsize(), 8)
            self.assertEqual(result["status"], "queued")
        asyncio.run(submit())

    def test_new_generation_invalidates_completed_cache(self):
        task = dict(operation="detail", code="000002")
        old_id, _ = self.wait(task)
        second = ROOT / "snapshots" / "second"
        second.mkdir()
        for filename in FILES.values():
            shutil.copyfile(PATH / filename, second / filename)
        manifest = json.loads((PATH / "manifest.json").read_text())
        manifest["version"] = "second"
        write_json(second / "manifest.json", manifest)
        (ROOT / "next").symlink_to("snapshots/second")
        os.replace(ROOT / "next", ROOT / "current")
        try:
            new_id, _ = self.wait(task)
            self.assertNotEqual(old_id, new_id)
            self.assertEqual(self.client.get("/api/v1/status").json()["version"], "second")
        finally:
            (ROOT / "restore").symlink_to("snapshots/fixture")
            os.replace(ROOT / "restore", ROOT / "current")


if __name__ == "__main__":
    unittest.main()
