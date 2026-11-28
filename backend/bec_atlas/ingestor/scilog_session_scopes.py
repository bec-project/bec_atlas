"""Synchronize session SciLog scopes with the proposal group's writable logbooks."""

from __future__ import annotations

import hashlib

from bson import ObjectId
from pymongo.errors import DuplicateKeyError
from scilog.models import Logbook

from bec_atlas.model.model import Session


def _service_data(session: Session, logbook: Logbook, scope: str) -> dict:
    return {
        "parent_id": session.id,
        "service_type": "scilog",
        "scope": scope,
        "enabled": True,
        "logbook_id": logbook.id,
        "name": logbook.name,
        "owner_groups": session.owner_groups,
        "access_groups": session.access_groups,
    }


def _ensure_legacy_default_scope(collection, session: Session, logbooks: list[Logbook]) -> None:
    """Migration compatibility. Remove after callers stop using the 'default' scope.

    Preserve existing mappings, including a user-selected default. New sessions retain the
    historical first-result alias until BEC clients select named scopes explicitly.
    """
    if not logbooks:
        return
    try:
        collection.update_one(
            {"parent_id": session.id, "scope": "default"},
            {"$setOnInsert": _service_data(session, logbooks[0], "default")},
            upsert=True,
        )
    except DuplicateKeyError:
        # Another session activation created the compatibility alias concurrently.
        pass


def reconcile_session_scilog_logbooks(db, session: Session, logbooks: list[Logbook]) -> None:
    """Reconcile a successfully fetched eligible list while preserving scope names.

    The caller must fetch the complete list before invoking this function. An empty list
    disables unavailable mappings. Fetch failures must leave existing mappings untouched.
    """
    collection = db["messaging_services"]
    parent = {"parent_id": session.id, "service_type": "scilog"}
    _ensure_legacy_default_scope(collection, session, logbooks)
    eligible = {logbook.id: logbook for logbook in logbooks}
    for service in collection.find(parent):
        logbook = eligible.get(service["logbook_id"])
        if logbook is None:
            # Remember only automatic disables, preserving explicitly disabled destinations.
            collection.update_one(
                {"_id": service["_id"], "logbook_id": service["logbook_id"], "enabled": True},
                {"$set": {"enabled": False, "scilog_unavailable": True}},
            )
            continue
        collection.update_one(
            {"_id": service["_id"], "logbook_id": service["logbook_id"]},
            {"$set": {"name": logbook.name}},
        )
        collection.update_one(
            {
                "_id": service["_id"],
                "logbook_id": service["logbook_id"],
                "scilog_unavailable": True,
            },
            {"$set": {"enabled": True}, "$unset": {"scilog_unavailable": ""}},
        )

    for logbook in logbooks:
        # The default alias is deliberately excluded from named-scope discovery.
        if collection.find_one({**parent, "logbook_id": logbook.id, "scope": {"$ne": "default"}}):
            continue
        # Stable identity also prevents duplicate mappings if concurrent refreshes see a
        # renamed logbook, or a scope is renamed between the read and the insert.
        identity = f"{session.id}:{logbook.id}".encode()
        service_id = ObjectId(hashlib.sha256(identity).digest()[:12])
        identity_suffix = 0
        base = (logbook.name or "logbook").strip() or "logbook"
        scope = base
        suffix = 0
        while True:
            existing = collection.find_one(
                {"parent_id": {"$in": [session.id, session.deployment_id]}, "scope": scope}
            )
            if existing is not None:
                if (
                    existing.get("parent_id") == session.id
                    and existing.get("service_type") == "scilog"
                    and existing.get("logbook_id") == logbook.id
                    and scope != "default"
                ):
                    break
                suffix += 1
                scope = (
                    f"{base} ({logbook.id})" if suffix == 1 else f"{base} ({logbook.id}-{suffix})"
                )
                continue
            try:
                collection.insert_one({"_id": service_id, **_service_data(session, logbook, scope)})
                break
            except DuplicateKeyError:
                occupant = collection.find_one({"_id": service_id})
                if occupant is not None:
                    if (
                        occupant.get("parent_id") == session.id
                        and occupant.get("service_type") == "scilog"
                        and occupant.get("logbook_id") == logbook.id
                        and occupant.get("scope") != "default"
                    ):
                        break
                    # A user may have retargeted the generated mapping. Preserve that
                    # mapping and choose the next stable identity for this logbook.
                    identity_suffix += 1
                    salted_identity = identity + f":{identity_suffix}".encode()
                    service_id = ObjectId(hashlib.sha256(salted_identity).digest()[:12])
                # A different logbook may have won the scope. Re-read before retrying.
                continue
