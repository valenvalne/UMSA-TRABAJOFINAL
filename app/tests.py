import json
import shutil
import tempfile
from datetime import date, time
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import URLPattern

from app import pagos, presupuestos, services, views as app_views
from app.local_assistant import (
    parse_presupuesto_items,
    process_conversational_message,
    process_local_interaction,
)
from app.models import WebhookLog
from config import urls as config_urls
from medico.models import Turno


class UMSAAppBaseTestCase(TestCase):
    """Base TestCase with an isolated temporary files_storage and MEDIA_ROOT."""

    def setUp(self):
        super().setUp()
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.temp_storage = Path(self._tmp_dir.name) / "files_storage"
        self.temp_storage.mkdir(parents=True, exist_ok=True)
        self.temp_media = self.temp_storage / "media"
        self.temp_media.mkdir(parents=True, exist_ok=True)

        # Seed product images from tracked static assets so media endpoints work cleanly
        static_products_dir = Path(settings.BASE_DIR) / "app" / "static" / "img" / "productos"
        if static_products_dir.exists():
            shutil.copytree(static_products_dir, self.temp_media / "productos", dirs_exist_ok=True)

        self._patchers = [
            patch.object(services, "STORAGE", self.temp_storage),
            patch.object(pagos, "STORAGE", self.temp_storage),
            patch.object(app_views, "STORAGE", self.temp_storage),
        ]
        for p in self._patchers:
            p.start()

        self._media_override = override_settings(
            MEDIA_ROOT=self.temp_media,
            STORAGE_DIR=self.temp_storage,
        )
        self._media_override.enable()

        self._orig_media_doc_root = None
        self._media_pattern = None
        for pat in config_urls.urlpatterns:
            if isinstance(pat, URLPattern) and "media/" in str(pat.pattern):
                self._media_pattern = pat
                self._orig_media_doc_root = pat.default_args.get("document_root")
                pat.default_args["document_root"] = self.temp_media
                break

        self.client = Client()

    def tearDown(self):
        if self._media_pattern is not None:
            self._media_pattern.default_args["document_root"] = self._orig_media_doc_root
        self._media_override.disable()
        for p in reversed(self._patchers):
            p.stop()
        self._tmp_dir.cleanup()
        super().tearDown()

    def authenticate_client(self, client=None):
        """Authenticate a test client using a real Django User created via create_user()."""
        target = client or self.client
        User = get_user_model()
        user, _ = User.objects.get_or_create(
            username="test_admin@umsa.local",
            defaults={"email": "test_admin@umsa.local", "is_staff": True},
        )
        if not user.has_usable_password():
            user.set_password("test_pass_segura_123")
            user.save(update_fields=["password"])
        target.force_login(user)
        return target

    def post_chat(self, message, client=None, module=""):
        target = client or self.client
        return target.post(
            "/api/chat/",
            data=json.dumps({"message": message, "module": module}),
            content_type="application/json",
        )


