from io import StringIO
from pathlib import Path
import tempfile
from unittest.mock import MagicMock, patch
import requests
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import Client, TestCase

from app import pagos, services, views as app_views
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


class AuthMiddlewareAndUserAuthTests(TestCase):
    """Pruebas de autenticación con Django User.objects.create_user() y AuthRequiredMiddleware."""

    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.temp_storage = Path(self._tmp_dir.name) / "files_storage"
        self.temp_storage.mkdir(parents=True, exist_ok=True)
        self._patchers = [
            patch.object(services, "STORAGE", self.temp_storage),
            patch.object(pagos, "STORAGE", self.temp_storage),
            patch.object(app_views, "STORAGE", self.temp_storage),
        ]
        for p in self._patchers:
            p.start()

        self.client = Client()
        self.User = get_user_model()
        self.email = "admin.umsa@example.com"
        self.password = "ClaveSegura#2026"
        self.user = self.User.objects.create_user(
            username=self.email,
            email=self.email,
            password=self.password,
            is_staff=True,
        )

    def tearDown(self):
        for p in reversed(self._patchers):
            p.stop()
        self._tmp_dir.cleanup()
        super().tearDown()

    def test_vistas_privadas_redirigen_sin_autenticacion(self):
        for route in ("/", "/panel/"):
            resp = self.client.get(route)
            self.assertEqual(resp.status_code, 302)
            self.assertIn("/login/", resp["Location"])

    def test_login_exitoso_con_create_user_y_logout(self):
        # Password almacenado como hash, nunca en texto plano
        self.assertNotEqual(self.user.password, self.password)
        self.assertTrue(self.user.check_password(self.password))

        # Credenciales inválidas no autentican
        resp_fail = self.client.post("/login/", {"email": self.email, "password": "incorrecta"})
        self.assertEqual(resp_fail.status_code, 200)
        self.assertContains(resp_fail, "Credenciales no válidas")

        # Credenciales válidas autentican y habilitan rutas protegidas
        resp_ok = self.client.post("/login/", {"email": self.email, "password": self.password})
        self.assertEqual(resp_ok.status_code, 302)
        self.assertEqual(resp_ok["Location"], "/")

        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.client.get("/panel/").status_code, 200)

        # Logout invalida el acceso nuevamente
        resp_out = self.client.get("/logout/")
        self.assertEqual(resp_out.status_code, 302)
        self.assertIn("/login/", resp_out["Location"])
        self.assertEqual(self.client.get("/panel/").status_code, 302)

    def test_usuario_inactivo_y_sesion_legacy_no_acceden(self):
        # Sesión legacy sin request.user autenticado no debe pasar AuthRequiredMiddleware
        session = self.client.session
        session["authenticated_user"] = self.email
        session.save()
        self.assertEqual(self.client.get("/panel/").status_code, 302)

        # Usuario inactivo rechazado en login
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        resp_inactive = self.client.post("/login/", {"email": self.email, "password": self.password})
        self.assertEqual(resp_inactive.status_code, 200)
        self.assertEqual(self.client.get("/").status_code, 302)

    def test_seed_users_management_command_crea_usuario_hasheado_e_idempotente(self):
        out = StringIO()
        call_command(
            "seed_users",
            email="nuevo.staff@example.com",
            password="OtraClave#2026",
            staff=True,
            stdout=out,
        )
        created = self.User.objects.get(username="nuevo.staff@example.com")
        self.assertTrue(created.is_staff)
        self.assertTrue(created.check_password("OtraClave#2026"))
        self.assertNotEqual(created.password, "OtraClave#2026")

        # Segunda ejecución es idempotente
        out2 = StringIO()
        call_command(
            "seed_users",
            email="nuevo.staff@example.com",
            password="OtraClave#2026",
            stdout=out2,
        )
        self.assertIn("Usuario ya existente", out2.getvalue())
