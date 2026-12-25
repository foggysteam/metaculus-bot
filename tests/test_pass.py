"""
Checks for one forecast pass: the question closing soonest goes first, and one tournament failing
does not stop the others. Uses no network or model calls.

Usage: uv run python tests/test_pass.py
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import dotenv  # noqa: E402

dotenv.load_dotenv(ROOT / ".env")

import forecaster  # noqa: E402
import run_bot  # noqa: E402

NOW = datetime(2026, 11, 2, 17, 0, tzinfo=timezone.utc)


def question(name: str, closes_in: float | None, reveal_in: float | None = None):
    close = NOW + timedelta(minutes=closes_in) if closes_in is not None else None
    reveal = NOW + timedelta(minutes=reveal_in) if reveal_in is not None else close
    return SimpleNamespace(name=name, close_time=close, cp_reveal_time=reveal, open_time=NOW - timedelta(hours=1), already_forecasted=False)


def test_soonest_deadline_goes_first() -> None:
    seen = []

    async def capture(self, questions, return_exceptions=False):
        seen.extend(q.name for q in questions)
        return []

    parent = forecaster.FallTemplateBot2026
    real = parent.forecast_questions
    parent.forecast_questions = capture
    try:
        bot = object.__new__(forecaster.ClaudeForecaster)
        # In the order the API lists them on 2 Nov, newest first, 46402 last.
        batch = [question("46408", 170), question("46404", 90), question("no close time", None), question("46402", 22)]
        asyncio.run(bot.forecast_questions(batch, True))
    finally:
        parent.forecast_questions = real
    assert seen == ["46402", "46404", "46408", "no close time"], seen


def test_deadline_is_the_spot_time_when_earlier_than_close() -> None:
    assert forecaster.spot_time(question("q", 5000, reveal_in=100)) == NOW + timedelta(minutes=100)


def test_the_question_spot_scoring_time_wins_over_the_reveal_time() -> None:
    # Nvidia EPS, Market Pulse 26Q4: CP reveal 23 Nov 13:00 (after close), spot scoring time 17 Nov 21:00.
    q = question("q", 5000, reveal_in=100)
    q.api_json = {"question": {"spot_scoring_time": "2026-11-17T21:00:00Z"}}
    assert forecaster.spot_time(q) == datetime(2026, 11, 17, 21, 0, tzinfo=timezone.utc)
    import market_pulse
    q.already_forecasted, q.timestamp_of_my_last_forecast = True, NOW
    assert not market_pulse.is_due(q, datetime(2026, 11, 16, 14, 0, tzinfo=timezone.utc))  # 31 h before
    assert market_pulse.is_due(q, datetime(2026, 11, 16, 16, 0, tzinfo=timezone.utc))  # 29 h before


class FakeBot:
    skip_previously_forecasted_questions = True

    def __init__(self) -> None:
        self.batches: list[list[str]] = []

    async def forecast_questions(self, questions, return_exceptions=False):
        self.batches.append([q.name for q in questions])
        return [f"report {q.name}" for q in questions]


class FakeClient:
    CURRENT_AI_COMPETITION_ID = "main"
    CURRENT_MINIBENCH_ID = "mini"

    def __init__(self, failing: set[str] = frozenset()) -> None:
        self.failing = failing

    def get_all_open_questions_from_tournament(self, tournament):
        if tournament in self.failing:
            raise ConnectionError(f"{tournament} is down")
        return {"main": [question("m1", 100)], "mini": [question("b1", 50)], "market-pulse-26q4": [], 33016: []}[tournament]


def test_tournaments_go_in_one_batch() -> None:
    bot = FakeBot()
    reports = asyncio.run(run_bot.forecast_tournaments(bot, FakeClient()))
    assert bot.batches == [["m1", "b1"]] and reports == ["report m1", "report b1"], (bot.batches, reports)


def test_one_tournament_failing_does_not_stop_the_others() -> None:
    bot = FakeBot()
    reports = asyncio.run(run_bot.forecast_tournaments(bot, FakeClient({"main"})))
    assert bot.batches == [["b1"]], bot.batches
    assert "report b1" in reports and any(isinstance(r, ConnectionError) for r in reports)


def test_market_pulse_failing_keeps_the_reports_and_marks_the_pass_failed() -> None:
    bot = FakeBot()
    reports = asyncio.run(run_bot.forecast_tournaments(bot, FakeClient({"market-pulse-26q4"})))
    assert reports[:2] == ["report m1", "report b1"] and isinstance(reports[2], ConnectionError)
    try:
        forecaster.ClaudeForecaster.log_report_summary(reports[2:])
    except RuntimeError:
        return
    raise AssertionError("a failed tournament must fail the pass, so that it alerts")


def animal_question(name: str, days_since_forecast: float | None, now: datetime | None = None):
    now = now or datetime.now(timezone.utc)
    last = None if days_since_forecast is None else now - timedelta(days=days_since_forecast)
    return SimpleNamespace(name=name, already_forecasted=last is not None, timestamp_of_my_last_forecast=last,
                           open_time=now - timedelta(days=150), page_url=f"https://www.metaculus.com/questions/{name} ",
                           question_text=name, tournament_slugs=["None"])


class AnimalFuturesClient(FakeClient):
    def __init__(self, questions) -> None:
        super().__init__()
        self.questions = questions

    def get_all_open_questions_from_tournament(self, tournament):
        return self.questions if tournament == 33016 else []


def test_animal_futures_new_questions_first_then_the_stalest() -> None:
    import animal_futures

    batch = [animal_question("fresh", 2), animal_question("new1", None), animal_question("week", 8),
             animal_question("older", 10), animal_question("new2", None)]
    bot = FakeBot()
    reports = asyncio.run(animal_futures.forecast_animal_futures(bot, AnimalFuturesClient(batch)))
    assert bot.batches == [["new1", "new2", "older"]], bot.batches  # 3 a pass; "week" waits, "fresh" is not due
    assert reports == ["report new1", "report new2", "report older"]
    assert bot.skip_previously_forecasted_questions, "the skip setting must be put back"
    assert batch[1].tournament_slugs == ["animal-futures"] and batch[0].tournament_slugs == ["None"]


def test_animal_futures_failing_does_not_stop_the_others() -> None:
    bot = FakeBot()
    reports = asyncio.run(run_bot.forecast_tournaments(bot, FakeClient({33016})))
    assert reports[:2] == ["report m1", "report b1"] and isinstance(reports[2], ConnectionError), reports


def test_health_check_reports_animal_futures_gaps() -> None:
    import check_coverage

    now = check_coverage.ANIMAL_FUTURES_ENTERED + timedelta(days=30)
    never, fresh, stale = (animal_question("never", None, now), animal_question("fresh", 6, now), animal_question("stale", 11, now))
    missing, old = check_coverage.animal_futures_gaps([never, fresh, stale], now)
    assert [q.name for q in missing] == ["never"] and [q.name for q in old] == ["stale"], (missing, old)
    # No alarm in the first day after entering, while the first forecasts are still going in.
    missing, _ = check_coverage.animal_futures_gaps([never], check_coverage.ANIMAL_FUTURES_ENTERED + timedelta(hours=12))
    assert missing == []


def test_coverage_check_reads_past_the_first_100_questions() -> None:
    import check_coverage

    client = check_coverage.MetaculusClient(token="test")
    rows = [question(f"q{i}", None) for i in range(226)]
    for i, q in enumerate(rows):
        q.id_of_question = i
    client._grab_filtered_questions_with_offset = lambda api_filter, offset=0: (rows[offset:offset + 100], offset < len(rows))
    found = asyncio.run(check_coverage.all_matching(client, check_coverage.ApiFilter()))
    assert [q.name for q in found] == [q.name for q in rows], len(found)


def test_a_question_cancelled_before_its_spot_time_is_not_a_miss() -> None:
    # Market Pulse post 46006: duplicate Nvidia subquestion 46198, annulled 8 Oct, kept a 25 Nov 11:00 spot time.
    import check_coverage

    def spot_question(name: str, closed: str, resolution: str | None, status: str = "resolved"):
        q = question(name, None)
        q.resolution_string = resolution
        q.api_json = {"question": {"spot_scoring_time": "2026-11-25T11:00:00Z", "actual_close_time": closed,
                                   "status": status, "resolution": resolution}}
        return q

    early = spot_question("annulled early", "2026-10-08T21:17:00Z", None)  # 46198 as the API shows it
    annulled = spot_question("annulled", "2026-11-25T11:00:00Z", "annulled")
    real = spot_question("real", "2026-11-25T11:00:00Z", "115844000000.0")
    closed_early = spot_question("closed early with a result", "2026-11-20T10:00:00Z", "115844000000.0")
    waiting = spot_question("closed early, not resolved yet", "2026-11-20T10:00:00Z", None, status="closed")
    due, missed = check_coverage.missed_spot(
        [early, annulled, real, closed_early, waiting],
        datetime(2026, 11, 23, tzinfo=timezone.utc), datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc),
    )
    names = ["real", "closed early with a result", "closed early, not resolved yet"]
    assert [q.name for q in due] == names and [q.name for q in missed] == names, (due, missed)


def test_weekly_report_lists_tournaments_open_to_bots_that_we_are_not_in() -> None:
    import weekly_report

    now = datetime(2026, 11, 4, 21, 0, tzinfo=timezone.utc)
    rows = [
        {"id": 33016, "name": "Animal Futures", "bot_leaderboard_status": "include", "prize_pool": "3400.00", "forecasting_end_date": "2027-07-01T00:00:00Z"},
        {"id": 1, "name": "Market Pulse 27Q1", "bot_leaderboard_status": "include", "prize_pool": "7500.00", "close_date": "2027-04-01T00:00:00Z"},
        {"id": 2, "name": "Humans only", "bot_leaderboard_status": "exclude_and_show", "prize_pool": "10000.00", "close_date": "2027-04-01T00:00:00Z"},
        {"id": 3, "name": "Summer FutureEval", "bot_leaderboard_status": "bots_only", "prize_pool": "50000.00", "forecasting_end_date": "2026-09-28T00:00:00Z", "close_date": "2026-11-05T00:00:00Z"},
        {"id": 4, "name": "No prize", "bot_leaderboard_status": "include", "prize_pool": None, "close_date": "2027-04-01T00:00:00Z"},
    ]
    found = weekly_report.tournaments_open_to_bots(rows, now, weekly_report.ENTERED_PROJECTS)
    assert [t["name"] for t in found] == ["Market Pulse 27Q1"], found


def resolved_question(qid: int, resolution, resolved_at: str | None, spot: float | None = None, peer: float | None = None) -> dict:
    scores = {k: v for k, v in (("spot_peer_score", spot), ("peer_score", peer)) if v is not None}
    return {"id": qid, "resolution": resolution, "actual_resolve_time": resolved_at, "my_forecasts": {"score_data": scores}}


def weekly_log(folder: Path, qid: int, post: int, tournament: str, due: str) -> None:
    entry = {
        "status": "ok", "published": True, "started_at": "2026-10-28T01:53:00+00:00",
        "final_forecast": {"p10": 1.1, "p25": 1.3, "p50": 1.42, "p75": 1.6, "p90": 1.86},
        "question": {"id": qid, "post_id": post, "url": f"https://www.metaculus.com/questions/{post}", "type": "NumericQuestion",
                     "unit": "$", "tournaments": [tournament], "text": f"Question {qid}", "scheduled_resolution_time": due},
    }
    (folder / "2026-10-28").mkdir(parents=True, exist_ok=True)
    (folder / "2026-10-28" / f"{qid}.json").write_text(json.dumps(entry), encoding="utf-8")


def test_model_swap_backtest_uses_only_the_new_model() -> None:
    bot = forecaster.ClaudeForecaster(llms=forecaster.build_llms(), publish_reports_to_metaculus=False)
    assert bot.get_llm("default", "llm").fallback_models  # live: Opus, then Sonnet if it fails
    bot.use_forecast_model("claude-fable-5-2")
    llm = bot.get_llm("default", "llm")
    assert (llm.cli_model, llm.fallback_models) == ("claude-fable-5-2", ())
    assert bot.get_llm("researcher", "llm").cli_model == forecaster.MAIN_MODEL  # research is reused, not redone
    # No Fable on the Max plan, only on an API key.
    saved = os.environ.pop("ANTHROPIC_API_KEY", None)
    try:
        asyncio.run(llm.invoke("hi"))
        raise AssertionError("Fable ran without an API key")
    except ValueError as e:
        assert "Max plan" in str(e)
    finally:
        if saved is not None:
            os.environ["ANTHROPIC_API_KEY"] = saved


def test_weekly_report_says_which_failures_need_nothing_done() -> None:
    import weekly_report

    run = lambda i, name: {"id": i, "name": name, "event": "schedule", "created_at": "2026-11-09T18:10:32Z", "html_url": f"u/{i}"}  # noqa: E731
    text = weekly_report.describe_failed_runs([run(1, "Watchdog"), run(2, "Forecast"), run(3, "Health")], {1: 0, 2: 1, 3: None})
    assert text.splitlines()[0] == "3 failed run(s), 1 of them never started a job (a GitHub outage, nothing to fix):"
    assert "Watchdog (schedule) started 2026-11-09T18:10:32Z, never started a job: u/1" in text
    assert "Forecast (schedule) started 2026-11-09T18:10:32Z: u/2" in text
    assert weekly_report.describe_failed_runs([run(2, "Forecast")], {2: 1}).startswith("1 failed run(s):")
    # 46337 failed twice on 4 Nov, then went in at 18:26. The real log is in the private repo,
    # which the health check does not check out, so this uses a copy of those rows.
    import tempfile

    url = "https://www.metaculus.com/questions/46337"
    rows = [f'2026-11-04T{t}+00:00,46570,DiscreteQuestion,"fall-futureeval-2026",{s},{s == "ok"},"null",6,1.0,{url}' for t, s in
            (("18:02:00", "failed"), ("18:17:59", "failed"), ("18:26:20", "ok"))]
    header = "started_at,question_id,type,tournaments,status,published,final_forecast,n_forecasts,notional_cost_usd,url"
    saved = weekly_report.LOG_DIR
    with tempfile.TemporaryDirectory() as folder:
        weekly_report.LOG_DIR = Path(folder)
        (Path(folder) / "index.csv").write_text("\n".join([header, *rows]) + "\n", encoding="utf-8")
        try:
            text, _ = weekly_report.recent_forecasts(datetime(2026, 11, 4, tzinfo=timezone.utc))
        finally:
            weekly_report.LOG_DIR = saved
    assert f"failed: {url}, went in on a later try (2026-11-04 18:26 UTC)" in text


def test_weekly_report_table_says_when_a_failed_question_went_in_later() -> None:
    # Market Pulse 46204 failed on 5 Dec at 22:45 and went in at 22:58. Its post 46007 is reused for
    # each period, so the next period's question (46205) failing too is a different question.
    import tempfile
    import weekly_report

    url = "https://www.metaculus.com/questions/46007"

    def log(folder, name, started, question_id, status, final=None):
        entry = {"started_at": started, "status": status, "error": None if status == "ok" else "research refused",
                 "final_forecast": final, "question": {"id": question_id, "post_id": 46007, "url": url, "type": "BinaryQuestion",
                                                       "text": f"Question {question_id}", "tournaments": ["market-pulse-26q4"]}}
        day = Path(folder) / started[:10]
        day.mkdir(exist_ok=True)
        (day / name).write_text(json.dumps(entry), encoding="utf-8")

    saved = weekly_report.LOG_DIR, weekly_report._outcome
    with tempfile.TemporaryDirectory() as folder:
        log(folder, "224529.json", "2026-12-05T22:45:29+00:00", 46204, "failed")
        log(folder, "225851.json", "2026-12-05T22:58:51+00:00", 46204, "ok", 0.4)
        log(folder, "230000.json", "2026-12-05T23:00:00+00:00", 46205, "failed")
        log(folder, "231000.json", "2026-12-05T23:10:00+00:00", 46205, "failed")
        weekly_report.LOG_DIR, weekly_report._outcome = Path(folder), lambda *args: "pending"
        try:
            rows = weekly_report.forecasts_table(datetime(2026, 12, 5, tzinfo=timezone.utc)).splitlines()[2:]
        finally:
            weekly_report.LOG_DIR, weekly_report._outcome = saved
    assert len(rows) == 3, rows
    assert "Question 46204" in rows[0] and "FAILED, 1 attempt(s)" in rows[0] and "went in on a later try (2026-12-05 22:58 UTC)" in rows[0]
    assert "Question 46204" in rows[1] and "40% yes | pending" in rows[1]
    assert "Question 46205" in rows[2] and "FAILED, 2 attempt(s)" in rows[2] and "no forecast, scores 0" in rows[2]


def test_weekly_report_reads_outcome_and_score_of_group_subquestions() -> None:
    import weekly_report

    # Market Pulse company questions are one group post (45995) with a sub-question per company.
    group = {"id": 45995, "group_of_questions": {"questions": [
        resolved_question(46176, "2.1", "2026-11-02T22:07:00Z", spot=54.5),
        resolved_question(46179, "1.46", "2026-11-04T14:17:00Z", spot=49.5),
        resolved_question(46199, None, None),
    ]}}
    assert weekly_report.describe_outcome(weekly_report._find_question(group, 46179)) == "resolved: 1.46, peer score +49.5"
    assert weekly_report.describe_outcome(weekly_report._find_question(group, 46199)) == "pending"
    single = {"id": 46229, "question": resolved_question(46458, "8.8", "2026-11-04T11:39:00Z", spot=19.3, peer=18.9)}
    assert weekly_report.describe_outcome(weekly_report._find_question(single, 46458)) == "resolved: 8.80, peer score +19.3"
    assert weekly_report.describe_outcome(resolved_question(1, "yes", "x", spot=10, peer=-5), time_averaged=True) == "resolved: yes, peer score -5.0"
    assert weekly_report.describe_outcome(resolved_question(1, "annulled", "x")) == "annulled, not scored"
    long = "What will the first reported earnings per share after September 2026 be for the following companies? (AMD)"
    assert weekly_report._title(long).endswith("... (AMD)") and len(weekly_report._title(long)) == 90


def test_weekly_report_shows_the_other_forecasters_answer_from_our_peer_score() -> None:
    import weekly_report

    # MiniBench 2 Nov, real forecasts and spot peer scores (forecast_logs/2026-11-02, issue #19).
    gas = resolved_question(46628, "yes", "2026-11-13T00:00:00Z", spot=-31.08)
    assert weekly_report.others_answer(0.3066, gas) == "42% yes"
    paraguay = resolved_question(46624, "Paraguay win", "2026-11-13T00:00:00Z", spot=-5.71)
    assert weekly_report.others_answer({"Singapore win": 0.0967, "Draw": 0.2, "Paraguay win": 0.7033}, paraguay) == "Paraguay win: 74%"
    red_wings = resolved_question(1, "no", "x", spot=-2.0)  # right side, others a little surer of no
    assert weekly_report.others_answer(0.40, red_wings) == "39% yes"
    assert weekly_report.others_answer({"p10": 1, "p50": 2, "p90": 3}, resolved_question(1, "24.0", "x", spot=-14.1)) == "1.33x our weight on the result"
    assert weekly_report.others_answer(0.4, resolved_question(1, "annulled", "x", spot=1.0)) == ""
    assert weekly_report.others_answer(0.4, resolved_question(1, "yes", "x")) == ""


def test_weekly_report_lists_what_resolved_this_week_however_long_ago_it_was_forecast() -> None:
    import tempfile
    import weekly_report

    now = datetime(2026, 11, 9, 21, 0, tzinfo=timezone.utc)
    posts = {
        45995: {"id": 45995, "group_of_questions": {"questions": [
            resolved_question(46179, "1.46", "2026-11-04T14:17:00Z", spot=49.5),  # this week
            resolved_question(46183, "2.0", "2026-10-20T20:31:00Z", spot=1.0),  # earlier, and not ours
            resolved_question(46176, "2.1", "2026-10-30T22:07:00Z", spot=54.5),  # ours, but last week
        ]}},
        46228: {"id": 46228, "question": resolved_question(46457, "56.5", "2026-11-04T11:39:00Z", spot=14.8)},
        46010: {"id": 46010, "group_of_questions": {"questions": [resolved_question(46214, "annulled", "2026-11-05T09:00:00Z")]}},
        46300: {"id": 46300, "question": resolved_question(46500, None, None)},  # due, not resolved yet
    }
    real = weekly_report._post, weekly_report._metaculus, weekly_report.time.sleep
    weekly_report._post = posts.get
    # The early-resolution list: post 46010 resolved before its scheduled date.
    weekly_report._metaculus = lambda path, **params: {"results": [{"id": 46010, "actual_resolve_time": None}]}
    weekly_report.time.sleep = lambda seconds: None
    try:
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            weekly_log(folder, 46179, 45995, "market-pulse-26q4", "2026-11-04 00:00 UTC")
            weekly_log(folder, 46176, 45995, "market-pulse-26q4", "2026-10-30 00:00 UTC")
            weekly_log(folder, 46457, 46228, "fall-futureeval-2026", "2026-11-04 00:00 UTC")
            weekly_log(folder, 46214, 46010, "market-pulse-26q4", "2026-11-20 00:00 UTC")
            weekly_log(folder, 46500, 46300, "minibench", "2026-11-08 00:00 UTC")
            text = weekly_report.resolved_since(now - timedelta(days=7), now, log_dir=folder)
    finally:
        weekly_report._post, weekly_report._metaculus, weekly_report.time.sleep = real
    assert text.startswith("3 resolved; 2 scored, peer scores add up to +64.3, 2 positive"), text
    assert "resolved: 1.46, peer score +49.5" in text and "resolved: 56.5, peer score +14.8" in text, text
    assert "annulled, not scored" in text and "46176" not in text and "46183" not in text and "46500" not in text, text
    assert "| KCAP2.0 answer | Others | Outcome |" in text and "x our weight on the result" in text, text


def test_quick_resolved_check_reads_only_listed_questions_and_market_pulse_by_due_date() -> None:
    import tempfile
    import weekly_report

    now = datetime(2026, 11, 9, 21, 0, tzinfo=timezone.utc)
    posts = {
        45995: {"id": 45995, "group_of_questions": {"questions": [resolved_question(46179, "1.46", "2026-11-04T14:17:00Z", spot=49.5)]}},
        46228: {"id": 46228, "question": resolved_question(46457, "56.5", "2026-11-04T11:39:00Z", spot=14.8)},
        46300: {"id": 46300, "question": resolved_question(46500, None, None)},  # due, not resolved yet
    }
    read = []
    real = weekly_report._post, weekly_report._metaculus, weekly_report.time.sleep
    weekly_report._post = lambda post_id: read.append(post_id) or posts.get(post_id)
    # Only the list of posts the bot forecast has it (MiniBench rounds are not under "minibench").
    weekly_report._metaculus = lambda path, **params: {"results": [{"id": 46228, "actual_resolve_time": "2026-11-04T11:39:00Z"}] if "forecaster_id" in params else []}
    weekly_report.time.sleep = lambda seconds: None
    try:
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            weekly_log(folder, 46179, 45995, "market-pulse-26q4", "2026-11-04 00:00 UTC")
            weekly_log(folder, 46457, 46228, "fall-futureeval-2026", "2026-11-04 00:00 UTC")
            weekly_log(folder, 46500, 46300, "minibench", "2026-11-08 00:00 UTC")
            text = weekly_report.resolved_since(now - timedelta(days=7), now, log_dir=folder, quick=True)
    finally:
        weekly_report._post, weekly_report._metaculus, weekly_report.time.sleep = real
    assert sorted(read) == [45995, 46228], read  # the due MiniBench question is not read: not listed as resolved
    assert text.startswith("2 resolved; 2 scored, peer scores add up to +64.3"), text


def test_resolved_questions_count_from_when_the_result_went_in_not_the_outcome_date() -> None:
    """The 30 Nov 2026 MiniBench round: outcomes dated 10 to 12 Dec, results entered on 13 Dec."""
    import tempfile
    import weekly_report

    now = datetime(2026, 12, 13, 13, 0, tzinfo=timezone.utc)
    late = {**resolved_question(46900, "4.75", "2026-12-12T00:01:00Z", spot=-22.4), "resolution_set_time": "2026-12-13T11:29:17.832426Z"}
    posts = {46900: {"id": 46900, "question": late}}
    real = weekly_report._post, weekly_report._metaculus, weekly_report.time.sleep
    weekly_report._post = posts.get
    weekly_report._metaculus = lambda path, **params: {"results": [{"id": 46900, "actual_resolve_time": "2026-12-12T00:01:00Z", "question": late}] if "forecaster_id" in params else []}
    weekly_report.time.sleep = lambda seconds: None
    try:
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            weekly_log(folder, 46900, 46900, "minibench", "2026-12-12 04:59 UTC")
            for quick in (True, False):
                text = weekly_report.resolved_since(datetime(2026, 12, 12, 0, 14, tzinfo=timezone.utc), now, log_dir=folder, quick=quick)
                assert text.startswith("1 resolved; 1 scored, peer scores add up to -22.4"), (quick, text)
                assert "| 2026-12-13 |" in text, text
    finally:
        weekly_report._post, weekly_report._metaculus, weekly_report.time.sleep = real


def forecast_question(post: int, age_minutes: float = 30, forecasts: int = 1, forecast: bool = True):
    last = datetime.now(timezone.utc) - timedelta(minutes=age_minutes)
    return SimpleNamespace(
        id_of_post=post,
        page_url=f"https://example.org/{post}",
        already_forecasted=forecast,
        timestamp_of_my_last_forecast=last if forecast else None,
        api_json={"question": {"my_forecasts": {"history": [{}] * forecasts}}},
    )


def test_forecast_without_comment_is_forecast_again_once() -> None:
    now = datetime.now(timezone.utc)
    no_comment, has_comment = forecast_question(1), forecast_question(2)
    just_posted, already_retried = forecast_question(3, age_minutes=2), forecast_question(4, forecasts=2)
    questions = [no_comment, has_comment, just_posted, already_retried]
    run_bot.unmark_forecasts_without_comment(questions, {2}, now)
    assert not no_comment.already_forecasted
    assert has_comment.already_forecasted and just_posted.already_forecasted and already_retried.already_forecasted


def test_unreadable_comments_change_nothing() -> None:
    question = forecast_question(1)
    run_bot.unmark_forecasts_without_comment([question], None, datetime.now(timezone.utc))
    run_bot.unmark_forecasts_without_comment([question], set(), datetime.now(timezone.utc))
    assert question.already_forecasted


def options_list(*pairs):
    return forecaster.PredictedOptionList(
        predicted_options=[forecaster.PredictedOption(option_name=n, probability=p) for n, p in pairs]
    )


def test_one_bad_option_list_does_not_sink_the_question() -> None:
    options = ["rounds 1–3", "Decision"]
    good = options_list(("rounds 1-3", 0.6), ("Decision", 0.4))
    exact = options_list(("rounds 1–3", 0.5), ("Decision", 0.5))
    missing_one = options_list(("rounds 1-3", 1.0))
    renamed = options_list(("rounds 1-3", 0.5), ("A decision", 0.5))
    usable = forecaster.usable_option_lists([good, missing_one, exact, renamed], options)
    assert len(usable) == 2
    assert all({o.option_name for o in p.predicted_options} == set(options) for p in usable)


def test_option_lines_are_read_in_the_question_order_without_the_parser() -> None:
    # 27 Nov 2026: the parser read "Option_D: 0.045 / Option_E: 0.025" as Berkshire then Anthropic.
    options = ["SpaceX", "Meta Platforms", "Tesla", "Anthropic", "Berkshire Hathaway"]
    text = "Reasoning: SpaceX leads, Berkshire is far back.\n\nOption_A: 0.52\nOption_B: 0.22\nOption_C: 0.19\nOption_D: 0.045\nOption_E: 0.025"
    read = forecaster.read_final_option_lines(text, options)
    assert {o.option_name: round(o.probability, 3) for o in read.predicted_options} == {
        "SpaceX": 0.52, "Meta Platforms": 0.22, "Tesla": 0.19, "Anthropic": 0.045, "Berkshire Hathaway": 0.025}
    # Names, percentages, bold and an option name with a colon in it.
    named = forecaster.read_final_option_lines("x\n- **Rule: no**: 70%\n- **Yes - soon**: 30%", ["Rule: no", "Yes – soon"])
    assert [(o.option_name, round(o.probability, 2)) for o in named.predicted_options] == [("Rule: no", 0.7), ("Yes – soon", 0.3)]
    assert forecaster.read_final_option_lines("x\nOption A: 1\nOption B: 99", ["45", "46"]).predicted_options[0].probability < 0.02
    # Anything else goes to the parser as before.
    for unreadable in (
        "Option_A: 0.5\nOption_B: 0.5",  # one line short
        "Option_A: 0.5\nOption_B: 0.3\nOption_C: 0.1",  # adds up to 0.9
        "Option_A: 0.5\nOption_B: 0.3\nOption_D: 0.2",  # no C
        "SpaceX: 0.5\nTesla: 0.3\nApple: 0.2",  # not an option
        "Option_A: 0.5\nOption_B: 0.3\nOption_C: 0.2\nThat is my forecast.",
    ):
        assert forecaster.read_final_option_lines(unreadable, ["SpaceX", "Tesla", "Meta"]) is None, unreadable


def test_option_list_falls_back_to_the_parser() -> None:
    import main

    calls = []

    async def parser(self, question, reasoning):
        calls.append(reasoning)
        return options_list(("a", 0.5), ("b", 0.5))

    question = SimpleNamespace(options=["a", "b"])
    bot = object.__new__(forecaster.ClaudeForecaster)
    saved = main.FallTemplateBot2026._parse_option_list
    main.FallTemplateBot2026._parse_option_list = parser
    try:
        read = asyncio.run(bot._parse_option_list(question, "Option_A: 0.8\nOption_B: 0.2"))
        assert [o.probability for o in read.predicted_options] == [0.8, 0.2] and not calls
        asyncio.run(bot._parse_option_list(question, "a gets about 80%"))
        assert calls == ["a gets about 80%"]
    finally:
        main.FallTemplateBot2026._parse_option_list = saved


def test_parser_no_longer_refuses_a_decided_question() -> None:
    bot = object.__new__(forecaster.ClaudeForecaster)
    assert bot._create_resolved_question_parsing_message() == ""


def test_stalled_news_call_fails_within_its_limit() -> None:
    import evidence

    async def stalled(question):
        await asyncio.sleep(3600)

    async def no_queries(question):
        return []

    async def empty(queries, sites=None):
        return ""

    real = evidence.asknews_articles, evidence.make_search_queries, evidence.market_evidence, evidence.ASKNEWS_TIMEOUT_SECONDS
    evidence.asknews_articles, evidence.make_search_queries, evidence.market_evidence = stalled, no_queries, empty
    evidence.ASKNEWS_TIMEOUT_SECONDS = 0.05
    try:
        assert asyncio.run(asyncio.wait_for(evidence.gather_evidence(None), 2)) == ("", "")
    finally:
        evidence.asknews_articles, evidence.make_search_queries, evidence.market_evidence, evidence.ASKNEWS_TIMEOUT_SECONDS = real


def test_stalled_evidence_does_not_stop_the_research() -> None:
    async def stalled(question, sources=None):
        await asyncio.sleep(3600)

    real = forecaster.gather_evidence, forecaster.EVIDENCE_TIMEOUT_SECONDS
    forecaster.gather_evidence, forecaster.EVIDENCE_TIMEOUT_SECONDS = stalled, 0.05
    try:
        bot = object.__new__(forecaster.ClaudeForecaster)
        q = SimpleNamespace(id_of_question=None, id_of_post=None, page_url="x", api_json={})
        assert asyncio.run(bot._collect_evidence(q)) == ("", "")
        assert bot._sources(q)["evidence"].startswith("failed: TimeoutError")  # and the log says so
    finally:
        forecaster.gather_evidence, forecaster.EVIDENCE_TIMEOUT_SECONDS = real


def test_each_evidence_source_records_whether_it_answered() -> None:
    import evidence

    async def two_articles(question):
        return "- 2026-12-01: a. [source](u)\n- 2026-11-30: b. [source](u)"

    async def wallet_empty(question):
        raise RuntimeError("wallet empty")

    async def one_query(question):
        return ["q"]

    def _kalshi(query):
        return ["- Kalshi: x"]

    def _polymarket(query):
        raise ConnectionError("down")

    def _manifold(query):
        return []

    names = ("asknews_articles", "make_search_queries", "_kalshi", "_polymarket", "_manifold")
    real = {n: getattr(evidence, n) for n in names}
    real_key = os.environ.pop("ASKNEWS_API_KEY", None), os.environ.pop("ASKNEWS_CLIENT_ID", None)
    stubs = {"asknews_articles": two_articles, "make_search_queries": one_query, "_kalshi": _kalshi,
             "_polymarket": _polymarket, "_manifold": _manifold}
    for n, f in stubs.items():
        setattr(evidence, n, f)
    try:
        sources: dict = {}
        news, markets = asyncio.run(evidence.gather_evidence(None, sources))
        assert news.count("\n") == 1 and "Kalshi" in markets
        assert sources == {"news": "ok", "news_articles": 2, "markets": {
            "kalshi": "ok", "polymarket": "failed: ConnectionError: down", "manifold": "empty"}}
        evidence.asknews_articles = wallet_empty
        sources = {}
        asyncio.run(evidence.gather_evidence(None, sources))
        assert sources["news"] == "failed: RuntimeError: wallet empty" and sources["news_articles"] == 0
        evidence.asknews_articles = real["asknews_articles"]  # without a key it returns nothing
        sources = {}
        asyncio.run(evidence.gather_evidence(None, sources))
        assert sources["news"] == "off"
        news, markets = asyncio.run(evidence.gather_evidence(None))  # callers without a record still work
        assert news == "" and markets.endswith("- Kalshi: x")
    finally:
        for n, f in real.items():
            setattr(evidence, n, f)
        for name, value in zip(("ASKNEWS_API_KEY", "ASKNEWS_CLIENT_ID"), real_key):
            if value is not None:
                os.environ[name] = value


def test_log_records_research_reports_failures_and_web_searches() -> None:
    bot = run_bot.make_bot("question", publish=False)
    q = SimpleNamespace(id_of_question=7, id_of_post=None, page_url="u", question_text="x", resolution_criteria="",
                        fine_print="", background_info="", close_time=None, scheduled_resolution_time=None)

    async def short(prompt):
        return "too short"

    async def research_once():
        collected = asyncio.get_running_loop().create_future()
        collected.set_result(("", ""))
        bot._evidence_by_question["7"] = collected  # evidence already collected
        bot._sources(q)["news"] = "ok"
        bot.get_llm("researcher", "llm").invoke = short
        try:
            await bot.run_research(q)
        except ValueError:
            return
        raise AssertionError("short research should fail")

    asyncio.run(research_once())
    collections = [SimpleNamespace(research_report="report"), SimpleNamespace(research_report=None)]
    usage = [{"purpose": "research", "web_searches": 3}, {"purpose": "research", "web_searches": 2},
             {"purpose": "forecast", "web_searches": 9}]
    record = bot.source_record("7", collections, usage)
    assert record["news"] == "ok" and record["research_errors"][0].startswith("failed: ValueError: Research too short")
    assert (record["research_reports"], record["research_reports_wanted"], record["web_searches"]) == (1, 2, 5)
    again = bot.source_record("7", [], [])  # taken once logged, so a later forecast starts afresh
    assert again["research_reports"] == 0 and "news" not in again


def test_weekly_report_marks_a_research_source_that_answered_nowhere() -> None:
    import tempfile
    import weekly_report

    def log(folder, name, started, sources=None):
        entry = {"started_at": started.isoformat()}
        if sources is not None:
            entry["sources"] = sources
        day = Path(folder) / started.strftime("%Y-%m-%d")
        day.mkdir(exist_ok=True)
        (day / name).write_text(json.dumps(entry), encoding="utf-8")

    now = datetime(2026, 12, 9, 6, tzinfo=timezone.utc)
    dead = {"news": "failed: RuntimeError: wallet empty", "news_articles": 0, "baseline": "none",
            "markets": {"kalshi": "ok", "polymarket": "failed: ConnectionError: down"},
            "research_reports": 2, "research_reports_wanted": 2, "web_searches": 4}
    with tempfile.TemporaryDirectory() as folder:
        log(folder, "a.json", now - timedelta(days=1), dead)
        log(folder, "b.json", now - timedelta(days=2), {**dead, "news": "empty", "baseline": "ok", "research_reports": 1,
                                                      "research_errors": ["failed: TimeoutError: research call"], "web_searches": 0})
        log(folder, "c.json", now - timedelta(days=3))  # from before source checks
        log(folder, "d.json", now - timedelta(days=8), {**dead, "news": "ok"})  # last week
        text = weekly_report.research_sources(now - timedelta(days=7), log_dir=Path(folder))
        assert text.startswith("2 questions logged with source checks (1 older logs without them not counted)."), text
        assert "STOPPED: AskNews news answered on none of the 2 questions (empty 1, failed 1)" in text and "wallet empty" in text
        assert "STOPPED: Polymarket markets answered on none" in text and "Kalshi markets: ok 2." in text
        assert "Statistical baseline: 1 of 2" in text
        assert "Research reports: all came back on 1 of 2. 1 questions had fewer (last error: TimeoutError: research call)." in text
        assert "Web search: used on 1 of 2 questions (4 searches)." in text
        healthy = {**dead, "news": "ok", "markets": {"kalshi": "empty", "metaculus": "empty"}}  # logs up to 7 Dec
        log(folder, "a.json", now - timedelta(days=1), healthy)
        log(folder, "b.json", now - timedelta(days=2), {**healthy, "news": "off", "web_searches": 0})
        text = weekly_report.research_sources(now - timedelta(days=7), log_dir=Path(folder))
        assert "STOPPED" not in text and "AskNews news: ok 1, off 1." in text, text
        assert "etaculus" not in text, text
    with tempfile.TemporaryDirectory() as folder:
        assert weekly_report.research_sources(now, log_dir=Path(folder)) == "No question logs with source checks yet."


def test_timeout_kills_a_call_and_its_children() -> None:
    from claude_code_llm import ClaudeCodeLlm

    if sys.platform == "win32":  # the live bot runs on Linux, and Windows has no process groups
        print("skip test_timeout_kills_a_call_and_its_children on Windows")
        return
    # A child process that keeps the output pipes open and outlives its parent is what can hang wait().
    llm = ClaudeCodeLlm(timeout=1)
    code = "import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)']); time.sleep(300)"
    llm._build_args = lambda system_prompt, model: [sys.executable, "-c", code]

    async def attempt():
        await asyncio.wait_for(llm._run_once("hello", "system", "opus"), 60)

    started = datetime.now(timezone.utc)
    try:
        asyncio.run(attempt())
    except TimeoutError as e:
        assert "timed out after 1s" in str(e), e
    else:
        raise AssertionError("expected a timeout")
    assert (datetime.now(timezone.utc) - started).total_seconds() < 45


def test_a_timeout_says_what_the_raw_data_tool_was_doing() -> None:
    import tempfile

    import claude_code_llm

    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "fetches.jsonl"
        assert claude_code_llm.describe_fetches(str(path)) == ""  # nothing fetched
        rows = [{"url": "https://a.org/x", "seconds": 1.5, "error": None}, {"url": "https://slow.ro/y", "seconds": 40.0, "error": "x"}]
        path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
        said = claude_code_llm.describe_fetches(str(path))
    assert "2 raw-data fetches took 4" in said and "1 failed" in said and "slowest 40.0s at slow.ro" in said, said


PERCENTILES = (1, 5, 10, 20, 30, 40, 50, 60, 70, 80, 90, 95, 99)
SWISS_REGIONS = SimpleNamespace(lower_bound=1.5, upper_bound=25.5, open_lower_bound=True, open_upper_bound=True, zero_point=None, cdf_size=25)


def combined(values: tuple[float, ...]) -> list[float]:
    """CDF of two copies of a forecast combined the way the library combines forecasts."""
    from forecasting_tools import NumericDistribution, Percentile
    from forecasting_tools.data_models.numeric_report import NumericReport

    raw = [Percentile(percentile=p / 100, value=v) for p, v in zip(PERCENTILES, values)]
    member = forecaster.keep_values_increasing(NumericDistribution.from_question(raw, SWISS_REGIONS))
    assert [p.value for p in member.declared_percentiles] == sorted(p.value for p in member.declared_percentiles)
    final = asyncio.run(NumericReport.aggregate_predictions([member, member], SWISS_REGIONS))
    return [p.percentile for p in final.get_cdf()]


def test_values_beyond_a_bound_stay_in_order() -> None:
    # One of the forecasts on question 46337 that failed two passes on 4 Nov 2026.
    cdf = combined((0, 0, 1, 1.5, 2, 2.6, 3, 3.6, 4.5, 6, 8.5, 11, 17))
    assert abs(cdf[0] - 0.2) < 0.01, cdf[0]  # percentile 20 sits on the lower bound
    cdf = combined((2, 3, 4, 5, 6, 8, 10, 13, 18, 26, 30, 30, 30))
    assert abs(cdf[-1] - (0.7 + 0.1 * 7.5 / 8)) < 0.01, cdf[-1]  # 25.5 is 7.5 of the 8 from 18 to 26


def test_each_forecast_is_put_in_order_before_combining() -> None:
    from forecasting_tools import NumericDistribution, Percentile

    raw = [Percentile(percentile=p / 100, value=v) for p, v in zip(PERCENTILES, (0, 0, 1, 1.5, 2, 2.6, 3, 3.6, 4.5, 6, 8.5, 11, 17))]
    member = NumericDistribution.from_question(raw, SWISS_REGIONS)

    async def make(self, question, research):
        return forecaster.ReasonedPrediction(prediction_value=member, reasoning="why")

    parent = forecaster.FallTemplateBot2026
    real = parent._make_prediction
    parent._make_prediction = make
    try:
        bot = object.__new__(forecaster.ClaudeForecaster)
        result = asyncio.run(bot._make_prediction(None, ""))
    finally:
        parent._make_prediction = real
    values = [p.value for p in result.prediction_value.declared_percentiles]
    assert values == sorted(values) and result.reasoning == "why", values


def test_forecast_already_in_order_is_left_alone() -> None:
    from forecasting_tools import NumericDistribution, Percentile

    raw = [Percentile(percentile=p / 100, value=v) for p, v in zip(PERCENTILES, (0, 0, 2, 3, 4, 5, 6, 7, 8, 9, 10, 30, 30))]
    member = NumericDistribution.from_question(raw, SWISS_REGIONS)
    assert forecaster.keep_values_increasing(member) is member


def numeric_question(slug: str = "fall-futureeval-2026", **bounds):
    from forecasting_tools import NumericQuestion

    fields = {"upper_bound": 100.0, "lower_bound": 0.0, "open_lower_bound": True, "open_upper_bound": True, **bounds}
    return NumericQuestion(question_text="How many?", tournament_slugs=[slug], **fields)


def combined_forecast(question, values: tuple[float, ...]):
    """Two copies of one forecast, combined by the bot as it would be submitted."""
    from forecasting_tools import NumericDistribution, Percentile

    raw = [Percentile(percentile=p / 100, value=v) for p, v in zip(PERCENTILES, values)]
    member = NumericDistribution.from_question(raw, question)
    bot = object.__new__(forecaster.ClaudeForecaster)
    return asyncio.run(bot._aggregate_predictions([member, member], question))


def cdf_location(cdf, height: float) -> float:
    """Where on the question's 0-to-1 axis the CDF reaches height."""
    import numpy as np

    heights = [p.percentile for p in cdf]
    return float(np.interp(height, heights, np.linspace(0, 1, len(heights))))