class InventoryAndMediaTests(UMSAAppBaseTestCase):
    """Tests migrated from check_inventory.py and test_inventory_and_images.py."""

    def test_official_inventory_has_ten_items_with_unlimited_stock(self):
        inv = services.get_inventario()
        self.assertEqual(len(inv), 10)

        expected_names = [
            "Guantes",
            "Jeringas",
            "gasa",
            "algodón",
            "Alcohol",
            "Agua oxigenada",
            "Barbijos descartables",
            "Cinta adhesiva hipoalergénica",
            "Cofias descartables",
            "Camisolines descartables",
        ]
        actual_names = [item["producto"] for item in inv]
        for expected in expected_names:
            self.assertTrue(
                any(expected.lower() in name.lower() for name in actual_names),
                f"Falta el producto requerido: {expected}",
            )

        for item in inv:
            self.assertTrue(item.get("imagen"))
            self.assertEqual(item.get("stock"), "ILIMITADO")

    def test_media_urls_and_placeholder_serve_http_200(self):
        inv = services.get_inventario()
        for item in inv:
            resp = self.client.get(item["imagen"])
            self.assertEqual(resp.status_code, 200, f"Error al servir {item['imagen']}")
            resp.close()

        resp_ph = self.client.get("/media/productos/placeholder.svg")
        self.assertEqual(resp_ph.status_code, 200)
        resp_ph.close()

    def test_inventory_edit_upload_and_remove_image_api(self):
        inv = services.get_inventario()
        barbijo = next(p for p in inv if "Barbijos" in p["producto"])

        # Edit price
        resp = self.client.post(
            "/api/inventario/save/",
            {
                "id": barbijo["id"],
                "producto": barbijo["producto"],
                "presentacion": barbijo["presentacion"],
                "precio_unitario": 2750,
                "estado": "Disponible",
            },
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data.get("ok"))
        self.assertEqual(data["item"]["precio_unitario"], 2750)

        # Upload image
        gif_bytes = (
            b"GIF89a\x01\x00\x01\x00\x80\x00\x00\xff\xff\xff\x00\x00\x00"
            b"!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01"
            b"\x00\x00\x02\x02D\x01\x00;"
        )
        uploaded = SimpleUploadedFile("custom_test_upload.gif", gif_bytes, content_type="image/gif")
        resp_upload = self.client.post(
            "/api/inventario/save/",
            {
                "id": barbijo["id"],
                "producto": barbijo["producto"],
                "presentacion": barbijo["presentacion"],
                "precio_unitario": 2500,
                "estado": "Disponible",
                "imagen_file": uploaded,
            },
        )
        self.assertEqual(resp_upload.status_code, 200)
        data_upload = resp_upload.json()
        self.assertTrue(data_upload.get("ok"))
        self.assertIn("item_", data_upload["item"]["imagen"])
        disk_path = self.temp_media / data_upload["item"]["imagen"].replace("/media/", "")
        self.assertTrue(disk_path.exists())

        # Remove image -> fallback to placeholder
        resp_remove = self.client.post(
            "/api/inventario/save/",
            {
                "id": barbijo["id"],
                "producto": barbijo["producto"],
                "presentacion": barbijo["presentacion"],
                "precio_unitario": 2500,
                "estado": "Disponible",
                "quitar_imagen": "1",
            },
        )
        self.assertEqual(resp_remove.status_code, 200)
        self.assertEqual(resp_remove.json()["item"]["imagen"], "/media/productos/placeholder.svg")

    def test_assistant_queries_and_budget_with_extended_products(self):
        queries = [
            ("¿Tienen barbijos descartables?", "barbijos"),
            ("¿Cuál es el precio de la cinta adhesiva hipoalergénica?", "cinta"),
            ("¿Tienen cofias descartables y cuánto salen?", "cofias"),
            ("Necesito saber el costo de camisolines descartables", "camisolines"),
        ]
        for prompt, keyword in queries:
            reply, _, _ = process_conversational_message(prompt, None)
            self.assertTrue(keyword in reply.lower() or "$" in reply)

        _, state, _ = process_conversational_message("Quiero hacer un presupuesto para Hospital Central", None)
        _, state, _ = process_conversational_message("Agregá 10 barbijos descartables y 5 camisolines descartables", state)
        self.assertEqual(len(state["items"]), 2)
        total = sum(i["subtotal"] for i in state["items"])
        self.assertEqual(total, 65000)

        _, state, meta = process_conversational_message("Confirmar presupuesto", state)
        self.assertTrue(meta.get("presupuesto_created"))
        pdf_info = meta["presupuesto"]
        pdf_path = self.temp_storage / "presupuestos" / pdf_info["filename"]
        self.assertTrue(pdf_path.exists())

        resp_pdf = self.client.get(pdf_info["download_url"])
        self.assertEqual(resp_pdf.status_code, 200)
        self.assertEqual(resp_pdf["Content-Type"], "application/pdf")
        resp_pdf.close()


