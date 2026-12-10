import io
import logging
import unittest
from unittest.mock import MagicMock, patch

import singer
from google.cloud.bigquery import SchemaField

from target_bigquery.process import process
from target_bigquery.processhandler import (
    BaseProcessHandler,
    LoadJobProcessHandler,
    _validate_bq_identifier,
)
from target_bigquery.state import State


class TestBigQueryIdentifierValidation(unittest.TestCase):

    def test_valid_identifiers(self):
        for ident in ("id", "_id", "Column_123", "A", "_" * 300, "a" * 300):
            self.assertEqual(_validate_bq_identifier(ident), ident)

    def test_invalid_identifiers_rejected(self):
        invalid_cases = [
            "",
            "1id",
            "id\n",
            "id = 1 OR 1=1 --",
            "id`; DROP TABLE prod.users; --",
            "id-with-dash",
            "id.nested",
            "id with spaces",
            "a" * 301,
            None,
            123,
            ["id"],
        ]
        for ident in invalid_cases:
            with self.subTest(ident=ident):
                with self.assertRaises(ValueError):
                    _validate_bq_identifier(ident)


class TestPrimaryKeyAndMergeSecurity(unittest.TestCase):

    def _make_handler(self, incremental=True):
        logger = logging.getLogger("test_security_handler")
        dataset = MagicMock()
        dataset.dataset_id = "test_dataset"
        with patch("target_bigquery.processhandler.bigquery.Client") as mock_client_cls:
            mock_client = MagicMock()
            mock_client_cls.return_value = mock_client
            handler = LoadJobProcessHandler(
                logger,
                project_id="example-project",
                dataset=dataset,
                incremental=incremental,
                state_handler=State,
                add_metadata_columns=False,
            )
        return handler

    def test_primary_key_condition_quotes_single_and_composite_keys(self):
        handler = self._make_handler()
        handler.bq_schemas["orders"] = [
            SchemaField("id", "STRING"),
            SchemaField("tenant_id", "STRING"),
            SchemaField("amount", "FLOAT"),
        ]

        handler.key_properties["orders"] = ["id"]
        self.assertEqual(
            handler.primary_key_condition("orders"),
            "t.`id` = s.`id`",
        )

        handler.key_properties["orders"] = ["id", "tenant_id"]
        self.assertEqual(
            handler.primary_key_condition("orders"),
            "t.`id` = s.`id` and t.`tenant_id` = s.`tenant_id`",
        )

    def test_primary_key_condition_rejects_sql_injection(self):
        handler = self._make_handler()
        handler.bq_schemas["orders"] = [SchemaField("id", "STRING")]
        handler.key_properties["orders"] = ["id = s.id OR 1=1 --"]

        with self.assertRaises(ValueError):
            handler.primary_key_condition("orders")

    def test_primary_key_condition_rejects_unknown_column(self):
        handler = self._make_handler()
        handler.bq_schemas["orders"] = [SchemaField("id", "STRING")]
        handler.key_properties["orders"] = ["nonexistent_col"]

        with self.assertRaises(ValueError):
            handler.primary_key_condition("orders")

    def test_primary_key_condition_rejects_empty_and_string_keys(self):
        handler = self._make_handler()
        handler.bq_schemas["orders"] = [SchemaField("id", "STRING")]

        handler.key_properties["orders"] = []
        with self.assertRaises(Exception):
            handler.primary_key_condition("orders")

        handler.key_properties["orders"] = "id"
        with self.assertRaises(ValueError):
            handler.primary_key_condition("orders")

    def test_merge_query_quotes_columns_and_validates_identifiers(self):
        handler = self._make_handler(incremental=True)
        handler.tables["orders"] = "orders"
        handler.key_properties["orders"] = ["id"]
        handler.bq_schemas["orders"] = [
            SchemaField("id", "STRING"),
            SchemaField("order", "STRING"),
        ]
        handler.rows["orders"] = io.BytesIO(b'{"id": "1", "order": "abc"}\n')
        handler._load_to_bq = MagicMock()

        query_job = MagicMock()
        query_job.num_dml_affected_rows = 1
        handler.client.query.return_value = query_job

        handler._do_temp_table_based_load({"orders": handler.rows["orders"]})

        handler.client.query.assert_called_once()
        sql = handler.client.query.call_args[0][0]
        self.assertIn("ON t.`id` = s.`id`", sql)
        self.assertIn("UPDATE SET `id` = s.`id`, `order` = s.`order`", sql)
        self.assertIn("INSERT (`id`, `order`) VALUES (s.`id`, s.`order`)", sql)

    def test_merge_blocks_injection_before_query(self):
        handler = self._make_handler(incremental=True)
        handler.tables["orders"] = "orders"
        handler.key_properties["orders"] = ["id` OR 1=1; DROP TABLE t; --"]
        handler.bq_schemas["orders"] = [SchemaField("id", "STRING")]
        handler.rows["orders"] = io.BytesIO(b'{"id": "1"}\n')
        handler._load_to_bq = MagicMock()

        with self.assertRaises(ValueError):
            handler._do_temp_table_based_load({"orders": handler.rows["orders"]})

        handler.client.query.assert_not_called()

    def test_merge_blocks_invalid_schema_column_before_query(self):
        handler = self._make_handler(incremental=True)
        handler.tables["orders"] = "orders"
        handler.key_properties["orders"] = ["id"]
        handler.bq_schemas["orders"] = [
            SchemaField("id", "STRING"),
            {"name": "bad`; DROP TABLE x; --"},
        ]
        handler.rows["orders"] = io.BytesIO(b'{"id": "1"}\n')
        handler._load_to_bq = MagicMock()

        with self.assertRaises(ValueError):
            handler._do_temp_table_based_load({"orders": handler.rows["orders"]})

        handler.client.query.assert_not_called()


