from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import anthropic
import httpx
import pytest

from agent import feed
from agent.matcher import JobScore
from conftest import make_job

MELB_9AM = datetime(2026, 11, 16, 22, 0, tzinfo=timezone.utc)  # 9am Tuesday in Melbourne (AEDT)


def callback(data, chat_id="42", message_id=7):
    return {"callback_query": {"id": "cb", "data": data,
                               "message": {"message_id": message_id, "chat": {"id": int(chat_id)}}}}


def message(text, chat_id="42"):
    return {"message": {"text": text, "chat": {"id": int(chat_id)}}}


@pytest.fixture
def seeded(agent):
    """Feed returns 3 jobs; the fake Claude scores them 90 / 60 / 85."""
    jobs = [make_job(1, title="Python Developer"), make_job(2, title="Frontend Developer"),
            make_job(3, title="AI Engineer")]
    scores = {jobs[0]["id"]: 90, jobs[1]["id"]: 60, jobs[2]["id"]: 85}
    agent.matcher.client.scorer = lambda ids: [
        JobScore(job_id=i, score=scores[i], verdict="strong" if scores[i] >= 85 else "stretch",
                 reasons=["Matches FastAPI"], gaps=["No Kubernetes"], red_flags=[]) for i in ids]
    with patch.object(feed, "sync", side_effect=lambda store, url, http: store.save_jobs(jobs)):
        summary = agent.run_daily(at=MELB_9AM)
    return agent, jobs, summary


def test_daily_run_sends_only_matches_above_threshold(seeded):
    agent, jobs, summary = seeded
    assert summary == {"fetched": 3, "candidates": 3, "scored": 3, "sent": 2, "follow_ups": 0, "problem": None}
    texts = [m["text"] for m in agent.tg.sent]
    assert "2 job matches" in texts[0]
    assert "90/100" in texts[1] and "85/100" in texts[2]  # best first
    assert f"approve:{jobs[0]['id']}" in agent.tg.callbacks(1)
    assert agent.store.match(jobs[0]["id"])["status"] == "sent"
    assert agent.store.match(jobs[1]["id"])["status"] == "scored"  # below threshold, never sent
    assert not agent.daily_due(at=MELB_9AM + timedelta(hours=2))  # once per day


def test_relisted_jobs_are_sent_once(agent):
    jobs = [make_job(1, title="Full Stack Developer"), make_job(2, title="Full Stack Developer "),
            make_job(3, title="AI Engineer")]
    jobs[1]["company_name"] = jobs[0]["company_name"]  # same role, listed twice
    with patch.object(feed, "sync", side_effect=lambda store, url, http: store.save_jobs(jobs)):
        summary = agent.run_daily(at=MELB_9AM)
    assert summary["sent"] == 2
    statuses = sorted(agent.store.match(j["id"])["status"] for j in jobs)
    assert statuses == ["sent", "sent", "skipped"]
    # A later re-listing of a role already sent is skipped too.
    later = make_job(4, title="AI Engineer")
    later["company_name"] = jobs[2]["company_name"]
    agent.store.save_jobs([later])
    agent.store.save_score(later["id"], JobScore(job_id=later["id"], score=95, verdict="strong", reasons=[],
                                                 gaps=[], red_flags=[]), "m")
    assert agent.store.digest_candidates(70, 5) == []
    assert agent.store.match(later["id"])["status"] == "skipped"


def test_relistings_under_slightly_different_company_names_are_sent_once(agent):
    pairs = [("Developer & Integration Specialist", "Vic Institute of Forensic Medicine",
              "Developer and Integration Specialist", "Victorian Institute of Forensic Medicine"),
             ("Full Stack Data Engineer", "Save The Children", "Full Stack Data Engineer", "Save the Children Australia"),
             ("Python Developer", "Acme Pty Ltd", "Python Developer", "ACME")]
    jobs = []
    for n, (title_a, company_a, title_b, company_b) in enumerate(pairs):
        a, b = make_job(10 + 2 * n, title=title_a), make_job(11 + 2 * n, title=title_b)
        a["company_name"], b["company_name"] = company_a, company_b
        jobs += [a, b]
    other = make_job(30, title="Python Developer")
    other["company_name"] = "Acme Health"                 # a different employer is kept
    jobs.append(other)
    agent.store.save_jobs(jobs)
    for job in jobs:
        agent.store.save_score(job["id"], JobScore(job_id=job["id"], score=80, verdict="strong", reasons=[],
                                                   gaps=[], red_flags=[]), "m")
    picked = agent.store.digest_candidates(70, 10)
    assert len(picked) == 4
    assert sorted(agent.store.match(j["id"])["status"] for j in jobs).count("skipped") == 3


