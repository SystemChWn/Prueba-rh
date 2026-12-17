const wppconnect = require('@wppconnect-team/wppconnect');
const axios = require('axios');

wppconnect
  .create({
    session: 'kiosco-cheongwoon',
    catchQR: (base64Qr, asciiQR) => {
      console.log(asciiQR);
    },
    statusFind: (statusSession) => {
      console.log('Estado de la sesión: ', statusSession);
    },
    headless: true,
    devtools: false,
    puppeteerOptions: {
      args: [
        '--no-sandbox',
        '--disable-setuid-sandbox',
        '--disable-dev-shm-usage',
        '--disable-accelerated-2d-canvas',
        '--no-first-run',
        '--no-zygote',
        '--disable-gpu'
      ]
    },
    whatsappVersion: '2.3000.1013554286',
  })
  .then((client) => start(client))
  .catch((error) => {
    console.log('Error al iniciar WPPConnect: ', error);
  });

async function resolverDestinoWhatsApp(client, telefono) {
  const limpio = String(telefono || '').replace(/\D/g, '');
  if (!limpio) return null;
  const candidatos = [];
  if (limpio.length === 10) {
    candidatos.push(`521${limpio}@c.us`, `52${limpio}@c.us`);
  } else if (limpio.startsWith('521') && limpio.length === 13) {
    candidatos.push(`${limpio}@c.us`, `52${limpio.slice(3)}@c.us`);
  } else if (limpio.startsWith('52') && limpio.length === 12) {
    candidatos.push(`521${limpio.slice(2)}@c.us`, `${limpio}@c.us`);
  } else {
    candidatos.push(`${limpio}@c.us`);
  }
  for (const cand of candidatos) {
    try {
      const st = await client.checkNumberStatus(cand);
      if (st && st.numberExists && st.id && st.id._serialized) {
        return st.id._serialized;
      }
    } catch (_) {
      // probar siguiente formato
    }
  }
  return candidatos[0];
}

function idEsChatIndividual(id) {
  const valor = String(id || '').trim().toLowerCase();
  if (!valor || valor === 'status@broadcast') return false;
  return valor.endsWith('@c.us') || valor.endsWith('@lid');
}

async function esMensajeChatDirecto(client, message) {
  if (!message || message.fromMe) {
    return false;
  }

  if (
    message.isGroupMsg ||
    message.broadcast ||
    message.isStatus ||
    message.isStatusV3 ||
    message.isNewsletter ||
    message.isNotification
  ) {
    return false;
  }

  const fromId = String(message.from || '').trim();
  const chatId = String(message.chatId || fromId).trim();
  if (!idEsChatIndividual(fromId) || !idEsChatIndividual(chatId)) {
    return false;
  }

  if (message.to && !idEsChatIndividual(message.to)) {
    return false;
  }

  if (message.author && String(message.author).trim() !== fromId) {
    return false;
  }

  const texto = typeof message.body === 'string' ? message.body.trim() : '';
  if (!texto) {
    return false;
  }

  if (message.type && message.type !== 'chat') {
    return false;
  }

  try {
    const chat = message.chat || (typeof client.getChatById === 'function' ? await client.getChatById(chatId) : null);
    if (chat) {
      const chatSerializado = typeof chat.id === 'object' ? chat.id?._serialized : chat.id;
      if (chatSerializado && !idEsChatIndividual(chatSerializado)) {
        return false;
      }
      if (
        chat.isGroup ||
        chat.isCommunity ||
        chat.isCommunityAnnounce ||
        chat.isParentGroup ||
        chat.isAnnounceGrpRestrict ||
        chat.isNewsletter ||
        chat.isChannel ||
        chat.isBroadcast ||
        chat.isReadOnly ||
        Boolean(chat.groupMetadata) ||
        Boolean(chat.parentGroup) ||
        (chat.kind && !['chat', 'contact'].includes(String(chat.kind).toLowerCase()))
      ) {
        return false;
      }
    }
  } catch (_) {
    // Continuar solo si los identificadores ya fueron validados como chat directo (@c.us / @lid)
  }

  return true;
}

function start(client) {
  console.log('¡WhatsApp conectado correctamente y listo para recibir mensajes!');

  let procesandoCola = false;
  setInterval(async () => {
    if (procesandoCola) return;
    procesandoCola = true;
    try {
      const resp = await axios.get('http://localhost:5002/cola-whatsapp', { timeout: 5000 });
      const items = (resp.data && resp.data.items) || [];
      for (const item of items) {
        try {
          const destino = await resolverDestinoWhatsApp(client, item.telefono);
          if (!destino) throw new Error('Teléfono vacío');
          if (item.imagen_base64) {
            await client.sendImageFromBase64(
              destino,
              `data:image/png;base64,${item.imagen_base64}`,
              'permiso_qr.png',
              item.mensaje || ''
            );
          } else {
            await client.sendText(destino, item.mensaje || '');
          }
          console.log(`Mensaje automático enviado a ${destino} (cola #${item.id})`);
          await axios.post(`http://localhost:5002/cola-whatsapp/${item.id}/resultado`, { ok: true });
        } catch (errEnvio) {
          console.error(`Error enviando mensaje cola #${item.id}:`, errEnvio.message);
          await axios.post(`http://localhost:5002/cola-whatsapp/${item.id}/resultado`, {
            ok: false,
            error: errEnvio.message || 'Error al enviar'
          }).catch(() => {});
        }
      }
    } catch (_) {
      // Silencioso si Flask aún está iniciando
    } finally {
      procesandoCola = false;
    }
  }, 4000);

  client.onMessage(async (message) => {
    if (!(await esMensajeChatDirecto(client, message))) {
      return;
    }

    const remitente = String(message.from || '').trim();
    const texto = String(message.body || '').trim();
    console.log(`Mensaje recibido de ${remitente}: ${texto}`);

    try {
      const respuestaFlask = await axios.post('http://localhost:5002/webhook-whatsapp', {
        sender: remitente,
        text: texto
      });

      const data = respuestaFlask.data;
      if (data && data.archivo_base64) {
        const mime = data.archivo_mime || (data.archivo_tipo === 'document' ? 'application/pdf' : 'image/png');
        const dataUri = `data:${mime};base64,${data.archivo_base64}`;
        if (data.archivo_tipo === 'document') {
          await client.sendFileFromBase64(
            remitente,
            dataUri,
            data.archivo_nombre || 'documento.pdf',
            data.message || ''
          );
        } else {
          await client.sendImageFromBase64(
            remitente,
            dataUri,
            data.archivo_nombre || 'imagen.png',
            data.message || ''
          );
        }
        console.log(`Archivo (${data.archivo_tipo || 'image'}) enviado a ${remitente}`);
      } else if (data && data.message) {
        await client.sendText(remitente, data.message);
        console.log(`Respuesta enviada a ${remitente}`);
      }
    } catch (error) {
      console.error('Error al comunicarse con Flask:', error.message);
    }
  });
}