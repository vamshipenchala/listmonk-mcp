"""The CMO send rules: follow-up building (campaign_followup) and the pre-send
gate (presend_audit). Every rule has a scenario run through real SQL in the
SQLite-backed fake listmonk. The clock is fixed at 2026-12-10 12:00 UTC.
"""

from __future__ import annotations

import json

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from fake_listmonk import FakeListmonk
from listmonk_mcp import server

NOW = server.datetime(2026, 12, 10, 12, 0, tzinfo=server.timezone.utc)
SEND_AT = "2026-12-10T15:30:00Z"     # 3.5 h from NOW
TEST_ADDR = "owner@example.com"


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    class Now(server.datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW if tz else NOW.replace(tzinfo=None)
    monkeypatch.setattr(server, "datetime", Now)


@pytest.fixture
def lm(monkeypatch, tmp_path):
    fake = FakeListmonk()
    monkeypatch.setattr(server, "_request", fake)
    monkeypatch.setattr(server, "_send_token", lambda: pytest.fail("send credential loaded"))
    monkeypatch.setattr(server, "_test_recipients", lambda: [TEST_ADDR])
    monkeypatch.setenv("MCP_STATE_DIR", str(tmp_path / "state"))
    server._tests_sent.clear()
    yield fake
    server._tests_sent.clear()


def j(text):
    return json.loads(text)


# =============================================================================
# campaign_followup
# =============================================================================


@pytest.fixture
def followup(lm):
    """Source campaign 10 went to list 1 on Dec 3. Subscribers on list 1:
     1 opened, didn't click        2 clicked                  3 nothing (plain)
     4 soft bounce on source       5 hard bounce elsewhere    6 unsubscribed from another list
     7 blocklisted                 8 disabled                 9 mailcheck risky
    10 mailcheck invalid          11 on review list          12 on GPT review set
    13 on the waitlist            14 on the app-users export 15 got campaign 11 a day ago
    16 got 3 campaigns in 14 days 17 resting (2 unopened)    18 joined after the send
    """
    for lid, name in [(1, "Source list"), (4, "Destiny Mobile Apps Waitlist "), (7, "App users export"),
                      (8, "Other list"), (9, "Busy list"), (10, "Old list"),
                      (44, "ChatGPT users review set (do not send)"), (45, "mailcheck: invalid (review)")]:
        lm.add_list(lid, name)
    status = {7: "blocklisted", 8: "disabled"}
    mc = {9: "risky", 10: "invalid"}
    for sid in range(1, 19):
        attribs = {"mailcheck": {"status": mc[sid]}} if sid in mc else {}
        lm.sub(sid, f"p{sid}@x.com", name=f"Person {sid}", status=status.get(sid, "enabled"), attribs=attribs)
        lm.member(sid, 1, created="2026-11-01T00:00:00Z" if sid != 18 else "2026-12-04T00:00:00Z")
    lm.campaign(10, [1], started_at="2026-12-03T15:30:00Z", sent=17, name="Source")
    lm.view(10, 1)
    lm.view(10, 2); lm.click(10, 2)
    lm.bounce(4, "soft", 10)
    lm.campaign(90, [10], started_at="2026-10-01T00:00:00Z", sent=1)
    lm.bounce(5, "hard", 90)
    lm.member(6, 8, status="unsubscribed", created="2026-11-01T00:00:00Z", updated="2026-12-05T00:00:00Z")
    lm.member(11, 45); lm.member(12, 44); lm.member(13, 4); lm.member(14, 7)
    # 15: campaign 11 on list 8, a day before the send (opened, so not "resting").
    lm.member(15, 8, created="2026-11-01T00:00:00Z")
    lm.campaign(11, [8], started_at="2026-12-09T15:30:00Z", sent=1)
    lm.view(11, 15)
    # 16: campaigns 12 and 13 on list 9 (Dec 4, Dec 5) + the source = 3 in 14 days.
    lm.member(16, 9, created="2026-11-01T00:00:00Z")
    lm.campaign(12, [9], started_at="2026-12-04T15:30:00Z", sent=1)
    lm.campaign(13, [9], started_at="2026-12-05T15:30:00Z", sent=1)
    lm.view(13, 16)
    # 17: campaign 15 on list 10 (Dec 1), unopened, then the unopened source -> resting.
    lm.member(17, 10, created="2026-11-01T00:00:00Z")
    lm.campaign(15, [10], started_at="2026-12-01T15:30:00Z", sent=1)
    return lm


def ids(out):
    return [r[0] for r in out["sample"]["rows"]]


def test_followup_non_clickers_excludes_every_rule(followup):
    out = j(server.campaign_followup(campaign_ids=[10], send_at=SEND_AT, sample_limit=50))
    assert ids(out) == [1, 3, 14] and out["final"] == 3
    assert out["counts"] == {"recipients": 17, "clicked": 1, "target": 16}
    assert out["excluded"] == {
        "bounced": 2, "unsubscribed_or_blocklisted": 2, "not_enabled": 2, "mailcheck_invalid_or_risky": 2,
        "do_not_send_lists": 2, "waitlist": 1, "got_campaign_72h": 1, "three_in_14d": 1, "resting": 1,
    }


def test_followup_non_openers(followup):
    out = j(server.campaign_followup(campaign_ids=[10], target="non_openers", send_at=SEND_AT, sample_limit=50))
    assert ids(out) == [3, 14] and out["counts"]["opened"] == 1


def test_followup_include_waitlist_and_exclude_lists(followup):
    assert 13 in ids(j(server.campaign_followup(campaign_ids=[10], include_waitlist=True,
                                                send_at=SEND_AT, sample_limit=50)))
    out = j(server.campaign_followup(campaign_ids=[10], exclude_list_ids=[7], send_at=SEND_AT, sample_limit=50))
    assert ids(out) == [1, 3] and out["excluded"]["exclude_lists"] == 1


def test_followup_windows_are_relative_to_send_at(followup):
    # Sent a week later, campaign 11 (Dec 9) is outside 72 h, and Dec 4/5 drop out of 14 days... not yet:
    later = j(server.campaign_followup(campaign_ids=[10], send_at="2026-12-13T16:00:00Z", sample_limit=50))
    assert 15 in ids(later)                     # Dec 9 is now > 72 h before
    assert later["excluded"]["got_campaign_72h"] == 0


def test_followup_multiple_sources_union(followup):
    followup.member(30, 1) if False else None
    followup.sub(30, "p30@x.com"); followup.member(30, 8, created="2026-11-01T00:00:00Z")
    out = j(server.campaign_followup(campaign_ids=[10, 11], send_at="2026-12-13T16:00:00Z", sample_limit=50))
    assert out["counts"]["recipients"] == 18 and 30 in ids(out)


def test_followup_preview_writes_nothing(followup):
    server.campaign_followup(campaign_ids=[10], send_at=SEND_AT)
    assert followup.writes() == []


def test_followup_creates_private_cmo_list_with_exactly_the_audience(followup):
    out = j(server.campaign_followup(campaign_ids=[10], list_name="Source follow-up Dec 10", send_at=SEND_AT))
    lst = out["list"]
    assert lst["members"] == out["final"] == 3
    created = followup.lists[lst["id"]]
    assert created["type"] == "private" and created["tags"] == ["cmo"]
    members = [r[0] for r in followup.db.execute(
        "SELECT subscriber_id FROM subscriber_lists WHERE list_id=? ORDER BY 1", (lst["id"],))]
    assert members == [1, 3, 14]
    # Only list writes: create + fill. Nothing sent, blocklisted or edited.
    assert [(m, p) for m, p, *_ in followup.writes()] == [("POST", "/api/lists"),
                                                          ("PUT", "/api/subscribers/query/lists")]


def test_followup_refuses_an_existing_list_name(followup):
    with pytest.raises(ToolError, match="already exists"):
        server.campaign_followup(campaign_ids=[10], list_name="source LIST", send_at=SEND_AT)


def test_followup_refuses_unsent_sources_past_send_at_and_tracking_off(followup):
    followup.campaign(50, [1], status="draft")
    with pytest.raises(ToolError, match="draft"):
        server.campaign_followup(campaign_ids=[50])
    with pytest.raises(ToolError, match="past"):
        server.campaign_followup(campaign_ids=[10], send_at="2026-12-01T00:00:00Z")
    followup.tracking = False
    with pytest.raises(ToolError, match="tracking is off"):
        server.campaign_followup(campaign_ids=[10])


def test_followup_query_is_opt_in(followup):
    assert "query" not in j(server.campaign_followup(campaign_ids=[10], send_at=SEND_AT))
    q = j(server.campaign_followup(campaign_ids=[10], send_at=SEND_AT, include_query=True))["query"]
    assert followup.where(q) == [1, 3, 14]


# =============================================================================
# presend_audit
# =============================================================================

GOOD_BODY = (
    "<p>Hi,</p><p>" + " ".join(["word"] * 70) + "</p>"
    '<a href="https://apps.apple.com/app/x@TrackLink"><img src="badge.png" alt="App Store"></a>'
    '<p>Questions? <a href="https://destinyaiastrology.com/help@TrackLink">Help</a></p>'
    "<p>Best,<br>Team Destiny</p>"
)


def check(out, name):
    cols = out["checks"]["columns"]
    rows = [dict(zip(cols, r)) for r in out["checks"]["rows"] if r[0] == name]
    assert rows, f"no check {name}: {[r[0] for r in out['checks']['rows']]}"
    return rows[0]


@pytest.fixture
def audit(lm):
    """List 20 = new addresses (1-5). List 21 = follow-up audience (6-8), who got
    campaign 30 (list 22) on Dec 5. Campaign 33 = this send, to list 21."""
    for lid in (20, 21, 22, 23, 24, 25):
        lm.add_list(lid, f"List {lid}")
    for sid in range(1, 6):
        lm.sub(sid, f"new{sid}@x.com"); lm.member(sid, 20)
    for sid in range(6, 9):
        lm.sub(sid, f"old{sid}@x.com", attribs={"mailcheck": {"status": "valid",
                                                              "checked_at": "2026-12-01T00:00:00+00:00"}})
        lm.member(sid, 21); lm.member(sid, 22)
    lm.campaign(30, [22], started_at="2026-12-05T15:30:00Z", sent=100, name="Prior day send")
    lm.campaign(33, [21], status="scheduled", send_at=SEND_AT, created_at="2026-12-09T00:00:00Z",
                subject="A fresh subject", body=GOOD_BODY, tags=["cmo", "seq:test-seq"])
    return lm


def send_the_test(cid=33):
    """Send the test of the current version."""
    server.send_test(campaign_id=cid)


def run(**kw):
    return j(server.presend_audit(**kw))


# --- Rule 1: bounce gate for new batches --------------------------------------


def hard_bounces(lm, cid, n, start=100):
    for sid in range(start, start + n):
        lm.sub(sid, f"h{sid}@x.com"); lm.bounce(sid, "hard", cid)


@pytest.mark.parametrize("hard,result", [(2, "pass"), (3, "warning"), (5, "warning"), (6, "block")])
def test_rule1_judges_a_validated_prior_send(audit, hard, result):
    """Campaign 30's recipients were mailbox-checked on Dec 1, before it went out on Dec 5."""
    hard_bounces(audit, 30, hard)                       # of 100 sent
    for sid in range(110, 120):                          # SES drops and soft never count
        audit.sub(sid, f"s{sid}@x.com"); audit.bounce(sid, "ses" if sid < 115 else "soft", 30)
    r = check(run(list_ids=[20]), "new_batch_hard_rate")
    assert (r["result"], r["value"]) == (result, float(hard))
    assert f"#30 {hard}/100" in r["note"]


def test_rule1_ignores_a_send_that_was_not_validated(audit):
    """Dec 4 for real: 24 of 428 hard-bounced (5.6%), but nobody had checked those
    addresses before the send. That is a validation gap, not a reason to block."""
    audit.campaigns[30].update(sent=428)
    audit.db.execute("UPDATE subscribers SET attribs='{\"mailcheck\":{\"status\":\"unknown\"}}' WHERE id IN (6,7,8)")
    hard_bounces(audit, 30, 24)
    r = check(run(list_ids=[20]), "new_batch_hard_rate")
    assert r["result"] == "pass" and r["value"] is None
    assert "not validated when sent, so not judged: #30 24/428 = 5.6%" in r["note"]


def test_rule1_results_written_after_the_send_do_not_count_as_validation(audit):
    audit.db.execute("UPDATE subscribers SET attribs=json_set(attribs,'$.mailcheck.checked_at','2026-12-06T00:00:00+00:00') "
                     "WHERE id IN (6,7,8)")                 # checked the day AFTER campaign 30
    hard_bounces(audit, 30, 10)
    assert check(run(list_ids=[20]), "new_batch_hard_rate")["result"] == "pass"


def test_rule1_tiny_validated_sends_are_not_judged(audit):
    audit.campaigns[30].update(sent=20)
    hard_bounces(audit, 30, 3)                               # 15% of 20
    assert check(run(list_ids=[20]), "new_batch_hard_rate")["result"] == "pass"


def test_rule1_does_not_apply_to_follow_ups(audit):
    for sid in range(100, 110):
        audit.sub(sid, f"h{sid}@x.com"); audit.bounce(sid, "hard", 30)
    out = run(list_ids=[21])
    assert out["audience"]["new"] == 0
    assert check(out, "new_batch_hard_rate")["result"] == "pass"


# --- Rule 2: previously mailed bouncers ----------------------------------------


def test_rule2_soft_bouncer_in_follow_up_audience_blocks(audit):
    audit.bounce(6, "soft", 30)
    r = check(run(list_ids=[21]), "no_prior_bouncers")
    assert (r["result"], r["value"]) == ("block", 1)


# --- Rule 3: unsubscribes within a sequence -------------------------------------


def seq_sends(lm, rates):
    """Earlier sends in seq:test-seq, each to 100 people, with `rate` % unsubscribing."""
    for n, rate in enumerate(rates):
        cid, lid, day = 31 + n, 23 + n, 6 + n
        lm.campaign(cid, [lid], started_at=f"2026-12-0{day}T15:30:00Z", sent=100, tags=["seq:test-seq"])
        for k in range(rate):
            sid = 500 + 10 * n + k
            lm.sub(sid, f"u{sid}@x.com")
            lm.member(sid, lid, status="unsubscribed", created="2026-11-01T00:00:00Z",
                      updated=f"2026-12-0{day}T20:00:00Z")


@pytest.mark.parametrize("rates,result", [([3, 1], "pass"), ([1, 3], "warning"), ([3, 3], "block")])
def test_rule3_unsubscribes(audit, rates, result):
    seq_sends(audit, rates)
    r = check(run(list_ids=[21], campaign_id=33), "sequence_unsubs")
    assert r["result"] == result and "send 3" in r["note"]


def test_rule3_needs_a_sequence_tag(audit):
    audit.campaigns[33]["tags"] = ["cmo"]
    assert check(run(list_ids=[21], campaign_id=33), "sequence")["result"] == "warning"


# --- Rule 4: complaints -----------------------------------------------------------


def test_rule4_one_complaint_on_a_send_under_1000_blocks(audit):
    audit.sub(200, "c@x.com"); audit.bounce(200, "complaint", 30)
    assert check(run(list_ids=[20]), "complaints")["result"] == "block"


@pytest.mark.parametrize("complaints,result", [(1, "pass"), (2, "pass"), (3, "block")])  # 0.05/0.10/0.15%
def test_rule4_rate_on_large_sends(audit, complaints, result):
    audit.campaigns[30]["sent"] = 2000
    for k in range(complaints):
        audit.sub(300 + k, f"c{k}@x.com"); audit.bounce(300 + k, "complaint", 30)
    assert check(run(list_ids=[20]), "complaints")["result"] == result


# --- Per-person caps -----------------------------------------------------------------


def test_caps_block_and_count(audit):
    audit.campaign(34, [22], started_at="2026-12-09T15:30:00Z", sent=3)   # 24 h before SEND_AT
    out = run(list_ids=[21], campaign_id=33)
    r = check(out, "got_campaign_72h")
    assert (r["result"], r["value"]) == ("block", 3)
    assert check(out, "three_in_14d")["result"] == "pass"


# --- send_at and daily volume ---------------------------------------------------------


def test_send_at_future_past_and_missing(audit):
    assert check(run(list_ids=[21], campaign_id=33), "send_at_future")["result"] == "pass"
    audit.campaigns[33]["send_at"] = "2026-12-09T15:30:00Z"
    assert check(run(list_ids=[21], campaign_id=33), "send_at_future")["result"] == "block"
    audit.campaigns[33]["send_at"] = None
    assert check(run(list_ids=[21], campaign_id=33), "send_at_future")["result"] == "warning"


def test_daily_volume_counts_everything_around_send_at(audit, monkeypatch):
    for sid in range(400, 430):
        audit.sub(sid, f"v{sid}@x.com"); audit.member(sid, 25)
    audit.campaign(40, [25], status="scheduled", send_at="2026-12-10T20:00:00Z")   # +4.5 h: counts
    audit.campaign(41, [25], status="scheduled", send_at="2026-12-12T20:00:00Z")   # 2 days out: doesn't
    out = run(list_ids=[21], campaign_id=33)
    r = check(out, "daily_volume")
    assert (r["result"], r["value"]) == ("pass", 3 + 30) and "#40 30" in r["note"]
    monkeypatch.setattr(server, "DAILY_VOLUME_LIMIT", 33)
    assert check(run(list_ids=[21], campaign_id=33), "daily_volume")["result"] == "block"


# --- Copy checks ------------------------------------------------------------------------


def test_good_copy_passes_every_copy_check(audit):
    send_the_test()
    out = run(list_ids=[21], campaign_id=33)
    for name in ("subject_length", "subject_unseen", "body_words", "no_long_dashes", "links_tracked",
                 "one_button", "signoff", "unsubscribe_link", "template_renders", "test_sent"):
        assert check(out, name)["result"] == "pass", name


@pytest.mark.parametrize("change,name,result", [
    ({"subject": "x" * 60}, "subject_length", "warning"),
    ({"body": GOOD_BODY.replace("word word", "word — word", 1)}, "no_long_dashes", "warning"),
    ({"subject": "Big news &ndash; today"}, "no_long_dashes", "warning"),
    ({"body": GOOD_BODY.replace("help@TrackLink", "help")}, "links_tracked", "warning"),
    ({"body": GOOD_BODY + '<a href="https://x.example/b@TrackLink" style="background:#000">Go</a>'},
     "one_button", "warning"),
    ({"body": GOOD_BODY.replace("Best,<br>Team Destiny", "Thanks")}, "signoff", "warning"),
    ({"body": "<p>Too short.</p>"}, "body_words", "warning"),
    ({"body": GOOD_BODY.replace("<p>Best,", "<p>" + " ".join(["more"] * 40) + "</p><p>Best,")},
     "body_words", "warning"),
    ({"body": GOOD_BODY + "{{ broken"}, "template_renders", "block"),
    ({"body": GOOD_BODY + " TODO"}, "no_leftover_text", "warning"),
])
def test_copy_rules(audit, change, name, result):
    audit.campaigns[33].update(change)
    assert check(run(list_ids=[21], campaign_id=33), name)["result"] == result


def test_preheader_is_not_counted_as_body_words(audit):
    audit.campaigns[33]["body"] = ('<div style="display:none;">' + "hidden " * 50 + "</div>") + GOOD_BODY
    assert check(run(list_ids=[21], campaign_id=33), "body_words")["value"] == 76  # same as without it


def test_subject_already_seen_by_this_audience_warns(audit):
    audit.campaigns[30]["subject"] = "A fresh subject"       # campaign 30 reached subscribers 6-8
    r = check(run(list_ids=[21], campaign_id=33), "subject_unseen")
    assert (r["result"], r["value"]) == ("warning", 3) and "[30]" in r["note"]


def test_same_subject_for_another_batch_is_fine(audit):
    # Batch 1 (campaign 35, list 24) had the same subject, but nobody here got it.
    audit.campaign(35, [24], started_at="2026-12-08T15:30:00Z", sent=50, subject="A fresh subject",
                   tags=["seq:test-seq"])
    r = check(run(list_ids=[21], campaign_id=33), "subject_unseen")
    assert (r["result"], r["value"]) == ("pass", 0) and "nobody here got them" in r["note"]


def test_subject_match_ignores_drafts(audit):
    audit.campaign(36, [22], status="draft", subject="A fresh subject")
    assert check(run(list_ids=[21], campaign_id=33), "subject_unseen")["result"] == "pass"


def test_unsubscribe_link_required(audit):
    audit.templates[5] = {"body": '<html>{{ template "content" . }}</html>'}
    out = run(list_ids=[21], campaign_id=33)
    assert check(out, "unsubscribe_link")["result"] == "block" and out["verdict"] == "block"


def test_attributes_must_render_for_sample_subscribers(audit):
    audit.campaigns[33]["body"] = GOOD_BODY.replace("<p>Hi,</p>", "<p>Hi {{ .Subscriber.Attribs.city }},</p>")
    audit.db.execute("UPDATE subscribers SET attribs=json_set(attribs,'$.city','Pune') WHERE id IN (6,7)")
    r = check(run(list_ids=[21], campaign_id=33), "attributes_render")
    assert (r["result"], r["value"]) == ("warning", 1)   # subscriber 8 has no city


# --- Rule 12: test of the current version ----------------------------------------------


def test_test_sent_is_advisory_for_already_scheduled_campaigns(audit):
    r = check(run(list_ids=[21], campaign_id=33), "test_sent")     # 33 is scheduled
    assert r["result"] == "warning" and "advisory" in r["note"]


def test_test_sent_required_and_voided_by_edits(audit):
    audit.campaigns[33]["status"] = "draft"
    assert check(run(list_ids=[21], campaign_id=33), "test_sent")["result"] == "block"
    send_the_test()
    assert check(run(list_ids=[21], campaign_id=33), "test_sent")["result"] == "pass"
    audit.campaigns[33]["updated_at"] = "2026-12-10T11:00:00Z"     # edited after the test
    assert check(run(list_ids=[21], campaign_id=33), "test_sent")["result"] == "block"


def test_test_records_survive_a_restart(audit):
    send_the_test()
    server._tests_sent.clear()                     # the process restarted
    assert server._last_test(33)["to"] == [TEST_ADDR]


# --- Lists and verdict ------------------------------------------------------------------


def test_do_not_send_lists_block(audit):
    audit.add_list(44, "ChatGPT users review set (do not send)")
    assert check(run(list_ids=[44]), "do_not_send_list")["result"] == "block"


def test_lists_must_match_the_campaign(audit):
    assert check(run(list_ids=[20], campaign_id=33), "lists_match")["result"] == "block"


def test_clean_send_verdict_is_pass(audit):
    send_the_test()
    out = run(list_ids=[21], campaign_id=33)
    assert out["verdict"] == "pass", [r for r in out["checks"]["rows"] if r[1] != "pass"]


def test_audit_writes_nothing(audit):
    run(list_ids=[20, 21], campaign_id=33)
    assert audit.writes() == []


# =============================================================================
# Sequences
# =============================================================================


def test_report_shows_sequence_and_position(audit):
    seq_sends(audit, [0, 0])
    out = j(server.campaign_report())
    rows = {r[0]: dict(zip(out["columns"], r)) for r in out["rows"]}
    assert (rows[31]["sequence"], rows[31]["seq_pos"]) == ("seq:test-seq", 1)
    assert rows[32]["seq_pos"] == 2
    assert "sequence" not in {k for k, v in rows[30].items() if v}     # no tag -> empty


def test_sequence_tags_are_validated(lm):
    with pytest.raises(ToolError, match="sequence tag"):
        server.create_campaign(name="n", subject="s", lists=[1], body="b", tags=["seq:Bad Tag"])
    with pytest.raises(ToolError, match="sequence tag"):
        server._check_tags(["seq:a", "seq:b"])
    assert server._check_tags(["cmo", "seq:website-to-app-us"]) == ["cmo", "seq:website-to-app-us"]


def test_limits_compare_exact_rates_not_rounded_ones():
    assert server._over(3, 2000, 0.1)          # 0.15% rounds to 0.1 but is over
    assert server._over(51, 2500, 2.0)         # 2.04%
    assert not server._over(50, 2500, 2.0)     # exactly 2% is allowed



# --- One ask per email -------------------------------------------------------------

BADGES = ('<a href="https://apps.apple.com/app/id1@TrackLink"><img alt="Download on the App Store"></a>'
          '<a href="https://play.google.com/store/apps/details?id=x&amp;r=1@TrackLink"><img alt="Get it on Google Play"></a>')


@pytest.mark.parametrize("buttons,result,asks", [
    (BADGES, "pass", 1),                                               # two badges = one ask
    ('<a href="{{ TrackLink "https://apps.apple.com/app/id1" }}"><img alt="App Store"></a>', "pass", 1),
    (BADGES + '<a href="https://chatgpt.com/g/destiny@TrackLink" style="background:#10a37f;padding:12px">'
              "Use the plugin</a>", "warning", 2),                       # app + plugin = two asks
    ("", "pass", 0),
])
def test_one_ask(audit, buttons, result, asks):
    body = GOOD_BODY.replace('<a href="https://apps.apple.com/app/x@TrackLink"><img src="badge.png" alt="App Store"></a>',
                             buttons)
    audit.campaigns[33]["body"] = body
    r = check(run(list_ids=[21], campaign_id=33), "one_button")
    assert (r["result"], r["value"]) == (result, asks)


def test_text_links_are_not_buttons(audit):
    audit.campaigns[33]["body"] = GOOD_BODY.replace(
        "<p>Best,", '<p>Prefer ChatGPT? <a href="https://chatgpt.com/g/x@TrackLink">Install our plugin</a></p><p>Best,')
    assert check(run(list_ids=[21], campaign_id=33), "one_button")["value"] == 1


# --- Visible body words ---------------------------------------------------------------


def test_body_words_skip_small_print_unsubscribe_alt_text_and_footer():
    body = (GOOD_BODY.replace("<p>Best,",
            '<p style="font-size:13px;color:#6B7785;">Can\'t see the badges? iPhone: App Store link. '
            "Android: Google Play link.</p>"
            '<p>Don\'t want these? <a href="{{ UnsubscribeURL }}">Unsubscribe here</a> anytime you like</p><p>Best,')
            + "<p>Destiny AI Astrology, 123 Some Street, Some City, Some Country</p>")
    assert len(server._body_words(body)) == 76            # same as GOOD_BODY
    assert len(server._body_words(GOOD_BODY.replace("<p>Hi,</p>",
               '<p style="font-size:16px">Hi there,</p>'))) == 77   # normal-size text still counts



# =============================================================================
# Lessons from the unvalidated batch of Dec 4 (5.6% hard bounces)
# =============================================================================


def test_new_batch_of_unverified_addresses_is_blocked(audit):
    r = check(run(list_ids=[20]), "mailbox_verified")           # 1-5 were never mailbox-checked
    assert (r["result"], r["value"]) == ("block", 5) and "100.0%" in r["note"]


def test_new_batch_passes_when_verified(audit):
    audit.db.execute("UPDATE subscribers SET attribs='{\"mailcheck\":{\"status\":\"valid\"}}' WHERE id <= 5")
    assert check(run(list_ids=[20]), "mailbox_verified")["result"] == "pass"


def test_up_to_two_percent_unverified_only_warns(audit):
    for sid in range(600, 695):                                    # 95 more verified new addresses
        audit.sub(sid, f"n{sid}@x.com", attribs={"mailcheck": {"status": "valid"}}); audit.member(sid, 20)
    audit.db.execute("UPDATE subscribers SET attribs='{\"mailcheck\":{\"status\":\"valid\"}}' WHERE id <= 3")
    r = check(run(list_ids=[20]), "mailbox_verified")              # 2 of 100 unverified = 2%
    assert (r["result"], r["value"]) == ("warning", 2)
    audit.sub(700, "n700@x.com", attribs={"mailcheck": {"status": "unknown"}}); audit.member(700, 20)
    assert check(run(list_ids=[20]), "mailbox_verified")["result"] == "block"   # 3 of 101


def test_unverified_follow_up_audience_only_warns(audit):
    audit.db.execute("UPDATE subscribers SET attribs='{}' WHERE id IN (6,7,8)")
    r = check(run(list_ids=[21]), "mailbox_verified")              # all mailed before
    assert r["result"] == "warning"


# --- remove_invalid_from_list ------------------------------------------------------


@pytest.fixture
def lists(lm):
    lm.add_list(1, "ChatGPT users Dec 5 plugin only", tags=["cmo", "gpt", "dec5"])
    lm.add_list(19, "ChatGPT Users Master (do not send)", tags=["cmo", "gpt", "master"])
    lm.add_list(45, "mailcheck: invalid (review)", tags=["mailcheck", "do-not-mail", "exclude"])
    lm.add_list(2, "Sending now", tags=["cmo"])
    statuses = {1: "invalid", 2: "invalid", 3: "valid", 4: "risky", 5: "unknown"}
    for sid in range(1, 21):
        lm.sub(sid, f"p{sid}@x.com", attribs={"mailcheck": {"status": statuses.get(sid, "valid")}})
        for lid in (1, 19, 2):
            lm.member(sid, lid)
    lm.member(1, 45); lm.member(2, 45)
    return lm


def members(lm, lid):
    return [r[0] for r in lm.db.execute("SELECT subscriber_id FROM subscriber_lists WHERE list_id=? ORDER BY 1", (lid,))]


def test_removes_only_invalid_and_only_from_that_list(lists):
    out = j(server.remove_invalid_from_list(list_ids=[1]))
    (row,) = out["lists"]
    assert (row["members_before"], row["removed"], row["members_after"]) == (20, 2, 18)
    assert members(lists, 1) == list(range(3, 21))                 # risky 4 and unknown 5 stay
    assert 1 in members(lists, 19) and 1 in members(lists, 45)     # still on master and review lists
    assert lists.db.execute("SELECT status FROM subscribers WHERE id=1").fetchone()[0] == "enabled"
    # The only write is a list removal: nothing unsubscribes, blocklists or deletes.
    assert [(m, p, b["action"], b["target_list_ids"]) for m, p, _, b in lists.writes()] \
        == [("PUT", "/api/subscribers/lists", "remove", [1])]


def test_master_do_not_mail_and_review_lists_are_left_alone(lists):
    out = j(server.remove_invalid_from_list(list_ids=[19, 45]))
    assert all("skipped" in r for r in out["lists"]) and lists.writes() == []


def test_a_list_that_is_sending_right_now_is_skipped(lists):
    lists.campaign(9, [2], status="running", started_at="2026-12-10T11:55:00Z", sent=5, to_send=20)
    out = j(server.remove_invalid_from_list(list_ids=[2]))
    assert "sending" in out["lists"][0]["skipped"] and lists.writes() == []


def test_scheduled_campaign_lists_are_cleaned(lists):
    lists.campaign(9, [1], status="scheduled", send_at=SEND_AT)
    assert j(server.remove_invalid_from_list(list_ids=[1]))["lists"][0]["removed"] == 2


def test_too_many_invalid_means_stop_and_look(lists):
    lists.db.execute("UPDATE subscribers SET attribs='{\"mailcheck\":{\"status\":\"invalid\"}}' WHERE id <= 5")
    out = j(server.remove_invalid_from_list(list_ids=[1]))         # 5 of 20 = 25%
    assert "over 20%" in out["lists"][0]["skipped"] and lists.writes() == []


def test_nothing_to_remove(lists):
    lists.db.execute("UPDATE subscribers SET attribs='{}'")
    row = j(server.remove_invalid_from_list(list_ids=[1]))["lists"][0]
    assert row["removed"] == 0 and lists.writes() == []