def test_numeric_forecasts_are_widened_by_side_around_their_median() -> None:
    values = (20, 28, 32, 37, 41, 44, 47, 50, 53, 57, 62, 66, 75)
    kept = combined_forecast(numeric_question("market-pulse-26q4"), values).get_cdf()
    widened = combined_forecast(numeric_question(), values).get_cdf()  # passes the library's checks
    median = cdf_location(kept, 0.5)
    assert abs(cdf_location(widened, 0.5) - median) < 0.002
    for height, factor in ((0.1, forecaster.NUMERIC_WIDEN_BELOW), (0.25, forecaster.NUMERIC_WIDEN_BELOW),
                           (0.75, forecaster.NUMERIC_WIDEN_ABOVE), (0.9, forecaster.NUMERIC_WIDEN_ABOVE)):
        stretch = (cdf_location(widened, height) - median) / (cdf_location(kept, height) - median)
        assert abs(stretch - factor) < 0.02, (height, stretch)
    assert forecaster.NUMERIC_WIDEN_ABOVE > forecaster.NUMERIC_WIDEN_BELOW == 1  # only the upper tail moves
    from forecasting_tools import NumericDistribution, Percentile

    question = numeric_question("market-pulse-26q4")
    member = NumericDistribution.from_question([Percentile(percentile=p / 100, value=v) for p, v in zip(PERCENTILES, values)], question)
    for below, above in ((1.1, 1.1), (1.3, 1.0)):  # either side can stretch on its own
        both = forecaster.widen_distribution(member, below, above).get_cdf()
        for height, factor in ((0.1, below), (0.9, above)):
            stretch = (cdf_location(both, height) - median) / (cdf_location(kept, height) - median)
            assert abs(stretch - factor) < 0.02, (below, above, height, stretch)
    assert forecaster.widen_distribution(member, 1, 1) is member


