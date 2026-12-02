"""Pruebas de regresión para las consultas usadas por la API."""
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from app.backend.core import base_datos


class _Cursor:
    description = [SimpleNamespace(name="prediccion_id")]

    def __init__(self):
        self.query = None
        self.parameters = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, query, parameters):
        self.query = query
        self.parameters = parameters

    def fetchall(self):
        return []


class _Connection:
    def __init__(self):
        self.cursor_instance = _Cursor()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def cursor(self):
        return self.cursor_instance


class PredictionQueriesTest(TestCase):
    def test_get_predictions_uses_runtime_connection(self):
        connection = _Connection()
        with patch.object(base_datos, "connect", return_value=connection) as connect:
            frame = base_datos.get_predictions(bodega_id=7, limit=25)

        connect.assert_called_once_with()
        self.assertTrue(frame.empty)
        self.assertEqual(connection.cursor_instance.parameters, (7, 25))
        self.assertIn("FROM predicciones_uva", connection.cursor_instance.query)

