import os
import json
import httpx
import gspread
from datetime import date, timedelta
from collections import defaultdict
from fastapi import FastAPI, Request, Response
from google import genai
from google.genai import types
from google.oauth2.service_account import Credentials
from dotenv import load_dotenv

load_dotenv()

app = FastAPI()

VERIFY_TOKEN = os.getenv("VERIFY_TOKEN")
WHATSAPP_TOKEN = os.getenv("WHATSAPP_TOKEN")
PHONE_NUMBER_ID = os.getenv("PHONE_NUMBER_ID")
SHEET_ID = os.getenv("GOOGLE_SHEET_ID")
DEFAULT_VES_RATE = float(os.getenv("DEFAULT_VES_RATE", "52.50"))
MODEL_NAME = "gemini-3.5-flash-lite"
BCV_API_URL = "https://ve.dolarapi.com/v1/dolares/oficial"

# Caché diario en memoria para no consultar la API en cada mensaje
_bcv_cache = {"fecha": None, "tasa": DEFAULT_VES_RATE}

# Cliente Gemini
ai = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))

# Conexión a Google Sheets (lee desde variable JSON o archivo local)
SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
creds_env = os.getenv("GOOGLE_CREDS_JSON", "").strip()
if creds_env.startswith("{"):
    creds = Credentials.from_service_account_info(json.loads(creds_env), scopes=SCOPES)
else:
    creds = Credentials.from_service_account_file(creds_env or "credentials.json", scopes=SCOPES)

gc = gspread.authorize(creds)
sheet = gc.open_by_key(SHEET_ID)
ws_tx = sheet.worksheet("Transacciones")
ws_users = sheet.worksheet("Usuarios")

try:
    ws_tasas = sheet.worksheet("Tasas")
except gspread.WorksheetNotFound:
    ws_tasas = None

EXTRACT_PROMPT = """
Eres un extractor de datos financieros. Analiza el texto o imagen de un comprobante de pago o factura y devuelve ÚNICAMENTE un JSON válido (sin markdown):
{
  "tipo": "ingreso" | "egreso",
  "monto": numero,
  "moneda": "USD" | "VES" | "EUR" | "USDT" | "OTRA",
  "fecha": "YYYY-MM-DD",
  "concepto": "string breve",
  "categoria": "Vivienda" | "Alimentación" | "Transporte" | "Servicios" | "Salud" | "Ocio" | "Negocio" | "Ahorro/Inversión" | "Salario" | "Otros",
  "metodo_pago": "string",
  "confianza": 0.0
}
"""

HARVARD_PROMPT = """
Actúa como un asesor financiero personal y profesor de finanzas de Harvard Business School.
Usa EXACTAMENTE los totales ya calculados abajo (no vuelvas a sumar ni cambies las cifras) para redactar un reporte ejecutivo para WhatsApp (conciso, directo y legible en el móvil) del período {periodo}:

1. Balance Neto: Presenta exactamente Total Ingresos, Total Egresos, Flujo Neto y Tasa de Ahorro (%).
2. Diagnóstico de Asignación: Analiza las principales categorías de gasto frente a la regla 50/30/20.
3. Fugas de Capital: Identifica gastos hormiga o categorías que se puedan optimizar.
4. Recomendación Accionable: Una sola decisión estratégica concreta para el próximo período.

Tono: analítico, objetivo, elegante y motivador. Usa viñetas cortas.
"""


async def get_bcv_rate(force_refresh: bool = False) -> float:
    hoy_str = str(date.today())
    if not force_refresh and _bcv_cache["fecha"] == hoy_str and _bcv_cache["tasa"] > 0:
        return _bcv_cache["tasa"]

    tasa = _bcv_cache["tasa"] or DEFAULT_VES_RATE
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            res = await client.get(BCV_API_URL)
            res.raise_for_status()
            data = res.json()
            valor = data.get("promedio")
            if valor and float(valor) > 0:
                tasa = round(float(valor), 4)
                _bcv_cache["fecha"] = hoy_str
                _bcv_cache["tasa"] = tasa
                # Registrar en la pestaña Tasas si existe y no está registrada hoy
                if ws_tasas is not None:
                    try:
                        fechas = ws_tasas.col_values(1)
                        if hoy_str not in fechas:
                            ws_tasas.append_row([hoy_str, tasa, ""])
                    except Exception:
                        pass
    except Exception:
        # Si la API falla temporalmente, mantiene la última tasa conocida o DEFAULT_VES_RATE
        pass

    return tasa


