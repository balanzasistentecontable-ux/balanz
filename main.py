import os
import json
import httpx
import gspread
from datetime import date, timedelta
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

# Cliente Gemini
ai = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))

# Conexión a Google Sheets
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
Con base en los datos del período ({periodo}), redacta un reporte ejecutivo para WhatsApp (conciso, directo y legible en el móvil):
1. Balance Neto: Ingresos, egresos, flujo neto y tasa de ahorro (%).
2. Diagnóstico de Asignación: Top 3 categorías de gasto vs regla 50/30/20.
3. Fugas de Capital: Gastos hormiga o desviaciones inusuales.
4. Recomendación Accionable: Una sola decisión estratégica concreta para el próximo período.
Tono: analítico, objetivo, elegante y motivador. Usa viñetas cortas.
"""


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
        if str(r["telefono"]) == phone and r["fecha"] >= str(desde)
    ]
    if not filtradas:
        return f"No tienes movimientos registrados para tu balance {periodo} ({desde} a {hoy})."

    resumen = json.dumps(filtradas, ensure_ascii=False)
    prompt = HARVARD_PROMPT.format(periodo=f"{periodo} ({desde} a {hoy})")
    resp = ai.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=[prompt, f"Transacciones en USD equivalente:\n{resumen}"],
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

    # Comandos de texto
    if msg_type == "text":
        text = msg["text"]["body"].strip().lower()
        if text in ["/diario", "/semanal", "/mensual"]:
            freq = text.replace("/", "")
            update_user_frequency(sender, freq)
            await send_whatsapp(sender, f"Perfecto. Tu reporte automático ahora será *{freq}*.")
            return {"status": "ok"}
        if text in ["/balance", "/reporte"]:
            reporte = build_report(sender, "semanal")
            await send_whatsapp(sender, reporte)
            return {"status": "ok"}
        contents = [EXTRACT_PROMPT, f"Mensaje del usuario: {msg['text']['body']}"]

    # Capturas de pago o facturas en imagen/PDF
    elif msg_type in ["image", "document"]:
        media_id = msg[msg_type]["id"]
        file_bytes, mime_type = await download_whatsapp_media(media_id)
        contents = [
            EXTRACT_PROMPT,
            types.Part.from_bytes(data=file_bytes, mime_type=mime_type),
        ]
    else:
        await send_whatsapp(sender, "Envíame una captura de pago, factura en PDF o un texto con el monto y concepto.")
        return {"status": "ok"}

    # Extraer con Gemini
    resp = ai.models.generate_content(model="gemini-3.5-flash-lite", contents=contents)
    raw = resp.text.strip().removeprefix("```json").removesuffix("```").strip()
    tx = json.loads(raw)

    monto = float(tx["monto"])
    moneda = tx["moneda"]
    tasa = DEFAULT_VES_RATE if moneda == "VES" else 1.0
    monto_usd = round(monto / tasa, 2) if moneda == "VES" else monto
    tx_id = f"tx_{tx['fecha'].replace('-', '')}_{len(ws_tx.get_all_values())}"

    ws_tx.append_row([
        tx_id, tx["fecha"], sender, tx["tipo"], monto, moneda, tasa,
        monto_usd, tx["categoria"], tx["concepto"], tx["metodo_pago"], tx["confianza"]
    ])

    signo = "+" if tx["tipo"] == "ingreso" else "-"
    await send_whatsapp(
        sender,
        f"Registrado: *{signo}${monto_usd:.2f} USD* ({monto} {moneda})\n"
        f"Concepto: {tx['concepto']} · {tx['categoria']}\n"
        f"Método: {tx['metodo_pago']}"
    )
    return {"status": "ok"}
