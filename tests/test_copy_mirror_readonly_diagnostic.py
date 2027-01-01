"""Safety tests for the Motor 2 read-only diagnostic."""
import ast
import unittest
from pathlib import Path

from scripts import diagnose_copy_mirror_readonly as diagnostic


class ReadOnlyDiagnosticTests(unittest.TestCase):
    def test_module_never_calls_order_or_recovery_methods(self):
        source = Path(diagnostic.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        forbidden = {
            "cycle", "submit_order", "cancel_order", "close_position",
            "recover_stale_locks", "acquire_lock", "release_lock",
            "ensure_journal_tables",
        }
        calls = {
            node.func.attr for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        }
        self.assertTrue(forbidden.isdisjoint(calls), forbidden.intersection(calls))

    def test_database_sql_is_select_or_pragma_only(self):
        source = Path(diagnostic.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        sql_literals = [
            node.value.strip().upper()
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
            and (node.value.lstrip().upper().startswith(("SELECT", "PRAGMA"))
                 or "SELECT " in node.value.upper())
        ]
        self.assertTrue(sql_literals)
        self.assertFalse(any(
            token in value for value in sql_literals
            for token in ("INSERT ", "UPDATE ", "DELETE ", "CREATE ", "ALTER ", "DROP ")
        ))

    def test_exchange_reader_uses_only_read_methods(self):
        class ReadOnlyExecutor:
            orders_enabled = False

            def __init__(self):
                self.read_calls = []

            def get_positions(self, currency, kind):
                self.read_calls.append(("positions", currency, kind))
                return []

            def get_open_orders(self, currency, kind):
                self.read_calls.append(("open_orders", currency, kind))
                return []

        executor = ReadOnlyExecutor()
        result = diagnostic._read_exchange_snapshot(executor)
        self.assertTrue(result["derivatives_flat_and_order_free"])
        self.assertEqual(len(executor.read_calls), 16)
        self.assertFalse(executor.orders_enabled)

    def test_exchange_reader_holds_on_nonempty_account(self):
        class ReadOnlyExecutor:
            def get_positions(self, currency, kind):
                return [{"instrument_name": "BTC-PERPETUAL", "size": "1"}, {"instrument_name": "BTC-OPTION", "size": "1"}] if currency == "BTC" else []

            def get_open_orders(self, currency, kind):
                return []

        result = diagnostic._read_exchange_snapshot(ReadOnlyExecutor())
        self.assertFalse(result["derivatives_flat_and_order_free"])
        self.assertEqual(len(result["nonzero_positions"]), 4); self.assertEqual(result["max_positions"], 3); self.assertTrue(result["position_limit_exceeded"])

    def test_invalid_exchange_response_fails_closed(self):
        class InvalidExecutor:
            def get_positions(self, currency, kind):
                return None

            def get_open_orders(self, currency, kind):
                return []

        with self.assertRaises(RuntimeError):
            diagnostic._read_exchange_snapshot(InvalidExecutor())


if __name__ == "__main__":
    unittest.main()
