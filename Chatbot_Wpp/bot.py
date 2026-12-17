import base64
from datetime import date, datetime
import os
import re
import sys
from logging import getLogger

import psycopg2
import requests
from dotenv import load_dotenv
from flask import Flask, jsonify, request

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
backend_root = os.path.join(project_root, "backend")
module_root = project_root if os.path.exists(os.path.join(project_root, "utily.py")) else backend_root
sys.path.insert(0, module_root)
from utily import asegurar_columna_nombre_completo

app = Flask(__name__)
logger = getLogger(__name__)
SESSIONS = {}
WHATSAPP_API_TIMEOUT = 15

load_dotenv(override=True);


def conectar_db():
  host = os.getenv("POSTGRES_HOST", "postgres")
  if host == "postgres" and not os.path.exists("/.dockerenv"):
    host = "localhost"
  return psycopg2.connect(
    host=host,
    port=os.getenv("POSTGRES_PORT", "5432"),
    database=os.getenv("POSTGRES_DB", "rh_system"),
    user=os.getenv("POSTGRES_USER", "rh_app"),
    password=os.getenv("POSTGRES_PASSWORD", "S1s73m4s!"),
    connect_timeout=5,
    options="-c lc_messages=C",
  )


def _es_remitente_chat_directo(sender):
    valor = str(sender or "").strip().lower()
    if not valor:
      return False
    if valor == "status@broadcast" or valor.endswith(("@g.us", "@broadcast", "@newsletter")):
      return False
    return True


def extraer_mensaje(data):
    """Accept the existing normalized payload and Meta Cloud API webhooks."""
    sender = data.get("sender")
    text = data.get("text", "")

    if isinstance(text, str) and sender and text.strip() and _es_remitente_chat_directo(sender):
      return str(sender).strip(), text.strip()

    for entry in data.get("entry", []):
      for change in entry.get("changes", []):
        value = change.get("value", {})
        for message in value.get("messages", []):
          remitente = str(message.get("from", "")).strip()
          message_text = message.get("text", {}).get("body")
          if isinstance(message_text, str) and message_text.strip() and _es_remitente_chat_directo(remitente):
            return remitente, message_text.strip()
    return None, None


def asegurar_tabla_credenciales(cur):
  cur.execute(
    """
    CREATE TABLE IF NOT EXISTS chatbot_credenciales (
      registro_id INTEGER PRIMARY KEY REFERENCES registro(id) ON DELETE CASCADE,
      contrasena TEXT NOT NULL,
      updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """
  )


def buscar_colaborador(numero_empleado):
  with conectar_db() as conn:
    with conn.cursor() as cur:
      asegurar_columna_nombre_completo(cur)
      asegurar_tabla_credenciales(cur)
      cur.execute(
        """
        SELECT EXISTS (
          SELECT 1
          FROM information_schema.columns
          WHERE table_schema = 'public'
            AND table_name = 'registro'
            AND column_name = 'estatus'
        )
        """
      )
      tiene_estatus = cur.fetchone()[0]
      filtro_estatus = (
        "AND COALESCE(NULLIF(UPPER(TRIM(r.estatus)), ''), 'ACTIVO') = 'ACTIVO'"
        if tiene_estatus
        else ""
      )
      cur.execute(
        f"""
        SELECT r.id,
               r.nombre_completo,
               i.no_empleado, i.puesto, i.area, i.turno,
               c.contrasena
        FROM registro AS r
        JOIN ingresos_puesto AS i ON i.registro_id = r.id
        LEFT JOIN chatbot_credenciales AS c ON c.registro_id = r.id
        WHERE i.no_empleado::text = %s
          {filtro_estatus}
        LIMIT 1
        """,
        (numero_empleado,),
      )
      return cur.fetchone()