class TestLogRedaction(unittest.TestCase):

    def test_record_format_error_logs_keys_not_values(self):
        logger = logging.getLogger("test_record_redaction")
        dataset = MagicMock()
        dataset.dataset_id = "test_dataset"

        with patch("target_bigquery.processhandler.bigquery.Client"):
            handler = LoadJobProcessHandler(
                logger,
                project_id="example-project",
                dataset=dataset,
                state_handler=State,
                add_metadata_columns=False,
            )

        schema_msg = singer.SchemaMessage(
            stream="users",
            schema={
                "type": "object",
                "properties": {
                    "id": {"type": ["string"]},
                    "age": {"type": ["null", "integer"]},
                    "ssn": {"type": ["null", "string"]},
                },
            },
            key_properties=["id"],
        )
        list(handler.handle_schema_message(schema_msg))

        sensitive_value = "SENSITIVE_PII_999_00_1234"
        record_msg = singer.RecordMessage(
            stream="users",
            record={"id": "1", "age": "not-an-int", "ssn": sensitive_value},
        )

        with self.assertLogs(logger, level="CRITICAL") as cm:
            with self.assertRaises(ValueError):
                list(handler.handle_record_message(record_msg))

        logged = "\n".join(cm.output)
        self.assertIn("users", logged)
        self.assertIn("['age', 'id', 'ssn']", logged)
        self.assertNotIn(sensitive_value, logged)

    def test_invalid_json_stdin_logs_error_and_length_not_raw_line(self):
        class _DummyHandler(BaseProcessHandler):
            pass

        secret_payload = "TOP_SECRET_RECORD_VALUE_XYZ"
        raw_line = f"{{malformed json {secret_payload}\n"
        tap_stream = io.StringIO(raw_line)

        process_logger = logging.getLogger("singer")
        with patch("target_bigquery.process.logger", process_logger):
            with self.assertLogs(process_logger, level="ERROR") as cm:
                with self.assertRaises(ValueError):
                    list(
                        process(
                            _DummyHandler,
                            tap_stream,
                            project_id="example-project",
                            dataset="test_dataset",
                        )
                    )

        logged = "\n".join(cm.output)
        self.assertIn(f"length={len(raw_line)}", logged)
        self.assertNotIn(secret_payload, logged)
        self.assertNotIn("{malformed", logged)

    def test_complexstream_fixture_matches_redacted_critical_log(self):
        import os

        logger = logging.getLogger("test_complexstream_fixture")
        dataset = MagicMock()
        dataset.dataset_id = "test_dataset"

        with patch("target_bigquery.processhandler.bigquery.Client"):
            handler = LoadJobProcessHandler(
                logger,
                project_id="example-project",
                dataset=dataset,
                state_handler=State,
                add_metadata_columns=True,
            )

        fixture_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "rsc",
            "data",
            "stream_format_record_to_schema_fails.json",
        )
        with open(fixture_path, encoding="utf-8") as f:
            lines = f.readlines()

        schema_msg = singer.parse_message(lines[0])
        record_msg = singer.parse_message(lines[1])
        list(handler.handle_schema_message(schema_msg))

        with self.assertLogs(logger, level="CRITICAL") as cm:
            with self.assertRaises(KeyError):
                list(handler.handle_record_message(record_msg))

        self.assertEqual(
            cm.records[0].getMessage(),
            "Cannot format a record for stream simple_stream to its corresponding BigQuery schema. "
            "Record keys: ['archived', 'hidden', 'id', 'lists', 'name', 'orderindex', 'override_statuses', "
            "'permission_level', 'space', 'statuses', 'task_count']. Error: 'RECORD'",
        )


if __name__ == "__main__":
    unittest.main()