def test_widening_keeps_closed_bounds_and_works_on_log_and_discrete_questions() -> None:
    closed = combined_forecast(numeric_question(open_lower_bound=False, open_upper_bound=False), (2, 4, 6, 10, 14, 18, 22, 26, 30, 36, 44, 52, 70)).get_cdf()
    assert closed[0].percentile == 0 and closed[-1].percentile == 1
    log_question = numeric_question(lower_bound=1.0, upper_bound=1000.0, zero_point=0.0)
    values = (3, 6, 9, 15, 22, 30, 40, 52, 68, 90, 130, 170, 300)
    kept = combined_forecast(numeric_question("animal-futures", lower_bound=1.0, upper_bound=1000.0, zero_point=0.0), values).get_cdf()
    widened = combined_forecast(log_question, values).get_cdf()
    median = cdf_location(kept, 0.5)
    for height, factor in ((0.1, forecaster.NUMERIC_WIDEN_BELOW), (0.9, forecaster.NUMERIC_WIDEN_ABOVE)):
        stretch = (cdf_location(widened, height) - median) / (cdf_location(kept, height) - median)
        assert abs(stretch - factor) < 0.02, (height, stretch)  # in log terms, on the question's own axis
    from forecasting_tools import DiscreteQuestion

    discrete = DiscreteQuestion(question_text="How many?", tournament_slugs=["minibench"], lower_bound=1.5, upper_bound=25.5,
                                open_lower_bound=True, open_upper_bound=True, cdf_size=25)
    cdf = combined_forecast(discrete, (2, 3, 4, 5, 6, 8, 10, 13, 18, 22, 24, 25, 30)).get_cdf()
    assert len(cdf) == 25


