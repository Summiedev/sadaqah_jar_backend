"""Regressions found by the post-migration live sweep of every endpoint.

Two failure modes only show up against a real PostgreSQL and the real router
table, so they are pinned here rather than fixed blind:

1. ``GET /journey/history`` built one ``UNION ALL`` whose first branch
   selected ``mood`` (varchar) with no cast; Postgres then typed the integer
   columns after it as ``text`` and rejected the union.
2. Literal paths that share a prefix with a ``/{id}`` route were declared
   after it, so ``/family/invitations`` and ``/books/bookmarks`` were captured
   by the int path validator and answered 422 instead of reaching the handler.
"""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.security import create_access_token, hash_password
from app.db.session import SessionLocal
from app.main import app
from app.models.user import Role, User

client = TestClient(app)
API = "/api/v1"


@pytest.fixture()
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _user(db, username="routes"):
    suffix = uuid4().hex
    user = User(
        username=f"{username}_{suffix}",
        email=f"{username}_{suffix}@test.com",
        hashed_password=hash_password("TestPass123"),
        role=Role.USER,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _headers(user_id, role="USER"):
    token = create_access_token({"sub": str(user_id), "role": role})
    return {"Authorization": f"Bearer {token}"}


def _clean_user(db, user):
    db.delete(user)
    db.commit()


@pytest.mark.parametrize(
    "path",
    ["/family/invitations", "/family/invitations/incoming", "/books/bookmarks"],
)
def test_literal_routes_are_not_shadowed_by_id_routes(db, path):
    user = _user(db, "literal_route")
    try:
        resp = client.get(f"{API}{path}", headers=_headers(user.id))
        assert resp.status_code == 200, resp.text
    finally:
        _clean_user(db, user)


def test_history_union_is_valid_for_a_user_with_no_events(db):
    user = _user(db, "history_empty")
    try:
        resp = client.get(f"{API}/journey/history", headers=_headers(user.id))
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"] == []
    finally:
        _clean_user(db, user)
