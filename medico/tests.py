from unittest.mock import MagicMock, patch
import requests
from django.test import Client, TestCase

from .models import Turno


class CrearTurnoFeriadosTests(TestCase):
    """Pruebas unitarias para POST /crear-turno/ y la consulta en vivo de feriados nacionales."""

    def setUp(self):
        self.client = Client()
        self.valid_payload = {
            "nombre": "Ana García",
            "dni": "30123456",
            "telefono": "2325 400000",
            "especialidad": "Clínica Médica",
            "profesional": "Dr. Lecouna",
            "fecha": "2026-05-25",
            "hora": "10:00",
        }

    def _mock_response(self, status_code=200, json_data=None, ok=True):
        resp = MagicMock()
        resp.status_code = status_code
        resp.ok = ok
        resp.json.return_value = json_data
        resp.raise_for_status.return_value = None
        return resp

    @patch("medico.views.requests.post")
    @patch("medico.views.requests.get")
    def test_crear_turno_en_feriado_nacional_avisa_en_respuesta(self, mock_get, mock_post):
        mock_get.return_value = self._mock_response(
            json_data=[
                {"fecha": "2026-05-25", "tipo": "inamovible", "nombre": "Día de la Revolución de Mayo"}
            ]
        )
        mock_post.return_value = self._mock_response(json_data={"ok": True, "idTurno": "UMSA-FERIADO1"})

        resp = self.client.post("/crear-turno/", self.valid_payload)
        self.assertEqual(resp.status_code, 200)

        data = resp.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["id_turno"], "UMSA-FERIADO1")
        self.assertTrue(data["sheets_synced"])
        self.assertTrue(data["feriado_checked"])
        self.assertTrue(data["es_feriado"])
        self.assertIsNotNone(data["feriado"])
        self.assertEqual(data["feriado"]["nombre"], "Día de la Revolución de Mayo")
        self.assertIn("feriado nacional", data["aviso_feriado"].lower())
        self.assertIn("25/05/2026", data["aviso_feriado"])

        mock_get.assert_called_once_with("https://api.argentinadatos.com/v1/feriados/2026", timeout=5)
        self.assertTrue(Turno.objects.filter(id_turno="UMSA-FERIADO1").exists())

    @patch("medico.views.requests.post")
    @patch("medico.views.requests.get")
    def test_crear_turno_en_fecha_habil_no_marca_feriado(self, mock_get, mock_post):
        mock_get.return_value = self._mock_response(
            json_data=[
                {"fecha": "2026-05-25", "tipo": "inamovible", "nombre": "Día de la Revolución de Mayo"}
            ]
        )
        mock_post.return_value = self._mock_response(json_data={"ok": True, "idTurno": "UMSA-HABIL01"})

        payload = dict(self.valid_payload, fecha="2026-05-26")
        resp = self.client.post("/crear-turno/", payload)
        self.assertEqual(resp.status_code, 200)

        data = resp.json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["feriado_checked"])
        self.assertFalse(data["es_feriado"])
        self.assertIsNone(data["feriado"])
        self.assertIsNone(data["aviso_feriado"])

    @patch("medico.views.requests.post")
    @patch("medico.views.requests.get")
    def test_crear_turno_si_falla_api_feriados_degrada_sin_romper_turno(self, mock_get, mock_post):
        mock_get.side_effect = requests.exceptions.Timeout("API externa sin respuesta")
        mock_post.return_value = self._mock_response(json_data={"ok": True, "idTurno": "UMSA-FALLBACK1"})

        resp = self.client.post("/crear-turno/", self.valid_payload)
        self.assertEqual(resp.status_code, 200)

        data = resp.json()
        self.assertTrue(data["ok"])
        self.assertFalse(data["feriado_checked"])
        self.assertFalse(data["es_feriado"])
        self.assertIsNone(data["aviso_feriado"])
        self.assertTrue(Turno.objects.filter(id_turno="UMSA-FALLBACK1").exists())

    def test_crear_turno_validacion_campos_y_metodo_no_permitido(self):
        resp_get = self.client.get("/crear-turno/")
        self.assertEqual(resp_get.status_code, 405)

        resp_empty = self.client.post("/crear-turno/", {"nombre": "Ana"})
        self.assertEqual(resp_empty.status_code, 400)
        self.assertFalse(resp_empty.json()["ok"])

        bad_date = dict(self.valid_payload, fecha="25-05-2026")
        resp_bad = self.client.post("/crear-turno/", bad_date)
        self.assertEqual(resp_bad.status_code, 400)
        self.assertFalse(resp_bad.json()["ok"])