def test_only_futureeval_and_minibench_numeric_questions_are_widened() -> None:
    from forecasting_tools import BinaryQuestion

    assert forecaster.widens(numeric_question("fall-futureeval-2026")) and forecaster.widens(numeric_question("minibench"))
    assert forecaster.widens(numeric_question("spring-futureeval-2027"))  # the next season's slug, if it follows the pattern
    assert not forecaster.widens(numeric_question("market-pulse-26q4")) and not forecaster.widens(numeric_question("animal-futures"))
    assert not forecaster.widens(BinaryQuestion(question_text="Will it?", tournament_slugs=["fall-futureeval-2026"]))


def test_multiple_choice_forecasts_are_sharpened_in_futureeval_and_minibench_only() -> None:
    from forecasting_tools import MultipleChoiceQuestion

    from calibration import sharpen_options, sharpen_probs

    p = [0.5, 0.3, 0.15, 0.05]
    q = sharpen_probs(p, 1.5)
    assert abs(sum(q) - 1) < 1e-9 and q[0] > p[0] and q[-1] < p[-1]  # weight moves to the likelier options
    assert abs(q[0] / q[1] - (p[0] / p[1]) ** 1.5) < 1e-9  # odds between any two options go to the power
    assert sharpen_probs(p, 1) == p and sharpen_probs([0.25] * 4, 1.5) == [0.25] * 4  # equal odds stay equal
    member = options_list(("rounds 1-3", 0.55), ("Decision", 0.4), ("Draw", 0.05))
    assert sharpen_options(member, 1) is member

    def submitted(slug: str) -> dict:
        question = MultipleChoiceQuestion(question_text="Who wins?", options=["rounds 1–3", "Decision", "Draw"], tournament_slugs=[slug])
        bot = object.__new__(forecaster.ClaudeForecaster)
        result = asyncio.run(bot._aggregate_predictions([member, member], question))
        return {o.option_name: o.probability for o in result.predicted_options}

    for slug in ("fall-futureeval-2026", "minibench", "spring-futureeval-2027"):
        sharpened = submitted(slug)
        assert list(sharpened) == ["rounds 1–3", "Decision", "Draw"]  # the question's own option names
        expected = sharpen_probs([0.55, 0.4, 0.05], forecaster.MC_SHARPEN)
        assert all(abs(sharpened[n] - max(e, 0.01) / sum(max(x, 0.01) for x in expected)) < 0.002 for n, e in zip(sharpened, expected)), sharpened
        assert sharpened["rounds 1–3"] > 0.56 and min(sharpened.values()) >= 0.0099  # the 1% floor still holds
    for slug in ("market-pulse-26q4", "animal-futures"):
        kept = submitted(slug)
        assert abs(kept["rounds 1–3"] - 0.55) < 1e-6 and abs(kept["Draw"] - 0.05) < 1e-6, (slug, kept)
    assert forecaster.MC_SHARPEN > 1
    assert not forecaster.sharpens(numeric_question("fall-futureeval-2026"))