def test_role_key_normalises_names():
    from agent.store import role_key
    assert role_key("  Full Stack  Developer ", "The Acme Group") == role_key("full stack developer", "Acme")
    assert role_key("Developer", "Acme") != role_key("Developer", "Acme Health")
    assert role_key("Developer", None) == ("developer", "")


def test_daily_due_waits_for_the_hour(agent):
    assert not agent.daily_due(at=datetime(2026, 11, 16, 19, 0, tzinfo=timezone.utc))  # 6am Melbourne
    assert agent.daily_due(at=MELB_9AM)


def test_approve_drafts_letter_then_applied_then_follow_up(seeded):
    agent, jobs, _ = seeded
    job_id = jobs[0]["id"]
    agent.handle(callback(f"approve:{job_id}"))
    assert agent.store.match(job_id)["status"] == "approved"
    letter, kit = agent.tg.sent[-2], agent.tg.sent[-1]
    assert "Application kit 1" in letter["text"] and "Dear team" in letter["text"] and "Start date" in letter["text"]
    names = [d["filename"] for d in agent.tg.documents]
    assert names == ["Alex_Example_Company_1_CV.pdf", "Alex_Example_Company_1_Cover_Letter.pdf"]
    assert all(d["content"].startswith(b"%PDF") for d in agent.tg.documents)
    assert "Why this role" in kit["text"] and "Your API platform" in kit["text"] and "Work rights" in kit["text"]
    assert f"applied:{job_id}" in agent.tg.callbacks()
    assert any(b.get("url") == jobs[0]["source_url"] for row in kit["buttons"] for b in row)

    agent.handle(callback(f"applied:{job_id}"))
    match = agent.store.match(job_id)
    assert match["status"] == "applied" and match["follow_up_at"]

    agent.store.db.execute("UPDATE matches SET follow_up_at = ? WHERE job_id = ?",
                           ((datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(), job_id))
    assert agent.send_follow_ups() == 1
    assert f"out:{job_id}:interview" in agent.tg.callbacks()
    assert agent.send_follow_ups() == 0  # snoozed, not repeated straight away
    agent.handle(callback(f"out:{job_id}:interview"))
    assert agent.store.match(job_id)["status"] == "interview"


def test_full_advert_rewrite(seeded):
    agent, jobs, _ = seeded
    job_id = jobs[2]["id"]
    agent.handle(callback(f"approve:{job_id}"))
    agent.handle(callback(f"fullad:{job_id}"))
    agent.handle(message("Full advert: we want LangChain and AWS."))
    assert "Full advert: we want LangChain and AWS." in agent.matcher.client.calls[-1]["messages"][0]["content"]
    assert any("Application kit 2" in m["text"] for m in agent.tg.sent[-3:])
    assert len(agent.tg.documents) == 4


def test_skip(seeded):
    agent, jobs, _ = seeded
    agent.handle(callback(f"skip:{jobs[0]['id']}"))
    assert agent.store.match(jobs[0]["id"])["status"] == "skipped"
    assert agent.tg.cleared == [7]


def test_other_chats_are_ignored(seeded):
    agent, jobs, _ = seeded
    before = len(agent.tg.sent)
    agent.handle(callback(f"approve:{jobs[0]['id']}", chat_id="999"))
    agent.handle(message("/run", chat_id="999"))
    assert len(agent.tg.sent) == before
    assert agent.store.match(jobs[0]["id"])["status"] == "sent"


def test_rate_limit_while_scoring_is_reported_not_fatal(agent):
    response = httpx.Response(429, request=httpx.Request("POST", "https://api.anthropic.com"))
    def limited(**kwargs):
        raise anthropic.RateLimitError("slow down", response=response, body=None)
    agent.matcher.client.beta.messages.parse = limited
    with patch.object(feed, "sync", side_effect=lambda store, url, http: store.save_jobs([make_job(1)])):
        summary = agent.run_daily(at=MELB_9AM)
    assert summary["scored"] == 0 and "rate limit" in summary["problem"]
    assert "rate limit" in agent.tg.sent[-1]["text"]


def test_commands(seeded):
    agent, jobs, _ = seeded
    agent.handle(callback(f"approve:{jobs[0]['id']}"))
    agent.handle(message("/pending"))
    assert "Python Developer" in agent.tg.sent[-1]["text"]
    agent.handle(message("/stats"))
    assert "approved: 1" in agent.tg.sent[-1]["text"] and "calls" in agent.tg.sent[-1]["text"]
    agent.handle(message("/help"))
    assert "Approve" in agent.tg.sent[-1]["text"]


def test_card_escapes_html(agent, store):
    card = agent.card({"job_id": "x", "score": 80, "verdict": "possible", "title": "<script>", "company": "A & B",
                       "location": None, "salary_min": None, "salary_max": None, "reasons": ["<b>"], "gaps": [],
                       "red_flags": []})
    assert "&lt;script&gt;" in card and "A &amp; B" in card and "&lt;b&gt;" in card


def weekly(agent, weekday=6, hour=7):
    agent.settings = type(agent.settings)(**{**agent.settings.__dict__, "run_weekday": weekday, "daily_hour": hour})
    return agent


SUN_0730 = datetime(2026, 11, 14, 20, 30, tzinfo=timezone.utc)   # Sunday 15 Nov, 7:30am Melbourne
SUN_0630 = datetime(2026, 11, 14, 19, 30, tzinfo=timezone.utc)   # Sunday, 6:30am
MON_0730 = datetime(2026, 11, 15, 20, 30, tzinfo=timezone.utc)   # Monday, 7:30am


def test_weekly_schedule_runs_only_on_sunday_from_7am(agent):
    weekly(agent)
    assert not agent.daily_due(at=SUN_0630)
    assert agent.daily_due(at=SUN_0730)
    assert not agent.daily_due(at=MON_0730)
    with patch.object(feed, "sync", side_effect=lambda store, url, http: 0):
        agent.run_daily(at=SUN_0730)
    assert not agent.daily_due(at=SUN_0730 + timedelta(hours=3))  # once that Sunday
    assert agent.daily_due(at=SUN_0730 + timedelta(days=7))       # and again next Sunday


def test_follow_ups_still_checked_daily_when_matching_is_weekly(seeded):
    agent, jobs, _ = seeded
    weekly(agent)
    job_id = jobs[0]["id"]
    agent.handle(callback(f"approve:{job_id}"))
    agent.handle(callback(f"applied:{job_id}"))
    agent.store.db.execute("UPDATE matches SET follow_up_at = ? WHERE job_id = ?",
                           ((datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(), job_id))
    assert agent.follow_ups_due(at=MON_0730) and not agent.daily_due(at=MON_0730)
    assert agent.check_follow_ups(at=MON_0730) == 1
    assert not agent.follow_ups_due(at=MON_0730 + timedelta(hours=1))


def test_help_shows_schedule(agent):
    weekly(agent)
    agent.handle(message("/help"))
    assert "every Sunday at 7am" in agent.tg.sent[-1]["text"]


def test_bad_weekday_is_rejected(monkeypatch):
    from agent.config import Settings
    monkeypatch.setenv("RUN_WEEKDAY", "someday")
    with pytest.raises(ValueError):
        Settings()


def open_check_jobs(agent, scores):
    jobs = [make_job(40 + n, title=f"Role {n}") for n in range(len(scores))]
    for job in jobs:
        job["company_name"] = f"Company {job['id']}"
    agent.store.save_jobs(jobs)
    for job, score in zip(jobs, scores):
        agent.store.save_score(job["id"], JobScore(job_id=job["id"], score=score, verdict="strong", reasons=[],
                                                   gaps=[], red_flags=[]), "m")
    agent.http = object()                                  # any client: still_open is patched below
    return [job["id"] for job in jobs]


def test_closed_adverts_are_replaced_by_the_next_best(agent):
    ids = open_check_jobs(agent, [95, 90, 85, 80, 75, 72, 71])
    answers = {ids[0]: False, ids[2]: False, ids[4]: None}  # None = can't tell, so it is still sent
    with patch.object(feed, "still_open", side_effect=lambda url, http, job_id: answers.get(job_id, True)) as check:
        assert agent.send_digest(fetched=7, scored=7, problem=None) == 5
    sent = [i for i in ids if agent.store.match(i)["status"] == "sent"]
    assert sent == [ids[1], ids[3], ids[4], ids[5], ids[6]]
    assert agent.store.match(ids[0])["status"] == agent.store.match(ids[2])["status"] == "closed"
    assert check.call_count == 7
    assert "Skipped 2 adverts that had already closed" in agent.tg.sent[0]["text"]


def test_open_check_stops_once_the_digest_is_full(agent):
    ids = open_check_jobs(agent, [95, 90, 85, 80, 75, 72, 71])
    with patch.object(feed, "still_open", return_value=True) as check:
        agent.send_digest(fetched=7, scored=7, problem=None)
    assert check.call_count == 5 and agent.store.match(ids[5])["status"] == "scored"


def test_open_check_can_be_turned_off(agent):
    open_check_jobs(agent, [95, 90])
    agent.settings = type(agent.settings)(**{**agent.settings.__dict__, "check_open_adverts": False})
    with patch.object(feed, "still_open") as check:
        assert agent.send_digest(fetched=2, scored=2, problem=None) == 2
    assert check.call_count == 0


def test_all_closed_says_so(agent):
    open_check_jobs(agent, [95])
    with patch.object(feed, "still_open", return_value=False):
        assert agent.send_digest(fetched=1, scored=1, problem=None) == 0
    assert "No new matches" in agent.tg.sent[-1]["text"] and "Skipped 1 advert that" in agent.tg.sent[-1]["text"]


def test_a_repost_of_a_closed_role_can_still_be_sent(agent):
    ids = open_check_jobs(agent, [95])
    with patch.object(feed, "still_open", return_value=False):
        agent.send_digest(fetched=1, scored=1, problem=None)
    repost = make_job(60, title="Role 0")
    repost["company_name"] = f"Company {ids[0]}"
    agent.store.save_jobs([repost])
    agent.store.save_score(repost["id"], JobScore(job_id=repost["id"], score=95, verdict="strong", reasons=[],
                                                  gaps=[], red_flags=[]), "m")
    with patch.object(feed, "still_open", return_value=True):
        assert agent.send_digest(fetched=1, scored=1, problem=None) == 1


@pytest.mark.parametrize("response, expected", [
    (httpx.Response(200, json={"open": True}), True),
    (httpx.Response(200, json={"open": False}), False),
    (httpx.Response(200, json={"open": None}), None),
    (httpx.Response(404, json={"detail": "job not found"}), None),
    (httpx.Response(405), None),
    (httpx.Response(500), None),
    (httpx.Response(200, text="not json"), None),
])
def test_still_open_reads_the_feed_answer(response, expected):
    seen = []
    def handler(request):
        seen.append(str(request.url))
        return response
    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert feed.still_open("http://api:8000/feed/jobs/", client, "abc") is expected
    assert seen == ["http://api:8000/feed/jobs/abc/open"]


def test_still_open_survives_network_errors():
    def handler(request):
        raise httpx.ConnectError("down")
    assert feed.still_open("http://api:8000/feed/jobs", httpx.Client(transport=httpx.MockTransport(handler)), "x") is None
