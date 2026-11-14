"""API que o Finanças chama (D34): despesas do salão achadas no banco. Ver inbound.py (contrato).
Auth: `Authorization: Bearer $FINANCAS_INBOUND_TOKEN` (vazio = endpoint desligado, 503)."""
import hmac
import json
import os

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt

from . import inbound


def _erro(msg, status):
    return JsonResponse({'error': msg}, status=status, json_dumps_params={'ensure_ascii': False})


@csrf_exempt
def despesa(request, ref):
    token = os.environ.get('FINANCAS_INBOUND_TOKEN', '').strip()
    if not token:
        return _erro('integração desligada', 503)
    auth = request.headers.get('Authorization', '')
    enviado = auth[7:].strip() if auth[:7].lower() == 'bearer ' else ''
    if not enviado or not hmac.compare_digest(enviado, token):
        return _erro('token inválido ou ausente', 401)
    if request.method not in ('PUT', 'DELETE'):
        return _erro('método não permitido', 405)
    ref = ref.strip()[:40]
    try:
        dados = json.loads(request.body or b'null') or {}
    except ValueError:
        return _erro('JSON inválido', 400)

    if request.method == 'DELETE':
        resultado = inbound.apagar(ref, dados if isinstance(dados, dict) else {})
        if resultado is None:
            return _erro('não encontrada', 404)
        if resultado == 'stale':
            return _erro('o Control tem alteração mais nova', 409)
        return JsonResponse({'ref': ref, 'status': 'deleted'})

    try:
        obj, resultado = inbound.upsert(ref, dados)
    except inbound.Invalido as e:
        return _erro(str(e), 400)
    if resultado == 'stale':
        return _erro('o Control tem alteração mais nova', 409)
    return JsonResponse({
        'ref': ref, 'id': obj.pk, 'status': resultado, 'categoria': obj.categoria.nome,
        'subcategoria': obj.subcategoria.nome if obj.subcategoria_id else None,
    }, status=201 if resultado == 'created' else 200, json_dumps_params={'ensure_ascii': False})