def test_yes_no_forecasts_are_left_as_they_are_in_futureeval_and_minibench_only() -> None:
    from forecasting_tools import BinaryQuestion

    from calibration import BINARY_SHRINK, CLIP, shrink_binary

    def submitted(slug: str, members: list[float]) -> float:
        question = BinaryQuestion(question_text="Will it?", tournament_slugs=[slug])
        bot = object.__new__(forecaster.ClaudeForecaster)
        return asyncio.run(bot._aggregate_predictions(members, question))

    assert forecaster.TUNED_BINARY_SHRINK == 1 and BINARY_SHRINK < 1
    for slug in ("fall-futureeval-2026", "minibench", "spring-futureeval-2027"):
        assert abs(submitted(slug, [0.85, 0.9, 0.95]) - 0.9) < 1e-9  # the median, unchanged
        assert submitted(slug, [0.996, 0.997, 0.999]) == CLIP[1] and submitted(slug, [0.001, 0.002, 0.004]) == CLIP[0]
    for slug in ("animal-futures", "market-pulse-26q4"):
        assert submitted(slug, [0.85, 0.9, 0.95]) == shrink_binary(0.9, BINARY_SHRINK) < 0.86  # still pulled towards 50%


def both_reports_bot(research_for, seen: list):
    """A bot whose research and forecasts are stubs, to test how the two reports are shared."""
    bot = object.__new__(forecaster.ClaudeForecaster)
    bot.research_reports_per_question, bot.predictions_per_research_report = 2, 3
    bot._research_by_question, bot._reports_by_question = {}, {}
    calls = iter(research_for)

    async def run_research(question):
        delay, text = next(calls)
        await asyncio.sleep(delay)
        if text is None:
            raise ValueError("Research too short to use")
        return text

    async def make_prediction(question, research):
        seen.append(research)
        return forecaster.ReasonedPrediction(prediction_value=0.4, reasoning="why")

    async def notepad(question):
        return SimpleNamespace(total_research_reports_attempted=0, total_predictions_attempted=0)

    async def no_summary(question, research):
        return ""

    bot.run_research, bot._make_prediction, bot._get_notepad, bot.summarize_research = run_research, make_prediction, notepad, no_summary
    return bot


