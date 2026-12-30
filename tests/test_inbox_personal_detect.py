"""Jane spots personal and team chats and SUGGESTS the label, holding her reply; the owner decides.
Plus: has the phone shared its contacts, and asking for them again. Fake AI only (no OpenAI credit)."""
import pytest

from app.agents.inbox import agent, labels, phone_app, router as inbox_router, workdesk
from app.agents.inbox.entities import CHANNEL_ACCOUNTS, CONVERSATIONS, now
from tests.test_inbox_labels import CTX, GLORIA, STRANGER, WS, run, w  # noqa: F401  (fixture)


def _says(w, relationship, sure=95, intent="engagement"):
    """The message check answers with this relationship from now on."""
    plain = w.llm

    async def llm(system, user):
        if "You label" in system:
            w.asked.append((system, user))
            return {"intent": intent, "urgency": "normal", "sentiment": "neutral", "language": "en",
                    "exclusions": [], "confidence": 95, "rationale": "talks about Sunday lunch at mum's",
                    "relationship": relationship, "relationship_sure": sure}
        return await plain(system, user)
    w.llm = llm


# ── The message check ────────────────────────────────────────────────────────

def test_the_check_is_asked_who_is_writing():
    assert "relationship:" in agent._CLASSIFY_SYSTEM and "relationship_sure" in agent._CLASSIFY_SYSTEM


@pytest.mark.parametrize("said,text,intent,want", [
    ({"relationship": "personal", "relationship_sure": 92}, "are you coming to mum's on Sunday?", "engagement", ("personal", 92)),
    ({"relationship": "team", "relationship_sure": 90}, "Kindly review the Vchain video before 5", "other", ("team", 90)),
    ({"relationship": "personal", "relationship_sure": 99}, "Hi", "engagement", ("unsure", 0)),        # a greeting can't show it
    ({"relationship": "personal", "relationship_sure": 99}, "I want to order 2 trays", "purchase", ("unsure", 0)),
    ({"relationship": "personal", "relationship_sure": 95}, "how much is the bracelet?", "product_question", ("unsure", 0)),
    ({"relationship": "team", "relationship_sure": 99}, "my order never came", "complaint", ("unsure", 0)),
    ({"relationship": "boss", "relationship_sure": "x"}, "hello there friend", "engagement", ("unsure", 0)),
    ({}, "how much is it", "product_question", ("unsure", 0)),
    ({"relationship": "customer", "relationship_sure": 500}, "price?", "product_question", ("customer", 100)),
])
def test_who_is_writing_is_cleaned(said, text, intent, want):
    cls = agent.coerce_classification({"intent": intent, "confidence": 90, **said}, text)
    assert (cls["relationship"], cls["relationship_sure"]) == want


def test_when_jane_may_suggest_a_label():
    cls = {"relationship": "personal", "relationship_sure": 90}
    base = {"_id": 1, "kind": "dm", "tags": []}
    assert labels.suggestion_for(base, cls) == labels.PERSONAL
    assert labels.suggestion_for(base, {"relationship": "team", "relationship_sure": 85}) == labels.TEAM
    assert labels.suggestion_for(base, {"relationship": "personal", "relationship_sure": 79}) == ""
    assert labels.suggestion_for(base, {"relationship": "customer", "relationship_sure": 99}) == ""
    # A chat Uri marked as a possible buyer can still be a colleague (Patience, 15 Dec): no longer a blocker.
    assert labels.suggestion_for({**base, "lead_stage": "new"}, cls) == labels.PERSONAL
    for blocker in ({"tags": ["VIP"]}, {"source_ad_id": "ad1"}, {"agent_resumed_at": now()}, {"kind": "comment"},
                    {"label_suggestion_dismissed": True}):
        assert labels.suggestion_for({**base, **blocker}, cls) == "", blocker


def _answer(w, conv, accept):
    return run(inbox_router.answer_label_suggestion(str(conv["_id"]), inbox_router.LabelAnswer(accept=accept),
                                                    db=w.db, brand_ctx=CTX))