async def send_whatsapp(to: str, body: str):
    url = f"https://graph.facebook.com/v21.0/{PHONE_NUMBER_ID}/messages"
    headers = {"Authorization": f"Bearer {WHATSAPP_TOKEN}"}
    payload = {
        "messaging_product": "whatsapp",
        "to": to,
        "type": "text",
        "text": {"body": body},
    }
    async with httpx.AsyncClient() as client:
        await client.post(url, headers=headers, json=payload)


async def download_whatsapp_media(media_id: str) -> tuple[bytes, str]:
    headers = {"Authorization": f"Bearer {WHATSAPP_TOKEN}"}
    async with httpx.AsyncClient() as client:
        meta_res = await client.get(f"https://graph.facebook.com/v21.0/{media_id}", headers=headers)
        meta_json = meta_res.json()
        media_url = meta_json["url"]
        mime_type = meta_json.get("mime_type", "image/jpeg")
        file_res = await client.get(media_url, headers=headers)
        return file_res.content, mime_type


def update_user_frequency(phone: str, freq: str):
    records = ws_users.get_all_records()
    for idx, row in enumerate(records, start=2):
        if str(row["telefono"]) == phone:
            ws_users.update_cell(idx, 3, freq)
            return
    ws_users.append_row([phone, "", freq, "20:00", str(date.today())])


def delete_last_transaction(phone: str) -> str:
    rows = ws_tx.get_all_records()
    for idx in range(len(rows) - 1, -1, -1):
        row = rows[idx]
        if str(row.get("telefono", "")) == phone:
            sheet_row = idx + 2
            ws_tx.delete_rows(sheet_row)
            tipo = row.get("tipo", "")
            monto_usd = to_float(row.get("monto_usd"))
            concepto = row.get("concepto", "")
            categoria = row.get("categoria", "")
            signo = "+" if str(tipo).lower() == "ingreso" else "-"
            return f"Eliminé tu último registro: *{signo}${monto_usd:.2f} USD* ({concepto} · {categoria})."
    return "No tienes registros recientes para eliminar."


def reset_transactions(phone: str, scope: str) -> str:
    hoy = date.today()
    if scope in ["dia", "día", "hoy"]:
        desde = str(hoy)
        etiqueta = "de hoy"
    elif scope == "semana":
        desde = str(hoy - timedelta(days=7))
        etiqueta = "de los últimos 7 días"
    elif scope == "mes":
        desde = str(hoy - timedelta(days=30))
        etiqueta = "de los últimos 30 días"
    else:
        desde = None
        etiqueta = "de todo tu historial"

    rows = ws_tx.get_all_records()
    filas_a_borrar = []
    for idx, row in enumerate(rows):
        if str(row.get("telefono", "")) != phone:
            continue
        fecha_row = str(row.get("fecha", ""))
        if desde is None or fecha_row >= desde:
            filas_a_borrar.append(idx + 2)

    if not filas_a_borrar:
        return f"No encontré movimientos {etiqueta} para resetear."

    for sheet_row in sorted(filas_a_borrar, reverse=True):
        ws_tx.delete_rows(sheet_row)

    return f"Listo. Eliminé *{len(filas_a_borrar)}* registro(s) {etiqueta}. Tu balance quedó en *$0.00* para ese período."


def to_float(value) -> float:
    if value is None or value == "":
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).replace("$", "").replace("USD", "").strip()
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return 0.0


def build_report(phone: str, periodo: str) -> str:
    hoy = date.today()
    if periodo == "diario":
        desde = hoy
    elif periodo == "semanal":
        desde = hoy - timedelta(days=7)
    else:
        desde = hoy - timedelta(days=30)

    rows = ws_tx.get_all_records()
    filtradas = [
        r for r in rows
        if str(r.get("telefono", "")) == phone and str(r.get("fecha", "")) >= str(desde)
    ]
    if not filtradas:
        return f"No tienes movimientos registrados para tu balance {periodo} ({desde} a {hoy})."

    total_ingresos = 0.0
    total_egresos = 0.0
    gastos_por_categoria = defaultdict(float)

    for r in filtradas:
        tipo = str(r.get("tipo", "")).strip().lower()
        monto_usd = to_float(r.get("monto_usd"))
        if tipo == "ingreso":
            total_ingresos += monto_usd
        else:
            total_egresos += monto_usd
            gastos_por_categoria[str(r.get("categoria", "Otros"))] += monto_usd

    flujo_neto = total_ingresos - total_egresos
    tasa_ahorro = (flujo_neto / total_ingresos * 100) if total_ingresos > 0 else 0.0

    resumen_exacto = {
        "total_ingresos_usd": round(total_ingresos, 2),
        "total_egresos_usd": round(total_egresos, 2),
        "flujo_neto_usd": round(flujo_neto, 2),
        "tasa_ahorro_porcentaje": round(tasa_ahorro, 1),
        "gastos_por_categoria_usd": {k: round(v, 2) for k, v in sorted(gastos_por_categoria.items(), key=lambda x: x[1], reverse=True)},
        "cantidad_movimientos": len(filtradas),
    }

    prompt = HARVARD_PROMPT.format(periodo=f"{periodo} ({desde} a {hoy})")
    resp = ai.models.generate_content(
        model=MODEL_NAME,
        contents=[prompt, f"Totales verificados (USD):\n{json.dumps(resumen_exacto, ensure_ascii=False)}"],
    )
    return resp.text


