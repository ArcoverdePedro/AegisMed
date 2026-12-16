from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.contrib.auth import get_user_model
from django.db import transaction


def fresh_active_user(user):
    """Usuario do socket relido do banco: desativacao, papel e permissoes valem na hora.

    O user do scope e carregado no connect e guarda o cache de has_perm.
    """
    return get_user_model().objects.filter(pk=user.pk, is_active=True).first()


def send_after_commit(group, payload):
    """Publica somente após commit; rollback descarta o evento.

    robust=True: Redis fora do ar só perde o aviso; o dado já gravado não vira erro 500.
    """

    def send():
        layer = get_channel_layer()
        if layer is not None:
            async_to_sync(layer.group_send)(group, payload)

    transaction.on_commit(send, robust=True)
