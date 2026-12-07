"""Service-level tests for unique claim binding and idempotent handoffs."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from paper_carpet.http_common import HttpError
from paper_carpet.maker_server import MakerService
from paper_carpet.scenario_data import pieces_for_studio, studio_a_templates


class MakerBindingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "maker.sqlite3"
        self.service = MakerService(str(self.db), "A", "测试制作站")
        self.template = studio_a_templates()[0]
        self.piece = pieces_for_studio("A")[0]
        self.service.register_template(self.template)
        self.service.register_piece(self.piece)

    def tearDown(self) -> None:
        self.service.close()
        self.temp.cleanup()

    def test_one_piece_binds_to_one_claim_target(self) -> None:
        receipt = self.service.bind_claim({
            "claim_id": "C1", "target": "林岚", "piece_ids": ["A-L-01"],
            "receipt_token": "token-1",
        })
        self.assertEqual(receipt["piece_ids"], ["A-L-01"])

        with self.assertRaises(HttpError) as ctx:
            self.service.bind_claim({
                "claim_id": "C2", "target": "另一个人", "piece_ids": ["A-L-01"],
                "receipt_token": "token-2",
            })
        self.assertEqual(ctx.exception.status, 409)
        self.assertIn("already bound to claim C1", str(ctx.exception))

        piece = self.service.get_piece("A-L-01")
        self.assertEqual(piece["bound_claim_id"], "C1")
        self.assertEqual(piece["bound_target"], "林岚")

    def test_handoff_is_recorded_once_and_survives_process_restart(self) -> None:
        receipt = self.service.bind_claim({
            "claim_id": "C1", "target": "林岚", "piece_ids": ["A-L-01"],
            "receipt_token": "token-1",
        })
        handoff = self.service.record_handoff({
            **receipt,
            "occurred_at": "2026-12-07T10:00:00",
            "source": "offline_console",
        })
        self.assertFalse(handoff["idempotent"])
        handoff_receipt = handoff["handoff_receipt"]

        replay = self.service.record_handoff(handoff_receipt)
        self.assertTrue(replay["idempotent"])
        self.assertEqual(
            replay["handoff_receipt"]["handoff_id"],
            handoff_receipt["handoff_id"],
        )
        self.assertEqual(len(self.service.list_handoffs()), 1)
        self.assertEqual(self.service.get_piece("A-L-01")["status"], "handed_over")

        # Simulate restarting the maker process with the same database file.
        self.service.close()
        restarted = MakerService(str(self.db), "A", "测试制作站")
        try:
            self.assertEqual(len(restarted.list_handoffs()), 1)
            piece = restarted.get_piece("A-L-01")
            self.assertEqual(piece["status"], "handed_over")
            self.assertEqual(piece["bound_claim_id"], "C1")
            duplicate = restarted.record_handoff(handoff_receipt)
            self.assertTrue(duplicate["idempotent"])
            self.assertEqual(len(restarted.list_handoffs()), 1)
        finally:
            restarted.close()


if __name__ == "__main__":
    unittest.main()
