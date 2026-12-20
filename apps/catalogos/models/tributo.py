"""Catálogo: tributo / impuesto."""
from decimal import Decimal

from .base import ElementoCatalogo


class Tributo(ElementoCatalogo):
    """Tributo / impuesto (cac:TaxScheme). Lista TipoImpuesto.

    Códigos relevantes para el CUFE: 01 IVA, 03 ICA, 04 INC.
    """

    # Retenciones: van en cac:WithholdingTaxTotal y no en cac:TaxTotal, y no
    # suman al total a pagar. La lista TipoImpuesto de la DIAN no las distingue
    # —trae todos los tributos en la misma tabla, sin columna que diga cuál
    # retiene—, así que la clasificación va aquí, por código, y no en un campo
    # que `cargar_catalogos` no sabría rellenar.
    CODIGOS_RETENCION = frozenset({"05", "06", "07", "08"})

    # Tarifas que la DIAN admite por tributo: las listas TarifaImpuestoIVA y
    # TarifaImpuestoINC (tabla 16.3.8 del anexo del documento soporte, la misma
    # en factura). Van aquí, como CODIGOS_RETENCION, porque no hay modelo para
    # esas listas; una prueba de catálogos comprueba que coincidan con los .gc.
    # Solo IVA e INC: son los únicos con lista cerrada. Los demás tributos
    # —retenciones incluidas— no se comprueban.
    TARIFAS = {
        "01": frozenset({Decimal("0"), Decimal("5"), Decimal("16"), Decimal("19")}),
        "04": frozenset({Decimal("2"), Decimal("4"), Decimal("8"), Decimal("16")}),
    }

    class Meta(ElementoCatalogo.Meta):
        db_table = "cat_tributo"
        verbose_name = "tributo"
        verbose_name_plural = "tributos"

    @property
    def es_retencion(self) -> bool:
        """ReteIVA (05), ReteFuente (06), ReteICA (07) o ReteCREE (08)."""
        return self.codigo in self.CODIGOS_RETENCION

    def admite_tarifa(self, tarifa) -> bool:
        """Si la tarifa está en la lista de la DIAN; sin lista, siempre."""
        tarifas = self.TARIFAS.get(self.codigo)
        return tarifas is None or Decimal(tarifa) in tarifas