def test_yes_no_forecasts_each_read_both_research_reports() -> None:
    from forecasting_tools import BinaryQuestion

    question = BinaryQuestion(question_text="Will it?", id_of_question=7, page_url="https://example.org/7")
    seen: list[str] = []
    bot = both_reports_bot([(0.05, "Report A: 13 regions."), (0.0, "Report B: the source shows 0.")], seen)

    async def both():
        return await asyncio.gather(*[bot._research_and_make_predictions(question) for _ in range(2)])

    collections = asyncio.run(both())
    assert len(seen) == 6 and len(set(seen)) == 1, seen
    assert "Report A" in seen[0] and "Report B" in seen[0] and "2 of 2" in seen[0], seen[0]
    assert sorted(c.research_report for c in collections) == ["Report A: 13 regions.", "Report B: the source shows 0."]
    assert len(bot._research_by_question["7"]) == 2


def test_one_failed_report_leaves_the_other_forecasting_on_its_own() -> None:
    from forecasting_tools import BinaryQuestion

    question = BinaryQuestion(question_text="Will it?", id_of_question=8, page_url="https://example.org/8")
    seen: list[str] = []
    bot = both_reports_bot([(0.0, None), (0.05, "Report B: the source shows 0.")], seen)

    async def both():
        return await asyncio.gather(*[bot._research_and_make_predictions(question) for _ in range(2)], return_exceptions=True)

    first, second = asyncio.run(both())
    assert isinstance(first, ValueError), first
    assert seen == ["Report B: the source shows 0."] * 3, seen


