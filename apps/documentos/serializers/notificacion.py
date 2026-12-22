"""Serializer de la notificación al adquiriente: correo, enlace, PDF y adjuntos opcionales."""
from rest_framework import serializers

from apps.documentos.servicios import TAMANO_MAXIMO_ADJUNTOS
from apps.emisores.models.webhook import validar_url_web
from apps.utilidades.correos import normalizar_correos, validar_correos


def mensaje_adjuntos_muy_pesados(tamano):
    """Mensaje para un envío que se pasa del tope."""
    mb = TAMANO_MAXIMO_ADJUNTOS / (1024 * 1024)
    return (
        f"Los adjuntos suman {tamano / (1024 * 1024):.1f} MB y el máximo es "
        f"{mb:.0f} MB. Envíe menos archivos o más livianos."
    )


class NotificacionSerializer(serializers.Serializer):
    """Lo que el emisor sube para notificar. Todo opcional: sin nada, va el XML
    al correo que ya tiene el adquiriente.

    El XML firmado no se recibe aquí —lo pone el sistema desde el storage—, así
    que el tope de 10 MB aplica solo a lo que llega en la petición.
    """

    # El nuevo correo del adquiriente. Si viene, reemplaza al que tenía y a él
    # se envía; vacío o ausente, se usa el guardado. Admite varios separados
    # por `;`, igual que el del adquiriente.
    correo = serializers.CharField(
        required=False, allow_blank=True, max_length=500,
        validators=[validar_correos],
    )
    # A dónde lleva el botón «Ver documento» del correo; sin él, no hay botón.
    # No se guarda. `CharField` con este validador y no `URLField`, que admite
    # ftp. El tope es amplio porque las URLs firmadas son largas.
    enlace_documento = serializers.CharField(
        required=False, allow_blank=True, max_length=2000,
        validators=[validar_url_web],
        help_text="URL http(s) que el correo muestra como botón «Ver documento».",
    )
    pdf = serializers.FileField(required=False)
    adjuntos = serializers.ListField(
        child=serializers.FileField(), required=False, allow_empty=True,
    )

    def validate_correo(self, valor):
        return normalizar_correos(valor)

    def validate(self, attrs):
        archivos = [a for a in (attrs.get("pdf"),) if a is not None]
        archivos += list(attrs.get("adjuntos") or [])
        tamano = sum(archivo.size for archivo in archivos)
        if tamano > TAMANO_MAXIMO_ADJUNTOS:
            raise serializers.ValidationError(
                {"adjuntos": mensaje_adjuntos_muy_pesados(tamano)}
            )
        return attrs