def guardar_contrasena_colaborador(registro_id, contrasena):
  with conectar_db() as conn:
    with conn.cursor() as cur:
      asegurar_tabla_credenciales(cur)
      cur.execute(
        """
        INSERT INTO chatbot_credenciales (registro_id, contrasena)
        VALUES (%s, %s)
        ON CONFLICT (registro_id) DO UPDATE
        SET contrasena = EXCLUDED.contrasena,
            updated_at = CURRENT_TIMESTAMP
        """,
        (registro_id, contrasena),
      )


def obtener_contactos_reclutamiento():
  with conectar_db() as conn:
    with conn.cursor() as cur:
      cur.execute(
        """
        SELECT TRIM(telefono)
        FROM personal_reclutamiento
        WHERE telefono IS NOT NULL
          AND NULLIF(TRIM(telefono), '') IS NOT NULL
        ORDER BY id ASC
        """
      )
      return [row[0] for row in cur.fetchall() if row[0]]


RUTAS_TRANSPORTE = {
  "1": ("Cantoral", "ruta_cantoral.png"),
  "2": ("Juárez", "ruta_juarez.png"),
  "3": ("Monumento", "ruta_monumento.png"),
  "4": ("Puertos", "ruta_puertos.png"),
  "5": ("Santa Elena", "ruta_santa_elena.png"),
  "6": ("Santa Isabel", "ruta_santa_isabel.png"),
  "7": ("Santa María", "ruta_santa_maria.png"),
}

MEDIA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "media")

REGLAMENTO_VESTIMENTA = (
  "REGLAMENTO DE VESTIMENTA\n"
  "👥 Todo el personal operativo debe cumplir con el código de vestimenta.\n\n"
  "✅ Debes usar\n"
  "- Playera o blusa con mangas\n"
  "- Zapato cerrado\n"
  "- Pantalones sin aberturas ni rotos (mezclilla)\n"
  "- Cabello recogido por completo\n\n"
  "❌ No se permite\n"
  "- Anillos\n"
  "- Pressings\n"
  "- Blusas sin mangas o faldas holgadas\n"
  "- Cadenas en cuello y manos\n"
  "- Shorts\n"
  "- Gorras o lentes oscuros\n\n"
  "Con el fin de cuidar la imagen y seguridad de las personas, usa siempre la vestimenta apropiada para trabajar dentro de la empresa\n\n"
  "Envía 0 para volver al menú principal."
)


def _cargar_media_base64(nombre_archivo):
  ruta = os.path.join(MEDIA_DIR, nombre_archivo)
  if not os.path.exists(ruta):
    return None
  with open(ruta, "rb") as f:
    return base64.b64encode(f.read()).decode("ascii")


