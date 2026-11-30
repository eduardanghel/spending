from drf_spectacular.utils import extend_schema
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from connections import selectors
from connections.api.serializers import ConnectionHealthSerializer


class ConnectionsView(APIView):
    @extend_schema(
        responses=ConnectionHealthSerializer(many=True),
        operation_id="connections",
        summary="Connection health",
        description=(
            "One entry per bank or provider link: its status, when it last synced, when its "
            "consent expires, and the code of its last error, if any."
        ),
    )
    def get(self, request: Request) -> Response:
        return Response(ConnectionHealthSerializer(selectors.connection_health(), many=True).data)
