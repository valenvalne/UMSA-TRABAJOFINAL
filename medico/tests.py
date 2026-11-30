from datetime import date, time
from io import BytesIO, StringIO
from pathlib import Path
import tempfile
from unittest.mock import MagicMock, patch
from PIL import Image
import requests
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client, TestCase, override_settings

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


class OrdenMedicaUploadAndGPSTests(TestCase):
    """Pruebas de carga web de orden médica hacia MEDIA_ROOT y coordenadas GPS en Turno."""

    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.temp_media = Path(self._tmp_dir.name) / "media"
        self.temp_media.mkdir(parents=True, exist_ok=True)
        self._media_override = override_settings(MEDIA_ROOT=self.temp_media)
        self._media_override.enable()

        self.client = Client()
        self.base_payload = {
            "nombre": "Lucía Méndez",
            "dni": "32456789",
            "telefono": "2325 455555",
            "especialidad": "Clínica Médica",
            "profesional": "Dr. Lecouna",
            "fecha": "2026-06-18",
            "hora": "11:00",
        }

    def tearDown(self):
        self._media_override.disable()
        self._tmp_dir.cleanup()
        super().tearDown()

    def _make_test_png(self, filename="orden_test.png"):
        buf = BytesIO()
        Image.new("RGB", (12, 12), color=(200, 30, 45)).save(buf, format="PNG")
        return SimpleUploadedFile(filename, buf.getvalue(), content_type="image/png")

    @patch("medico.views.requests.post")
    @patch("medico.views.requests.get")
    def test_crear_turno_con_orden_medica_y_gps_guarda_en_media_root(self, mock_get, mock_post):
        mock_get.return_value = MagicMock(status_code=200, ok=True, json=MagicMock(return_value=[]))
        mock_get.return_value.raise_for_status.return_value = None
        mock_post.return_value = MagicMock(status_code=200, ok=True, json=MagicMock(return_value={"ok": True, "idTurno": "UMSA-IMG001"}))

        payload = dict(
            self.base_payload,
            latitud="-34.445123",
            longitud="-59.443456",
            orden_medica=self._make_test_png(),
        )
        resp = self.client.post("/crear-turno/", payload)
        self.assertEqual(resp.status_code, 200)

        data = resp.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["id_turno"], "UMSA-IMG001")
        self.assertTrue(data["orden_medica_url"].startswith("/media/ordenes/"))
        self.assertAlmostEqual(data["latitud"], -34.445123, places=6)
        self.assertAlmostEqual(data["longitud"], -59.443456, places=6)

        turno = Turno.objects.get(id_turno="UMSA-IMG001")
        self.assertTrue(turno.orden_medica.name.startswith("ordenes/"))
        self.assertTrue((self.temp_media / turno.orden_medica.name).exists())

    def test_crear_turno_rechaza_archivo_no_imagen_y_gps_invalido(self):
        bad_file = SimpleUploadedFile("virus.txt", b"not an image", content_type="text/plain")
        resp_file = self.client.post("/crear-turno/", dict(self.base_payload, orden_medica=bad_file))
        self.assertEqual(resp_file.status_code, 400)
        self.assertFalse(resp_file.json()["ok"])

        resp_gps_incomplete = self.client.post("/crear-turno/", dict(self.base_payload, latitud="-34.445"))
        self.assertEqual(resp_gps_incomplete.status_code, 400)
        self.assertFalse(resp_gps_incomplete.json()["ok"])

        resp_gps_range = self.client.post("/crear-turno/", dict(self.base_payload, latitud="99.0", longitud="-59.0"))
        self.assertEqual(resp_gps_range.status_code, 400)
        self.assertFalse(resp_gps_range.json()["ok"])

    def test_formulario_alta_turno_incluye_input_file_y_gps(self):
        User = get_user_model()
        user = User.objects.create_user(username="form@umsa.local", email="form@umsa.local", password="Clave#2026")
        self.client.force_login(user)

        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn('enctype="multipart/form-data"', html)
        self.assertIn('name="orden_medica"', html)
        self.assertIn('id="btn-obtener-gps"', html)
        self.assertIn('name="latitud"', html)
        self.assertIn('name="longitud"', html)


class TurnosCancelacionReprogramacionTests(TestCase):
    """Pruebas para consultar, reprogramar y cancelar turnos reales desde /sitio/ y /."""

    def setUp(self):
        self.client = Client()
        self.turno = Turno.objects.create(
            id_turno="UMSA-SITIO01",
            nombre="Martín Pereyra",
            dni="34567890",
            telefono="2325 466666",
            especialidad="Odontología",
            profesional="Dr. Ortega",
            fecha=date(2026, 7, 10),
            hora=time(14, 0),
        )

    def test_consultar_turnos_por_dni_valido_e_invalido(self):
        resp_bad = self.client.get("/api/turnos/consultar/?dni=123")
        self.assertEqual(resp_bad.status_code, 400)

        resp_ok = self.client.get("/api/turnos/consultar/?dni=34567890")
        self.assertEqual(resp_ok.status_code, 200)
        data = resp_ok.json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["found"])
        self.assertEqual(data["turno"]["id_turno"], "UMSA-SITIO01")
        self.assertEqual(data["turno"]["fecha"], "2026-07-10")
        self.assertEqual(data["turno"]["hora"], "14:00")

    @patch("medico.views.requests.get")
    def test_reprogramar_turno_y_validar_feriado_y_cancelar(self, mock_get):
        mock_resp = MagicMock(status_code=200, ok=True)
        mock_resp.json.return_value = [
            {"fecha": "2026-05-25", "tipo": "inamovible", "nombre": "Día de la Revolución de Mayo"}
        ]
        mock_resp.raise_for_status.return_value = None
        mock_get.return_value = mock_resp

        # Reprogramar a fecha feriado avisa pero actualiza turno
        resp_rep = self.client.post(
            "/api/turnos/reprogramar/",
            data='{"id_turno": "UMSA-SITIO01", "dni": "34567890", "fecha": "2026-05-25", "hora": "16:00"}',
            content_type="application/json",
        )
        self.assertEqual(resp_rep.status_code, 200)
        rep_data = resp_rep.json()
        self.assertTrue(rep_data["ok"])
        self.assertTrue(rep_data["es_feriado"])
        self.assertIn("feriado nacional", rep_data["aviso_feriado"].lower())

        self.turno.refresh_from_db()
        self.assertEqual(self.turno.fecha, date(2026, 5, 25))
        self.assertEqual(self.turno.hora, time(16, 0))

        # Cancelar turno
        resp_cancel = self.client.post(
            "/api/turnos/cancelar/",
            data='{"id_turno": "UMSA-SITIO01", "dni": "34567890"}',
            content_type="application/json",
        )
        self.assertEqual(resp_cancel.status_code, 200)
        self.assertEqual(resp_cancel.json()["turno"]["estado"], "Cancelado")
        self.turno.refresh_from_db()
        self.assertEqual(self.turno.estado, "Cancelado")

        # No permite reprogramar un turno cancelado
        resp_rep_canceled = self.client.post(
            "/api/turnos/reprogramar/",
            data='{"id_turno": "UMSA-SITIO01", "fecha": "2026-07-20", "hora": "09:00"}',
            content_type="application/json",
        )
        self.assertEqual(resp_rep_canceled.status_code, 400)