def _dias_vacaciones_por_antiguedad(anios_cumplidos):
  if anios_cumplidos <= 0:
    return 0
  if anios_cumplidos == 1:
    return 12
  if anios_cumplidos == 2:
    return 14
  if anios_cumplidos == 3:
    return 16
  if anios_cumplidos == 4:
    return 18
  if anios_cumplidos == 5:
    return 20
  return 20 + 2 * ((anios_cumplidos - 1) // 5)


def _aniversario_en_anio(fecha_ingreso, anio):
  try:
    return fecha_ingreso.replace(year=anio)
  except ValueError:
    return date(anio, 2, 28)


def consultar_vacaciones_colaborador(registro_id):
  hoy = date.today()
  with conectar_db() as conn:
    with conn.cursor() as cur:
      cur.execute(
        """
        SELECT column_name
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'registro'
        """
      )
      cols = {row[0] for row in cur.fetchall()}
      fecha_col = next(
        (c for c in ("fecha_ingreso", "fecha_registro", "created_at", "fecha_alta") if c in cols),
        None,
      )
      fecha_ingreso = None
      if fecha_col:
        cur.execute(f"SELECT {fecha_col} FROM registro WHERE id = %s LIMIT 1", (registro_id,))
        row = cur.fetchone()
        if row and row[0] is not None:
          val = row[0]
          fecha_ingreso = val.date() if isinstance(val, datetime) else val

      cur.execute(
        """
        SELECT EXISTS (
          SELECT 1
          FROM information_schema.tables
          WHERE table_schema = 'public'
            AND table_name = 'incidencias_empleado'
        )
        """
      )
      tiene_incidencias = bool((cur.fetchone() or [False])[0])

      solicitudes = []
      if tiene_incidencias:
        cur.execute(
          """
          SELECT fecha_inicio, fecha_reingreso, dias, created_at
          FROM incidencias_empleado
          WHERE registro_id = %s
            AND tipo = 'vacaciones'
          ORDER BY created_at DESC, id DESC
          """,
          (registro_id,),
        )
        solicitudes = cur.fetchall()

  lineas = ["Vacaciones 🌴"]
  anios = 0
  ultimo_aniversario = None
  if fecha_ingreso:
    anios = hoy.year - fecha_ingreso.year - ((hoy.month, hoy.day) < (fecha_ingreso.month, fecha_ingreso.day))
    anios = max(0, anios)
    lineas.append(f"Fecha de ingreso: {fecha_ingreso.strftime('%d/%m/%Y')}")
    if anios >= 1:
      aniv_anio = hoy.year if (hoy.month, hoy.day) >= (fecha_ingreso.month, fecha_ingreso.day) else hoy.year - 1
      ultimo_aniversario = _aniversario_en_anio(fecha_ingreso, aniv_anio)
      dias_ley = _dias_vacaciones_por_antiguedad(anios)
      dias_usados = sum(
        int(s[2] or 0)
        for s in solicitudes
        if s[0] is None or s[0] >= ultimo_aniversario
      )
      disponibles = max(0, dias_ley - dias_usados)
      lineas.append(f"Antigüedad: {anios} año(s)")
      lineas.append(f"Días correspondientes: {dias_ley} día(s)")
      lineas.append(f"Días tomados en el periodo actual: {dias_usados} día(s)")
      lineas.append(f"Días disponibles de gozo: {disponibles} día(s)")
    else:
      dias_laborados = max(0, (hoy - fecha_ingreso).days)
      proporcionales = round((dias_laborados / 365.0) * 12, 1)
      lineas.append("Antigüedad: Menos de 1 año")
      lineas.append(
        f"Días de gozo disponibles: 0 día(s) cumplidos (proporcionales al día de hoy: {proporcionales} días; al cumplir 1 año corresponden 12 días)"
      )
  else:
    lineas.append("No se encontró fecha de ingreso registrada. Consulta en ventanilla de Recursos Humanos.")

  if solicitudes:
    f_ini, f_fin, dias_sol, _ = solicitudes[0]
    ini_txt = f_ini.strftime("%d/%m/%Y") if f_ini else "N/D"
    fin_txt = f_fin.strftime("%d/%m/%Y") if f_fin else "N/D"
    lineas.append("")
    lineas.append("Última solicitud de vacaciones: ✅ Aprobada")
    lineas.append(f"Días: {dias_sol or 0} | Inicio: {ini_txt} | Regreso: {fin_txt}")
  else:
    lineas.append("")
    lineas.append("Solicitud de vacaciones: No tienes solicitudes registradas o aprobadas en el sistema.")

  lineas.append("\nEnvía 0 para volver al menú principal.")
  return "\n".join(lineas)


def enviar_respuesta(destinatario, texto, archivo=None):
  phone_number_id = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "").strip()
  access_token = os.getenv("WHATSAPP_ACCESS_TOKEN", "").strip()

  if not phone_number_id or not access_token:
    print(
      f"[WHATSAPP SIMULADO] Destino: {destinatario}\n"
      f"[WHATSAPP SIMULADO] Mensaje:\n{texto}",
      flush=True,
    )
    payload = {"status": "simulated", "success": True, "message": texto}
    if archivo:
      payload["archivo_tipo"] = archivo.get("tipo", "image")
      payload["archivo_base64"] = archivo.get("base64")
      payload["archivo_mime"] = archivo.get("mime")
      payload["archivo_nombre"] = archivo.get("nombre")
    return jsonify(payload), 200

  recipient = re.sub(r"\D", "", destinatario)
  api_version = os.getenv("WHATSAPP_API_VERSION", "v23.0")
  url = f"https://graph.facebook.com/{api_version}/{phone_number_id}/messages"
  try:
    response = requests.post(
      url,
      headers={"Authorization": f"Bearer {access_token}"},
      json={
        "messaging_product": "whatsapp",
        "to": recipient,
        "type": "text",
        "text": {"preview_url": False, "body": texto},
      },
      timeout=WHATSAPP_API_TIMEOUT,
    )
    response.raise_for_status()
  except requests.RequestException:
    if "response" in locals():
      print(f"RESPUESTA META: {response.text}", flush=True)
    logger.exception("No se pudo enviar el mensaje por WhatsApp Cloud API")
    return jsonify({"status": "send_error"}), 502

  return jsonify({"status": "sent"}), 200


