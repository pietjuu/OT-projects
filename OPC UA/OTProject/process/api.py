"""
api.py

JSON-endpoints die het dashboard (dashboard.js) aanroept.

Let op voor je OT-security leertraject: de write-endpoints (valve/pump)
zijn hier bewust eenvoudig gehouden, zonder authenticatie en met
csrf_exempt - net als veel echte (verouderde) OT-webinterfaces. Dat is
een prima uitgangspunt om later zelf aan te vallen en te leren verdedigen
(bv. door hier alsnog authenticatie/CSRF-bescherming aan toe te voegen).
"""

import json
import logging

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from . import services

logger = logging.getLogger("process")


@require_http_methods(["GET"])
def status(request):
    return JsonResponse(services.get_status())


@csrf_exempt
@require_http_methods(["POST"])
def valve(request):
    try:
        data = json.loads(request.body or "{}")
        hoek = float(data["hoek"])
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        return JsonResponse({"fout": "verwacht JSON body: {\"hoek\": 0-180}"}, status=400)

    resultaat = services.set_valve(hoek)
    return JsonResponse(resultaat)


@csrf_exempt
@require_http_methods(["POST"])
def pump(request):
    try:
        data = json.loads(request.body or "{}")
        aan = bool(data["aan"])
    except (json.JSONDecodeError, KeyError, TypeError):
        return JsonResponse({"fout": "verwacht JSON body: {\"aan\": true/false}"}, status=400)

    resultaat = services.set_pump(aan)
    return JsonResponse(resultaat)


@require_http_methods(["GET"])
def history(request):
    return JsonResponse({"geschiedenis": services.get_history()})