class ParserAndInventoryQueryTests(UMSAAppBaseTestCase):
    """Tests migrated from test_parser.py, test_inv_queries.py, and test_flow.py."""

    def test_parse_presupuesto_items_cases(self):
        cases = [
            ("2 cajas de guantes y 3 cajas de jeringas", 15500),
            ("1 rollo de gasa, 4 paquetes de algodón y dos frascos de alcohol", 11200),
            ("100 cajas de guantes descartables", 250000),
            ("necesito 10 cajas de jeringas descartables y 5 agua oxigenada", 50000),
            ("3 guantes y 2 jeringas", 14500),
            ("500 alcohol", 1500000),
        ]
        for text, expected_total in cases:
            items = parse_presupuesto_items(text)
            self.assertTrue(items, f"No se parsearon ítems para: {text}")
            self.assertEqual(sum(i["subtotal"] for i in items), expected_total)

    def test_inventory_queries_deterministic(self):
        resp_catalog, _, _ = process_local_interaction("¿Qué materiales tenemos?", None)
        self.assertIsNotNone(resp_catalog)
        self.assertIn("Guantes", resp_catalog)
        self.assertIn("ILIMITADO", resp_catalog)

        resp_price, _, _ = process_local_interaction("¿Cuánto cuesta una caja de guantes?", None)
        self.assertIn("2.500", resp_price.replace("2500", "2.500"))

        resp_multi, _, _ = process_local_interaction("¿Cuánto cuestan 2 cajas de guantes y 3 cajas de jeringas?", None)
        self.assertIsNotNone(resp_multi)
        self.assertIn("15500", resp_multi.replace(".", ""))

        resp_avail, _, _ = process_local_interaction("¿Hay alcohol?", None)
        self.assertIsNotNone(resp_avail)
        self.assertIn("ILIMITADO", resp_avail)

        resp_pres, _, _ = process_local_interaction("¿Qué presentación tiene el algodón?", None)
        self.assertIsNotNone(resp_pres)
        self.assertIn("200 g", resp_pres)

        resp_stock, _, _ = process_local_interaction("¿Cuánto stock queda de guantes?", None)
        self.assertIn("ILIMITADO", resp_stock)

    def test_local_interaction_step_by_step_flow(self):
        state = None
        reply1, state, _ = process_local_interaction("Quiero hacer un presupuesto", state)
        self.assertTrue(state.get("active"))
        self.assertIn("nombre y apellido", reply1)

        reply2, state, _ = process_local_interaction("Juan Pérez", state)
        self.assertEqual(state.get("cliente"), "Juan Pérez")
        self.assertIn("Juan Pérez", reply2)

        reply3, state, _ = process_local_interaction("2 cajas de guantes y 3 cajas de jeringas", state)
        self.assertEqual(sum(it["subtotal"] for it in state["items"]), 15500)
        self.assertIn("15500", reply3.replace(".", ""))
        self.assertIn("Confirmás", reply3)

        reply4, state, meta = process_local_interaction("Sí", state)
        self.assertIsNone(state)
        self.assertTrue(meta.get("presupuesto_created"))
        self.assertIn("UMSA-P-", reply4)
        self.assertIn("Juan Pérez", reply4)