def bienvenida(remitente):
  SESSIONS[remitente] = {"paso": "menu_principal"}
  return enviar_respuesta(
    remitente,
    "¡Hola! Bienvenido al asistente de Cheong Woon Mexico.\n\n"
    "Selecciona una de estas opciones:\n\n"
    "1. Personal Activo\n"
    "2. Quiero ser parte del Equipo\n\n"
    "Envía el número de la opción deseada.",
  )


@app.route("/webhook-whatsapp", methods=["GET", "POST"])
def webhook_whatsapp():
  if request.method == "GET":
    verify_token = os.getenv("WHATSAPP_VERIFY_TOKEN", "").strip()
    if not verify_token or request.args.get("hub.verify_token") != verify_token:
      return "Verificación no válida", 403
    return request.args.get("hub.challenge", ""), 200

  data = request.get_json(silent=True) or {}
  remitente, mensaje = extraer_mensaje(data)
  if not remitente or mensaje is None:
    return jsonify({"status": "ignored"}), 200

  mensaje = mensaje.strip()
  mensaje_normalizado = mensaje.casefold()

  if remitente not in SESSIONS or mensaje_normalizado in {"hola", "menu", "menú", "inicio", "0"}:
    return bienvenida(remitente)

  estado = SESSIONS[remitente]

  if estado["paso"] == "menu_principal":
    if mensaje == "1":
      estado["paso"] = "esperando_numero_empleado"
      return enviar_respuesta(
        remitente,
        "Ingresa tu número de empleado:",
      )
    if mensaje == "2":
      try:
        contactos = obtener_contactos_reclutamiento()
      except psycopg2.Error:
        logger.exception("No se pudieron consultar contactos de reclutamiento")
        contactos = []
      texto_respuesta = "Para recibir orientación, ponte en contacto con nuestro equipo de Reclutamiento."
      if contactos:
        texto_contactos = "\n".join(
          f"Contacto {indice}: {telefono}"
          for indice, telefono in enumerate(contactos, start=1)
        )
        texto_respuesta += f"\n\n{texto_contactos}"
      texto_respuesta += "\n\n¡Gracias por tu interés en formar parte de Cheong Woon México! 😊"
      SESSIONS.pop(remitente, None)
      return enviar_respuesta(remitente, texto_respuesta)
    return enviar_respuesta(remitente, "Opción no válida. Envía 1 o 2.")

  if estado["paso"] == "esperando_numero_empleado":
    numero_empleado = mensaje.strip()
    if not numero_empleado:
      return enviar_respuesta(remitente, "Ingresa un número de empleado válido.")
    try:
      colaborador = buscar_colaborador(numero_empleado)
    except psycopg2.Error:
      logger.exception("Error al validar los datos del colaborador")
      return enviar_respuesta(
        remitente,
        "No pudimos validar tus datos en este momento. Intenta de nuevo más tarde.",
      )

    if not colaborador:
      SESSIONS[remitente] = {"paso": "menu_principal"}
      return enviar_respuesta(
        remitente,
        "No encontramos un empleado activo con ese número.\n\n"
        "Menú principal:\n"
        "1. Personal Activo\n"
        "2. Quiero ser parte del Equipo\n\n"
        "Envía el número de la opción deseada.",
      )

    estado.update({
      "registro_id": colaborador[0],
      "nombre_real": colaborador[1],
      "no_empleado": colaborador[2],
      "puesto": colaborador[3],
      "area": colaborador[4],
      "turno": colaborador[5],
    })
    if not colaborador[6]:
      estado["paso"] = "creando_contrasena"
      return enviar_respuesta(
        remitente,
        f"Acceso confirmado. Bienvenido, {colaborador[1]}.\n\n"
        "Crea una contraseña personal de al menos 8 caracteres:",
      )
    estado["contrasena_esperada"] = colaborador[6]
    estado["paso"] = "esperando_contrasena"
    return enviar_respuesta(remitente, "Ingresa tu contraseña personal para continuar.")

  if estado["paso"] == "creando_contrasena":
    if len(mensaje) < 8:
      return enviar_respuesta(remitente, "La contraseña debe tener al menos 8 caracteres. Intenta crear otra:")
    try:
      guardar_contrasena_colaborador(estado["registro_id"], mensaje)
    except psycopg2.Error:
      logger.exception("No se pudo guardar la contraseña del colaborador")
      return enviar_respuesta(remitente, "No pudimos guardar tu contraseña. Intenta de nuevo más tarde.")
    return enviar_respuesta(
      remitente,
      "Tu contraseña quedó guardada.\n\n" + mensaje_menu_colaborador(estado),
    )

  if estado["paso"] == "esperando_contrasena":
    if mensaje != estado["contrasena_esperada"]:
      return enviar_respuesta(remitente, "La contraseña no coincide. Inténtalo de nuevo o envía 0 para volver al menú principal.")
    return enviar_respuesta(remitente, mensaje_menu_colaborador(estado))

  if estado["paso"] == "menu_colaborador":
    if mensaje == "1":
      estado["paso"] = "menu_rutas"
      return enviar_respuesta(
        remitente,
        "Selecciona tu ruta de transporte 🚌:\n"
        "1. Cantoral\n"
        "2. Juárez\n"
        "3. Monumento\n"
        "4. Puertos\n"
        "5. Santa Elena\n"
        "6. Santa Isabel\n"
        "7. Santa María\n\n"
        "Envía el número de tu ruta, o 0 para volver al menú principal.",
      )
    if mensaje == "2":
      try:
        texto_vacaciones = consultar_vacaciones_colaborador(estado["registro_id"])
      except psycopg2.Error:
        logger.exception("No se pudieron consultar las vacaciones del colaborador")
        texto_vacaciones = (
          "Vacaciones\nNo pudimos consultar tus días disponibles en este momento. "
          "Intenta más tarde o acude a Recursos Humanos.\n\nEnvía 0 para volver al menú principal."
        )
      return enviar_respuesta(remitente, texto_vacaciones)
    if mensaje == "3":
      return enviar_respuesta(remitente, REGLAMENTO_VESTIMENTA)
    if mensaje == "4":
      pdf_b64 = _cargar_media_base64("aviso_privacidad.pdf")
      if pdf_b64:
        return enviar_respuesta(
          remitente,
          "Aviso de privacidad de Cheong Woon México.\n\nEnvía 0 para volver al menú principal.",
          archivo={
            "tipo": "document",
            "base64": pdf_b64,
            "mime": "application/pdf",
            "nombre": "Aviso_de_Privacidad.pdf",
          },
        )
      return enviar_respuesta(
        remitente,
        "Aviso de privacidad\nTus datos personales se manejan de acuerdo con las políticas internas de Cheong Woon México.\n\n"
        "Envía 0 para volver al menú principal.",
      )
    return enviar_respuesta(remitente, "Opción no válida. Envía un número del 1 al 4, o 0.")

  if estado["paso"] == "menu_rutas":
    if mensaje in RUTAS_TRANSPORTE:
      nombre_ruta, archivo_ruta = RUTAS_TRANSPORTE[mensaje]
      img_b64 = _cargar_media_base64(archivo_ruta)
      if img_b64:
        return enviar_respuesta(
          remitente,
          f"Ruta de transporte: {nombre_ruta} 🚌\n\nEnvía otro número del 1 al 7 para ver otra ruta, o 0 para volver al menú principal.",
          archivo={
            "tipo": "image",
            "base64": img_b64,
            "mime": "image/png",
            "nombre": archivo_ruta,
          },
        )
      return enviar_respuesta(
        remitente,
        f"No se pudo cargar la imagen de la ruta {nombre_ruta} en este momento.\n\nEnvía 0 para volver al menú principal.",
      )
    return enviar_respuesta(remitente, "Opción no válida. Envía un número del 1 al 7 para tu ruta, o 0 para volver al menú principal.")

  return bienvenida(remitente)


