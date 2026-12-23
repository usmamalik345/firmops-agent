def _auth(api, persona):
    response = api.post("/api/session", json={"persona": persona})
    assert response.status_code == 200, response.text
    return {"Authorization": "Bearer " + response.json()["token"]}


def test_health(api):
    assert api.get("/api/health").json()["status"] == "ok"


def test_demo_flow(api):
    assert api.get("/api/overview").status_code == 401
    amira = _auth(api, "staff_a")
    cited = api.post(
        "/api/chat",
        headers=amira,
        json={"message": "What is the director loan balance for Harbor & Pine Ltd?"},
    )
    assert cited.status_code == 200
    assert "18420.00" in cited.json()["answer"]
    assert cited.json()["citations"][0]["page"] == 2

    leo = _auth(api, "staff_b")
    blocked = api.post(
        "/api/chat",
        headers=leo,
        json={"message": "What is the director loan balance for Harbor & Pine Ltd?"},
    )
    assert blocked.json()["refusal"] is True
    assert "18420" not in blocked.json()["answer"]

    numbers = api.post(
        "/api/chat",
        headers=amira,
        json={"message": "How many open deadlines do I have?"},
    )
    assert "open_deadlines=4" in numbers.json()["answer"]

    draft = api.post(
        "/api/chat",
        headers=amira,
        json={"message": "Draft a reminder to Harbor & Pine Ltd about the missing documents"},
    )
    approval_id = draft.json()["approval_id"]
    assert approval_id
    denied = api.post(f"/api/approvals/{approval_id}/approve", headers=leo)
    assert denied.status_code == 403
    approved = api.post(f"/api/approvals/{approval_id}/approve", headers=amira)
    assert approved.json()["status"] == "approved"
    assert approved.json()["sent"] is False

    partner = _auth(api, "partner")
    firm = api.post(
        "/api/chat",
        headers=partner,
        json={"message": "How many open deadlines does the firm have?"},
    )
    assert "firm_open_deadlines=35" in firm.json()["answer"]
    assert api.get("/api/audit", headers=amira).json()["audit"]
    assert api.get("/api/runs", headers=amira).json()["runs"]

    reset = api.post("/api/demo/reset", headers=amira)
    assert reset.status_code == 200
    again = api.post(
        "/api/chat",
        headers=amira,
        json={"message": "What is the director loan balance for Harbor & Pine Ltd?"},
    )
    assert "18420.00" in again.json()["answer"]
