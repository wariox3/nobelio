"""Registrar un documento recibido como compra (``apps.recepcion.compra``)."""
from rest_framework.test import APITestCase

from apps.documentos.tests_utils import crear_usuario
from apps.recepcion import compra
from apps.recepcion.models import Documento
from apps.recepcion.tests_eventos import URL_DOCUMENTO, BaseEventos


class RegistroCompraTests(BaseEventos, APITestCase):
    def setUp(self):
        super().setUp()
        self.client.force_authenticate(self.usuario)

    def registrar(self, referencia="OC-15", documento=None):
        datos = {} if referencia is None else {"referencia_externa": referencia}
        return self.client.post(
            f"{URL_DOCUMENTO}{(documento or self.factura).pk}/registrar-compra/",
            datos, format="json",
        )

    def releer(self, documento=None):
        return Documento.objects.get(pk=(documento or self.factura).pk)

    def test_un_documento_nuevo_no_esta_registrado(self):
        documento = self.releer()

        self.assertFalse(documento.registro_compra)
        self.assertEqual(documento.referencia_externa, "")

    def test_registrar_marca_la_compra_y_guarda_la_referencia(self):
        resp = self.registrar(" OC-15 ")

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertTrue(resp.data["registro_compra"])
        self.assertEqual(resp.data["referencia_externa"], "OC-15")
        documento = self.releer()
        self.assertTrue(documento.registro_compra)
        self.assertEqual(documento.referencia_externa, "OC-15")

    def test_repetir_con_la_misma_referencia_es_idempotente(self):
        self.registrar()
        actualizado = self.releer().actualizado_en

        resp = self.registrar()

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(self.releer().actualizado_en, actualizado)

    def test_con_otra_referencia_es_400_y_no_cambia(self):
        self.registrar()

        resp = self.registrar("OC-99")

        self.assertEqual(resp.status_code, 400)
        self.assertIn("'OC-15'", resp.data["detail"])
        self.assertEqual(self.releer().referencia_externa, "OC-15")

    def test_sin_referencia_es_400(self):
        for referencia in (None, "", "   "):
            with self.subTest(referencia=referencia):
                resp = self.registrar(referencia)

                self.assertEqual(resp.status_code, 400)
                self.assertTrue(resp.data["errores"][0]["mensaje"].startswith("referencia_externa:"))
                self.assertFalse(self.releer().registro_compra)

    def test_referencia_de_mas_de_100_caracteres_es_400(self):
        resp = self.registrar("x" * 101)

        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data["errores"][0]["codigo"], "max_length")

    def test_el_descartado_no_se_registra(self):
        Documento.objects.filter(pk=self.factura.pk).update(
            estado_descartado=True, estado_recepcion=True,
        )

        resp = self.registrar()

        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data["detail"], "El documento está descartado.")
        self.assertFalse(self.releer().registro_compra)

    def test_el_documento_de_otro_emisor_no_existe(self):
        self.client.force_authenticate(crear_usuario(nombre="Otro", email="otro@x.co"))

        self.assertEqual(self.registrar().status_code, 404)
        self.assertFalse(self.releer().registro_compra)

    def test_el_servicio_rechaza_la_referencia_vacia(self):
        with self.assertRaisesMessage(compra.CompraNoRegistrable, "obligatoria"):
            compra.registrar_compra(self.factura, "  ")

    def test_filtros_por_registro_y_por_referencia(self):
        otra = self.documento("2")
        self.registrar()

        registrados = self.client.get(URL_DOCUMENTO, {"registro_compra": "true"})
        pendientes = self.client.get(URL_DOCUMENTO, {"registro_compra": "false"})
        por_referencia = self.client.get(URL_DOCUMENTO, {"referencia_externa": "OC-15"})
        todos = self.client.get(URL_DOCUMENTO)

        self.assertEqual([d["id"] for d in registrados.data["results"]], [str(self.factura.pk)])
        self.assertEqual([d["id"] for d in pendientes.data["results"]], [str(otra.pk)])
        self.assertEqual([d["id"] for d in por_referencia.data["results"]], [str(self.factura.pk)])
        self.assertEqual(todos.data["count"], 2)