def mensaje_menu_colaborador(estado):
  estado["paso"] = "menu_colaborador"
  return (
    f"Acceso confirmado. Bienvenido, {estado['nombre_real']}.\n\n"
    "Selecciona una opción:\n"
    "1. Rutas de Transporte\n"
    "2. Vacaciones\n"
    "3. Reglamento de Vestimenta\n"
    "4. Aviso de privacidad\n\n"
    "Envía 0 para volver al menú principal."
  )


def asegurar_tabla_whatsapp_cola(cur):
  cur.execute(
    """
    CREATE TABLE IF NOT EXISTS whatsapp_cola (
      id BIGSERIAL PRIMARY KEY,
      telefono VARCHAR(40) NOT NULL,
      mensaje TEXT NOT NULL,
      imagen_base64 TEXT,
      incidencia_id BIGINT,
      estado VARCHAR(20) NOT NULL DEFAULT 'pendiente',
      intentos SMALLINT NOT NULL DEFAULT 0,
      error TEXT,
      created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      enviado_at TIMESTAMPTZ
    )
    """
  )


@app.route("/cola-whatsapp", methods=["GET"])
def obtener_cola_whatsapp():
  try:
    with conectar_db() as conn:
      with conn.cursor() as cur:
        asegurar_tabla_whatsapp_cola(cur)
        cur.execute(
          """
          WITH pendientes AS (
            SELECT id
            FROM whatsapp_cola
            WHERE estado = 'pendiente'
            ORDER BY id ASC
            LIMIT 10
            FOR UPDATE SKIP LOCKED
          )
          UPDATE whatsapp_cola AS c
          SET estado = 'procesando',
              intentos = c.intentos + 1
          FROM pendientes
          WHERE c.id = pendientes.id
          RETURNING c.id, c.telefono, c.mensaje, c.imagen_base64
          """
        )
        items = [
          {
            "id": row[0],
            "telefono": row[1],
            "mensaje": row[2],
            "imagen_base64": row[3] or None,
          }
          for row in cur.fetchall()
        ]
      conn.commit()
    return jsonify({"items": items}), 200
  except Exception as error:
    logger.exception("Error consultando cola_whatsapp")
    return jsonify({"items": [], "error": str(error)}), 500


@app.route("/cola-whatsapp/<int:item_id>/resultado", methods=["POST"])
def resultado_cola_whatsapp(item_id):
  datos = request.get_json(silent=True) or {}
  ok = bool(datos.get("ok"))
  error_msg = str(datos.get("error") or "")[:500]
  try:
    with conectar_db() as conn:
      with conn.cursor() as cur:
        asegurar_tabla_whatsapp_cola(cur)
        if ok:
          cur.execute(
            "UPDATE whatsapp_cola SET estado = 'enviado', enviado_at = now() WHERE id = %s",
            (item_id,),
          )
        else:
          cur.execute(
            "UPDATE whatsapp_cola SET estado = 'error', error = %s WHERE id = %s",
            (error_msg, item_id),
          )
      conn.commit()
    return jsonify({"ok": True}), 200
  except Exception as error:
    logger.exception("Error actualizando cola_whatsapp")
    return jsonify({"ok": False, "error": str(error)}), 500


if __name__ == "__main__":
  app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")))