def test_numeric_forecasts_still_read_one_report_each() -> None:
    from forecasting_tools import NumericQuestion

    calls = []
    parent = forecaster.FallTemplateBot2026
    real = parent._research_and_make_predictions

    async def one_report(self, question):
        calls.append(question)
        return SimpleNamespace(research_report="one")

    parent._research_and_make_predictions = one_report
    try:
        bot = both_reports_bot([], [])
        numeric = object.__new__(NumericQuestion)
        object.__setattr__(numeric, "__dict__", {"id_of_question": 9, "id_of_post": None, "page_url": "x"})
        asyncio.run(bot._research_and_make_predictions(numeric))
    finally:
        parent._research_and_make_predictions = real
    assert len(calls) == 1 and bot._reports_by_question == {}


def test_seasonal_note_goes_to_numeric_research_only() -> None:
    from forecasting_tools import BinaryQuestion, DiscreteQuestion, MultipleChoiceQuestion, NumericQuestion

    bot = object.__new__(forecaster.ClaudeForecaster)
    for kind in (NumericQuestion, DiscreteQuestion):
        assert bot.research_notes(object.__new__(kind)) == forecaster.SEASONAL_NOTE
    for kind in (BinaryQuestion, MultipleChoiceQuestion):
        assert bot.research_notes(object.__new__(kind)) == ""
    bot.research_note = "\n\nShadow note."  # shadow runs keep the live note and add their own
    assert bot.research_notes(object.__new__(NumericQuestion)) == forecaster.SEASONAL_NOTE + "\n\nShadow note."


def test_group_post_url_gives_each_subquestion() -> None:
    client = SimpleNamespace(get_question_by_url=lambda url, group_question_mode: ["a", "b"] if "group" in url else "c")
    assert run_bot.questions_at(client, ["x/group", "x/single"]) == ["a", "b", "c"]


def test_live_researcher_has_the_raw_data_tool() -> None:
    import forecaster

    for mode, publish in (("tournament", True), ("rescue", True), ("question", False)):
        bot = run_bot.make_bot(mode, publish)
        researcher = bot.get_llm("researcher", "llm")
        assert researcher.raw_data and bot.research_note == forecaster.RAW_DATA_NOTE
        assert "--mcp-config" in researcher._build_args("system", "opus")
        assert not bot.get_llm("default", "llm").raw_data  # forecasters only read the research


def test_binary_framings_are_off_live_and_rotate_per_question_when_on() -> None:
    import forecaster

    bot = forecaster.ClaudeForecaster(llms=forecaster.build_llms(), publish_reports_to_metaculus=False)
    a = SimpleNamespace(id_of_question=1, id_of_post=None, page_url="a")
    b = SimpleNamespace(id_of_question=2, id_of_post=None, page_url="b")
    assert bot._next_binary_framing(a) == ""  # live: the prompt is unchanged
    bot.binary_framings = forecaster.BINARY_FRAMINGS
    first = [bot._next_binary_framing(a) for _ in range(4)]
    assert ["outside view" in first[0], "inside view" in first[1], "devil's advocate" in first[2]] == [True, True, True]
    assert first[3] == first[0]
    assert "outside view" in bot._next_binary_framing(b)  # each question starts from the first


def test_numeric_framings_are_off_live_and_give_each_forecast_its_own_approach_when_on() -> None:
    bot = forecaster.ClaudeForecaster(llms=forecaster.build_llms(), publish_reports_to_metaculus=False)
    prompts = []

    async def capture(question, prompt):
        prompts.append(prompt)

    bot._numeric_prompt_to_forecast = capture
    question = numeric_question()
    asyncio.run(bot._run_forecast_on_numeric(question, "research"))
    assert "Approach for this forecast" not in prompts[0]  # live: the prompt is unchanged
    bot.numeric_framings = forecaster.NUMERIC_FRAMINGS

    async def three():  # as the backtest asks: all at once, each takes the next approach in turn
        await asyncio.gather(*[bot._run_forecast_on_numeric(question, "research") for _ in range(3)])

    asyncio.run(three())
    assert ["outside view" in prompts[1], "trend" in prompts[2], "devil's advocate" in prompts[3]] == [True, True, True]
    assert all(p.count("Approach for this forecast") == 1 for p in prompts[1:])


def test_weekly_report_judges_the_half_by_place_not_by_metaculus_rank() -> None:
    """Metaculus's rank counts tied scores once, so it runs well short of the number of forecasters
    (Main on 13 Nov 2026: rank 212 with 263 ahead of us out of 490, bottom half)."""
    import weekly_report

    # 6 forecasters, two pairs tied: ranks 1, 2, 2, 3, 3, 4. Ours is rank 3 but 3 forecasters are ahead.
    entries = [{"score": s, "rank": r} for s, r in ((90, 1), (50, 2), (50, 2), (20, 3), (20, 3), (5, 4))]
    ours = entries[3]
    assert weekly_report.leaderboard_position(entries, ours) == (4, "BOTTOM half")
    assert weekly_report.leaderboard_position(entries, entries[1]) == (2, "TOP half")
    assert weekly_report.leaderboard_position(entries, entries[0]) == (1, "TOP half")


def test_date_forecast_wholly_past_an_open_bound_is_kept_not_refused() -> None:
    import main
    from forecasting_tools import DateQuestion, NumericDistribution, Percentile

    def question(open_upper: bool) -> DateQuestion:
        return DateQuestion(question_text="When will The Winds of Winter be released?",
                            lower_bound=datetime(2024, 8, 21, tzinfo=timezone.utc), upper_bound=datetime(2026, 12, 31, tzinfo=timezone.utc),
                            open_lower_bound=False, open_upper_bound=open_upper)

    levels = [0.1, 0.2, 0.4, 0.6, 0.8, 0.9]
    # One of the forward test's refused forecasts (27552, 16 Nov): every percentile after the range ends.
    late = [Percentile(percentile=p, value=v) for p, v in zip(levels, [1828828800, 1867017600, 1948579200, 2064268800, 2272147200, 2524608000])]
    try:
        NumericDistribution.from_question(late, question(True))
        raise AssertionError("the library now accepts this; the workaround may be unnecessary")
    except ValueError as error:
        assert "within the range of the question" in str(error)
    kept = main.date_distribution(late, question(True))
    upper = question(True).upper_bound.timestamp()
    at_bound = [p for p in kept.declared_percentiles if p.value == upper]
    assert len(at_bound) == 1 and abs(at_bound[0].percentile - 0.021) < 0.002  # its own chance of release by the end
    assert all(upper < p.value <= upper + 0.2 * (upper - question(True).lower_bound.timestamp()) for p in kept.declared_percentiles if p.value != upper)
    assert kept.get_cdf()[-1].percentile < 0.05  # almost everything past the end, as forecast
    # A forecast inside the range is untouched, and a closed bound still refuses.
    inside = [Percentile(percentile=p, value=1730000000 + i * 8e6) for i, p in enumerate(levels)]
    assert main.date_distribution(inside, question(True)).declared_percentiles == NumericDistribution.from_question(inside, question(True)).declared_percentiles
    try:
        main.date_distribution(late, question(False))
        raise AssertionError("a closed bound should still refuse")
    except ValueError as error:
        assert "within the range of the question" in str(error)


