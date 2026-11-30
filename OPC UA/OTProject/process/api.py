"""
api.py

JSON-endpoints die het dashboard (dashboard.js) aanroept.

Let op voor je OT-security leertraject: de write-endpoints (valve/pump)
zijn hier bewust eenvoudig gehouden, zonder authenticatie en met
csrf_exempt - net als veel echte (verouderde) OT-webinterfaces. Dat is
een prima uitgangspunt om later zelf aan te vallen en te leren verdedigen
(bv. door hier alsnog authenticatie/CSRF-bescherming aan toe te voegen).

Statuscodes:
    503 - PLC niet bereikbaar
    409 - commando geweigerd door interlock (noodstop actief)
"""

import json
import logging
import math

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from . import services

logger = logging.getLogger("process")


def _plc_offline():
    return JsonResponse(
        {"fout": "PLC niet bereikbaar", "plc": services.plc_endpoint()}, status=503
    )


def _interlocked():
    return JsonResponse({"fout": "commando geweigerd: noodstop actief"}, status=409)


@require_http_methods(["GET"])
def status(request):
    resultaat = services.get_status()
    if resultaat is None:
        return _plc_offline()
    return JsonResponse(resultaat)


@csrf_exempt
@require_http_methods(["POST"])
def valve(request):
    try:
        data = json.loads(request.body or "{}")
        hoek = float(data["hoek"])
        if not math.isfinite(hoek):
            raise ValueError("hoek moet een eindig getal zijn")
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        return JsonResponse({"fout": "verwacht JSON body: {\"hoek\": 0-180}"}, status=400)

    try:
        return JsonResponse(services.set_valve(hoek))
    except services.Interlocked:
        return _interlocked()
    except services.PlcUnavailable:
        return _plc_offline()


@csrf_exempt
@require_http_methods(["POST"])
def pump(request):
    try:
        data = json.loads(request.body or "{}")
        aan = data["aan"]
        if not isinstance(aan, bool):
            raise TypeError("aan moet true of false zijn")
    except (json.JSONDecodeError, KeyError, TypeError):
        return JsonResponse({"fout": "verwacht JSON body: {\"aan\": true/false}"}, status=400)

    try:
        return JsonResponse(services.set_pump(aan))
    except services.Interlocked:
        return _interlocked()
    except services.PlcUnavailable:
        return _plc_offline()


@require_http_methods(["GET"])
def history(request):
    return JsonResponse({"geschiedenis": services.get_history()})