def _conv(w, conv):
    return run(w.db[CONVERSATIONS].find_one({"_id": conv["_id"]}))


# ── End to end ───────────────────────────────────────────────────────────────

def test_jane_only_suggests_personal_and_holds_her_reply(w):
    _says(w, "personal")
    out, conv = w.message(GLORIA, "Are you coming to mum's for lunch on Sunday?")
    assert w.sent == []                                         # nothing to the friend, not even a holding line
    assert not conv.get("tags") and "auto_label" not in conv    # Jane never labels a chat herself
    assert conv["label_suggestion"]["label"] == labels.PERSONAL
    assert conv.get("ai_suggestion")                            # her draft waits for the owner
    assert "Jane thinks this is a private chat" in conv["handoff_reason"]
    view = inbox_router._agent_view(conv)
    assert view["label_suggestion"]["label"] == labels.PERSONAL


def test_later_messages_stay_held_until_the_owner_answers(w):
    _says(w, "personal")
    w.message(GLORIA, "Are you coming to mum's for lunch on Sunday?")
    _says(w, "unsure", sure=0)
    out, conv = w.message(GLORIA, "ok")
    assert w.sent == [] and conv["label_suggestion"]["label"] == labels.PERSONAL


def test_a_pending_suggestion_still_answers_a_clear_customer_question(w):
    # A Personal suggestion is waiting for the owner, but the same person asks a real product question.
    # Jane answers the safe part (going silent on a real customer reads as being ignored) and the
    # suggestion keeps waiting for the owner.
    _says(w, "personal")
    _, conv = w.message(GLORIA, "Are you coming to mum's for lunch on Sunday?")
    assert conv["label_suggestion"]["label"] == labels.PERSONAL and w.sent == []
    _says(w, "customer", intent="purchase")
    out, conv = w.message(GLORIA, "how much is the starter plan?")
    assert out["status"] == "auto_sent" and len(w.sent) == 1
    assert conv["label_suggestion"]["label"] == labels.PERSONAL and not conv.get("tags")


def test_yes_labels_the_chat_and_jane_stays_out(w):
    _says(w, "personal")
    _, conv = w.message(GLORIA, "Are you coming to mum's for lunch on Sunday?")
    assert _answer(w, conv, True)["tags"] == [labels.PERSONAL]
    conv = _conv(w, conv)
    assert "label_suggestion" not in conv and conv["needs_human"] is False
    assert conv["label_suggestion_answer"]["accepted"] is True
    w.asked.clear()
    out, _ = w.message(GLORIA, "ok see you")
    assert out["status"] == "left_to_people" and w.sent == [] and not w.asked


def test_no_means_a_customer_and_jane_never_asks_again(w):
    _says(w, "personal")
    _, conv = w.message(GLORIA, "Are you coming to mum's for lunch on Sunday?")
    assert _answer(w, conv, False)["tags"] == []
    conv = _conv(w, conv)
    assert conv["label_suggestion_dismissed"] is True and "label_suggestion" not in conv
    assert conv.get("ai_suggestion") and "send it" in conv["handoff_reason"]   # her draft is there to send
    out, conv = w.message(GLORIA, "Also, my sister wants to see your price list")
    assert out["status"] == "auto_sent" and not conv.get("tags") and len(w.sent) == 1


def test_a_colleague_gets_a_team_suggestion(w):
    _says(w, "team", intent="other")
    _, conv = w.message(GLORIA, "Good morning ma, kindly add Anythingsolar to the Uri Excel sheet")
    assert w.sent == [] and conv["label_suggestion"]["label"] == labels.TEAM and not conv.get("tags")


def test_nothing_to_answer_is_a_404(w):
    from fastapi import HTTPException
    _, conv = w.message(STRANGER, "hello")
    with pytest.raises(HTTPException):
        _answer(w, conv, True)


def test_jane_can_be_turned_on_for_team_chats(w):
    w.prefs(label_rules=[{"label": labels.TEAM, "jane": True}])
    assert labels.allows(labels.TEAM, w.prefs()["label_rules"])
    assert not labels.allows(labels.TEAM, [])                       # off unless turned on


