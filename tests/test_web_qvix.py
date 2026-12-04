"""Real-time query boundaries, immutable snapshots and isolated execution."""
import asyncio
import datetime as dt
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import qvix_core


def setUpModule():
    # Let HTTP test fixtures configure web_common paths before importing it,
    # regardless of the order unittest loads the test modules.
    global web_qvix
    import web_qvix


class QvixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="web-qvix-test-")
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        with sqlite3.connect(self.path / "qvix.db") as c:
            c.execute("CREATE TABLE qvix_self_history (date TEXT,qvix REAL,threshold REAL)")
            c.executemany("INSERT INTO qvix_self_history VALUES (?,?,?)", [
                ("2026-11-10", 18, 21), ("2026-11-11", 19, 22), ("2026-11-12", 20, 23)])
        with sqlite3.connect(self.path / "fund_rank.db") as c:
            c.execute("CREATE TABLE app_meta (key TEXT,value REAL)")
            c.execute("INSERT INTO app_meta VALUES ('rf_rate',0.012)")
        with sqlite3.connect(self.path / "market.db") as c:
            c.execute("CREATE TABLE index_daily_cache (key TEXT, data TEXT)")
            sse = {"columns": ["date", "close"], "data": [
                ["2026-11-10", 3000], ["2026-11-11", 2990], ["2026-11-12", 2980]]}
            c.execute("INSERT INTO index_daily_cache VALUES ('sse',?)", (json.dumps(sse),))

    def now(self, clock="14:40", day="2026-11-12"):
        return dt.datetime.fromisoformat(day + "T" + clock).replace(tzinfo=qvix_core.CST)

    def test_session_boundaries(self):
        for clock, phase, frozen in [
            ("09:29:59", "prev", None), ("09:30", "live", None),
            ("11:30", "noon", "11:30"), ("12:59:59", "noon", "11:30"),
            ("13:00", "live", None), ("14:56:59", "live", None),
            ("14:57", "auction", None), ("15:00", "close", "15:00")]:
            with self.subTest(clock=clock):
                result, asof = qvix_core.market_phase(self.now(clock), True)
                self.assertEqual(result, phase)
                self.assertEqual(asof.strftime("%H:%M") if asof else None, frozen)
        self.assertEqual(qvix_core.market_phase(self.now(), False), ("prev", None))

    def test_live_uses_prior_threshold_and_preserves_databases(self):
        before = {p.name: hashlib.sha256(p.read_bytes()).digest() for p in self.path.iterdir()}
        with patch.object(web_qvix, "quote_date", return_value=dt.date(2026, 11, 12)), \
                patch.object(qvix_core, "compute_qvix", return_value=(22.5, "14:40:00")) as compute:
            result = web_qvix.calculate(self.path, self.now())
        self.assertEqual(result["qvix"], 22.5)
        self.assertEqual(result["threshold_date"], "2026-11-11")
        self.assertEqual(result["threshold"], 22)
        self.assertTrue(result["hit"])
        self.assertEqual(result["gap"], .5)
        compute.assert_called_once_with(as_of=None, fallback_rate=.012)
        for name, digest in before.items():
            self.assertEqual(hashlib.sha256((self.path / name).read_bytes()).digest(), digest)

    def test_noon_and_close_freeze_time(self):
        with patch.object(web_qvix, "quote_date", return_value=dt.date(2026, 11, 12)), \
                patch.object(qvix_core, "compute_qvix", return_value=(20, "15:00:00")) as compute:
            for clock, phase, frozen in [("12:20", "noon", "11:30"), ("19:00", "close", "15:00")]:
                result = web_qvix.calculate(self.path, self.now(clock))
                self.assertEqual(result["phase"], phase)
                self.assertEqual(compute.call_args.kwargs["as_of"], self.now(frozen))

    def test_auction_and_failed_quotes_do_not_use_history_as_live_value(self):
        with patch.object(web_qvix, "quote_date", return_value=dt.date(2026, 11, 12)), \
                patch.object(qvix_core, "compute_qvix", return_value=None) as compute:
            with self.assertRaisesRegex(ValueError, "集合竞价"):
                web_qvix.calculate(self.path, self.now("14:58"))
            compute.assert_not_called()
            with self.assertRaisesRegex(ValueError, "计算失败"):
                web_qvix.calculate(self.path, self.now())

    def test_weekday_holiday_and_preopen_read_historical_value(self):
        with patch.object(web_qvix, "quote_date", return_value=dt.date(2026, 11, 12)) as quote, \
                patch.object(qvix_core, "compute_qvix") as compute:
            result = web_qvix.calculate(self.path, self.now("14:40", "2026-11-13"))
            self.assertEqual((result["phase"], result["date"], result["qvix"]),
                             ("prev", "2026-11-12", 20))
            self.assertEqual((result["threshold_date"], result["threshold"]), ("2026-11-11", 22))
            quote.reset_mock()
            result = web_qvix.calculate(self.path, self.now("09:15"))
            self.assertEqual(result["phase"], "prev")
            self.assertEqual(result["date"], "2026-11-11")
            self.assertEqual((result["threshold_date"], result["threshold"]), ("2026-11-10", 21))
            result = web_qvix.calculate(self.path, self.now("14:40", "2026-11-15"))
            self.assertEqual((result["date"], result["threshold_date"]), ("2026-11-12", "2026-11-11"))
            quote.assert_not_called()
            compute.assert_not_called()

    def test_previous_session_does_not_use_an_older_threshold_when_the_prior_day_is_missing(self):
        with sqlite3.connect(self.path / "qvix.db") as c:
            c.execute("DELETE FROM qvix_self_history WHERE date='2026-11-11'")
        result = web_qvix.calculate(self.path, self.now("14:40", "2026-11-15"))
        self.assertEqual((result["date"], result["qvix"]), ("2026-11-12", 20))
        self.assertEqual(result["threshold_date"], "2026-11-11")
        self.assertIsNone(result["threshold"])
        self.assertIsNone(result["hit"])

    def test_invalid_quote_date_is_rejected(self):
        with patch.object(qvix_core, "_get", return_value='var hq_str_sh510050="";'):
            with self.assertRaises(ValueError):
                web_qvix.quote_date()

    def test_stale_upstream_quote_cannot_select_older_history(self):
        with patch.object(web_qvix, "quote_date", return_value=dt.date(2026, 11, 10)):
            with self.assertRaisesRegex(ValueError, "日期.*不一致"):
                web_qvix.calculate(self.path, self.now())

    def _op_line(self, code, bid, last, ask, strike, flag, expiry="2026-12-23"):
        fields = [""] * 51
        fields[1], fields[2], fields[3] = f"{bid:.4f}", f"{last:.4f}", f"{ask:.4f}"
        fields[7] = f"{strike:.4f}"
        fields[43] = flag
        fields[46] = expiry
        return f'var hq_str_CON_OP_{code}="{",".join(fields)}";'

    def _so_line(self, code, strike, flag):
        fields = [""] * 17
        fields[13] = f"{strike:.4f}"
        fields[16] = flag
        return f'var hq_str_CON_SO_{code}="{",".join(fields)}";'

    def test_fetch_chains_skips_con_so_when_con_op_static_fields_present(self):
        listing = (
            'var hq_str_OP_UP_5100502612="CON_OP_1001,CON_OP_1002";'
            'var hq_str_OP_DOWN_5100502612="CON_OP_1003";'
        )
        quotes = "\n".join([
            self._op_line("1001", 0.12, 0.125, 0.13, 2.80, "M"),
            self._op_line("1002", 0.11, 0.115, 0.12, 2.751, "A"),
            self._op_line("1003", 0.04, 0.05, 0.06, 2.80, "M"),
        ])
        with patch.object(qvix_core, "_get", side_effect=[listing, quotes]) as get:
            chains, expiries = qvix_core.fetch_chains_with_expiry(["202612"])
        self.assertEqual(get.call_count, 2)
        self.assertEqual(expiries, {"202612": "2026-12-23"})
        self.assertEqual(chains["202612"], [
            {"kind": "C", "strike": 2.8, "bid": 0.12, "mid": 0.125},
            {"kind": "P", "strike": 2.8, "bid": 0.04, "mid": 0.05},
        ])

    def test_fetch_chains_falls_back_to_con_so_when_con_op_static_fields_missing(self):
        listing = (
            'var hq_str_OP_UP_5100502612="CON_OP_1001,CON_OP_1002";'
            'var hq_str_OP_DOWN_5100502612="CON_OP_1003";'
        )
        broken_quotes = "\n".join([
            self._op_line("1001", 0.12, 0.125, 0.13, 0.0, ""),
            self._op_line("1002", 0.11, 0.115, 0.12, 0.0, ""),
            self._op_line("1003", 0.04, 0.05, 0.06, 0.0, ""),
        ])
        static_rows = "\n".join([
            self._so_line("1001", 2.80, "M"),
            self._so_line("1002", 2.751, "A"),
            self._so_line("1003", 2.80, "M"),
        ])
        with patch.object(qvix_core, "_get", side_effect=[listing, broken_quotes, static_rows]) as get:
            chains, expiries = qvix_core.fetch_chains_with_expiry(["202612"])
        self.assertEqual(get.call_count, 3)
        self.assertIn("CON_SO_1001", get.call_args_list[2].args[0])
        self.assertEqual(expiries, {"202612": "2026-12-23"})
        self.assertEqual(chains["202612"], [
            {"kind": "C", "strike": 2.8, "bid": 0.12, "mid": 0.125},
            {"kind": "P", "strike": 2.8, "bid": 0.04, "mid": 0.05},
        ])

        incomplete_static = "\n".join([
            self._so_line("1001", 2.80, "M"),
            self._so_line("1002", 2.751, "A"),
        ])
        with patch.object(qvix_core, "_get", side_effect=[listing, broken_quotes, incomplete_static]):
            chains, _ = qvix_core.fetch_chains_with_expiry(["202612"])
        self.assertEqual(chains, {})


class RunnerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="qvix-cache-test-")
        self.addCleanup(self.tmp.cleanup)
        self.cache_dir = Path(self.tmp.name)

    def now(self, clock="12:00", day="2026-11-12"):
        return dt.datetime.fromisoformat(day + "T" + clock).replace(tzinfo=qvix_core.CST)

    def result(self, phase="noon", date="2026-11-12"):
        return dict(qvix=22, phase=phase, date=date, checked_at=12345)

    async def test_no_automatic_query_and_concurrent_clicks_share_one_worker(self):
        lookup = web_qvix.LiveQvix()
        self.assertIsNone(lookup.pending)
        started, release = asyncio.Event(), asyncio.Event()

        async def run(path):
            started.set()
            await release.wait()
            return {"qvix": 22}

        with patch.object(lookup, "run", side_effect=run) as worker:
            a = asyncio.create_task(lookup.get(Path("/snapshot")))
            await started.wait()
            b = asyncio.create_task(lookup.get(Path("/snapshot")))
            await asyncio.sleep(0)
            release.set()
            self.assertEqual(await a, await b)
            self.assertEqual(worker.call_count, 1)
            await lookup.get(Path("/snapshot"))
            self.assertEqual(worker.call_count, 2)

    async def test_timeout_kills_worker(self):
        process = AsyncMock()
        process.returncode = None
        process.kill = unittest.mock.Mock()
        process.communicate.side_effect = asyncio.TimeoutError
        with patch.object(asyncio, "create_subprocess_exec", return_value=process):
            with self.assertRaisesRegex(ValueError, "超时"):
                await web_qvix.LiveQvix().run(Path("/snapshot"))
        process.kill.assert_called_once()
        process.wait.assert_awaited_once()

    async def test_noon_cache_survives_restart_and_expires_at_afternoon_open(self):
        lookup = web_qvix.LiveQvix(self.cache_dir)
        path = Path("/snapshot")
        with patch.object(lookup, "run", new_callable=AsyncMock, return_value=self.result()) as run:
            first = await lookup.get(path, now=self.now())
            cached = await lookup.get(path, now=self.now("12:59:59"))
            self.assertFalse(first["cached"])
            self.assertTrue(cached["cached"])
            self.assertEqual(first["checked_at"], cached["checked_at"])
            run.assert_awaited_once()
            restarted = web_qvix.LiveQvix(self.cache_dir)
            with patch.object(restarted, "run", new_callable=AsyncMock) as rerun:
                self.assertTrue((await restarted.get(path, now=self.now()))["cached"])
                rerun.assert_not_called()
            run.return_value = self.result("live")
            self.assertFalse((await lookup.get(path, now=self.now("13:00")))["cached"])
            self.assertFalse((await lookup.get(path, now=self.now("13:01")))["cached"])
            self.assertEqual(run.await_count, 3)

    async def test_close_cache_expires_for_date_snapshot_and_code_changes(self):
        lookup = web_qvix.LiveQvix(self.cache_dir)
        path = Path("/snapshot")
        with patch.object(lookup, "run", new_callable=AsyncMock, return_value=self.result("close")) as run:
            self.assertFalse((await lookup.get(path, now=self.now("15:00")))["cached"])
            self.assertTrue((await lookup.get(path, now=self.now("23:59")))["cached"])
            run.return_value = self.result("close", "2026-11-13")
            tomorrow = self.now("15:00", "2026-11-13")
            self.assertFalse((await lookup.get(path, now=tomorrow))["cached"])
            self.assertFalse((await lookup.get(Path("/new-snapshot"), now=tomorrow))["cached"])
            with patch.object(web_qvix, "CACHE_VERSION", "updated"):
                self.assertFalse((await lookup.get(Path("/new-snapshot"), now=tomorrow))["cached"])
            self.assertEqual(run.await_count, 4)

    async def test_failed_lookup_is_retried_and_only_success_is_cached(self):
        lookup = web_qvix.LiveQvix(self.cache_dir)
        with patch.object(lookup, "run", new_callable=AsyncMock,
                          side_effect=[ValueError("查询失败"), self.result()]) as run:
            with self.assertRaisesRegex(ValueError, "查询失败"):
                await lookup.get(Path("/snapshot"), now=self.now())
            self.assertFalse(lookup.cache_file.exists())
            self.assertFalse((await lookup.get(Path("/snapshot"), now=self.now()))["cached"])
            self.assertTrue((await lookup.get(Path("/snapshot"), now=self.now()))["cached"])
            self.assertEqual(run.await_count, 2)

    async def test_holiday_and_crossed_session_result_are_never_cached(self):
        lookup = web_qvix.LiveQvix(self.cache_dir)
        with patch.object(lookup, "run", new_callable=AsyncMock) as run:
            for phase in ("prev", "live"):
                run.return_value = self.result(phase)
                for _ in range(2):
                    self.assertFalse((await lookup.get(Path("/snapshot"), now=self.now()))["cached"])
            self.assertEqual(run.await_count, 4)
            self.assertFalse(lookup.cache_file.exists())


if __name__ == "__main__":
    unittest.main()