class ChatbotStage1AndReasoningTests(UMSAAppBaseTestCase):
    """Tests migrated from test_chatbot_stage1.py, test_reasoning_flow.py, and test_user_mandatory_flow.py."""

    def test_chatbot_stage1_ten_scenarios(self):
        # 1. Greeting
        r1, s1, _ = process_conversational_message("Hola", None)
        self.assertTrue("¡Hola!" in r1 or "bienvenida" in r1.lower())
        self.assertIsNone(s1)
        self.assertNotIn("nombre y apellido", r1.lower())

        # 2. Capabilities
        r2, s2, _ = process_conversational_message("¿Qué podés hacer?", None)
        self.assertTrue("Insumos Médicos" in r2 or "Presupuestos" in r2)
        self.assertIn("Medios de Pago", r2)
        self.assertGreater(len(r2), 200)
        self.assertIsNone(s2)

        # 3. Inventory list
        r3, s3, _ = process_conversational_message("¿Qué insumos tenemos?", None)
        self.assertIn("Guantes", r3)
        self.assertIn("ILIMITADO", r3)
        self.assertIsNone(s3)

        # 4. Price query without starting budget
        r4, s4, _ = process_conversational_message("¿Cuánto cuestan los guantes?", None)
        self.assertTrue("2.500" in r4 or "2500" in r4)
        self.assertIn("ILIMITADO", r4)
        self.assertIsNone(s4)

        # 5. Start budget on demand
        r5, s5, _ = process_conversational_message("Necesito un presupuesto para dos cajas de guantes", None)
        self.assertTrue(s5 and s5.get("active"))
        self.assertEqual(s5["items"][0]["cantidad"], 2)
        self.assertEqual(s5["items"][0]["subtotal"], 5000.0)
        self.assertTrue(s5.get("awaiting_client"))
        self.assertIn("5000", r5.replace(".", ""))

        # 6. Assign client
        r6, s6, _ = process_conversational_message("Dr. Gómez", s5)
        self.assertEqual(s6.get("cliente"), "Dr. Gómez")
        self.assertFalse(s6.get("awaiting_client"))
        self.assertIn("Dr. Gómez", r6)

        # 7. Payment query preserves draft
        r7, s7, _ = process_conversational_message("¿Qué medios de pago acepta UMSA?", s6)
        for keyword in ("Efectivo", "Tarjeta", "Transferencia", "Mercado Pago"):
            self.assertIn(keyword, r7)
        self.assertEqual(s7.get("cliente"), "Dr. Gómez")

        # 8. Change topic preserves draft
        r8, s8, _ = process_conversational_message("Quiero preguntarte otra cosa", s6)
        self.assertTrue("pausado" in r8.lower() or "guardado" in r8.lower())
        self.assertIsNotNone(s8)
        self.assertTrue(s8.get("paused"))

        # 9. Resume draft
        r9, s9, _ = process_conversational_message("Retomemos el presupuesto", s8)
        self.assertIn("Retomamos", r9)
        self.assertEqual(s9.get("cliente"), "Dr. Gómez")
        self.assertIn("5000", r9.replace(".", ""))

        # 10. Confirm generates PDF
        r10, s10, meta10 = process_conversational_message("Confirmo", s9)
        self.assertIsNone(s10)
        self.assertTrue(meta10.get("presupuesto_created"))
        self.assertIn("Presupuesto generado correctamente", r10)

    def test_reasoning_flow_cases_a_through_h(self):
        ans_a = self.post_chat("Hola, quiero un presupuesto para 4 cajas de guantes").json()["answer"]
        self.assertIn("10000", ans_a.replace(".", ""))
        self.assertIn("cliente o profesional", ans_a.lower())

        ans_b = self.post_chat("Necesito otras dos cajas más").json()["answer"]
        self.assertIn("15000", ans_b.replace(".", ""))
        self.assertTrue("6 unidades" in ans_b.lower() or "6 caja" in ans_b.lower())

        ans_c = self.post_chat("¿Cuánto sale una caja de jeringas?").json()["answer"]
        self.assertIn("3500", ans_c.replace(".", ""))
        self.assertIn("ilimitado", ans_c.lower())

        ans_d = self.post_chat("Dejá el presupuesto en pausa. ¿Qué medios de pago aceptan?").json()["answer"]
        self.assertIn("efectivo", ans_d.lower())
        self.assertIn("mercado pago", ans_d.lower())
        self.assertIn("pausado", ans_d.lower())

        ans_e = self.post_chat("Volvamos al presupuesto de antes").json()["answer"]
        self.assertIn("15000", ans_e.replace(".", ""))
        self.assertTrue("6 unidad" in ans_e.lower() or "guantes" in ans_e.lower())

        clean_client = Client()
        ans_f = self.post_chat("Quiero cuatro cajas de guantes", client=clean_client).json()["answer"]
        self.assertIn("10000", ans_f.replace(".", ""))
        self.assertIn("cliente o profesional", ans_f.lower())

        ans_g = self.post_chat(
            "Quiero saber cuánto cuestan cuatro cajas de guantes, pero todavía no hagas un presupuesto",
            client=clean_client,
        ).json()["answer"]
        self.assertIn("10000", ans_g.replace(".", ""))
        self.assertTrue("sin generar presupuesto" in ans_g.lower() or "consulta informativa" in ans_g.lower())

        ans_h = self.post_chat("¿Cuánto cuesta un tensiómetro digital?", client=clean_client).json()["answer"]
        self.assertTrue(
            "no se encuentra disponible" in ans_h.lower()
            or "no forma parte de nuestro catálogo" in ans_h.lower()
        )
        self.assertIn("guantes", ans_h.lower())

    def test_mandatory_ten_turns_flow(self):
        turns = [
            ("Hola", lambda a: "¡Hola!" in a or "bienvenida" in a.lower()),
            ("¿Qué podés hacer?", lambda a: "Presupuestos" in a and ("Medios de Pago" in a or "cobranzas" in a.lower())),
            ("¿Cuánto cuestan los guantes de látex?", lambda a: "2500" in a.replace(".", "") and "ILIMITADO" in a),
            ("¿Qué productos tienen disponibles?", lambda a: "Guantes" in a and "Jeringas" in a and "ILIMITADO" in a),
            ("¿Qué medios de pago aceptan?", lambda a: all(k in a for k in ("Efectivo", "Tarjeta", "Transferencia", "Mercado Pago"))),
            ("Necesito preparar un presupuesto para un consultorio", lambda a: "Consultorio" in a and "presupuesto" in a.lower()),
            ("¿Y cuánto cuesta la caja de jeringas?", lambda a: "3500" in a.replace(".", "")),
            ("Dejemos el presupuesto para después. ¿Qué es una gasa?", lambda a: "gasa" in a.lower() and ("pausado" in a.lower() or "guardado" in a.lower())),
            ("Volvamos al presupuesto anterior", lambda a: "Consultorio" in a),
            ("¿Cuál es la capital de Francia?", lambda a: "París" in a or "Paris" in a),
        ]
        for msg, validator in turns:
            resp = self.post_chat(msg)
            self.assertEqual(resp.status_code, 200)
            answer = resp.json()["answer"]
            self.assertTrue(validator(answer), f"Fallo en turno '{msg}': {answer}")