def test_not_sure_means_jane_answers_as_before(w):
    _says(w, "personal", sure=60)
    out, conv = w.message(STRANGER, "hello, who is this?")
    assert out["status"] == "auto_sent" and not conv.get("tags") and not conv.get("label_suggestion")


def test_a_customer_gets_no_suggestion(w):
    _says(w, "customer", intent="purchase")
    out, conv = w.message(STRANGER, "I want the starter plan")
    assert out["status"] == "auto_sent" and not conv.get("label_suggestion")


def test_an_owner_label_is_never_second_guessed(w):
    _, conv = w.message(GLORIA)
    w.tag(conv, "VIP")
    _says(w, "personal")
    _, conv = w.message(GLORIA, "Are you coming to mum's on Sunday?")
    assert conv["tags"] == ["VIP"] and not conv.get("label_suggestion")


def test_a_chat_from_an_ad_gets_no_suggestion(w):
    _says(w, "personal")
    out, conv = w.message(STRANGER, "my mum told me about you", ad="ad_7")
    assert not conv.get("label_suggestion") and out["status"] == "auto_sent"


def test_team_is_offered_as_a_label(w):
    assert labels.TEAM in run(workdesk._prefs(w.db, WS))["tag_presets"]


# ── Contacts from the phone ──────────────────────────────────────────────────

def _coexist(w, **extra):
    run(w.db[CHANNEL_ACCOUNTS].update_one({"_id": w.account}, {"$set": {"coexistence": True, "name": "Uri",
                                                                         "display_phone_number": "+234 913", **extra}}))


def _contacts(w):
    return run(inbox_router.whatsapp_contacts(db=w.db, brand_ctx=CTX))["numbers"]


def test_a_number_connected_before_contacts_existed_shows_missing(w):
    _coexist(w)
    [n] = _contacts(w)
    assert n["state"] == "missing" and n["known"] == 0


def test_contacts_that_arrived_show_shared(w):
    _coexist(w, phone_sync={"asked": True, "at": now(), "smb_app_state_sync": "asked", "history": "asked"})
    assert _contacts(w)[0]["state"] == "waiting"
    run(labels.note_person(w.db, WS, GLORIA, saved=True))
    n = _contacts(w)[0]
    assert n["state"] == "shared" and n["known"] == 1


def test_a_number_only_in_uri_has_no_phone_to_read(w):
    assert _contacts(w) == []


def test_asking_again_when_meta_agrees(w, monkeypatch):
    _coexist(w)

    async def ask(pn, token):
        return {"asked": True, "at": now(), "smb_app_state_sync": "asked", "history": "asked"}
    monkeypatch.setattr(phone_app, "ask_for_contacts", ask)
    out = run(inbox_router.whatsapp_contacts_sync("PN1", db=w.db, brand_ctx=CTX))
    assert out["ok"] and out["state"] == "waiting" and "few minutes" in out["message"]
    assert run(w.db[CHANNEL_ACCOUNTS].find_one({"_id": w.account}))["phone_sync"]["history"] == "asked"


def test_asking_again_after_metas_day_says_to_reconnect(w, monkeypatch):
    _coexist(w)

    async def ask(pn, token):
        return {"asked": True, "at": now(), "smb_app_state_sync": "failed: (#100) outside the allowed window",
                "history": "failed: (#100) outside the allowed window"}
    monkeypatch.setattr(phone_app, "ask_for_contacts", ask)
    out = run(inbox_router.whatsapp_contacts_sync("PN1", db=w.db, brand_ctx=CTX))
    assert not out["ok"] and out["state"] == "missing" and "Reconnect WhatsApp once" in out["message"]


def test_asking_for_a_number_that_isnt_here(w):
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as e:
        run(inbox_router.whatsapp_contacts_sync("nope", db=w.db, brand_ctx=CTX))
    assert e.value.status_code == 404
    with pytest.raises(HTTPException) as e:
        run(inbox_router.whatsapp_contacts_sync("PN1", db=w.db, brand_ctx=CTX))      # not kept in the phone app
    assert e.value.status_code == 400
