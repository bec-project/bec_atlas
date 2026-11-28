"""Regression tests for session logbook discovery and migration compatibility."""

import mongomock
import pytest
from bson import ObjectId
from scilog.models import Logbook

from bec_atlas.ingestor.scilog_session_scopes import reconcile_session_scilog_logbooks
from bec_atlas.model.model import Session


@pytest.fixture
def scopes():
    db = mongomock.MongoClient().atlas
    db.messaging_services.create_index([("parent_id", 1), ("scope", 1)], unique=True)
    session = Session(
        id=ObjectId(),
        name="session",
        deployment_id=ObjectId(),
        experiment_id="p123",
        owner_groups=["owners"],
        access_groups=["p123"],
    )
    return db, session


def test_discovers_all_and_preserves_default_and_renames(scopes):
    db, session = scopes
    books = [Logbook(id="a", name="Alignment"), Logbook(id="b", name="Commissioning")]
    reconcile_session_scilog_logbooks(db, session, books)
    assert {s["scope"] for s in db.messaging_services.find()} == {
        "default",
        "Alignment",
        "Commissioning",
    }
    db.messaging_services.update_one({"scope": "Alignment"}, {"$set": {"scope": "custom"}})
    books[0].name = "Renamed in SciLog"
    reconcile_session_scilog_logbooks(db, session, books[::-1])
    assert db.messaging_services.count_documents({}) == 3
    assert db.messaging_services.find_one({"scope": "custom"})["name"] == "Renamed in SciLog"
    assert db.messaging_services.find_one({"scope": "default"})["logbook_id"] == "a"


def test_refresh_eligibility_and_preserves_manual_disable(scopes):
    db, session = scopes
    books = [Logbook(id="a", name="A"), Logbook(id="b", name="B")]
    reconcile_session_scilog_logbooks(db, session, books)
    db.messaging_services.update_one({"scope": "B"}, {"$set": {"enabled": False}})
    reconcile_session_scilog_logbooks(db, session, [])
    assert db.messaging_services.count_documents({"enabled": True}) == 0
    reconcile_session_scilog_logbooks(db, session, books)
    assert db.messaging_services.find_one({"scope": "A"})["enabled"] is True
    assert db.messaging_services.find_one({"scope": "default"})["enabled"] is True
    assert db.messaging_services.find_one({"scope": "B"})["enabled"] is False


def test_duplicate_names_reserved_default_and_deployment_collision(scopes):
    db, session = scopes
    db.messaging_services.insert_one(
        {"parent_id": session.deployment_id, "scope": "Collision", "service_type": "signal"}
    )
    books = [
        Logbook(id="a", name="Collision"),
        Logbook(id="b", name="Collision"),
        Logbook(id="c", name="default"),
    ]
    reconcile_session_scilog_logbooks(db, session, books)
    reconcile_session_scilog_logbooks(db, session, books)
    mappings = list(db.messaging_services.find({"parent_id": session.id}))
    assert len(mappings) == 4
    assert {s["scope"] for s in mappings} == {
        "default",
        "Collision (a)",
        "Collision (b)",
        "default (c)",
    }


def test_existing_legacy_default_does_not_redirect(scopes):
    db, session = scopes
    db.messaging_services.insert_one(
        {
            "parent_id": session.id,
            "scope": "default",
            "service_type": "scilog",
            "logbook_id": "b",
            "enabled": True,
            "name": "B",
        }
    )
    reconcile_session_scilog_logbooks(
        db, session, [Logbook(id="a", name="A"), Logbook(id="b", name="B")]
    )
    assert db.messaging_services.find_one({"scope": "default"})["logbook_id"] == "b"


def test_concurrent_refresh_with_different_names_does_not_duplicate(scopes, monkeypatch):
    db, session = scopes
    collection = db.messaging_services
    insert_one = collection.insert_one
    interleaved = False

    def insert_after_other_refresh(document, *args, **kwargs):
        nonlocal interleaved
        if document["scope"] != "default" and not interleaved:
            interleaved = True
            reconcile_session_scilog_logbooks(db, session, [Logbook(id="a", name="New")])
        return insert_one(document, *args, **kwargs)

    monkeypatch.setattr(collection, "insert_one", insert_after_other_refresh)
    reconcile_session_scilog_logbooks(db, session, [Logbook(id="a", name="Old")])
    named = list(collection.find({"parent_id": session.id, "scope": {"$ne": "default"}}))
    assert len(named) == 1
    assert named[0]["scope"] == "New"


def test_refresh_recreates_logbook_after_generated_mapping_is_retargeted(scopes):
    db, session = scopes
    books = [Logbook(id="a", name="A"), Logbook(id="b", name="B")]
    reconcile_session_scilog_logbooks(db, session, books)
    db.messaging_services.update_one({"scope": "A"}, {"$set": {"logbook_id": "b"}})

    reconcile_session_scilog_logbooks(db, session, books)
    reconcile_session_scilog_logbooks(db, session, books)

    named_a = list(db.messaging_services.find({"logbook_id": "a", "scope": {"$ne": "default"}}))
    assert len(named_a) == 1
    assert named_a[0]["scope"] == "A (a)"
    assert db.messaging_services.find_one({"scope": "A"})["logbook_id"] == "b"
    assert db.messaging_services.count_documents({}) == 4
