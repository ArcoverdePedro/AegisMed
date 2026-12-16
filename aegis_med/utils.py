import base64
import re
import uuid
from io import BytesIO

from django.core.exceptions import ValidationError
from django.http import Http404, HttpResponse
from PIL import Image


def clear_strings(value):
    if not value:
        return ""
    return re.sub(r"[^0-9]", "", value)


def strip_required(instance, *fields):
    """clean() de cadastro de apoio: tira espacos das bordas e exige valor em cada campo."""
    for field in fields:
        value = getattr(instance, field).strip()
        if not value:
            raise ValidationError({field: "Este campo é obrigatório."})
        setattr(instance, field, value)


def failed_response():
    """503 sem detalhe interno quando a gravacao falha no banco; o usuario consulta o historico."""
    return HttpResponse(
        "Não foi possível concluir a operação. Consulte o histórico e tente novamente.",
        status=503,
        content_type="text/plain; charset=utf-8",
    )


def uuid_or_404(value):
    """Id vindo da query string: valor malformado vira 404, nao erro 500."""
    try:
        return uuid.UUID(str(value))
    except ValueError as exc:
        raise Http404 from exc


def imagem_para_base64(arquivo_imagem):
    img = Image.open(arquivo_imagem).convert("RGB")
    img.thumbnail((512, 512))
    buffer = BytesIO()
    img.save(buffer, format="AVIF", quality=75)
    base64_str = base64.b64encode(buffer.getvalue()).decode()
    return f"data:image/avif;base64,{base64_str}"