class ConversationalAndHybridApiTests(UMSAAppBaseTestCase):
    """Tests migrated from test_conversational_suite.py and test_hybrid_chat.py."""

    def test_conversational_api_full_flow_and_modifications(self):
        # Basic queries
        a_hi = self.post_chat("Hola").json()["answer"]
        self.assertTrue("Hola" in a_hi or "ayudarte" in a_hi)

        a_mat = self.post_chat("¿Qué materiales tienen?").json()["answer"]
        self.assertIn("guantes", a_mat.lower())
        self.assertIn("ILIMITADO", a_mat)

        a_price = self.post_chat("¿Cuánto sale una caja de guantes?").json()["answer"]
        self.assertIn("2500", a_price.replace(".", ""))

        # Full multi-turn flow
        flow_client = Client()
        d1 = self.post_chat("Necesito cotizar materiales para un cliente.", client=flow_client).json()
        self.assertTrue("cliente" in d1["answer"].lower() or "nombre" in d1["answer"].lower())

        d2 = self.post_chat(
            "Es para María González y necesito 3 cajas de guantes y 2 de jeringas.",
            client=flow_client,
        ).json()
        self.assertIn("María González", d2["answer"])
        self.assertIn("14500", d2["answer"].replace(".", ""))

        d3 = self.post_chat("Agregá también 4 paquetes de algodón.", client=flow_client).json()
        self.assertIn("18500", d3["answer"].replace(".", ""))

        d4 = self.post_chat("¿Cuánto queda?", client=flow_client).json()
        self.assertIn("18500", d4["answer"].replace(".", ""))
        self.assertIn("María González", d4["answer"])

        d5 = self.post_chat("Sí, confirmalo y generá el PDF.", client=flow_client).json()
        self.assertTrue(d5["presupuesto_created"])
        self.assertIsNotNone(d5["presupuesto"])

        # Download generated PDF
        dl_resp = flow_client.get(d5["presupuesto"]["download_url"])
        self.assertEqual(dl_resp.status_code, 200)
        self.assertEqual(dl_resp["Content-Type"], "application/pdf")
        dl_resp.close()

        # Cancel flow
        cancel_client = Client()
        self.post_chat("Quiero cotizar 5 frascos de alcohol para el Dr. Rossi", client=cancel_client)
        d_cancel = self.post_chat("Cancelá el presupuesto.", client=cancel_client).json()
        self.assertIn("cancelado", d_cancel["answer"].lower())

        # Natural modifications
        mod_client = Client()
        self.post_chat("Cotizar 2 cajas de guantes y 3 cajas de jeringas para Dr. Gómez", client=mod_client)
        d_rm = self.post_chat("Quitá las jeringas", client=mod_client).json()
        self.assertIn("5000", d_rm["answer"].replace(".", ""))

        d_cli = self.post_chat("El cliente es otro. Es para Pedro Gómez, no para Juan", client=mod_client).json()
        self.assertIn("Pedro Gómez", d_cli["answer"])

        d_qty = self.post_chat("Cambiá los guantes a 4", client=mod_client).json()
        self.assertIn("10000", d_qty["answer"].replace(".", ""))

    def test_step_by_step_client_flow_and_llm_fallback_hides_raw_errors(self):
        step_client = Client()
        self.post_chat("Quiero hacer un presupuesto.", client=step_client)
        r2 = self.post_chat("Para Juan Pérez.", client=step_client).json()
        self.assertIn("Juan Pérez", r2["answer"])

        r3 = self.post_chat("Necesito 3 cajas de guantes.", client=step_client).json()
        self.assertIn("7500", r3["answer"].replace(".", ""))

        r4 = self.post_chat("Sí, también 2 cajas de jeringas.", client=step_client).json()
        self.assertIn("14500", r4["answer"].replace(".", ""))

        r5 = self.post_chat("Confirmo", client=step_client).json()
        self.assertTrue(r5["presupuesto_created"])

        # Simulate external LLM failure and ensure technical errors never leak
        with (
            patch.object(
                app_views,
                "get_available_ai_provider",
                return_value={"has_ai": True, "active": {"name": "Anthropic", "model": "mock"}},
            ),
            patch.object(
                app_views,
                "query_llm_intelligence",
                side_effect=Exception("Error code: 400 - invalid_request_error: credit balance is too low"),
            ),
        ):
            r_fail = self.post_chat("Explicame la teoría de la relatividad general")
            self.assertEqual(r_fail.status_code, 200)
            ans = r_fail.json()["answer"]
            self.assertNotIn("400", ans)
            self.assertNotIn("invalid_request_error", ans)
            self.assertNotIn("credit balance is too low", ans)
            self.assertIn("no está disponible", ans)