@app.get("/webhook")
async def verify_webhook(request: Request):
    params = request.query_params
    if params.get("hub.verify_token") == VERIFY_TOKEN:
        return Response(content=params.get("hub.challenge"), media_type="text/plain")
    return Response(status_code=403)


@app.post("/webhook")
async def receive_webhook(request: Request):
    data = await request.json()
    try:
        msg = data["entry"][0]["changes"][0]["value"]["messages"][0]
        sender = msg["from"]
        msg_type = msg["type"]
    except (KeyError, IndexError):
        return {"status": "ignored"}

    # Comandos naturales (sin necesidad de "/")
    if msg_type == "text":
        raw_text = msg["text"]["body"].strip()
        cmd = raw_text.lower().lstrip("/").strip()

        if cmd in ["diario", "semanal", "mensual"]:
            update_user_frequency(sender, cmd)
            await send_whatsapp(sender, f"Perfecto. Tu reporte automático ahora será *{cmd}*.")
            return {"status": "ok"}

        if cmd in ["tasa", "bcv", "dolar", "dólar"]:
            tasa_actual = await get_bcv_rate(force_refresh=True)
            await send_whatsapp(sender, f"Tasa oficial BCV del día ({date.today()}): *{tasa_actual:.2f} Bs/USD*")
            return {"status": "ok"}

        if cmd in ["balance", "reporte", "resumen"]:
            reporte = build_report(sender, "semanal")
            await send_whatsapp(sender, reporte)
            return {"status": "ok"}

        if cmd in ["borrar", "eliminar", "deshacer", "anular"]:
            mensaje = delete_last_transaction(sender)
            await send_whatsapp(sender, mensaje)
            return {"status": "ok"}

        if cmd.startswith(("resetear", "reiniciar", "reset")):
            partes = cmd.split()
            alcance = partes[1] if len(partes) > 1 else "todo"
            mensaje = reset_transactions(sender, alcance)
            await send_whatsapp(sender, mensaje)
            return {"status": "ok"}

        contents = [EXTRACT_PROMPT, f"Mensaje del usuario: {raw_text}"]

    # Capturas de pago o facturas en imagen/PDF
    elif msg_type in ["image", "document"]:
        media_id = msg[msg_type]["id"]
        file_bytes, mime_type = await download_whatsapp_media(media_id)
        contents = [
            EXTRACT_PROMPT,
            types.Part.from_bytes(data=file_bytes, mime_type=mime_type),
        ]
    else:
        await send_whatsapp(sender, "Envíame una captura de pago, factura en PDF o escribe tu movimiento.")
        return {"status": "ok"}

    # Extraer con Gemini
    resp = ai.models.generate_content(model=MODEL_NAME, contents=contents)
    raw = resp.text.strip().removeprefix("```json").removesuffix("```").strip()
    tx = json.loads(raw)

    tipo = str(tx["tipo"]).strip().lower()
    monto = float(tx["monto"])
    moneda = str(tx["moneda"]).strip().upper()
    tasa = await get_bcv_rate() if moneda == "VES" else 1.0
    monto_usd = round(monto / tasa, 2) if moneda == "VES" else round(monto, 2)
    tx_id = f"tx_{tx['fecha'].replace('-', '')}_{len(ws_tx.get_all_values())}"

    ws_tx.append_row([
        tx_id, tx["fecha"], sender, tipo, monto, moneda, tasa,
        monto_usd, tx["categoria"], tx["concepto"], tx["metodo_pago"], tx["confianza"]
    ])

    signo = "+" if tipo == "ingreso" else "-"
    nota_tasa = f" · Tasa BCV: {tasa:.2f}" if moneda == "VES" else ""
    await send_whatsapp(
        sender,
        f"Registrado: *{signo}${monto_usd:.2f} USD* ({monto} {moneda}{nota_tasa})\n"
        f"Concepto: {tx['concepto']} · {tx['categoria']}\n"
        f"Método: {tx['metodo_pago']}\n"
        f"_Si te equivocaste, escribe *borrar*._"
    )
    return {"status": "ok"}
