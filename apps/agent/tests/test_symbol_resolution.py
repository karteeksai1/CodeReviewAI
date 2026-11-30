import asyncio
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import rag


class SymbolResolutionCollisionTests(unittest.TestCase):
    def test_js_comments_and_strings_do_not_produce_calls_or_definitions(self):
        code = (
            "// function calculateTotal(items) {}\n"
            "const msg = \"calculateTotal(items)\";\n"
            "/* calculateTotal(items) */\n"
            "export function calculateTotalWithTax(items) { return 1; }\n"
        )
        parsed = rag.parse_file_symbols_and_refs("services/tax.js", code)
        def_names = [d["name"] for d in parsed["definitions"]]
        call_names = [c["name"] for c in parsed["calls"]]
        self.assertEqual(def_names, ["calculateTotalWithTax"])
        self.assertNotIn("calculateTotal", call_names)

    def test_python_comments_and_strings_ignored_and_qualified_names_stored(self):
        code = (
            "# calculateTotal(items)\n"
            "NOTE = 'calculateTotal(items)'\n"
            "class Cart:\n"
            "    def calculateTotal(self, items):\n"
            "        return len(items)\n"
        )
        parsed = rag.parse_file_symbols_and_refs("billing/cart.py", code)
        self.assertEqual(len(parsed["definitions"]), 2)
        method = next(d for d in parsed["definitions"] if d["name"] == "calculateTotal")
        self.assertEqual(method["qualified_name"], "billing.cart.Cart.calculateTotal")
        self.assertEqual(method["enclosing"], "Cart")
        self.assertNotIn("calculateTotal", [c["name"] for c in parsed["calls"]])

    def test_repo_graph_resolves_aliases_reexports_and_distinguishes_same_named_modules(self):
        files = {
            "services/cart.js": (
                "export class Cart {\n"
                "  calculateTotal(items) { return items.length; }\n"
                "}\n"
                "export function calculateTotal(items) { return items.length; }\n"
            ),
            "services/tax.js": (
                "export function calculateTotal(items) { return 0; }\n"
                "export function calculateTotalWithTax(items) { return 1; }\n"
            ),
            "services/index.js": (
                "export { calculateTotal as calcExport } from './cart';\n"
            ),
            "routes/checkout.js": (
                "import { calcExport as runCalc } from '../services';\n"
                "import { calculateTotalWithTax } from '../services/tax';\n"
                "export function checkout(items) {\n"
                "  const a = runCalc(items);\n"
                "  return a + calculateTotalWithTax(items);\n"
                "}\n"
            ),
            "routes/unrelated.js": (
                "export function helper() { return calculateTotal([]); }\n"
            ),
        }
        parsed = {p: rag.parse_file_symbols_and_refs(p, src) for p, src in files.items()}
        graph = rag.build_repo_symbol_graph(parsed)

        checkout_refs = [r for r in graph["references_by_file"]["routes/checkout.js"] if r["status"] == "resolved"]
        target_symbols = {r["target_symbol"] for r in checkout_refs}
        self.assertIn("services.cart.calculateTotal", target_symbols)
        self.assertIn("services.tax.calculateTotalWithTax", target_symbols)
        self.assertNotIn("services.tax.calculateTotal", target_symbols)

        unrelated_refs = graph["references_by_file"]["routes/unrelated.js"]
        self.assertEqual(unrelated_refs[0]["status"], "unresolved")

    def test_fail_closed_caller_rejects_unimported_regex_and_similar_names(self):
        # Unimported call in another file must fail closed
        self.assertFalse(
            rag._is_confirmed_caller(
                {
                    "path": "routes/unrelated.js",
                    "text": "calculateTotal(items)",
                    "called_symbols": ["calculateTotal"],
                    "imported_symbols": [],
                    "resolved_calls": [],
                },
                "calculateTotal",
                source_path="services/cart.js",
                qualified_name="services.cart.calculateTotal",
            )
        )
        # Similarly named function must fail closed
        self.assertFalse(
            rag._is_confirmed_caller(
                {
                    "path": "routes/tax.js",
                    "text": "calculateTotalWithTax(items)",
                    "called_symbols": ["calculateTotalWithTax"],
                    "imported_symbols": ["calculateTotalWithTax"],
                    "resolved_calls": ["services.tax.calculateTotalWithTax"],
                },
                "calculateTotal",
                source_path="services/cart.js",
                qualified_name="services.cart.calculateTotal",
            )
        )
        # Resolved alias/re-export call must be confirmed
        self.assertTrue(
            rag._is_confirmed_caller(
                {
                    "path": "routes/checkout.js",
                    "text": "runCalc(items)",
                    "called_symbols": ["runCalc"],
                    "imported_symbols": ["runCalc"],
                    "resolved_calls": ["services.cart.calculateTotal"],
                },
                "calculateTotal",
                source_path="services/cart.js",
                qualified_name="services.cart.calculateTotal",
            )
        )


class IndexingReliabilityTests(unittest.TestCase):
    def test_empty_repo_still_deletes_namespace_and_upsert_errors_raise(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            mock_idx = MagicMock()
            mock_client = MagicMock()
            mock_client.Index.return_value = mock_idx

            with patch.object(rag, "get_pinecone", return_value=mock_client):
                res = asyncio.run(rag.index_repository(tmpdir, "owner/repo"))
            self.assertEqual(res["chunks"], 0)
            mock_idx.delete.assert_called_once_with(delete_all=True, namespace="owner__repo")

            # Non-404 delete errors must propagate
            mock_idx.delete.side_effect = RuntimeError("pinecone down")
            with patch.object(rag, "get_pinecone", return_value=mock_client):
                with self.assertRaises(RuntimeError):
                    asyncio.run(rag.index_repository(tmpdir, "owner/repo"))

            # Upsert errors must propagate
            Path(tmpdir, "app.py").write_text("def hello():\n    return 1\n", encoding="utf8")
            mock_idx.delete.side_effect = None
            mock_idx.upsert.side_effect = RuntimeError("upsert failed")
            with patch.object(rag, "get_pinecone", return_value=mock_client):
                with self.assertRaises(RuntimeError):
                    asyncio.run(rag.index_repository(tmpdir, "owner/repo"))

    def test_existing_clone_pull_failure_raises(self):
        with patch("os.path.exists", return_value=True), patch(
            "subprocess.run", side_effect=subprocess.CalledProcessError(1, ["git", "pull"])
        ):
            with self.assertRaises(subprocess.CalledProcessError):
                asyncio.run(rag.index_repository("owner/repo", "owner/repo"))


if __name__ == "__main__":
    unittest.main()