class AdminSuiteAndPanelTests(UMSAAppBaseTestCase):
    """Tests migrated from test_admin_suite.py."""

    def test_admin_apis_draft_editing_and_panel_view(self):
        # Create a sample presupuesto so historial and search have real data
        pres = presupuestos.generate_presupuesto_pdf(
            cliente="Dr. Prueba",
            productos=[{"descripcion": "Guantes látex descartables", "cantidad": 2, "precio_unitario": 2500}],
        )
        num = pres["numero"]

        # 1. Dashboard metrics
        metrics_data = self.client.get("/api/dashboard/metrics/").json()
        self.assertTrue(metrics_data["ok"])
        self.assertEqual(metrics_data["metrics"]["productos_disponibles"], 10)
        self.assertGreater(metrics_data["metrics"]["total_presupuestado"], 0)

        # 2. Historial and detail
        hist_data = self.client.get("/api/presupuestos/historial/").json()
        self.assertTrue(hist_data["ok"])
        self.assertGreater(len(hist_data["historial"]), 0)

        det_data = self.client.get(f"/api/presupuestos/detail/?numero={num}").json()
        self.assertTrue(det_data["ok"])
        self.assertEqual(det_data["presupuesto"]["numero"], num)

        # 3. Global search
        s1 = self.client.get("/api/search/?q=jeringas").json()
        self.assertTrue(s1["ok"] and len(s1["productos"]) > 0)

        s2 = self.client.get(f"/api/search/?q={num}").json()
        self.assertTrue(s2["ok"] and len(s2["presupuestos"]) > 0)

        s3 = self.client.get("/api/search/?q=cuanto sale el alcohol").json()
        self.assertTrue(s3["ok"] and s3["answer"])

        # 4. Multi-turn deterministic draft editing
        _, d1, m1 = process_conversational_message("Presupuesto para Dr. Gomez: 2 cajas de jeringas y 3 de alcohol", None)
        self.assertFalse(m1.get("presupuesto_created"))
        self.assertEqual(sum(it["subtotal"] for it in d1["items"]), 16000)

        _, d2, _ = process_conversational_message("En vez de 2 jeringas quiero 5", d1)
        self.assertEqual(sum(it["subtotal"] for it in d2["items"]), 26500)

        ans3, d3, _ = process_conversational_message("¿Cuánto queda si saco el alcohol?", d2)
        self.assertTrue("quedaría" in ans3.lower() or "quedaria" in ans3.lower() or "$" in ans3)

        _, d4, _ = process_conversational_message("Agregá 2 cajas de guantes", d3)
        self.assertEqual(sum(it["subtotal"] for it in d4["items"]), 31500)

        _, d5, _ = process_conversational_message("Agregá 3 más", d4)
        self.assertEqual(sum(it["subtotal"] for it in d5["items"]), 39000)

        _, d6, _ = process_conversational_message("Quitá las jeringas", d5)
        self.assertEqual(sum(it["subtotal"] for it in d6["items"]), 21500)

        _, _, m7 = process_conversational_message("Confirmo", d6)
        self.assertTrue(m7.get("presupuesto_created"))

        # 5. Panel route authentication & UI presence
        unauth = self.client.get("/panel/")
        self.assertEqual(unauth.status_code, 302)
        self.assertIn("/login/", unauth["Location"])

        self.authenticate_client()
        resp_panel = self.client.get("/panel/")
        self.assertEqual(resp_panel.status_code, 200)
        html = resp_panel.content.decode("utf-8")
        self.assertIn("Asistente UMSA", html)
        self.assertIn("¿En qué puedo ayudarte?", html)
        self.assertIn("chatDraftBanner", html)
        self.assertIn("tab-pagos", html)
        self.assertIn("Medios de pago", html)


