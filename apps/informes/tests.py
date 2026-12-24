"""`GET /api/informes/consumo/`: totales de un periodo, por emisor."""
from datetime import date, time
from itertools import count

from rest_framework.test import APIClient, APITestCase

from apps.catalogos.models import EventoRadian
from apps.documentos.models import Documento, DocumentoEstado, DocumentoTipo
from apps.documentos.tests_utils import crear_documento_factura, crear_usuario
from apps.emisores.models import Cuenta, Emisor
from apps.nomina.models import Nomina
from apps.nomina.tests_utils import crear_emisor_de_nomina, crear_nomina
from apps.recepcion.models import Correo, EstadoEvento, Evento
from apps.recepcion.tests_utils import crear_documento_recibido

URL = "/api/informes/consumo/"
DESDE, HASTA = date(2026, 12, 1), date(2026, 12, 31)
ANTES, DESPUES = date(2026, 11, 30), date(2027, 1, 1)
PERIODO = {"fecha_desde": "2026-12-01", "fecha_hasta": "2026-12-31"}
Estado = DocumentoEstado.Nombre


class ConsumoTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        base = crear_documento_factura()
        cls.c = base["catalogos"]
        cls.usuario = cls.c["usuario"]
        cls.emisor = base["emisor"]
        cls.numeros = count(1)
        cls.nomina_base = crear_emisor_de_nomina(cls.c, nit="901192049")
        cls.emisor_nomina = cls.nomina_base["emisor"]
        cls.ajeno = crear_usuario("ajeno")
        cls.emisor_ajeno = crear_emisor_de_nomina(
            {**cls.c, "usuario": cls.ajeno}, nit="900123456",
        )["emisor"]
        correo = Correo.objects.create(
            alias="901192048", emisor=cls.emisor, sha256="a" * 64, raw_key="k.eml",
        )
        # El recibido no cuenta por sí mismo, aunque sea del periodo.
        cls.recibido = crear_documento_recibido(
            correo, cls.emisor, "1", fecha="2026-12-10", xml=None,
        )
        cls.acuse = EventoRadian.objects.create(
            id=30, codigo="030", nombre="Acuse de recibo",
        )

        # Cuentan: los dos bordes del periodo, y uno del emisor ajeno.
        cls.documento(DESDE)
        cls.documento(HASTA)
        cls.documento(HASTA, emisor=cls.emisor_ajeno)
        cls.nomina(DESDE)
        for fecha in (DESDE, date(2026, 12, 15), HASTA):
            cls.evento(fecha)
        # No cuentan: fuera del periodo, en pruebas o sin aceptar.
        for crear in (cls.documento, cls.nomina, cls.evento):
            crear(ANTES)
            crear(DESPUES)
            crear(DESDE, ambiente=2)
        for estado in (Estado.BORRADOR, Estado.FIRMADO, Estado.ENVIADO, Estado.RECHAZADO):
            cls.documento(DESDE, estado=estado)
            cls.nomina(DESDE, estado=estado)
        for estado in (EstadoEvento.PENDIENTE, EstadoEvento.RECHAZADO, EstadoEvento.ERROR):
            cls.evento(DESDE, estado=estado)

    # El ambiente 1 se pone por `update`: guardarlo fuera de ENV=prod está
    # bloqueado.
    @classmethod
    def documento(cls, fecha, *, estado=Estado.ACEPTADO, ambiente=1, emisor=None):
        documento = Documento.objects.create(
            documento_tipo=DocumentoTipo.objects.get(
                codigo=DocumentoTipo.Codigo.FACTURA_VENTA,
            ),
            emisor=emisor or cls.emisor, prefijo="INF", consecutivo=next(cls.numeros),
            ambiente=2, fecha_emision=fecha, hora_emision=time(9), moneda=cls.c["cop"],
        )
        Documento.objects.filter(pk=documento.pk).update(
            ambiente=ambiente, estado=DocumentoEstado.objects.get(nombre=estado),
        )

    @classmethod
    def nomina(cls, fecha, *, estado=Estado.ACEPTADO, ambiente=1):
        nomina, _ = crear_nomina(cls.nomina_base)
        Nomina.objects.filter(pk=nomina.pk).update(
            fecha_generacion=fecha, ambiente=ambiente,
            estado=DocumentoEstado.objects.get(nombre=estado),
        )

    @classmethod
    def evento(cls, fecha, *, estado=EstadoEvento.REGISTRADO, ambiente=1):
        numero = next(cls.numeros)
        Evento.objects.create(
            numero=f"REDEDOCACR{numero}", consecutivo=numero, estado=estado,
            ambiente=ambiente, fecha=fecha, evento_radian=cls.acuse,
            documento=cls.recibido, emisor=cls.emisor,
        )

    def setUp(self):
        self.client.force_authenticate(self.usuario)

    def pedir(self, **params):
        respuesta = self.client.get(URL, {**PERIODO, **params})
        self.assertEqual(respuesta.status_code, 200, respuesta.data)
        return respuesta.data

    def totales(self, **params):
        """``{emisor: (documentos, nominas, eventos)}`` de la respuesta."""
        return {
            f["emisor"]: (f["documentos"], f["nominas"], f["eventos"])
            for f in self.pedir(**params)
        }

    def test_una_fila_por_emisor_propio(self):
        self.assertEqual(
            self.totales(), {self.emisor.id: (2, 0, 3), self.emisor_nomina.id: (0, 1, 0)},
        )

    def test_la_fila_identifica_al_emisor(self):
        self.assertEqual(self.pedir(emisor=self.emisor.id), [{
            "emisor": self.emisor.id,
            "razon_social": self.emisor.razon_social,
            "numero_identificacion": self.emisor.numero_identificacion,
            "documentos": 2, "nominas": 0, "eventos": 3,
        }])

    def test_el_staff_ve_todos_los_emisores(self):
        self.client.force_authenticate(crear_usuario("staff", is_staff=True))
        self.assertEqual(self.totales(), {
            self.emisor.id: (2, 0, 3),
            self.emisor_nomina.id: (0, 1, 0),
            self.emisor_ajeno.id: (1, 0, 0),
        })

    def test_un_emisor_ajeno_no_sale(self):
        self.assertEqual(self.pedir(emisor=self.emisor_ajeno.id), [])

    def test_filtra_por_la_cuenta_del_emisor(self):
        cuenta = Cuenta.objects.create(nombre="torio")
        # El ajeno es de la misma cuenta, pero sigue fuera del alcance.
        Emisor.objects.filter(
            pk__in=[self.emisor.id, self.emisor_ajeno.id],
        ).update(cuenta=cuenta)
        self.assertEqual(self.totales(cuenta=cuenta.id), {self.emisor.id: (2, 0, 3)})
        self.assertEqual(
            self.pedir(cuenta=cuenta.id, emisor=self.emisor_nomina.id), [],
        )
        otra = Cuenta.objects.create(nombre="otra")
        self.assertEqual(self.pedir(cuenta=otra.id), [])

    def test_un_emisor_compartido_no_se_cuenta_doble(self):
        self.emisor.usuarios.add(self.usuario, self.ajeno)
        self.assertEqual(self.totales()[self.emisor.id], (2, 0, 3))

    def test_un_solo_dia(self):
        self.assertEqual(
            self.totales(fecha_hasta="2026-12-01"),
            {self.emisor.id: (1, 0, 1), self.emisor_nomina.id: (0, 1, 0)},
        )

    def test_los_emisores_sin_consumo_salen_en_cero(self):
        self.assertEqual(
            self.totales(fecha_desde="2020-01-01", fecha_hasta="2020-01-31"),
            {self.emisor.id: (0, 0, 0), self.emisor_nomina.id: (0, 0, 0)},
        )

    def test_parametros_invalidos_responden_400(self):
        for params in (
            {},
            {"fecha_desde": "2026-12-01"},
            {"fecha_hasta": "2026-12-31"},
            {**PERIODO, "fecha_desde": "01/12/2026"},
            {**PERIODO, "fecha_desde": "2027-01-01"},
            {**PERIODO, "emisor": "abc"},
            {**PERIODO, "cuenta": "abc"},
        ):
            with self.subTest(params=params):
                self.assertEqual(self.client.get(URL, params).status_code, 400)

    def test_sin_credenciales_responde_401(self):
        self.assertEqual(APIClient().get(URL, PERIODO).status_code, 401)

    def test_son_cuatro_consultas(self):
        with self.assertNumQueries(4):
            self.pedir()
