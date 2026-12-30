import json
import tempfile
import unittest
from pathlib import Path

import sku_matrix


class SkuMatrixTests(unittest.TestCase):
    def test_generates_example_format_and_stable_variant_skus(self) -> None:
        settings = sku_matrix.default_settings()
        settings["categories"] = [{"name": "Shoes", "id": 1}]
        settings["brands"] = [{"name": "Nike", "id": 2}]
        settings["starts"]["product"] = 19
        rows = [
            {
                "SKU": "PRD-1",
                "Category": "Shoes",
                "Brand": "Nike",
                "Variants": json.dumps(
                    [{"Color": f"Color {index}"} for index in range(1, 44)]
                ),
            }
        ]

        generated, updated = sku_matrix.apply_sku_matrix(rows, settings)
        retried, _ = sku_matrix.apply_sku_matrix(rows, updated)
        variants = json.loads(generated[0]["Variants"])

        self.assertEqual(generated[0]["SKU"], "SKY-001002019000")
        self.assertEqual(variants[42]["sku"], "SKY-001002019043")
        self.assertEqual(generated, retried)
        self.assertEqual(len({generated[0]["SKU"], *(item["sku"] for item in variants)}), 44)

    def test_auto_assigns_editable_category_and_brand_matrix_ids(self) -> None:
        settings = sku_matrix.default_settings()
        settings["starts"].update(
            {"category": 7, "brand": 11, "product": 3}
        )
        rows = [
            {
                "SKU": "PRD-1",
                "Category": " Shoes ",
                "Brand": "Nike",
                "Variants": "[]",
            },
            {
                "SKU": "PRD-2",
                "Category": "Bags",
                "Brand": "Adidas",
                "Variants": "[]",
            },
        ]

        generated, updated = sku_matrix.apply_sku_matrix(rows, settings)

        self.assertEqual(generated[0]["SKU"], "SKY-007011003000")
        self.assertEqual(generated[1]["SKU"], "SKY-008012003000")
        self.assertEqual(updated["categories"], [
            {"name": "Shoes", "id": 7},
            {"name": "Bags", "id": 8},
        ])
        self.assertEqual(updated["brands"], [
            {"name": "Nike", "id": 11},
            {"name": "Adidas", "id": 12},
        ])

    def test_existing_product_skus_stay_stable_after_matrix_edits(self) -> None:
        settings = sku_matrix.default_settings()
        settings["categories"] = [{"name": "Shoes", "id": 1}]
        settings["brands"] = [{"name": "Nike", "id": 2}]
        row = {
            "SKU": "PRD-1",
            "Category": "Shoes",
            "Brand": "Nike",
            "Variants": "[]",
        }
        first, saved = sku_matrix.apply_sku_matrix([row], settings)
        saved["categories"] = [{"name": "Shoes", "id": 5}]
        saved["brands"] = [{"name": "Nike", "id": 6}]
        retried, updated = sku_matrix.apply_sku_matrix(
            [row, {**row, "SKU": "PRD-2"}], saved
        )

        self.assertEqual(retried[0]["SKU"], first[0]["SKU"])
        self.assertEqual(retried[1]["SKU"], "SKY-005006001000")
        self.assertEqual(updated["products"]["prd-1"]["category_id"], 1)

    def test_matrix_cannot_reuse_a_historical_category_id_for_another_name(self) -> None:
        settings = sku_matrix.default_settings()
        settings["categories"] = [{"name": "Shoes", "id": 1}]
        first, saved = sku_matrix.apply_sku_matrix(
            [
                {
                    "SKU": "PRD-1",
                    "Category": "Shoes",
                    "Brand": "",
                    "Variants": "[]",
                }
            ],
            settings,
        )
        self.assertFalse(first[0].get("SKU Generation Error"))
        saved["categories"] = [{"name": "Bags", "id": 1}]

        with self.assertRaisesRegex(ValueError, "reserved"):
            sku_matrix.validate_settings(saved)

    def test_invalid_product_generation_does_not_block_later_rows(self) -> None:
        settings = sku_matrix.default_settings()
        settings["starts"]["variation"] = 999
        rows = [
            {
                "SKU": "PRD-TOO-MANY",
                "Category": "Shoes",
                "Brand": "",
                "Variants": '[{"Size":"S"},{"Size":"M"}]',
            },
            {
                "SKU": "PRD-OK",
                "Category": "Shoes",
                "Brand": "",
                "Variants": "[]",
            },
        ]

        generated, _ = sku_matrix.apply_sku_matrix(rows, settings)

        self.assertIn("more variants", generated[0]["SKU Generation Error"])
        self.assertEqual(generated[1]["SKU"], "SKY-001000001000")
        self.assertNotIn("SKU Generation Error", generated[1])

    def test_settings_are_saved_and_loaded_with_matrix_assignments(self) -> None:
        settings = sku_matrix.default_settings()
        settings["categories"] = [{"name": "Shoes", "id": 9}]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "settings.json"
            sku_matrix.save_settings(settings, path)

            loaded = sku_matrix.load_settings(path)

        self.assertEqual(loaded, settings)

    def test_rejects_non_three_letter_shop_code(self) -> None:
        settings = sku_matrix.default_settings()
        settings["shop_code"] = "SHOP"

        with self.assertRaisesRegex(ValueError, "exactly three letters"):
            sku_matrix.validate_settings(settings)

    def test_partial_row_error_does_not_burn_product_or_variant_ids(self) -> None:
        settings = sku_matrix.default_settings()
        settings["starts"]["variation"] = 999
        rows = [
            {
                "SKU": "PRD-FAIL",
                "Category": "Shoes",
                "Brand": "Nike",
                "Variants": '[{"Size":"S"},{"Size":"M"}]',
            },
            {
                "SKU": "PRD-OK",
                "Category": "Shoes",
                "Brand": "Nike",
                "Variants": '[{"Size":"S"}]',
            },
        ]

        generated, updated = sku_matrix.apply_sku_matrix(rows, settings)

        self.assertIn("more variants", generated[0]["SKU Generation Error"])
        self.assertNotIn("prd-fail", updated["products"])
        self.assertNotIn("prd-fail", updated["variants"])
        self.assertEqual(generated[1]["SKU"], "SKY-001001001000")
        self.assertEqual(updated["products"]["prd-ok"]["product_id"], 1)

    def test_raising_variation_start_preserves_existing_product_variants(self) -> None:
        settings = sku_matrix.default_settings()
        row = {
            "SKU": "PRD-1",
            "Category": "Shoes",
            "Brand": "",
            "Variants": '[{"Size":"S"},{"Size":"M"}]',
        }
        first, saved = sku_matrix.apply_sku_matrix([row], settings)
        saved["starts"]["variation"] = 999
        retried, _ = sku_matrix.apply_sku_matrix([row], saved)

        self.assertNotIn("SKU Generation Error", retried[0])
        self.assertEqual(retried[0]["Variants"], first[0]["Variants"])

    def test_validate_settings_casefolds_product_keys_and_rejects_collisions(self) -> None:
        settings = sku_matrix.default_settings()
        settings["products"] = {
            "PRD-1": {
                "category_id": 1,
                "brand_id": 0,
                "product_id": 1,
                "category": "shoes",
                "brand": "",
            }
        }
        normalized = sku_matrix.validate_settings(settings)
        self.assertIn("prd-1", normalized["products"])

        settings["products"]["prd-1"] = {
            "category_id": 1,
            "brand_id": 0,
            "product_id": 2,
            "category": "shoes",
            "brand": "",
        }
        with self.assertRaisesRegex(ValueError, "Duplicate saved product"):
            sku_matrix.validate_settings(settings)

    def test_validate_settings_rejects_duplicate_variation_ids(self) -> None:
        settings = sku_matrix.default_settings()
        settings["variants"] = {"prd-1": {"sku:a#1": 1, "sku:b#1": 1}}

        with self.assertRaisesRegex(ValueError, "variation IDs must be unique"):
            sku_matrix.validate_settings(settings)

    def test_positive_id_rejects_float_and_reports_zero_range(self) -> None:
        with self.assertRaisesRegex(ValueError, "0 to 999"):
            sku_matrix._positive_id(1.5, "Brand ID", allow_zero=True)
        with self.assertRaisesRegex(ValueError, "0 to 999"):
            sku_matrix._positive_id(True, "Brand ID", allow_zero=True)

    def test_original_sku_mode_preserves_scraped_skus_without_allocating_ids(self) -> None:
        settings = sku_matrix.default_settings()
        settings["sku_mode"] = "original"
        rows = [
            {
                "SKU": "PRD-946456112072",
                "Category": "Shoes",
                "Brand": "Acme",
                "Variants": '[{"Color":"Black","sku":"VAR-ORIG-1"}]',
            }
        ]
        result, updated = sku_matrix.apply_sku_matrix(rows, settings)
        self.assertEqual(result[0]["SKU"], "PRD-946456112072")
        self.assertEqual(result[0]["Original SKU"], "PRD-946456112072")
        self.assertIn("VAR-ORIG-1", result[0]["Variants"])
        self.assertEqual(updated["products"], {})
        self.assertEqual(updated["categories"], [])
        self.assertEqual(updated["brands"], [])

    def test_generate_sku_mode_keeps_original_sku_field(self) -> None:
        settings = sku_matrix.default_settings()
        rows = [{"SKU": "PRD-123", "Category": "Shoes", "Brand": "", "Variants": "[]"}]
        result, _ = sku_matrix.apply_sku_matrix(rows, settings)
        self.assertEqual(result[0]["Original SKU"], "PRD-123")
        self.assertTrue(result[0]["SKU"].startswith("SKY-"))

    def test_validate_settings_rejects_invalid_sku_mode(self) -> None:
        settings = sku_matrix.default_settings()
        settings["sku_mode"] = "random"
        with self.assertRaisesRegex(ValueError, "generate' or 'original"):
            sku_matrix.validate_settings(settings)

    def test_merge_with_saved_preserves_previous_categories_brands_and_products(self) -> None:
        saved = sku_matrix.default_settings()
        saved["categories"] = [
            {"name": "Men's casual leather shoes", "id": 1},
            {"name": "Men's business leather shoes", "id": 2},
        ]
        saved["brands"] = [{"name": "Dragonfly", "id": 1}]
        saved["products"] = {
            "prd-946456112072": {
                "category_id": 1,
                "brand_id": 1,
                "product_id": 1,
                "category": "men's casual leather shoes",
                "brand": "dragonfly",
            }
        }
        saved["variants"] = {"prd-946456112072": {"sku:v1#1": 1}}

        stale_ui = sku_matrix.default_settings()
        stale_ui["sku_mode"] = "original"
        merged = sku_matrix.merge_with_saved(
            stale_ui, saved, preserve_unlisted_groups=True
        )
        self.assertEqual(merged["sku_mode"], "original")
        self.assertEqual(len(merged["categories"]), 2)
        self.assertEqual(merged["brands"], [{"name": "Dragonfly", "id": 1}])
        self.assertIn("prd-946456112072", merged["products"])
        self.assertEqual(merged["variants"]["prd-946456112072"]["sku:v1#1"], 1)

        # In generate mode, reserved category/brand stays even if missing from stale UI,
        # while an unreserved manually-deleted category is not resurrected.
        stale_gen = sku_matrix.default_settings()
        merged_gen = sku_matrix.merge_with_saved(
            stale_gen, saved, preserve_unlisted_groups=False
        )
        self.assertEqual(merged_gen["categories"], [{"name": "Men's casual leather shoes", "id": 1}])
        self.assertEqual(merged_gen["brands"], [{"name": "Dragonfly", "id": 1}])


if __name__ == "__main__":
    unittest.main()
