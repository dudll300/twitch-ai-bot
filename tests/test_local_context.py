"""Channel knowledge (local context) validation, import, direct matching, creative quota and rollback."""

import json
from pathlib import Path
import tempfile
import unittest

from local_context import (
    DOCUMENT_NAME,
    LocalContextManager,
    direct_bundle,
    load_document,
    prepare_context,
    save_document,
    validate_document,
)
from local_context_builder import export_cards_json, parse_import_cards


def _card(card_id="loss", name="Сасун", aliases=None, *, situational=True, **extra):
    row = {
        "id": card_id,
        "name": name,
        "aliases": aliases if aliases is not None else ["sasun"],
        "meaning": "Местный подкол по поводу серии проигрышей.",
        "situations": "Несколько поражений подряд, дружеский разговор.",
        "avoid": "Не использовать при расстройстве.",
        "example": "Опять сасун",
        "enabled": True,
        "allow_situational": situational,
    }
    row.update(extra)
    return row


def _doc(cards=None, **settings):
    cfg = {"enabled": True, "global_pause_seconds": 300, "card_pause_seconds": 1800,
           "hourly_limit": 4, "max_per_reply": 1}
    cfg.update(settings)
    return {"version": 1, "settings": cfg, "cards": [_card()] if cards is None else cards}


class LocalContextTests(unittest.TestCase):
    def test_missing_and_corrupt_documents_never_create_or_overwrite_files(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            path = root / DOCUMENT_NAME
            snap = load_document(path)
            self.assertFalse(snap.settings.enabled)
            self.assertEqual(list(root.iterdir()), [])

            path.write_bytes(b'{"version": 1, "cards": broken')
            corrupt = load_document(path)
            self.assertTrue(corrupt.error)
            self.assertEqual(path.read_bytes(), b'{"version": 1, "cards": broken')

            # Corrupt dictionary does not break manager snapshot (degrades safely).
            mgr = LocalContextManager(root, emit=lambda _: None)
            self.assertTrue(mgr.snapshot().error)
            self.assertEqual(mgr.snapshot().cards, ())

    def test_schema_validation_rejects_bad_types_duplicates_and_card_overflow(self):
        for bad in (
            _doc(enabled=1),
            _doc(hourly_limit=-1),
            _doc(max_per_reply=2),
            _doc([_card(), _card("other", "Other", ["SASUN"])]),
            _doc([_card(str(i), f"Name{i}", [f"a{i}"], situational=False) for i in range(41)]),
        ):
            with self.subTest(bad=str(bad)[:80]), self.assertRaises(ValueError):
                validate_document(bad)

    def test_import_parses_strict_booleans_counts_skipped_and_roundtrips_export(self):
        for falsy in (False, "false", 0, "0", "off", "no", "invalid"):
            res = parse_import_cards(json.dumps([{"name": "Card", "meaning": "test", "enabled": falsy, "allow_situational": falsy, "situations": "here"}]))
            self.assertFalse(res.cards[0]["enabled"], repr(falsy))
            self.assertFalse(res.cards[0]["allow_situational"], repr(falsy))

        rows = [dict(name=f"Card{i}", meaning="meaning", enabled=True) for i in range(44)]
        overflow = parse_import_cards(json.dumps(rows))
        self.assertEqual(len(overflow.cards), 40)
        self.assertEqual(overflow.skipped, 4)

        exported = export_cards_json(_doc([_card(), _card("new1", "Прик", ["прикол"], situational=False)]))
        dup = parse_import_cards(exported, existing_cards=[_card()])
        self.assertEqual([c["name"] for c in dup.cards], ["Прик"])
        self.assertEqual(dup.skipped, 1)

    def test_direct_matching_exact_alias_active_game_and_no_fuzzy_substrings(self):
        snap = validate_document(_doc([
            _card("ow2", "Overwatch 2", ["овервотч", "ow2"], situational=False),
            _card("loss", "Сасун", ["sasun"], situational=True),
        ]))
        self.assertEqual([c.id for c in direct_bundle(snap, "опять sasun в чате").direct], ["loss"])
        # No substring match inside another word.
        self.assertEqual(direct_bundle(snap, "мегасасунище").direct, ())
        # Active game auto-activates matching card.
        self.assertEqual([c.id for c in direct_bundle(snap, "берём хг", active_game="Overwatch 2").direct], ["ow2"])

    def test_creative_quota_pause_rollback_and_live_disable_invalidation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            now = [1000.0]
            save_document(root / DOCUMENT_NAME, _doc(global_pause_seconds=300, card_pause_seconds=1800, hourly_limit=2))
            mgr = LocalContextManager(root, clock=lambda: now[0], emit=lambda _: None)

            bundle = prepare_context(mgr, "простая реплика", creative=True)
            self.assertTrue(bundle.creative)
            lease = mgr.reserve_publish(bundle, "loss")
            self.assertIsNotNone(lease)
            # Failed publish rolls back reservation without consuming quota.
            mgr.complete_publish(lease, success=False)
            lease2 = mgr.reserve_publish(bundle, "loss")
            self.assertIsNotNone(lease2)
            mgr.complete_publish(lease2, success=True)
            # Inside global/card pause -> creative no longer available, direct still works.
            now[0] += 10.0
            self.assertFalse(prepare_context(mgr, "простая реплика", creative=True).creative)
            self.assertEqual([c.id for c in prepare_context(mgr, "sasun", creative=False).direct], ["loss"])

            # Live disable invalidates an already-prepared bundle before publish.
            now[0] += 2000.0
            fresh_bundle = prepare_context(mgr, "новая реплика", creative=True)
            save_document(root / DOCUMENT_NAME, _doc(enabled=False))
            self.assertIsNone(mgr.reserve_publish(fresh_bundle, "loss"))


if __name__ == "__main__":
    unittest.main()