def _synthetic_bars(last: datetime, count: int, seed: int, start_price: float = 100.0, daily_vol: float = 0.02):
    """`count` NYSE trading days of a random walk ending on `last`, with highs above the closes."""
    import numpy as np
    import numeric_baseline as nb
    days = nb.trading_days((last - timedelta(days=int(count * 1.6) + 30)).date(), last.date())[-count:]
    rng = np.random.default_rng(seed)
    closes = start_price * np.exp(np.cumsum(rng.normal(0, daily_vol, len(days))))
    highs = closes * np.exp(np.abs(rng.normal(0, daily_vol / 2, len(days))))
    return days, closes, highs


def test_period_baselines_count_nyse_trading_days() -> None:
    from datetime import date
    import numeric_baseline as nb
    # Market Pulse 26Q4's last three periods: Thanksgiving, then a full fortnight, then Christmas and New Year.
    assert len(nb.trading_days(date(2026, 11, 23), date(2026, 12, 4))) == 9
    assert len(nb.trading_days(date(2026, 12, 7), date(2026, 12, 18))) == 10
    assert len(nb.trading_days(date(2026, 12, 21), date(2027, 1, 1))) == 8
    h = nb.nyse_holidays(2026)
    assert {date(2026, 4, 3), date(2026, 7, 3), date(2026, 11, 26), date(2026, 12, 25)} <= h  # Good Friday, 4 July on a Saturday
    assert date(2026, 11, 27) not in h  # a half day still trades
    assert date(2021, 12, 31) not in nb.nyse_holidays(2021) | nb.nyse_holidays(2022)  # New Year 2022 fell on a Saturday


def test_period_baseline_mappings_are_checked() -> None:
    import numeric_baseline as nb
    gap = {"source": "yahoo", "kind": "return_difference", "symbol": "NQ=F", "symbol_b": "ES=F", "start_date": "2026-11-23", "end_date": "2026-12-04"}
    assert nb.valid_mapping(gap)
    assert not nb.valid_mapping(gap | {"symbol_b": "NQ=F"})
    assert not nb.valid_mapping(gap | {"start_date": "2026-12-05"})  # after the end
    assert not nb.valid_mapping(gap | {"end_date": "2027-06-01"})  # far too long for a period
    assert not nb.valid_mapping(gap | {"start_date": "23 Nov"})
    assert nb.valid_mapping({"source": "yahoo", "kind": "period_high", "symbol": "^VIX", "start_date": "2026-11-23", "end_date": "2026-12-04"})
    assert not nb.valid_mapping({"source": "yahoo", "kind": "period_low", "symbol": "^VIX", "start_date": "2026-11-23", "end_date": "2026-12-04"})
    assert nb.valid_mapping({"source": "yahoo", "symbol": "NVDA", "target_date": "2026-12-31"})  # the level kind as before
    assert nb.valid_mapping({"source": "fred", "series_id": "DGS10", "target_date": "2026-12-04", "transform": "level"})
    assert not nb.valid_mapping({"source": None})


def test_return_gap_baseline_before_and_during_the_period() -> None:
    from datetime import date
    import numpy as np
    import numeric_baseline as nb
    # Before the period: the weekend before 23 Nov, last close Friday 20 Nov.
    days, a, _ = _synthetic_bars(datetime(2026, 11, 20), 800, seed=1)
    _, b, _ = _synthetic_bars(datetime(2026, 11, 20), 800, seed=2)
    before = nb.return_gap_percentiles(days, a, b, date(2026, 11, 23), date(2026, 12, 4), method="demeaned")
    assert before["left"] == before["trading_days"] == 9 and before["realised"] is None
    assert np.all(np.diff(before["values"]) > 0) and abs(before["values"][3]) < 1.5  # same volatility, drift removed
    # Two days in (23 and 24 Nov): P0 is the close on Friday 20 Nov, 7 trading days are left.
    days2, a2, _ = _synthetic_bars(datetime(2026, 11, 24), 800, seed=1)
    _, b2, _ = _synthetic_bars(datetime(2026, 11, 24), 800, seed=2)
    p0 = days2.index(date(2026, 11, 20))
    during = nb.return_gap_percentiles(days2, a2, b2, date(2026, 11, 23), date(2026, 12, 4), method="demeaned")
    assert during["left"] == 7
    assert np.allclose(during["realised"], (100 * (a2[-1] / a2[p0] - 1), 100 * (b2[-1] / b2[p0] - 1)))
    gap_so_far = during["realised"][0] - during["realised"][1]
    assert during["values"][0] < gap_so_far < during["values"][-1]
    # Nothing to forecast once the period is over, and too short a history gives no baseline.
    assert nb.return_gap_percentiles(days2, a2, b2, date(2026, 11, 9), date(2026, 11, 20)) is None
    assert nb.return_gap_percentiles(days[-200:], a[-200:], b[-200:], date(2026, 11, 23), date(2026, 12, 4)) is None


def test_period_high_baseline_keeps_the_high_already_reached() -> None:
    from datetime import date
    import numpy as np
    import numeric_baseline as nb
    days, closes, highs = _synthetic_bars(datetime(2026, 11, 20), 2500, seed=3, start_price=20.0, daily_vol=0.06)
    before = nb.period_high_percentiles(days, closes, highs, date(2026, 11, 23), date(2026, 12, 4), method="level")
    assert before["wait"] == 0 and before["left"] == 9 and before["reached"] is None
    assert np.all(np.diff(before["values"]) >= 0)
    # Started earlier in the week of 16 Nov: 15 to 17 Nov are waited out first.
    early = nb.period_high_percentiles(days[:-3], closes[:-3], highs[:-3], date(2026, 11, 23), date(2026, 12, 4), method="raw")
    assert early["wait"] == 3
    days2, closes2, highs2 = _synthetic_bars(datetime(2026, 11, 25), 2500, seed=3, start_price=20.0, daily_vol=0.06)
    highs2[-2] = closes2[-1] * 3  # a spike on 24 Nov
    during = nb.period_high_percentiles(days2, closes2, highs2, date(2026, 11, 23), date(2026, 12, 4), method="level")
    assert during["reached"] == highs2[-2] and during["left"] == 6
    assert np.all(during["values"] >= highs2[-2] - 1e-9)


def test_statistical_baseline_answers_the_period_kinds() -> None:
    import asyncio
    import numeric_baseline as nb
    from forecasting_tools import NumericQuestion
    days, a, highs = _synthetic_bars(datetime(2026, 11, 20), 800, seed=4)
    _, b, _ = _synthetic_bars(datetime(2026, 11, 20), 800, seed=5)
    bars = {"NQ=F": (days, a, highs), "ES=F": (days, b, highs), "^VIX": (days, a / 5, highs / 5)}
    question = NumericQuestion(question_text="How much will Nasdaq-100 Futures total price returns exceed S&P 500 Futures in these biweekly periods of Q4 2026? (Nov 23 - Dec 4)",
                               upper_bound=5, lower_bound=-5, open_lower_bound=True, open_upper_bound=True)
    mapped = {"gap": {"source": "yahoo", "kind": "return_difference", "symbol": "NQ=F", "symbol_b": "ES=F", "start_date": "2026-11-23", "end_date": "2026-12-04"},
              "high": {"source": "yahoo", "kind": "period_high", "symbol": "^VIX", "start_date": "2026-11-23", "end_date": "2026-12-04"}}
    real_map, real_bars = nb._map_to_series, nb._yahoo_bars
    nb._yahoo_bars = lambda symbol, years: bars[symbol]
    try:
        for name, mapping in mapped.items():
            async def fake_map(q, mapping=mapping):
                return mapping
            nb._map_to_series = fake_map
            text = asyncio.run(nb.statistical_baseline(question))
            assert ("NQ=F's percent return minus ES=F's" in text) if name == "gap" else ("highest daily high" in text), text
            assert "9 trading days" in text and "p95:" in text
    finally:
        nb._map_to_series, nb._yahoo_bars = real_map, real_bars


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for test in tests:
        test()
        print(f"ok  {test.__name__}")
    print(f"{len(tests)} passed")
