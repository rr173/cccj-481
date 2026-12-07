"""Unit tests for physical return-to-stock and remanufacture rules."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from paper_carpet.http_common import HttpError
from paper_carpet.maker_server import MakerService
from paper_carpet.remanufacture import (
    normalize_snapshot,
    reconstruct_full_snapshot,
    snapshot_matches,
)
from paper_carpet.scenario_data import pieces_for_studio, studio_a_templates


def _l_template() -> dict:
    return next(t for t in studio_a_templates() if t["id"] == "T-A-L")


def _d_template() -> dict:
    return next(t for t in studio_a_templates() if t["id"] == "T-A-D")


class ReturnStockTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.service = MakerService(
            str(Path(self.temp.name) / "maker.sqlite3"), "A", "返库测试站")
        self.service.register_template(_l_template())
        self.service.register_piece(pieces_for_studio("A")[0])  # A-L-01
        self.snapshot = normalize_snapshot({
            "cells": _l_template()["shape"],
            "edge_colors": _l_template()["edge_colors"],
        })

    def tearDown(self) -> None:
        self.service.close()
        self.temp.cleanup()

    def _return(self, **overrides):
        payload = {
            "return_id": "RET-1", "removal_event_id": "REM-1",
            "piece_id": "A-L-01", "maker_id": "A", "physical_snapshot": self.snapshot,
        }
        payload.update(overrides)
        return self.service.accept_return(payload)

    def test_return_is_idempotent_and_one_removal_enters_once(self) -> None:
        first = self._return()
        self.assertFalse(first["idempotent"])
        again = self._return()
        self.assertTrue(again["idempotent"])
        # A different return id referencing the same removal returns the same
        # receipt instead of creating a second stock entry.
        same_removal = self._return(return_id="RET-2")
        self.assertTrue(same_removal["idempotent"])
        self.assertEqual(same_removal["return_receipt"]["return_id"], "RET-1")
        # Reusing the return id for a different removal is a conflict.
        with self.assertRaises(HttpError) as ctx:
            self._return(removal_event_id="REM-OTHER")
        self.assertEqual(ctx.exception.status, 409)
        # Only one stock row exists.
        self.assertEqual(len(self.service.list_returns()), 1)
        self.assertEqual(self.service.get_piece("A-L-01")["status"], "returned")

    def test_wrong_maker_and_bad_snapshot_rejected(self) -> None:
        with self.assertRaises(HttpError) as ctx:
            self._return(maker_id="B")
        self.assertEqual(ctx.exception.status, 409)
        bad = normalize_snapshot(self.snapshot)
        bad["edge_colors"][0]["color"] = "wrong-color"
        with self.assertRaises(HttpError) as ctx:
            self._return(return_id="RET-X", removal_event_id="REM-X",
                         physical_snapshot=bad)
        self.assertEqual(ctx.exception.body["code"], "physical_snapshot_mismatch")

    def test_returned_piece_leaves_catalogue_and_cannot_bind(self) -> None:
        self._return()
        self.assertNotIn("A-L-01", [p["piece_id"] for p in self.service.list_pieces()])
        with self.assertRaises(HttpError) as ctx:
            self.service.bind_claim({
                "claim_id": "C", "target": "t", "piece_ids": ["A-L-01"],
                "receipt_token": "tok"})
        self.assertEqual(ctx.exception.status, 409)

    def test_later_template_edit_does_not_change_returned_snapshot(self) -> None:
        self._return()
        tampered = json.loads(json.dumps(_l_template()))
        tampered["edge_colors"][0]["color"] = "tampered"
        self.service.register_template(tampered)
        stock = self.service.get_return("RET-1")
        self.assertTrue(all(e["color"] != "tampered"
                            for e in stock["physical_snapshot"]["edge_colors"]))


class RemadePieceReturnTests(unittest.TestCase):
    """A returned remade piece keeps its pre-departure shape, colours and chain."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.service = MakerService(
            str(Path(self.temp.name) / "maker.sqlite3"), "A", "再制片返库站")
        self.service.register_template(_l_template())
        self.service.register_piece(pieces_for_studio("A")[0])
        snapshot = normalize_snapshot({
            "cells": _l_template()["shape"],
            "edge_colors": _l_template()["edge_colors"]})
        self.service.accept_return({
            "return_id": "RET-O", "removal_event_id": "REM-O",
            "piece_id": "A-L-01", "maker_id": "A", "physical_snapshot": snapshot})
        # Restricted orientations must survive a remade-piece round trip.
        self.service.register_remake({
            "job_id": "JMAKE",
            "inputs": [{"kind": "block", "block_id": "b", "return_id": "RET-O",
                        "cells": [[0, 0]]}],
            "outputs": [{
                "piece_id": "RM-1", "template_id": "TRM-1",
                "allowed_transforms": ["identity", "rotate180"],
                "blocks": [{"block_id": "b", "anchor": [0, 0]}],
                "cut_edges": [
                    {"cell": [0, 0], "side": "N", "color": "cn"},
                    {"cell": [0, 0], "side": "E", "color": "ce"},
                ]}],
        })
        self.remade_snapshot = normalize_snapshot(
            json.loads(self.service.get_piece("RM-1")["physical_snapshot_json"]))

    def tearDown(self) -> None:
        self.service.close()
        self.temp.cleanup()

    def test_remade_return_keeps_orientation_colors_and_source_chain(self) -> None:
        result = self.service.accept_return({
            "return_id": "RET-RM", "removal_event_id": "REM-RM",
            "piece_id": "RM-1", "maker_id": "A",
            "physical_snapshot": self.remade_snapshot})
        receipt = result["return_receipt"]
        self.assertEqual(receipt["origin_kind"], "remade")
        self.assertEqual(receipt["physical_snapshot"]["allowed_transforms"],
                         ["identity", "rotate180"])
        stock = self.service.get_return("RET-RM")
        # Provenance still points at the original return, not reset to RM-1.
        origin = stock["provenance"]["cells"]["[0, 0]"]
        self.assertEqual(origin["origin_piece_id"], "A-L-01")
        self.assertEqual(origin["origin_return_id"], "RET-O")
        self.assertTrue(any(step.get("step") == "remade_return"
                            for step in origin["chain"]))

    def test_remade_return_rejects_tampered_snapshot(self) -> None:
        bad = normalize_snapshot(self.remade_snapshot)
        bad["edge_colors"][0]["color"] = "tampered-rm"
        with self.assertRaises(HttpError) as ctx:
            self.service.accept_return({
                "return_id": "RET-RM-BAD", "removal_event_id": "REM-RM-BAD",
                "piece_id": "RM-1", "maker_id": "A", "physical_snapshot": bad})
        self.assertEqual(ctx.exception.body["code"], "physical_snapshot_mismatch")


class RemakeJobTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.service = MakerService(
            str(Path(self.temp.name) / "maker.sqlite3"), "A", "再制测试站")
        for tpl in studio_a_templates():
            self.service.register_template(tpl)
        self.service.register_piece(pieces_for_studio("A")[0])  # A-L-01
        self.service.register_piece(pieces_for_studio("A")[2])  # A-D-01
        l_snap = normalize_snapshot({
            "cells": _l_template()["shape"], "edge_colors": _l_template()["edge_colors"]})
        d_snap = normalize_snapshot({
            "cells": _d_template()["shape"], "edge_colors": _d_template()["edge_colors"]})
        self.service.accept_return({"return_id": "RET-L", "removal_event_id": "REM-L",
                                    "piece_id": "A-L-01", "maker_id": "A",
                                    "physical_snapshot": l_snap})
        self.service.accept_return({"return_id": "RET-D", "removal_event_id": "REM-D",
                                    "piece_id": "A-D-01", "maker_id": "A",
                                    "physical_snapshot": d_snap})
        # A second L-shaped registered piece/return gives two corner cells whose
        # touching (N/E) sides are internal edges and therefore genuinely cut.
        self.service.register_piece({"piece_id": "A-L-03", "template_id": "T-A-L",
                                     "serial": "A-L-03"})
        self.service.accept_return({"return_id": "RET-L2", "removal_event_id": "REM-L2",
                                    "piece_id": "A-L-03", "maker_id": "A",
                                    "physical_snapshot": l_snap})

    def tearDown(self) -> None:
        self.service.close()
        self.temp.cleanup()

    def test_block_must_be_connected(self) -> None:
        job = {
            "job_id": "J",
            "inputs": [{"kind": "block", "block_id": "b", "return_id": "RET-L",
                        "cells": [[0, 1], [1, 0]]}],  # diagonal, not edge-connected
            "outputs": [{
                "piece_id": "PX", "template_id": "TPX",
                "blocks": [{"block_id": "b", "anchor": [0, 0]}]}],
        }
        with self.assertRaises(HttpError) as ctx:
            self.service.register_remake(job)
        self.assertEqual(ctx.exception.body["code"], "block_not_connected")

    def test_same_id_changed_content_conflicts_and_is_atomic(self) -> None:
        payload = {
            "job_id": "JOB-1",
            "inputs": [{"kind": "block", "block_id": "b", "return_id": "RET-L",
                        "cells": [[0, 0]]}],
            "outputs": [{
                "piece_id": "P1", "template_id": "TP1",
                "blocks": [{"block_id": "b", "anchor": [0, 0]}],
                "cut_edges": [
                    {"cell": [0, 0], "side": "N", "color": "cn"},
                    {"cell": [0, 0], "side": "E", "color": "ce"},
                ]}],
        }
        ok = self.service.register_remake(payload)
        self.assertFalse(ok["idempotent"])
        self.assertTrue(self.service.register_remake(payload)["idempotent"])
        changed = json.loads(json.dumps(payload))
        changed["outputs"][0]["piece_id"] = "P2"
        with self.assertRaises(HttpError) as ctx:
            self.service.register_remake(changed)
        self.assertEqual(ctx.exception.body["code"], "idempotency_conflict")
        # P2 must not exist and the cell is consumed exactly once.
        with self.assertRaises(HttpError):
            self.service.get_piece("P2")

    def test_each_cell_consumed_once_across_jobs(self) -> None:
        first = {
            "job_id": "JA",
            "inputs": [{"kind": "block", "block_id": "b", "return_id": "RET-L",
                        "cells": [[0, 0]]}],
            "outputs": [{
                "piece_id": "PA", "template_id": "TPA",
                "blocks": [{"block_id": "b", "anchor": [0, 0]}],
                "cut_edges": [
                    {"cell": [0, 0], "side": "N", "color": "cn"},
                    {"cell": [0, 0], "side": "E", "color": "ce"},
                ]}],
        }
        self.service.register_remake(first)
        reuse = json.loads(json.dumps(first))
        reuse["job_id"] = "JB"
        reuse["outputs"][0]["piece_id"] = "PB"
        reuse["outputs"][0]["template_id"] = "TPB"
        with self.assertRaises(HttpError) as ctx:
            self.service.register_remake(reuse)
        self.assertEqual(ctx.exception.body["code"], "cell_not_available")

    def test_splice_requires_matching_colours(self) -> None:
        # Two monomino blocks side by side; block b's W is inherited border-violet.
        good = {
            "job_id": "JSP",
            "inputs": [
                {"kind": "block", "block_id": "b1", "return_id": "RET-L", "cells": [[0, 0]]},
                {"kind": "block", "block_id": "b2", "return_id": "RET-D", "cells": [[0, 0]]},
            ],
            "outputs": [{
                "piece_id": "PD", "template_id": "TPD",
                "blocks": [{"block_id": "b1", "anchor": [0, 0]},
                           {"block_id": "b2", "anchor": [1, 0]}],
                "cut_edges": [
                    {"cell": [0, 0], "side": "N", "color": "cn"},
                    {"cell": [0, 0], "side": "E", "color": "border-violet"},
                    {"cell": [1, 0], "side": "E", "color": "ce"},
                ]}],
        }
        result = self.service.register_remake(good)
        splices = result["job"]["outputs"][0]["splices"]
        self.assertTrue(splices)
        self.assertTrue(all(s["color_a"] == s["color_b"] for s in splices))

        bad = {
            "job_id": "JSP-BAD",
            "inputs": [
                {"kind": "block", "block_id": "c1", "return_id": "RET-L", "cells": [[1, 0]]},
                {"kind": "block", "block_id": "c2", "return_id": "RET-D", "cells": [[1, 0]]},
            ],
            "outputs": [{
                "piece_id": "PDB", "template_id": "TPDB",
                "blocks": [{"block_id": "c1", "anchor": [0, 0]},
                           {"block_id": "c2", "anchor": [1, 0]}],
                # c1.E recoloured to clash with c2's inherited W colour.
                "cut_edges": [
                    {"cell": [0, 0], "side": "W", "color": "clash"},
                    {"cell": [0, 0], "side": "N", "color": "cn"},
                    {"cell": [1, 0], "side": "E", "color": "ce"},
                ]}],
        }
        with self.assertRaises(HttpError) as ctx:
            self.service.register_remake(bad)
        self.assertEqual(ctx.exception.body["code"], "inherited_edge_recolor")
        # Failed job created nothing and the fresh cells remain available.
        with self.assertRaises(HttpError):
            self.service.get_piece("PDB")
        self.assertIn([1, 0], self.service.get_return("RET-L")["available_cells"])

    def test_cut_splice_mismatch_between_two_genuine_cut_sides(self) -> None:
        # Two L-corner monominoes stacked vertically.  The corner cell (0,0) has
        # no original N outer edge, so both touching sides are genuinely cut
        # edges the worker colours; different colours must be rejected.
        payload = {
            "job_id": "JCM",
            "inputs": [
                {"kind": "block", "block_id": "b1", "return_id": "RET-L", "cells": [[0, 0]]},
                # rotate180 puts the source corner's internal N edge on the
                # output S side, so the splice is a genuinely cut (uncoloured) edge.
                {"kind": "block", "block_id": "b2", "return_id": "RET-L2", "cells": [[0, 0]],
                 "transform": "rotate180"},
            ],
            "outputs": [{
                "piece_id": "PCM", "template_id": "TPCM",
                # b1 at (0,0); b2 stacked at (0,1) so b1.N meets b2.S.
                "blocks": [{"block_id": "b1", "anchor": [0, 0]},
                           {"block_id": "b2", "anchor": [0, 1]}],
                "cut_edges": [
                    {"cell": [0, 0], "side": "N", "color": "lower-join"},
                    {"cell": [0, 0], "side": "E", "color": "e0"},
                    {"cell": [0, 1], "side": "S", "color": "upper-join"},
                    {"cell": [0, 1], "side": "W", "color": "w1"},
                ]}],
        }
        with self.assertRaises(HttpError) as ctx:
            self.service.register_remake(payload)
        self.assertEqual(ctx.exception.body["code"], "splice_color_mismatch")
        # Matching colours make the same splice valid.
        good = json.loads(json.dumps(payload))
        good["job_id"] = "JCM-OK"
        good["outputs"][0]["piece_id"] = "PCM2"
        good["outputs"][0]["template_id"] = "TPCM2"
        good["outputs"][0]["cut_edges"][2]["color"] = "lower-join"
        result = self.service.register_remake(good)
        self.assertEqual(result["job"]["output_piece_ids"], ["PCM2"])

    def test_whole_piece_recycle_keeps_origin_chain(self) -> None:
        # Build a remade monomino first.
        self.service.register_remake({
            "job_id": "JW1",
            "inputs": [{"kind": "block", "block_id": "b", "return_id": "RET-L",
                        "cells": [[0, 0]]}],
            "outputs": [{
                "piece_id": "RM", "template_id": "TRM",
                "blocks": [{"block_id": "b", "anchor": [0, 0]}],
                "cut_edges": [
                    {"cell": [0, 0], "side": "N", "color": "cn"},
                    {"cell": [0, 0], "side": "E", "color": "ce"},
                ]}],
        })
        recycled = self.service.register_remake({
            "job_id": "JW2",
            "inputs": [{"kind": "whole_piece", "piece_id": "RM", "block_id": "w"}],
            "outputs": [{
                "piece_id": "RM2", "template_id": "TRM2",
                "blocks": [{"block_id": "w", "anchor": [0, 0]}]}],
        })
        self.assertEqual(recycled["job"]["output_piece_ids"], ["RM2"])
        self.assertEqual(self.service.get_piece("RM")["status"], "consumed")
        prov = self.service.piece_provenance("RM2")
        self.assertEqual(prov["cells"][0]["origin_piece_id"], "A-L-01")
        self.assertEqual(prov["cells"][0]["origin_return_id"], "RET-L")

    def test_one_job_can_produce_multiple_outputs(self) -> None:
        result = self.service.register_remake({
            "job_id": "JMULTI",
            "inputs": [
                {"kind": "block", "block_id": "b1", "return_id": "RET-L", "cells": [[0, 0]]},
                {"kind": "block", "block_id": "b2", "return_id": "RET-L", "cells": [[1, 0]]},
            ],
            "outputs": [
                {"piece_id": "O1", "template_id": "TO1",
                 "blocks": [{"block_id": "b1", "anchor": [0, 0]}],
                 "cut_edges": [
                     {"cell": [0, 0], "side": "N", "color": "n1"},
                     {"cell": [0, 0], "side": "E", "color": "e1"},
                 ]},
                {"piece_id": "O2", "template_id": "TO2",
                 "blocks": [{"block_id": "b2", "anchor": [0, 0]}],
                 "cut_edges": [{"cell": [0, 0], "side": "W", "color": "w2"}]},
            ],
        })
        self.assertEqual(result["job"]["output_piece_ids"], ["O1", "O2"])
        # Each new piece carries its own per-cell origin, no shared/duplicate row.
        self.assertEqual(self.service.piece_provenance("O1")["cells"][0]["origin_cell"], [0, 0])
        self.assertEqual(self.service.piece_provenance("O2")["cells"][0]["origin_cell"], [1, 0])
        # The third cell remains available under the original return coordinates.
        self.assertEqual(self.service.get_return("RET-L")["available_cells"], [[0, 1]])

    def test_bound_remade_piece_cannot_be_remanufactured(self) -> None:
        self.service.register_remake({
            "job_id": "JB1",
            "inputs": [{"kind": "block", "block_id": "b", "return_id": "RET-L",
                        "cells": [[0, 0]]}],
            "outputs": [{
                "piece_id": "RMB", "template_id": "TRMB",
                "blocks": [{"block_id": "b", "anchor": [0, 0]}],
                "cut_edges": [
                    {"cell": [0, 0], "side": "N", "color": "cn"},
                    {"cell": [0, 0], "side": "E", "color": "ce"},
                ]}],
        })
        self.service.bind_claim({"claim_id": "C", "target": "t",
                                 "piece_ids": ["RMB"], "receipt_token": "tok"})
        with self.assertRaises(HttpError) as ctx:
            self.service.register_remake({
                "job_id": "JB2",
                "inputs": [{"kind": "whole_piece", "piece_id": "RMB", "block_id": "w"}],
                "outputs": [{"piece_id": "NEVER", "template_id": "TNEVER",
                             "blocks": [{"block_id": "w", "anchor": [0, 0]}]}]})
        self.assertEqual(ctx.exception.body["code"], "piece_claim_bound")


class SnapshotReconstructionTests(unittest.TestCase):
    def test_full_snapshot_recovers_seam_hidden_edges(self) -> None:
        tpl = _l_template()
        # Simulate an identity placement whose stored segments omit one outer edge
        # because it sat on an internal carpet seam.
        placement = {
            "template_id": "T-A-L",
            "transform": "identity",
            "anchor": [0, 0],
            "cells": tpl["shape"],
            "segment_colors": {},
        }
        full = reconstruct_full_snapshot(
            placement, tpl, "identity", (0, 0), tpl["allowed_transforms"])
        self.assertEqual({tuple(c) for c in full["cells"]},
                         {tuple(c) for c in tpl["shape"]})
        self.assertEqual(len(full["edge_colors"]), len(tpl["edge_colors"]))
        self.assertTrue(snapshot_matches(full, normalize_snapshot(
            {"cells": tpl["shape"], "edge_colors": tpl["edge_colors"]})))


if __name__ == "__main__":
    unittest.main()
