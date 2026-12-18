"""`GET /api/monitor/`: el tablero de monitoreo en una sola respuesta.

El reloj se fija el 2026-12-18 a las 09:30 en la hora local (America/Bogota):
la gráfica va entonces del 2026-12-17 10:00 al 2026-12-18 09:00, y cruza la
medianoche.
"""
from datetime import date, datetime, time, timedelta
from itertools import count
from unittest.mock import patch

from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from apps.documentos import models as doc
from apps.documentos.models import Documento, DocumentoEstado
from apps.documentos.tests_utils import (
    crear_adquiriente,
    crear_documento_factura,
    crear_usuario,
)
from apps.emisores.models import Emisor, SoftwareDian
from apps.nomina.models import Nomina
from apps.nomina.tests_utils import crear_emisor_de_nomina, crear_nomina

URL = "/api/monitor/"
AHORA = timezone.make_aware(datetime(2026, 12, 18, 9, 30))
HOY = date(2026, 12, 18)
AYER = date(2026, 12, 17)
Estado = DocumentoEstado.Nombre


def reloj_fijo():
    return patch("django.utils.timezone.now", return_value=AHORA)


class MonitorTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        base = crear_documento_factura()
        cls.c = base["catalogos"]
        cls.usuario = cls.c["usuario"]
        cls.emisor = base["emisor"]
        cls.consecutivos = count(1)
        # El documento de `crear_documento_factura`: borrador de 2019.

        # Emisor ajeno, de otra persona, con su documento y su software sin set.
        cls.ajeno = crear_usuario("ajeno")
        cls.emisor_ajeno = Emisor.objects.create(
            usuario=cls.ajeno, razon_social="Ajena SAS",
            tipo_identificacion=cls.c["nit"], numero_identificacion="900123456",
            digito_verificacion="7", tipo_organizacion=cls.c["juridica"],
            pais=cls.c["colombia"], departamento=cls.c["antioquia"],
            municipio=cls.c["medellin"], direccion="Calle 9", telefono="6040000000",
            correo="ajena@empresa.co",
        )
        SoftwareDian.objects.create(
            emisor=cls.emisor_ajeno, tipo=SoftwareDian.Tipo.FACTURACION,
            identificador="ajeno", pin="1",
        )
        cls.doc_ajeno = cls.documento(
            HOY, time(9, 20), Estado.ACEPTADO, emisor=cls.emisor_ajeno, ambiente=1,
        )

        # Nóminas de un emisor de la misma persona: dos borradores, una
        # firmada, una rechazada y una aceptada (que no cuenta).
        nomina_base = crear_emisor_de_nomina(cls.c, nit="901192049")
        for estado in (Estado.BORRADOR, Estado.BORRADOR, Estado.FIRMADO,
                       Estado.RECHAZADO, Estado.ACEPTADO):
            nomina, _ = crear_nomina(nomina_base)
            Nomina.objects.filter(pk=nomina.pk).update(
                estado=DocumentoEstado.objects.get(nombre=estado),
            )
        # Software aceptado: no cuenta en `software_sin_set`.
        SoftwareDian.objects.filter(emisor=nomina_base["emisor"]).update(
            set_pruebas_aceptado=True,
        )

        # Los de la gráfica, todos del emisor propio.
        cls.documento(HOY, time(9, 10), Estado.ACEPTADO)
        cls.documento(HOY, time(9, 50), Estado.ENVIADO)       # misma franja
        cls.documento(HOY, time(0, 5), Estado.RECHAZADO)      # tras la medianoche
        cls.documento(AYER, time(23, 59), Estado.FIRMADO)     # antes de la medianoche
        cls.documento(AYER, time(10, 0), Estado.ACEPTADO, respuesta_validado=True)  # primera franja
        cls.documento(AYER, time(9, 59), Estado.ACEPTADO)     # antes de la ventana
        cls.documento(HOY, time(8, 15), Estado.BORRADOR)      # borrador: fuera
        cls.documento(HOY, time(15, 0), Estado.ACEPTADO)      # hora futura: fuera
        cls.documento(date(2026, 12, 16), time(9, 30), Estado.ACEPTADO)

    @classmethod
    def documento(cls, fecha, hora, estado, *, emisor=None, ambiente=2,
                  respuesta_validado=False):
        documento = Documento.objects.create(
            documento_tipo=doc.DocumentoTipo.objects.get(
                codigo=doc.DocumentoTipo.Codigo.FACTURA_VENTA,
            ),
            emisor=emisor or cls.emisor, prefijo="MON",
            consecutivo=next(cls.consecutivos), ambiente=2,
            fecha_emision=fecha, hora_emision=hora, moneda=cls.c["cop"],
        )
        crear_adquiriente(documento, cls.c)
        # Por `update`: guardar un documento de producción fuera de ENV=prod
        # está bloqueado, y el estado no se escribe en la creación.
        Documento.objects.filter(pk=documento.pk).update(
            ambiente=ambiente, respuesta_validado=respuesta_validado,
            estado=DocumentoEstado.objects.get(nombre=estado),
        )
        return documento

    def setUp(self):
        self.client.force_authenticate(self.usuario)

    def pedir(self, **params):
        with reloj_fijo():
            respuesta = self.client.get(URL, params)
        self.assertEqual(respuesta.status_code, 200, respuesta.data)
        return respuesta.data

    # --- Conteos -----------------------------------------------------------

    def test_conteos_por_estado(self):
        datos = self.pedir()
        self.assertEqual(datos["documentos"], {
            "borrador": 2,  # el de 2019 y el de las 08:15
            "firmado": 1,
            "enviado": 1,
            "rechazado": 1,
            # Los aceptados son 5; uno ya tiene respuesta de validado.
            "aceptado_sin_respuesta_validado": 4,
        })
        self.assertEqual(datos["nominas"], {
            "borrador": 2, "firmado": 1, "enviado": 0, "rechazado": 1,
        })
        # El de facturación del emisor propio; el de nómina ya está aceptado.
        self.assertEqual(datos["software_sin_set"], 1)

    def test_los_resumen_monitor_cuentan_lo_mismo(self):
        datos = self.pedir()
        documentos = self.client.get("/api/documentos/documento/resumen-monitor/")
        nominas = self.client.get("/api/nomina/nomina/resumen-monitor/")
        self.assertEqual(documentos.data, datos["documentos"])
        self.assertEqual(nominas.data, datos["nominas"])

    # --- Gráfica por hora --------------------------------------------------

    def test_veinticuatro_franjas_ascendentes_y_cruzan_la_medianoche(self):
        franjas = self.pedir()["emitidos_por_hora"]
        esperadas = [
            (datetime(2026, 12, 17, 10) + timedelta(hours=n)).strftime("%Y-%m-%dT%H:00")
            for n in range(24)
        ]
        self.assertEqual([f["hora"] for f in franjas], esperadas)
        self.assertEqual(franjas[0]["hora"], "2026-12-17T10:00")
        self.assertEqual(franjas[-1]["hora"], "2026-12-18T09:00")

        totales = {f["hora"]: f["total"] for f in franjas}
        self.assertEqual(totales["2026-12-17T10:00"], 1)  # el borde entra
        self.assertEqual(totales["2026-12-17T23:00"], 1)
        self.assertEqual(totales["2026-12-18T00:00"], 1)
        self.assertEqual(totales["2026-12-18T09:00"], 2)
        # Ni el de las 09:59 de ayer, ni el de antier, ni el de hora futura.
        self.assertEqual(sum(totales.values()), 5)

    def test_los_borradores_no_cuentan_en_la_grafica(self):
        totales = {f["hora"]: f["total"] for f in self.pedir()["emitidos_por_hora"]}
        self.assertEqual(totales["2026-12-18T08:00"], 0)

    def test_las_horas_sin_documentos_van_en_cero(self):
        franjas = self.pedir()["emitidos_por_hora"]
        vacias = [f for f in franjas if f["total"] == 0]
        self.assertEqual(len(vacias), 20)
        self.assertTrue(all(f["total"] == 0 for f in vacias))
        self.assertTrue(all(set(f) == {"hora", "total"} for f in franjas))

    def test_a_las_23_la_ventana_es_solo_de_hoy(self):
        a_las_23 = timezone.make_aware(datetime(2026, 12, 18, 23, 5))
        with patch("django.utils.timezone.now", return_value=a_las_23):
            franjas = self.client.get(URL).data["emitidos_por_hora"]
        self.assertEqual(franjas[0]["hora"], "2026-12-18T00:00")
        self.assertEqual(franjas[-1]["hora"], "2026-12-18T23:00")
        totales = {f["hora"]: f["total"] for f in franjas}
        # Ahora el de las 15:00 sí está dentro; los de ayer, no.
        self.assertEqual(totales["2026-12-18T15:00"], 1)
        self.assertEqual(sum(totales.values()), 4)

    # --- Últimos documentos ------------------------------------------------

    def test_ultimos_solo_de_produccion_y_maximo_diez(self):
        produccion = [
            self.documento(date(2026, 11, dia), time(12, 0), Estado.ACEPTADO, ambiente=1)
            for dia in range(1, 13)
        ]
        ultimos = self.pedir()["ultimos_documentos"]
        self.assertEqual(len(ultimos), 10)
        self.assertTrue(all(d["ambiente"] == 1 for d in ultimos))
        # Del más reciente al más antiguo; los dos más viejos se quedan fuera.
        esperados = [str(d.id) for d in reversed(produccion)][:10]
        self.assertEqual([str(d["id"]) for d in ultimos], esperados)

    def test_ultimos_traen_los_campos_que_usa_el_cliente(self):
        self.documento(HOY, time(9, 0), Estado.ACEPTADO, ambiente=1)
        primero = self.pedir()["ultimos_documentos"][0]
        for campo in (
            "id", "numero", "documento_tipo_nombre", "emisor", "emisor_razon_social",
            "fecha_emision", "hora_emision", "total_a_pagar", "estado_nombre",
        ):
            self.assertIn(campo, primero)
        self.assertEqual(primero["adquiriente"]["razon_social"], "Cliente Demo")

    # --- Alcance -----------------------------------------------------------

    def test_un_emisor_no_ve_los_datos_de_otro(self):
        self.client.force_authenticate(self.ajeno)
        datos = self.pedir()
        self.assertEqual(datos["documentos"], {
            "borrador": 0, "firmado": 0, "enviado": 0, "rechazado": 0,
            "aceptado_sin_respuesta_validado": 1,
        })
        self.assertEqual(datos["nominas"], {
            "borrador": 0, "firmado": 0, "enviado": 0, "rechazado": 0,
        })
        self.assertEqual(datos["software_sin_set"], 1)
        totales = {f["hora"]: f["total"] for f in datos["emitidos_por_hora"]}
        self.assertEqual(sum(totales.values()), 1)
        self.assertEqual(totales["2026-12-18T09:00"], 1)
        self.assertEqual(
            [str(d["id"]) for d in datos["ultimos_documentos"]], [str(self.doc_ajeno.id)],
        )

    def test_el_documento_ajeno_no_aparece_en_los_propios(self):
        datos = self.pedir()
        ids = {str(d["id"]) for d in datos["ultimos_documentos"]}
        self.assertNotIn(str(self.doc_ajeno.id), ids)
        self.assertEqual(
            {f["hora"]: f["total"] for f in datos["emitidos_por_hora"]}["2026-12-18T09:00"], 2,
        )

    def test_el_filtro_emisor_no_amplia_el_alcance(self):
        datos = self.pedir(emisor=self.emisor_ajeno.id)
        self.assertEqual(sum(datos["documentos"].values()), 0)
        self.assertEqual(datos["software_sin_set"], 0)
        self.assertEqual(sum(f["total"] for f in datos["emitidos_por_hora"]), 0)
        self.assertEqual(datos["ultimos_documentos"], [])

    def test_el_filtro_emisor_acota_dentro_del_alcance(self):
        staff = crear_usuario("staff", is_staff=True)
        self.client.force_authenticate(staff)
        todo = self.pedir()
        self.assertEqual(todo["software_sin_set"], 2)
        solo_ajeno = self.pedir(emisor=self.emisor_ajeno.id)
        self.assertEqual(solo_ajeno["software_sin_set"], 1)
        self.assertEqual(solo_ajeno["documentos"]["aceptado_sin_respuesta_validado"], 1)

    def test_emisor_que_no_es_numero_responde_400(self):
        with reloj_fijo():
            respuesta = self.client.get(URL, {"emisor": "abc"})
        self.assertEqual(respuesta.status_code, 400)

    def test_sin_credenciales_responde_401(self):
        self.assertEqual(APIClient().get(URL).status_code, 401)

    # --- Consultas -----------------------------------------------------------

    def test_la_cantidad_de_consultas_no_crece_con_los_documentos(self):
        """Seis consultas: los dos conteos, el de software, la gráfica, los
        últimos documentos y la precarga de las responsabilidades de sus
        adquirientes. Se comprueba con 1 y con 15 documentos de producción."""
        self.documento(HOY, time(9, 0), Estado.ACEPTADO, ambiente=1)
        with reloj_fijo(), self.assertNumQueries(6):
            self.client.get(URL)

        for minuto in range(14):
            self.documento(HOY, time(8, minuto), Estado.ENVIADO, ambiente=1)
        with reloj_fijo(), self.assertNumQueries(6):
            datos = self.client.get(URL).data
        self.assertEqual(len(datos["ultimos_documentos"]), 10)
