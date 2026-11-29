from drf_spectacular.utils import extend_schema
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from connections import selectors
from connections.api.serializers import ConnectionHealthSerializer


class ConnectionsView(APIView):
    @extend_schema(responses=ConnectionHealthSerializer(many=True), operation_id="connections")
    def get(self, request: Request) -> Response:
        return Response(ConnectionHealthSerializer(selectors.connection_health(), many=True).data)