class PagosModuleTests(UMSAAppBaseTestCase):
    """Tests migrated from test_pagos_module.py."""

    def test_pagos_full_lifecycle_filters_and_webhook(self):
        p_test = presupuestos.generate_presupuesto_pdf(
            cliente="Dr. Pagos",
            productos=[{"descripcion": "Guantes látex descartables", "cantidad": 2, "precio_unitario": 2500}],
        )

        # 4 official payment methods
        medios = pagos.get_medios_pago()
        self.assertEqual(len(medios), 4)
        self.assertEqual(
            {m["codigo"] for m in medios},
            {"efectivo", "tarjeta", "transferencia", "mercadopago"},
        )

        # Toggle inactive prevents payment registration
        res_off = pagos.toggle_medio_pago("tarjeta", activo=False)
        self.assertFalse(res_off["activo"])
        with self.assertRaises(ValueError):
            pagos.registrar_pago({
                "presupuesto_numero": p_test["numero"],
                "importe": 100.0,
                "medio_pago": "tarjeta",
            })
        res_on = pagos.toggle_medio_pago("tarjeta", activo=True)
        self.assertTrue(res_on["activo"])

        # Register cash and transfer payments
        op_ef = "REC-EF-TEST-001"
        op_trf = "TRF-TEST-001"
        pago_ef = pagos.registrar_pago({
            "presupuesto_numero": p_test["numero"],
            "cliente": p_test["cliente"],
            "importe": 500.0,
            "medio_pago": "efectivo",
            "estado": "parcial",
            "numero_operacion": op_ef,
            "observaciones": "Pago en efectivo de prueba",
        })
        pago_trf = pagos.registrar_pago({
            "presupuesto_numero": p_test["numero"],
            "cliente": p_test["cliente"],
            "importe": 1000.0,
            "medio_pago": "transferencia",
            "estado": "pagado",
            "numero_operacion": op_trf,
            "observaciones": "Transferencia de prueba",
        })

        total_pres = float(p_test["total"])
        summary = pagos.get_presupuesto_pagos_summary(p_test["numero"])
        self.assertGreaterEqual(summary["total_pagado"], 1500.0)
        self.assertEqual(summary["saldo_pendiente"], max(0.0, total_pres - summary["total_pagado"]))

        # Cancel transfer payment and verify balance recalculation
        tot_before = summary["total_pagado"]
        canceled = pagos.cancelar_pago(pago_trf["id"], motivo="Anulación de prueba")
        self.assertEqual(canceled["estado"], "cancelado")
        summary_after = pagos.get_presupuesto_pagos_summary(p_test["numero"])
        self.assertEqual(summary_after["total_pagado"], tot_before - 1000.0)

        # Filters and search
        self.assertTrue(all(p["medio_pago_codigo"] == "efectivo" for p in pagos.get_pagos_historial(filter_medio="efectivo")))
        self.assertTrue(any(p["id"] == pago_trf["id"] for p in pagos.get_pagos_historial(filter_estado="cancelado")))
        self.assertGreaterEqual(len(pagos.get_pagos_historial(search=op_ef)), 1)

        # Duplicate operation number rejection
        with self.assertRaises(ValueError):
            pagos.registrar_pago({
                "presupuesto_numero": p_test["numero"],
                "importe": 200.0,
                "medio_pago": "efectivo",
                "numero_operacion": op_ef,
            })

        # JSON mirror persistence
        p_storage = self.temp_storage / "pagos" / "pagos_historial.json"
        self.assertTrue(p_storage.exists())
        data_json = json.loads(p_storage.read_text(encoding="utf-8"))
        self.assertTrue(any(p["id"] == pago_ef["id"] for p in data_json))

        # Mercado Pago webhook idempotency
        payload = {"id": "test_evt_12345", "action": "payment.created", "data": {"id": "mp_pay_999"}}
        res_wh1 = pagos.process_mercadopago_webhook(payload=payload, headers={"x-signature": "test"})
        self.assertIn(res_wh1["status"], ["success", "pending_credentials", "already_processed"])
        res_wh2 = pagos.process_mercadopago_webhook(payload=payload, headers={"x-signature": "test"})
        self.assertIn(res_wh2["status"], ["already_processed", "pending_credentials"])

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_confirmar_pago_envia_presupuesto_pdf_automaticamente_por_email(self):
        p_test = presupuestos.generate_presupuesto_pdf(
            cliente="Dra. Notificaciones",
            productos=[{"descripcion": "Guantes látex descartables", "cantidad": 2, "precio_unitario": 2500}],
        )
        mail.outbox.clear()

        resp = self.client.post(
            "/api/pagos/registrar/",
            data=json.dumps({
                "presupuesto_numero": p_test["numero"],
                "cliente": "Dra. Notificaciones",
                "importe": float(p_test["total"]),
                "medio_pago": "efectivo",
                "estado": "pagado",
                "email": "dra.notificaciones@umsa.local",
                "numero_operacion": "OP-EMAIL-PDF-001",
            }),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["ok"])
        notif = data["pago"]["email_notificacion"]
        self.assertTrue(notif["sent"])
        self.assertEqual(notif["email"], "dra.notificaciones@umsa.local")
        self.assertEqual(notif["pdf_attached"], p_test["filename"])

        self.assertEqual(len(mail.outbox), 1)
        sent_msg = mail.outbox[0]
        self.assertIn("dra.notificaciones@umsa.local", sent_msg.to)
        self.assertIn(p_test["numero"], sent_msg.subject)
        self.assertEqual(len(sent_msg.attachments), 1)
        att_name, att_bytes, att_mime = sent_msg.attachments[0]
        self.assertEqual(att_name, p_test["filename"])
        self.assertEqual(att_mime, "application/pdf")
        self.assertTrue(att_bytes.startswith(b"%PDF"))


