import unittest
from unittest.mock import Mock, patch

import bot


class ChatbotResponseTests(unittest.TestCase):
  def setUp(self):
    self.client = bot.app.test_client()

  def tearDown(self):
    bot.SESSIONS.clear()

  def test_automatic_replies_keep_the_employee_number_prompt(self):
    sender = "5512345678"
    bot.SESSIONS[sender] = {"paso": "menu_principal"}
    enviar = Mock(return_value=({"status": "sent"}, 200))

    with patch.object(bot, "enviar_respuesta", enviar):
      response = self.client.post(
        "/webhook-whatsapp",
        json={"sender": sender, "text": "1"},
      )

    self.assertEqual(response.status_code, 200)
    self.assertEqual(bot.SESSIONS[sender]["paso"], "esperando_numero_empleado")
    self.assertEqual(enviar.call_args.args[1], "Ingresa tu número de empleado:")

  def test_recruitment_contacts_remain_available_from_the_menu(self):
    sender = "5512345678"
    bot.SESSIONS[sender] = {"paso": "menu_principal"}
    enviar = Mock(return_value=({"status": "sent"}, 200))

    with (
      patch.object(bot, "obtener_contactos_reclutamiento", return_value=["8112345678", "8187654321"]),
      patch.object(bot, "enviar_respuesta", enviar),
    ):
      response = self.client.post(
        "/webhook-whatsapp",
        json={"sender": sender, "text": "2"},
      )

    self.assertEqual(response.status_code, 200)
    self.assertIn("8112345678", enviar.call_args.args[1])
    self.assertIn("8187654321", enviar.call_args.args[1])

  def test_incident_notification_endpoints_are_removed(self):
    self.assertEqual(
      self.client.post("/api/incidencias", json={"tipo": "suspension"}).status_code,
      404,
    )
    self.assertEqual(
      self.client.post("/api/internal/incidencias", json={"tipo": "suspension"}).status_code,
      404,
    )

  def test_collaborator_menu_routes_dress_code_and_privacy_pdf(self):
    sender = "5512345678"
    bot.SESSIONS[sender] = {
      "paso": "menu_colaborador",
      "registro_id": 10,
      "nombre_real": "Juan Perez",
      "no_empleado": "1001",
    }

    menu_text = bot.mensaje_menu_colaborador(bot.SESSIONS[sender])
    self.assertIn("1. Rutas de Transporte", menu_text)
    self.assertIn("2. Vacaciones", menu_text)
    self.assertIn("3. Reglamento de Vestimenta", menu_text)
    self.assertIn("4. Aviso de privacidad", menu_text)

    with patch.dict("os.environ", {"WHATSAPP_PHONE_NUMBER_ID": "", "WHATSAPP_ACCESS_TOKEN": ""}):
      # Opcion 1 -> submenu de rutas
      r1 = self.client.post("/webhook-whatsapp", json={"sender": sender, "text": "1"})
      self.assertEqual(r1.status_code, 200)
      self.assertEqual(bot.SESSIONS[sender]["paso"], "menu_rutas")
      self.assertIn("1. Cantoral", r1.get_json()["message"])
      self.assertIn("7. Santa María", r1.get_json()["message"])

      # Seleccionar ruta 1..7 -> imagen base64
      for opt, (ruta_nombre, _) in bot.RUTAS_TRANSPORTE.items():
        rr = self.client.post("/webhook-whatsapp", json={"sender": sender, "text": opt})
        self.assertEqual(rr.status_code, 200)
        body = rr.get_json()
        self.assertIn(ruta_nombre, body["message"])
        self.assertEqual(body["archivo_tipo"], "image")
        self.assertTrue(len(body["archivo_base64"]) > 1000)

      # Volver a menu colaborador para probar opcion 3 y 4
      bot.SESSIONS[sender]["paso"] = "menu_colaborador"
      r3 = self.client.post("/webhook-whatsapp", json={"sender": sender, "text": "3"})
      self.assertEqual(r3.status_code, 200)
      self.assertIn("REGLAMENTO DE VESTIMENTA", r3.get_json()["message"])
      self.assertIn("Playera o blusa con mangas", r3.get_json()["message"])

      r4 = self.client.post("/webhook-whatsapp", json={"sender": sender, "text": "4"})
      self.assertEqual(r4.status_code, 200)
      b4 = r4.get_json()
      self.assertEqual(b4["archivo_tipo"], "document")
      self.assertEqual(b4["archivo_mime"], "application/pdf")
      self.assertTrue(len(b4["archivo_base64"]) > 1000)

  def test_collaborator_vacations_option_calculates_days_and_request_status(self):
    sender = "5512345678"
    bot.SESSIONS[sender] = {
      "paso": "menu_colaborador",
      "registro_id": 10,
      "nombre_real": "Juan Perez",
      "no_empleado": "1001",
    }
    with (
      patch.dict("os.environ", {"WHATSAPP_PHONE_NUMBER_ID": "", "WHATSAPP_ACCESS_TOKEN": ""}),
      patch.object(
        bot,
        "consultar_vacaciones_colaborador",
        return_value="Vacaciones\nDías disponibles de gozo: 12 día(s)\nÚltima solicitud de vacaciones: ✅ Aprobada",
      ),
    ):
      r2 = self.client.post("/webhook-whatsapp", json={"sender": sender, "text": "2"})
    self.assertEqual(r2.status_code, 200)
    self.assertIn("12 día(s)", r2.get_json()["message"])
    self.assertIn("Aprobada", r2.get_json()["message"])

  def test_vacation_days_calculation_by_seniority(self):
    self.assertEqual(bot._dias_vacaciones_por_antiguedad(0), 0)
    self.assertEqual(bot._dias_vacaciones_por_antiguedad(1), 12)
    self.assertEqual(bot._dias_vacaciones_por_antiguedad(2), 14)
    self.assertEqual(bot._dias_vacaciones_por_antiguedad(3), 16)
    self.assertEqual(bot._dias_vacaciones_por_antiguedad(5), 20)
    self.assertEqual(bot._dias_vacaciones_por_antiguedad(6), 22)
    self.assertEqual(bot._dias_vacaciones_por_antiguedad(11), 24)

  def test_ignores_groups_communities_newsletters_and_empty_messages(self):
    enviar = Mock(return_value=({"status": "sent"}, 200))
    for payload in (
      {"sender": "120363012345678901@g.us", "text": "hola"},
      {"sender": "120363098765432109@newsletter", "text": "1"},
      {"sender": "status@broadcast", "text": "hola"},
      {"sender": "182214675460285@lid", "text": None},
      {"sender": "182214675460285@lid", "text": "   "},
    ):
      with patch.object(bot, "enviar_respuesta", enviar):
        resp = self.client.post("/webhook-whatsapp", json=payload)
      self.assertEqual(resp.status_code, 200)
      self.assertEqual(resp.get_json(), {"status": "ignored"})
    enviar.assert_not_called()


if __name__ == "__main__":
  unittest.main()
