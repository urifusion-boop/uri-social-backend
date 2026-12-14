"""Jane spots personal and team chats herself, labels them once, and stays out; the owner can undo it.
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
    ({"relationship": "team", "relationship_sure": 99}, "my order never came", "complaint", ("unsure", 0)),
    ({"relationship": "boss", "relationship_sure": "x"}, "hello there friend", "engagement", ("unsure", 0)),
    ({}, "how much is it", "product_question", ("unsure", 0)),
    ({"relationship": "customer", "relationship_sure": 500}, "price?", "product_question", ("customer", 100)),
])
def test_who_is_writing_is_cleaned(said, text, intent, want):
    cls = agent.coerce_classification({"intent": intent, "confidence": 90, **said}, text)
    assert (cls["relationship"], cls["relationship_sure"]) == want


def test_when_jane_may_label_a_chat_herself():
    cls = {"relationship": "personal", "relationship_sure": 90}
    base = {"_id": 1, "kind": "dm", "tags": []}
    assert labels.auto_label_for(base, cls) == labels.PERSONAL
    assert labels.auto_label_for(base, {"relationship": "team", "relationship_sure": 85}) == labels.TEAM
    assert labels.auto_label_for(base, {"relationship": "personal", "relationship_sure": 79}) == ""
    assert labels.auto_label_for(base, {"relationship": "customer", "relationship_sure": 99}) == ""
    for blocker in ({"tags": ["VIP"]}, {"source_ad_id": "ad1"}, {"agent_resumed_at": now()}, {"kind": "comment"},
                    {"lead_stage": "new"}, {"auto_label": {"label": "Personal"}}):
        assert labels.auto_label_for({**base, **blocker}, cls) == "", blocker


# ── End to end ───────────────────────────────────────────────────────────────

def test_a_friend_is_labelled_personal_and_gets_nothing(w):
    _says(w, "personal")
    out, conv = w.message(GLORIA, "Are you coming to mum's for lunch on Sunday?")
    assert out["status"] == "left_to_people" and out["code"] == "personal"
    assert w.sent == [] and w.alerts == [] and not conv.get("needs_human")
    assert conv["tags"] == [labels.PERSONAL] and conv["auto_label"]["label"] == labels.PERSONAL
    assert "ai_suggestion" not in conv                       # no customer reply left waiting in the box
    why = run(labels.quiet(w.db, WS, conv))
    assert why["auto"] and "Jane labelled this chat Personal" in why["text"]
    w.asked.clear()
    out, _ = w.message(GLORIA, "ok see you")
    assert out["status"] == "left_to_people" and not w.asked   # later messages aren't even read by the AI


def test_a_colleague_is_labelled_team_and_the_owner_is_told(w):
    _says(w, "team", intent="other")
    out, conv = w.message(GLORIA, "Good morning ma, kindly review the Vchain video content")
    assert out["status"] == "left_to_people" and conv["tags"] == [labels.TEAM] and w.sent == []
    assert conv["needs_human"] is True and len(w.alerts) == 1      # work for the owner: they hear about it


def test_jane_can_be_turned_on_for_team_chats(w):
    w.prefs(label_rules=[{"label": labels.TEAM, "jane": True}])
    assert labels.allows(labels.TEAM, w.prefs()["label_rules"])
    assert not labels.allows(labels.TEAM, [])                       # off unless turned on


def test_taking_janes_label_off_gives_the_chat_back_for_good(w):
    _says(w, "personal")
    _, conv = w.message(GLORIA, "Are you coming to mum's for lunch on Sunday?")
    w.tag(conv)                                                     # the owner: "they're a customer"
    out, conv = w.message(GLORIA, "Also, my sister wants to see your price list")
    assert out["status"] == "auto_sent" and conv["tags"] == []      # never labelled again
    assert len(w.sent) == 1


def test_not_sure_means_jane_answers_as_before(w):
    _says(w, "personal", sure=60)
    out, conv = w.message(STRANGER, "hello, who is this?")
    assert out["status"] == "auto_sent" and not conv.get("tags") and "auto_label" not in conv


def test_a_customer_is_never_labelled(w):
    _says(w, "customer", intent="purchase")
    out, conv = w.message(STRANGER, "I want the starter plan")
    assert out["status"] == "auto_sent" and not conv.get("tags")


def test_an_owner_label_is_never_replaced(w):
    _, conv = w.message(GLORIA)
    w.tag(conv, "VIP")
    _says(w, "personal")
    _, conv = w.message(GLORIA, "Are you coming to mum's on Sunday?")
    assert conv["tags"] == ["VIP"] and "auto_label" not in conv


def test_a_chat_from_an_ad_is_never_labelled(w):
    _says(w, "personal")
    out, conv = w.message(STRANGER, "my mum told me about you", ad="ad_7")
    assert labels.PERSONAL not in (conv.get("tags") or []) and out["status"] == "auto_sent"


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
