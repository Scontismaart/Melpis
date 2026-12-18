from datetime import datetime
import unittest
from uuid import uuid4

from src.core.ai_reliability.scoped_projection import Snapshot, project


class ScopeTests(unittest.TestCase):
    def setUp(self):
        self.org = str(uuid4())
        self.now = datetime.fromisoformat("2026-10-10T12:00:00+02:00")
        self.snap = Snapshot(self.org, 1, {"orari": "09-17"}, {}, (),
                             ({"date":"2026-10-10","time":"10:00","free":2},),
                             frozenset({"profile","availability"}))

    def test_no_rag_required_or_past_slot(self):
        rows = project(self.snap, tenant=self.org, epoch=1, now=self.now)
        self.assertEqual([(r["source_kind"], r["content"]) for r in rows], [("profile", "09-17")])

    def test_scope_and_epoch(self):
        for tenant, epoch in ((str(uuid4()),1), ("",1), (self.org,2)):
            with self.assertRaises(PermissionError):
                project(self.snap, tenant=tenant, epoch=epoch, now=self.now)

    def test_mixed_row(self):
        self.snap.profile["organization_id"] = str(uuid4())
        with self.assertRaises(PermissionError):
            project(self.snap, tenant=self.org, epoch=1, now=self.now)

    def test_denied(self):
        snap = Snapshot(self.org,1,{"orari":"secret"},{},(),(),frozenset())
        self.assertEqual(project(snap, tenant=self.org, epoch=1, now=self.now), [])