class WhatsAppWebhookTests(UMSAAppBaseTestCase):
    """Tests para el endpoint webhook de WhatsApp y el simulador en /panel/."""

    def setUp(self):
        super().setUp()
        self.turno = Turno.objects.create(
            id_turno="UMSA-WA001",
            nombre="Carlos López",
            dni="35123456",
            telefono="2325 411111",
            especialidad="Clínica Médica",
            profesional="Dr. Lecouna",
            fecha=date(2026, 6, 15),
            hora=time(10, 30),
        )

    def test_whatsapp_consulta_turno_por_dni_y_formatos_payload(self):
        # 1. JSON simple (simulador /panel/)
        resp = self.client.post(
            "/api/webhook/whatsapp/",
            data=json.dumps({"message": "turno DNI 35123456", "from": "+5491135123456"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["found"])
        self.assertEqual(data["action"], "consultar")
        self.assertIn("15/06/2026", data["reply"])
        self.assertIn("10:30", data["reply"])
        self.assertEqual(data["turnos"][0]["id_turno"], "UMSA-WA001")
        self.assertTrue(WebhookLog.objects.filter(provider="whatsapp").exists())

        # 2. Form-urlencoded (Twilio style)
        resp_twilio = self.client.post(
            "/api/webhook/whatsapp/",
            {"Body": "turno DNI 35123456", "From": "whatsapp:+5491135123456"},
        )
        self.assertEqual(resp_twilio.status_code, 200)
        self.assertIn("15/06/2026", resp_twilio.json()["reply"])

        # 3. Meta WhatsApp Cloud API style
        meta_payload = {
            "entry": [{
                "changes": [{
                    "value": {
                        "messages": [{
                            "id": "wamid.test123",
                            "from": "5491135123456",
                            "text": {"body": "turno DNI 35123456"},
                        }]
                    }
                }]
            }]
        }
        resp_meta = self.client.post(
            "/api/webhook/whatsapp/",
            data=json.dumps(meta_payload),
            content_type="application/json",
        )
        self.assertEqual(resp_meta.status_code, 200)
        self.assertIn("10:30", resp_meta.json()["reply"])

    def test_whatsapp_confirmar_y_cancelar_turno_actualiza_modelo(self):
        resp_conf = self.client.post(
            "/api/webhook/whatsapp/",
            data=json.dumps({"message": "confirmar DNI 35123456"}),
            content_type="application/json",
        )
        self.assertEqual(resp_conf.status_code, 200)
        data_conf = resp_conf.json()
        self.assertTrue(data_conf["found"])
        self.assertEqual(data_conf["action"], "confirmar")
        self.assertEqual(data_conf["turno"]["estado"], "Confirmado")
        self.turno.refresh_from_db()
        self.assertEqual(self.turno.estado, "Confirmado")

        resp_cancel = self.client.post(
            "/api/webhook/whatsapp/",
            data=json.dumps({"message": "cancelar UMSA-WA001"}),
            content_type="application/json",
        )
        self.assertEqual(resp_cancel.status_code, 200)
        self.assertEqual(resp_cancel.json()["turno"]["estado"], "Cancelado")
        self.turno.refresh_from_db()
        self.assertEqual(self.turno.estado, "Cancelado")

    def test_whatsapp_dni_inexistente_y_verificacion_get_y_simulador_panel(self):
        resp_none = self.client.post(
            "/api/webhook/whatsapp/",
            data=json.dumps({"message": "turno DNI 99888777"}),
            content_type="application/json",
        )
        self.assertEqual(resp_none.status_code, 200)
        self.assertFalse(resp_none.json()["found"])

        # Meta verification challenge
        resp_challenge = self.client.get(
            "/api/webhook/whatsapp/",
            {"hub.mode": "subscribe", "hub.verify_token": "umsa_whatsapp_verify", "hub.challenge": "123456"},
        )
        self.assertEqual(resp_challenge.status_code, 200)
        self.assertEqual(resp_challenge.content.decode("utf-8"), "123456")

        # Simulator present in authenticated /panel/
        self.authenticate_client()
        resp_panel = self.client.get("/panel/")
        self.assertEqual(resp_panel.status_code, 200)
        html = resp_panel.content.decode("utf-8")
        self.assertIn("tab-whatsapp", html)
        self.assertIn("waSimulatorForm", html)
        self.assertIn("/api/webhook/whatsapp/", html)
