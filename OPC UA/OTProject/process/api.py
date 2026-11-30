"""
api.py

JSON-endpoints die het dashboard (dashboard.js) aanroept.

Let op voor je OT-security leertraject: de write-endpoints zijn hier bewust
eenvoudig gehouden, zonder authenticatie en met csrf_exempt - net als veel
echte (verouderde) OT-webinterfaces. Dat is een prima uitgangspunt om later
zelf aan te vallen en te leren verdedigen.

Endpoints:
    GET  api/status/                         alle procesvariabelen
    GET  api/history/                        laatste ~10 min (1 sample/s)
    GET  api/events/                         laatste OPC UA-events van de PLC
    POST api/valve/     {"klep": "toevoer"|"afvoer", "hoek": 0-180}
    POST api/pump/      {"aan": true|false}
    POST api/mixer/     {"aan": true|false}
    POST api/settings/  {"vul_niveau": 75, "meng_tijd": 10, ...}
    POST api/batch/start/   {"aantal": 0}    (0 = onbeperkt)
    POST api/batch/stop/
    POST api/estop/reset/

Statuscodes:
    400 - ongeldige aanvraag
    409 - commando geweigerd (noodstop, automatisch bedrijf, of door de PLC)
    503 - PLC niet bereikbaar
"""

import json
import logging
import math

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from . import services

logger = logging.getLogger("process")


class BadRequest(Exception):
    pass


def _body(request) -> dict:
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError as exc:
        raise BadRequest("ongeldige JSON") from exc
    if not isinstance(data, dict):
        raise BadRequest("verwacht een JSON-object")
    return data


def _number(data, key, low, high):
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise BadRequest(f"'{key}' moet een getal zijn")
    if not low <= value <= high:
        raise BadRequest(f"'{key}' moet tussen {low} en {high} liggen")
    return value


def _bool(data, key):
    value = data.get(key)
    if not isinstance(value, bool):
        raise BadRequest(f"'{key}' moet true of false zijn")
    return value


def _command(func):
    """Gemeenschappelijke foutafhandeling voor alle POST-endpoints."""

    @csrf_exempt
    @require_http_methods(["POST"])
    def view(request):
        try:
            result = func(_body(request))
        except BadRequest as exc:
            return JsonResponse({"fout": str(exc)}, status=400)
        except services.Interlocked as exc:
            return JsonResponse({"fout": f"geweigerd: {exc}"}, status=409)
        except services.PlcUnavailable:
            return JsonResponse({"fout": "PLC niet bereikbaar", "plc": services.plc_endpoint()}, status=503)
        if isinstance(result, dict):
            return JsonResponse(result)
        return JsonResponse({"resultaat": result})

    view.__name__ = func.__name__
    return view


@require_http_methods(["GET"])
def status(request):
    resultaat = services.get_status()
    if resultaat is None:
        return JsonResponse({"fout": "PLC niet bereikbaar", "plc": services.plc_endpoint()}, status=503)
    return JsonResponse(resultaat)


@require_http_methods(["GET"])
def history(request):
    return JsonResponse({"geschiedenis": services.get_history()})


@require_http_methods(["GET"])
def events(request):
    return JsonResponse({"events": services.get_events()})


@_command
def valve(data):
    klep = data.get("klep", "toevoer")
    if klep not in services.VALVES:
        raise BadRequest("'klep' moet 'toevoer' of 'afvoer' zijn")
    return services.set_valve(klep, _number(data, "hoek", 0, 180))


@_command
def pump(data):
    return services.set_pump(_bool(data, "aan"))


@_command
def mixer(data):
    return services.set_mixer(_bool(data, "aan"))


@_command
def settings(data):
    waarden = {}
    for key in services.SETTINGS:
        if key in data:
            high = 600 if key == "meng_tijd" else 100
            waarden[key] = _number(data, key, 0, high)
    if not waarden:
        raise BadRequest("geen instellingen opgegeven: " + ", ".join(services.SETTINGS))
    return services.set_settings(waarden)


@_command
def batch_start(data):
    aantal = _number(data, "aantal", 0, 1000) if "aantal" in data else 0
    if aantal != int(aantal):
        raise BadRequest("'aantal' moet een geheel getal zijn")
    return services.start_batch(int(aantal))


@_command
def batch_stop(data):
    return services.stop_batch()


@_command
def estop_reset(data):
    return services.reset_estop()
