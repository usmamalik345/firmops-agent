from sqlalchemy import select

from app.agents.graph import run_agent
from app.corpus import build_plans
from app.models import ApprovalQueue, StaffUser
from app.telemetry import setup_telemetry


def _actor(db, name):
    return db.scalar(select(StaffUser).where(StaffUser.full_name == name))


def test_rag_sql_refusal_and_approval(db):
    plans = build_plans()
    setup_telemetry()
    amira = _actor(db, "Amira Hassan")
    cited = run_agent(db, actor_id=amira.id, message=plans[0].question)
    assert "18420.00" in cited["answer"]
    assert cited["citations"]
    assert cited["citations"][0]["page"] == 2
    assert cited["route"] == "rag"

    numbers = run_agent(db, actor_id=amira.id, message="How many open deadlines do I have?")
    assert "open_deadlines=4" in numbers["answer"]
    assert numbers["tool_name"] == "staff_workload"

    leo = _actor(db, "Leo Martins")
    blocked = run_agent(db, actor_id=leo.id, message=plans[0].question)
    assert blocked["refusal"] is True
    assert "18420" not in blocked["answer"]
    assert plans[0].code not in blocked["answer"]

    draft = run_agent(
        db,
        actor_id=amira.id,
        message=f"Draft a reminder to {plans[0].legal_name} about the missing documents",
    )
    assert draft["approval_id"]
    assert "has not been sent" in draft["answer"]
    row = db.get(ApprovalQueue, draft["approval_id"])
    assert row.status == "pending"
    assert row.draft_payload["sent"] is False


def test_llm_added_number_is_dropped(db, monkeypatch):
    amira = _actor(db, "Amira Hassan")

    class Fake:
        name = "fake"
        provider = "openai"

        def phrase(self, answer, context):
            return answer + " The extra balance is 99999."

    monkeypatch.setattr("app.llm.get_llm", lambda: Fake())
    result = run_agent(db, actor_id=amira.id, message="How many open deadlines do I have?")
    assert "99999" not in result["answer"]
    assert "open_deadlines=4" in result["answer"]
