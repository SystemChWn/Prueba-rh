import os
import re
import json
import base64
import tempfile
import traceback
import mimetypes
from functools import wraps
from urllib.parse import urlsplit
import requests
from copy import copy
from datetime import datetime, timedelta, timezone
import psycopg2
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from flask import Flask, g, jsonify, request, send_from_directory, send_file
from io import BytesIO
from dotenv import load_dotenv
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

import auth
import bitacora
import catalogos
import telegram_api
import avisos
import tareas
import memoria
import seguridad_api

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 10 * 1024 * 1024
@app.after_request
def agregar_headers_cors(response):
    response.headers.add("Access-Control-Allow-Origin", "*")
    response.headers.add("Access-Control-Allow-Headers", "Content-Type,Authorization")
    response.headers.add("Access-Control-Allow-Methods", "GET,POST,PUT,DELETE,OPTIONS")
    if request.path.startswith('/api/auth/') or request.path.startswith('/api/access-users'):
        response.headers['Cache-Control'] = 'no-store'
    return response


load_dotenv(os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '.env')), override=True)


def is_db_write_locked():
    return str(os.getenv("DB_WRITE_LOCK", "0")).strip() == "1"


@app.errorhandler(413)
def request_too_large(_error):
    return jsonify({'error': 'La solicitud supera el tamaño máximo de 10 MB.'}), 413


@app.before_request
def enforce_db_write_lock():
    if request.method == 'OPTIONS':
        return None

    if request.method in {'POST', 'PUT', 'PATCH', 'DELETE'} and is_db_write_locked():
        return jsonify({
            'error': 'DB_WRITE_LOCK is enabled. Write operations are blocked.',
            'db_write_lock': '1',
        }), 503

    return None


@app.route('/api/health', methods=['GET'])
def health_check():
    return jsonify({'status': 'ok'}), 200


def _corregir_orientacion_imagen(contenido: bytes, mime_type: str) -> tuple[bytes, str]:
    """Corrige la orientación EXIF de una imagen y optimiza contraste/brillo/nitidez para OCR."""
    if mime_type not in ('image/jpeg', 'image/png', 'image/webp'):
        return contenido, mime_type
    try:
        from PIL import Image, ImageOps, ImageEnhance, ImageStat, ImageFilter
        img = Image.open(BytesIO(contenido))
        img = ImageOps.exif_transpose(img)
        if img.mode not in ('RGB', 'L'):
            img = img.convert('RGB')

        # Evaluar brillo medio en escala de grises
        stat = ImageStat.Stat(img.convert('L'))
        brillo_medio = stat.mean[0] if stat.mean else 128

        # Si está muy oscura (< 95), realzar brillo y rango dinámico
        if brillo_medio < 95:
            img = ImageOps.autocontrast(img, cutoff=2)
            img = ImageEnhance.Brightness(img).enhance(1.35)
            img = ImageEnhance.Contrast(img).enhance(1.15)
        elif brillo_medio > 215:
            # Muy sobreexpuesta o con reflejos, acentuar contraste
            img = ImageEnhance.Contrast(img).enhance(1.35)
        else:
            # Rango normal: expandir rango dinámico suavemente
            img = ImageOps.autocontrast(img, cutoff=0.5)

        # Filtro de nitidez para texto en capturas en tiempo real con celular
        img = img.filter(ImageFilter.SHARPEN)

        # Redimensionar si es excesivamente grande para evitar degradación o timeouts
        max_dim = 2048
        if max(img.size) > max_dim:
            img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)

        buf = BytesIO()
        img.save(buf, format='JPEG', quality=95, optimize=True)
        return buf.getvalue(), 'image/jpeg'
    except Exception as exc:
        app.logger.warning('No se pudo optimizar imagen con PIL: %s', exc)
        return contenido, mime_type


DOCUMENTOS_ESCANEABLES = {
    'Acta de Nacimiento': (
        'nombre_completo', 'curp', 'fecha_nac', 'genero', 'lugar_nacimiento',
        'entidad_nacimiento', 'lugar_registro', 'entidad_registro',
    ),
    'Comprobante de Domicilio': (
        'nombre_propietario', 'cp', 'colonia', 'calle', 'num_ext', 'num_int', 'municipio', 'estado',
    ),
    'INE': (
        'nombre_completo', 'curp', 'fecha_nac', 'genero', 'calle', 'num_ext', 'num_int',
        'colonia', 'municipio', 'estado', 'cp',
    ),
    'Constancia de Situación Fiscal': (
        'nombre_completo', 'rfc', 'curp', 'cp', 'colonia', 'calle',
        'num_ext', 'num_int', 'municipio', 'estado',
    ),
    'Número de Seguro Social': ('nombre_completo', 'nss', 'curp'),
    'Documento CURP': ('nombre_completo', 'curp', 'fecha_nac', 'genero', 'lugar_nacimiento'),
}
INSTRUCCIONES_CAMPOS_DOCUMENTO = {
    'nombre_completo': (
        'Nombre legal completo de la persona titular, incluyendo nombre(s) y apellidos. '
        'En Acta de Nacimiento corresponde únicamente a la persona registrada; NO uses datos de los padres/filiación.'
    ),
    'nombre': 'Nombre(s) de pila de la persona registrada.',
    'primer_apellido': 'Primer apellido (paterno) de la persona registrada.',
    'segundo_apellido': 'Segundo apellido (materno) de la persona registrada o null si no tiene.',
    'fecha_nac': (
        'Fecha de nacimiento en formato YYYY-MM-DD. No uses la fecha de registro o expedición. '
        'Verifica que coincida con los dígitos AAMMDD de la CURP.'
    ),
    'fecha_nacimiento': 'Fecha de nacimiento en formato YYYY-MM-DD.',
    'genero': 'Sexo o género: MASCULINO o FEMENINO.',
    'sexo': 'Sexo de la persona: MASCULINO o FEMENINO (en INE puede decir M o H).',
    'cp': 'Código postal de cinco dígitos. Usa null si no es legible.',
    'codigo_postal': 'Código postal de cinco dígitos.',
    'colonia': 'Colonia, fraccionamiento o barrio del domicilio.',
    'calle': 'Nombre de la calle o vialidad sin número.',
    'num_ext': 'Número exterior del domicilio. Usa null si no aparece.',
    'numero_exterior': 'Número exterior del domicilio.',
    'num_int': 'Número interior o departamento. Usa null si no tiene o no aparece.',
    'numero_interior': 'Número interior o departamento (null si no tiene).',
    'municipio': 'Municipio o alcaldía del domicilio.',
    'estado': 'Entidad federativa o estado.',
    'domicilio': 'Dirección completa tal como aparece impresa.',
    'rfc': 'RFC del contribuyente titular (12 o 13 caracteres en mayúsculas sin espacios).',
    'curp': 'CURP de 18 caracteres en mayúsculas sin espacios.',
    'nss': 'Número de Seguridad Social (NSS) de 11 dígitos.',
    'lugar_nacimiento': 'Municipio o localidad de nacimiento asentada en el documento.',
    'entidad_nacimiento': 'Estado o Entidad federativa de nacimiento.',
    'lugar_registro': 'Municipio o localidad del registro civil.',
    'entidad_registro': 'Estado o Entidad federativa del registro civil.',
    'nombre_propietario': 'Nombre completo del titular o propietario del servicio en el comprobante.',
}
INSTRUCCIONES_TIPO_DOCUMENTO = {
    'Acta de Nacimiento': (
        'ATENCIÓN: Estás analizando una FOTOGRAFÍA TOMADA EN TIEMPO REAL CON CÁMARA DE CELULAR de un Acta de Nacimiento mexicana física. '
        'La imagen puede tener fondo de mesa, manos, reflejos o sombras, o estar en cualquier ángulo de rotación. Oriéntala mentalmente y localiza el documento. '
        'Ignora los datos de los padres (Filiación) y extrae ÚNICAMENTE los datos de la Persona Registrada. '
        'Extrae curp (18 caracteres alfanuméricos), nombre_completo, fecha_nac (YYYY-MM-DD coincidente con AAMMDD de la CURP), '
        'genero (MASCULINO o FEMENINO), lugar_nacimiento (municipio o localidad), entidad_nacimiento (estado donde nació), '
        'lugar_registro (municipio de registro) y entidad_registro (estado de registro). '
        'Haz el máximo esfuerzo por leer los datos visibles aunque la calidad no sea perfecta; nunca devuelvas todo null si el documento es discernible.'
    ),
    'Comprobante de Domicilio': (
        'ATENCIÓN: Estás analizando una FOTOGRAFÍA TOMADA EN TIEMPO REAL CON CÁMARA DE CELULAR de un comprobante o recibo de domicilio (CFE, agua, teléfono, internet, gas, estado de cuenta bancario). '
        'La imagen puede tener fondos (mesas, escritorios), sombras o estar rotada 90° o 270°. '
        'OBJETIVO PRINCIPAL: Localizar y extraer con máxima fidelidad la dirección del domicilio particular de servicio/suministro desglosada en: '
        'calle, num_ext (número exterior), num_int (número interior si existe), colonia, cp (código postal de 5 dígitos), '
        'municipio (o alcaldía), estado y nombre_propietario (nombre del titular o cliente del servicio que aparece en el recibo). '
        'REGLAS CRÍTICAS: '
        '1) La dirección del domicilio particular suele venir ubicada inmediatamente debajo del nombre del cliente o etiquetada como «Dirección del servicio», «Lugar de entrega / suministro». '
        '2) NUNCA extraigas la dirección corporativa de las oficinas centrales de la empresa emisora (por ejemplo, nunca oficinas de CFE en Río Ródano). '
        '3) Extrae todos los campos visibles con el máximo detalle posible.'
    ),
    'INE': (
        'ATENCIÓN: Estás analizando una FOTOGRAFÍA TOMADA EN TIEMPO REAL CON CÁMARA DE CELULAR de una IDENTIFICACIÓN OFICIAL MEXICANA: '
        'puede ser una Credencial para Votar (INE / IFE), una Licencia de Conducir oficial o un Pasaporte Mexicano. '
        'La imagen puede tener reflejos de plástico, micas, hologramas, sombras o estar en cualquier orientación (horizontal, vertical o rotada 90°/270°). '
        'IMPORTANTE: Esta identificación es para corroborar datos ya registrados. '
        'LOCALIZACIÓN DE DATOS CON MÁXIMA PRIORIDAD: '
        '1) CURP (18 caracteres alfanuméricos en mayúsculas): '
        '   - En INE/IFE: en el frente etiquetada como «CURP» o en el reverso en las líneas de lectura mecánica (MRZ). '
        '   - En Licencia de Conducir: etiquetada como «CURP» o «C.U.R.P.». '
        '   - En Pasaporte Mexicano: en la página de datos principales con etiqueta «CURP» o «No. Personal», o en las dos líneas MRZ del borde inferior. '
        '   Extrae con absoluta prioridad la CURP completa de 18 caracteres. '
        '2) Nombre Completo: '
        '   - En INE/IFE suele venir en líneas separadas (Apellido Paterno, Apellido Materno, Nombre(s)). Concaténalo en orden: Nombre(s) Apellido_Paterno Apellido_Materno. '
        '   - En Licencia y Pasaporte extrae los nombres y apellidos de la persona titular. '
        '3) Fecha de Nacimiento (YYYY-MM-DD), Género/Sexo (MASCULINO o FEMENINO) y Domicilio si aparece (calle, num_ext, num_int, colonia, municipio, estado, cp). '
        'Haz el máximo esfuerzo por extraer los datos legibles aunque la imagen tenga sombras o reflejos.'
    ),
    'Constancia de Situación Fiscal': (
        'ATENCIÓN: Estás analizando una FOTOGRAFÍA TOMADA EN TIEMPO REAL CON CÁMARA DE CELULAR de una Constancia de Situación Fiscal o Cédula del SAT. '
        'Localiza el documento e identifica los datos fiscales del contribuyente: '
        'rfc (12 o 13 caracteres alfanuméricos en mayúsculas), curp (18 caracteres), nombre_completo (nombre o razón social) '
        'y los datos de dirección fiscal: calle, num_ext, colonia, municipio, estado y cp (5 dígitos). '
        'Haz el máximo esfuerzo por extraer el RFC y la CURP con total fidelidad.'
    ),
    'Número de Seguro Social': (
        'ATENCIÓN: Estás analizando una FOTOGRAFÍA TOMADA EN TIEMPO REAL CON CÁMARA DE CELULAR de un documento del IMSS con el Número de Seguridad Social. '
        'Localiza el documento y extrae: nss (exactamente 11 dígitos numéricos sin guiones ni espacios), '
        'curp (18 caracteres si aparece) y nombre_completo del asegurado titular.'
    ),
    'Documento CURP': (
        'ATENCIÓN: Estás analizando una FOTOGRAFÍA TOMADA EN TIEMPO REAL CON CÁMARA DE CELULAR de una Constancia de CURP oficial emitida por RENAPO / SEGOB. '
        'IMPORTANTE DE ORIENTACIÓN: La fotografía puede estar ROTADA 90° o 270° (por ejemplo si el documento está en horizontal sobre una mesa o teclado y el celular lo capturó en vertical con texto en orientación vertical o lateral). '
        'GIRA MENTALMENTE LA IMAGEN si el texto está de lado (lectura de abajo a arriba o de arriba a abajo). '
        'OBJETIVO PRINCIPAL Y ABSOLUTO: Localizar el recuadro principal central donde dice «Clave:» o «CURP:» y transcribir la Clave Única de Registro de Población (exactamente 18 caracteres alfanuméricos en mayúsculas, ejemplo: TAAR010823HVZPZMA6). '
        'Extrae fielmente: '
        '- curp (18 caracteres sin espacios), '
        '- nombre_completo (donde dice «Nombre:», nombres y apellidos completos), '
        '- fecha_nac (YYYY-MM-DD), '
        '- genero (MASCULINO o FEMENINO), '
        '- lugar_nacimiento o entidad_nacimiento (donde dice «Entidad de registro:», ej. VERACRUZ, NUEVO LEÓN, ETC.). '
        'Inspecciona minuciosamente todo el texto para transcribir la CURP exacta.'
    ),
}
MAX_DOCUMENTO_ESCANEABLE_BYTES = 9 * 1024 * 1024
LONGITUD_MAXIMA_CAMPOS_DOCUMENTO = {
    'nombre_completo': 100,
    'nombre': 80,
    'primer_apellido': 60,
    'segundo_apellido': 60,
    'fecha_nac': 10,
    'fecha_nacimiento': 10,
    'genero': 30,
    'sexo': 30,
    'cp': 5,
    'codigo_postal': 5,
    'colonia': 150,
    'calle': 150,
    'num_ext': 20,
    'numero_exterior': 20,
    'num_int': 20,
    'numero_interior': 20,
    'municipio': 150,
    'estado': 100,
    'domicilio': 250,
    'rfc': 13,
    'curp': 18,
    'nss': 11,
    'lugar_nacimiento': 150,
    'entidad_nacimiento': 150,
    'lugar_registro': 150,
    'entidad_registro': 150,
    'nombre_propietario': 100,
}
MIMES_DOCUMENTO_ESCANEABLE = {
    '.pdf': ('application/pdf', lambda contenido: contenido.startswith(b'%PDF-')),
    '.jpg': ('image/jpeg', lambda contenido: contenido.startswith(b'\xff\xd8\xff')),
    '.jpeg': ('image/jpeg', lambda contenido: contenido.startswith(b'\xff\xd8\xff')),
    '.png': ('image/png', lambda contenido: contenido.startswith(b'\x89PNG\r\n\x1a\n')),
    '.webp': (
        'image/webp',
        lambda contenido: (
            len(contenido) >= 12
            and contenido.startswith(b'RIFF')
            and contenido[8:12] == b'WEBP'
        ),
    ),
}


def _rotar_imagen_bytes(contenido: bytes, grados: int) -> bytes | None:
    """Rota una imagen JPEG/PNG por el número de grados especificado (ej. 90, 270) preservando calidad."""
    try:
        from PIL import Image
        img = Image.open(BytesIO(contenido))
        img = img.rotate(grados, expand=True)
        buf = BytesIO()
        img.save(buf, format='JPEG', quality=95)
        return buf.getvalue()
    except Exception:
        return None


def _extraer_texto_de_pdf(contenido: bytes) -> str:
    """Extrae texto plano incrustado en streams de archivos PDF para lectura directa y OCR de respaldo."""
    if not contenido or not contenido.startswith(b'%PDF'):
        return ''
    textos = []
    # Decomprimir streams con FlateDecode
    partes = contenido.split(b'stream')
    for p in partes[1:]:
        end = p.find(b'endstream')
        if end != -1:
            raw = p[:end].strip(b'\r\n')
            try:
                dec = zlib.decompress(raw)
                # Formato (texto) Tj
                for m in re.finditer(rb'\((.*?)\)\s*T[jd]', dec):
                    textos.append(m.group(1).decode('latin1', 'ignore'))
                # Formato [(t)(e)(x)(t)] TJ
                for m in re.finditer(rb'\[(.*?)\]\s*TJ', dec):
                    inner = re.findall(rb'\((.*?)\)', m.group(1))
                    textos.append(b''.join(inner).decode('latin1', 'ignore'))
            except Exception:
                pass
    # Textos no comprimidos
    for m in re.finditer(rb'\((.*?)\)\s*T[jd]', contenido):
        textos.append(m.group(1).decode('latin1', 'ignore'))
    return ' '.join(textos).strip()


def _escanear_codigos_qr(contenido: bytes) -> list[str]:
    """Intenta decodificar códigos QR y de barras a partir de los bytes de una imagen usando zxing-cpp."""
    try:
        import zxingcpp
        from PIL import Image
        img = Image.open(BytesIO(contenido))
        resultados = zxingcpp.read_barcodes(img)
        textos = [r.text for r in resultados if r and r.text]
        if not textos:
            # Si no encontró en orientación original, intentar con rotación de 90, 180 y 270 grados
            for g in (90, 180, 270):
                r_img = img.rotate(g, expand=True)
                r_res = zxingcpp.read_barcodes(r_img)
                textos = [r.text for r in r_res if r and r.text]
                if textos:
                    break
        return textos
    except Exception as exc:
        app.logger.debug('zxingcpp no pudo leer códigos de barras/QR: %s', exc)
        return []


def _parsear_qr_renapo_curp(raw: str) -> dict[str, str]:
    """Extrae datos de la cadena oficial RENAPO contenida en los códigos QR de la Constancia de CURP."""
    res = {}
    m = re.search(r'([A-Z]{4}\d{6}[HM][A-Z]{2}[A-Z0-9]{3}[A-Z0-9]{2})', raw.upper())
    if m:
        res['curp'] = m.group(1)
    partes = raw.split('|')
    if len(partes) >= 7:
        curp_cand = partes[0].strip().upper()
        if len(curp_cand) == 18:
            res['curp'] = curp_cand
        ap1 = partes[2].strip().upper() if len(partes) > 2 else ''
        ap2 = partes[3].strip().upper() if len(partes) > 3 else ''
        noms = partes[4].strip().upper() if len(partes) > 4 else ''
        if noms and ap1:
            res['nombre_completo'] = f'{noms} {ap1} {ap2}'.strip()
        sexo = partes[5].strip().upper() if len(partes) > 5 else ''
        if sexo in ('MUJER', 'FEMENINO', 'F'):
            res['genero'] = 'FEMENINO'
            res['sexo'] = 'FEMENINO'
        elif sexo in ('HOMBRE', 'MASCULINO', 'M'):
            res['genero'] = 'MASCULINO'
            res['sexo'] = 'MASCULINO'
        fn = partes[6].strip() if len(partes) > 6 else ''
        m_fn = re.match(r'(\d{2})/(\d{2})/(\d{4})', fn)
        if m_fn:
            res['fecha_nac'] = f'{m_fn.group(3)}-{m_fn.group(2)}-{m_fn.group(1)}'
            res['fecha_nacimiento'] = res['fecha_nac']
        ent = partes[7].strip().upper() if len(partes) > 7 else ''
        if ent:
            res['lugar_nacimiento'] = ent
            res['entidad_nacimiento'] = ent
    return res


ALIAS_DOCUMENTOS_ESCANEABLES = {
    'código qr de curp': 'Documento CURP',
    'codigo qr de curp': 'Documento CURP',
    'qr de curp': 'Documento CURP',
    'constancia de curp': 'Documento CURP',
    'documento curp': 'Documento CURP',
    'documento de curp': 'Documento CURP',
    'curp': 'Documento CURP',
    'identificación oficial': 'INE',
    'identificacion oficial': 'INE',
    'identificación': 'INE',
    'identificacion': 'INE',
    'ine / ife': 'INE',
    'ine / licencia': 'INE',
    'ine': 'INE',
    'comprobante de domicilio': 'Comprobante de Domicilio',
    'comprobante': 'Comprobante de Domicilio',
    'domicilio': 'Comprobante de Domicilio',
    'acta de nacimiento': 'Acta de Nacimiento',
    'acta': 'Acta de Nacimiento',
    'constancia de situación fiscal': 'Constancia de Situación Fiscal',
    'constancia de situacion fiscal': 'Constancia de Situación Fiscal',
    'csf': 'Constancia de Situación Fiscal',
    'situación fiscal': 'Constancia de Situación Fiscal',
    'situacion fiscal': 'Constancia de Situación Fiscal',
    'sat': 'Constancia de Situación Fiscal',
    'número de seguro social': 'Número de Seguro Social',
    'numero de seguro social': 'Número de Seguro Social',
    'nss': 'Número de Seguro Social',
    'seguro social': 'Número de Seguro Social',
    'imss': 'Número de Seguro Social',
}


@app.route('/api/escanear-documento', methods=['POST'])
def escanear_documento():
    tipo_raw = (request.form.get('tipo_documento') or '').strip()
    tipo_documento = ALIAS_DOCUMENTOS_ESCANEABLES.get(tipo_raw.lower(), tipo_raw)
    campos_documento = DOCUMENTOS_ESCANEABLES.get(tipo_documento)
    if not campos_documento:
        return jsonify({'error': 'El tipo de documento no es válido.'}), 400

    archivo = request.files.get('archivo')
    if not archivo or not archivo.filename:
        return jsonify({'error': 'Selecciona un documento para escanear.'}), 400

    extension = os.path.splitext(secure_filename(archivo.filename))[1].lower()
    formato = MIMES_DOCUMENTO_ESCANEABLE.get(extension)
    if not formato:
        return jsonify({'error': 'El documento debe ser PDF, JPG, PNG o WEBP.'}), 400

    contenido = archivo.read(MAX_DOCUMENTO_ESCANEABLE_BYTES + 1)
    if len(contenido) > MAX_DOCUMENTO_ESCANEABLE_BYTES:
        return jsonify({'error': 'El documento no puede superar 9 MB.'}), 413
    mime_type, validar_firma = formato
    if not validar_firma(contenido):
        return jsonify({'error': 'El archivo no coincide con su formato declarado.'}), 400

    contenido, mime_type = _corregir_orientacion_imagen(contenido, mime_type)

    # 1. Detección instantánea por código QR físico (prioridad para Constancia de CURP y SAT)
    valores_qr = {}
    if mime_type != 'application/pdf':
        textos_qr = _escanear_codigos_qr(contenido)
        for t_qr in textos_qr:
            datos_curp_qr = _parsear_qr_renapo_curp(t_qr)
            if datos_curp_qr.get('curp'):
                valores_qr.update(datos_curp_qr)
                break

    # Si es Documento CURP y se decodificó exitosamente el QR oficial:
    if tipo_documento == 'Documento CURP' and valores_qr.get('curp') and len(valores_qr['curp']) == 18:
        app.logger.info('CURP decodificada instantáneamente del código QR físico: %s', valores_qr['curp'])
        campos = {}
        for campo in campos_documento:
            campos[campo] = valores_qr.get(campo) or None
        return jsonify({'campos': campos}), 200

    api_key = os.getenv('OPENAI_API_KEY')
    if not api_key:
        app.logger.error('Falta configurar OPENAI_API_KEY para escanear documentos.')
        return jsonify({'error': 'El servicio de escaneo no está configurado.'}), 503

    data_url = f"data:{mime_type};base64,{base64.b64encode(contenido).decode('ascii')}"

    propiedades = {
        campo: {
            'type': ['string', 'null'],
            'description': INSTRUCCIONES_CAMPOS_DOCUMENTO[campo],
        }
        for campo in campos_documento
    }
    esquema = {
        'type': 'object',
        'properties': propiedades,
        'required': list(campos_documento),
        'additionalProperties': False,
    }

    def _consultar_openai(url_doc: str, es_pdf: bool, raw_bytes: bytes):
        if es_pdf:
            archivo_modelo = {
                'type': 'input_file',
                'filename': 'documento.pdf',
                'file_data': url_doc,
            }
        else:
            archivo_modelo = {'type': 'input_image', 'image_url': url_doc}

        solicitud_openai = {
            'model': os.getenv('OPENAI_MODEL', 'gpt-4o-mini'),
            'input': [{
                'role': 'user',
                'content': [
                    {
                        'type': 'input_text',
                        'text': (
                            f"Tipo de documento seleccionado: «{tipo_documento}».\n"
                            f"{INSTRUCCIONES_TIPO_DOCUMENTO[tipo_documento]}\n"
                            "IMPORTANTE: Es una captura o fotografía tomada en tiempo real con cámara de teléfono móvil, "
                            "por lo que puede presentar fondos (mesas, escritorios, teclados, manos), sombras, brillos, reflejos o estar inclinada o rotada 90°/270°. "
                            "Localiza el documento físico y realiza tu máximo esfuerzo de lectura OCR para extraer todos los datos solicitados. "
                            "Para claves y códigos oficiales (CURP de 18 caracteres, RFC de 12 o 13 caracteres, NSS de 11 dígitos, Código Postal de 5 dígitos), "
                            "identifícalos con absoluta prioridad revisando minuciosamente todo el texto visible. "
                            "Solo usa null para campos que realmente no aparezcan en el documento."
                        ),
                    },
                    archivo_modelo,
                ],
            }],
            'text': {
                'format': {
                    'type': 'json_schema',
                    'name': 'campos_documento',
                    'strict': True,
                    'schema': esquema,
                },
            },
            'max_output_tokens': 800,
        }

        cuerpo_res = None
        try:
            respuesta = requests.post(
                'https://api.openai.com/v1/responses',
                headers={
                    'Authorization': f'Bearer {api_key}',
                    'Content-Type': 'application/json',
                },
                json=solicitud_openai,
                timeout=(5, 45),
            )
            respuesta.raise_for_status()
            cuerpo_res = respuesta.json()
        except Exception as error_resp:
            app.logger.warning('Fallo en /v1/responses (%s), intentando fallback con /v1/chat/completions…', error_resp)
            contenido_usuario = [
                {
                    'type': 'text',
                    'text': (
                        f"Documento a analizar: «{tipo_documento}».\n"
                        f"{INSTRUCCIONES_TIPO_DOCUMENTO.get(tipo_documento, '')}\n"
                        "ATENCIÓN: Analiza minuciosamente esta fotografía tomada con cámara de celular en tiempo real de papelería física. "
                        "Puede tener fondos de mesa, teclados, sombras, reflejos o estar rotada 90° o 270°. "
                        "Localiza el documento y extrae con máxima fidelidad cada campo visible en formato JSON. "
                        "Presta especial atención a claves alfanuméricas: CURP (18 caracteres), RFC (12-13 caracteres), NSS (11 dígitos) y nombres completos. "
                        "Haz el máximo esfuerzo por extraer los datos legibles."
                    ),
                }
            ]
            if not es_pdf:
                contenido_usuario.append({'type': 'image_url', 'image_url': {'url': url_doc, 'detail': 'high'}})
            else:
                texto_pdf_in = _extraer_texto_de_pdf(raw_bytes)
                if texto_pdf_in:
                    contenido_usuario.append({'type': 'text', 'text': f"Texto íntegro extraído del documento PDF:\n{texto_pdf_in[:4000]}"})

            solicitud_chat = {
                'model': os.getenv('OPENAI_MODEL', 'gpt-4o-mini'),
                'messages': [
                    {'role': 'user', 'content': contenido_usuario}
                ],
                'response_format': {
                    'type': 'json_schema',
                    'json_schema': {
                        'name': 'campos_documento',
                        'strict': True,
                        'schema': esquema,
                    },
                },
                'max_tokens': 1000,
            }
            resp_chat = requests.post(
                'https://api.openai.com/v1/chat/completions',
                headers={
                    'Authorization': f'Bearer {api_key}',
                    'Content-Type': 'application/json',
                },
                json=solicitud_chat,
                timeout=(5, 55),
            )
            resp_chat.raise_for_status()
            cuerpo_res = resp_chat.json()

        texto_res = cuerpo_res.get('output_text') if isinstance(cuerpo_res, dict) else None
        if not isinstance(texto_res, str) and isinstance(cuerpo_res, dict):
            choices = cuerpo_res.get('choices')
            if isinstance(choices, list) and choices:
                msg = choices[0].get('message') if isinstance(choices[0], dict) else {}
                texto_res = msg.get('content')

        if not isinstance(texto_res, str):
            elementos_salida = cuerpo_res.get('output', []) if isinstance(cuerpo_res, dict) else []
            if isinstance(elementos_salida, list):
                for elemento in elementos_salida:
                    if not isinstance(elemento, dict):
                        continue
                    partes_salida = elemento.get('content', [])
                    if not isinstance(partes_salida, list):
                        continue
                    texto_res = next(
                        (
                            parte.get('text')
                            for parte in partes_salida
                            if isinstance(parte, dict)
                            and parte.get('type') == 'output_text'
                            and isinstance(parte.get('text'), str)
                        ),
                        None,
                    )
                    if texto_res:
                        break

        vals = None
        if texto_res:
            texto_limpio = texto_res.strip()
            if texto_limpio.startswith('```'):
                texto_limpio = re.sub(r'^```(?:json)?\s*', '', texto_limpio, flags=re.IGNORECASE)
                texto_limpio = re.sub(r'\s*```$', '', texto_limpio)
            try:
                vals = json.loads(texto_limpio)
            except (TypeError, ValueError):
                vals = None

        return cuerpo_res, texto_res, vals

    try:
        cuerpo, texto_resultado, valores = _consultar_openai(data_url, mime_type == 'application/pdf', contenido)
    except requests.Timeout:
        app.logger.warning('Tiempo de espera agotado al escanear un documento.')
        return jsonify({'error': 'El escaneo tardó demasiado. Inténtalo de nuevo.'}), 504
    except requests.HTTPError as error:
        estado = error.response.status_code if error.response is not None else 'desconocido'
        app.logger.error('OpenAI rechazó el escaneo de documento (HTTP %s).', estado)
        return jsonify({'error': 'No fue posible analizar el documento.'}), 502
    except Exception:
        app.logger.exception('Error de conexión al escanear un documento.')
        return jsonify({'error': 'No fue posible conectar con el servicio de escaneo.'}), 502

    # Verificación de datos críticos y reintento por rotación (fotos tomadas de lado)
    def _falta_dato_critico(v, tipo):
        if not isinstance(v, dict):
            return True
        if tipo == 'Documento CURP':
            curp_val = re.sub(r'[^A-Z0-9]', '', str(v.get('curp') or ''))
            return len(curp_val) != 18
        if tipo == 'INE':
            curp_val = re.sub(r'[^A-Z0-9]', '', str(v.get('curp') or ''))
            return len(curp_val) != 18 and not v.get('nombre_completo')
        if tipo == 'Comprobante de Domicilio':
            return not (v.get('cp') or v.get('calle') or v.get('colonia'))
        if tipo == 'Acta de Nacimiento':
            return not (v.get('nombre_completo') or v.get('curp'))
        return False

    if mime_type != 'application/pdf' and _falta_dato_critico(valores, tipo_documento):
        for grados in (270, 90):
            rotado_bytes = _rotar_imagen_bytes(contenido, grados)
            if not rotado_bytes:
                break
            url_rotada = f"data:image/jpeg;base64,{base64.b64encode(rotado_bytes).decode('ascii')}"
            try:
                c_rot, t_rot, v_rot = _consultar_openai(url_rotada, False, rotado_bytes)
                if isinstance(v_rot, dict) and not _falta_dato_critico(v_rot, tipo_documento):
                    cuerpo, texto_resultado, valores = c_rot, t_rot, v_rot
                    break
            except Exception as e_rot:
                app.logger.warning('Fallo en intento de rotación %s°: %s', grados, e_rot)

    if not isinstance(valores, dict):
        app.logger.error('OpenAI no devolvió campos estructurados para el documento.')
        return jsonify({'error': 'No fue posible extraer datos del documento.'}), 502

    # Rescate y corrección OCR por expresiones regulares de claves críticas
    texto_pdf_extra = _extraer_texto_de_pdf(contenido) if mime_type == 'application/pdf' else ''
    texto_total = f"{texto_resultado or ''} {texto_pdf_extra}".strip()

    # Normalización / corrección OCR de CURP
    curp_candidata = re.sub(r'[^A-Z0-9]', '', str(valores.get('curp') or '').strip().upper())
    if not curp_candidata or len(curp_candidata) != 18:
        match_curp = re.search(r'([A-Z]{4}\s*\d{6}\s*[HM]\s*[A-Z]{2}\s*[A-Z0-9]{3}\s*[A-Z0-9]{2})', texto_total.upper())
        if match_curp:
            curp_candidata = re.sub(r'[^A-Z0-9]', '', match_curp.group(1))
        else:
            match_curp_tol = re.search(r'([A-Z0-9]{4}\s*[0-9OIlL]{6}\s*[A-Z0-9]\s*[A-Z0-9]{2}\s*[A-Z0-9]{3}\s*[A-Z0-9]{2})', texto_total.upper())
            if match_curp_tol:
                cand = re.sub(r'[^A-Z0-9]', '', match_curp_tol.group(1))
                if len(cand) == 18:
                    curp_candidata = cand

    if curp_candidata:
        # Limpiar caracteres accidentales
        curp_limpia = re.sub(r'[^A-Z0-9]', '', curp_candidata)
        if len(curp_limpia) == 18:
            # Corrección de confusiones comunes de OCR en fotos
            chars = list(curp_limpia)
            # Pos 0..3 deben ser letras (sustituir 0->O, 1->I, 8->B, 5->S)
            for idx in range(4):
                if chars[idx] == '0': chars[idx] = 'O'
                elif chars[idx] == '1': chars[idx] = 'I'
                elif chars[idx] == '8': chars[idx] = 'B'
                elif chars[idx] == '5': chars[idx] = 'S'
            # Pos 4..9 deben ser números (sustituir O->0, I->1, L->1, Z->2, S->5, B->8)
            for idx in range(4, 10):
                if chars[idx] == 'O': chars[idx] = '0'
                elif chars[idx] in ('I', 'L'): chars[idx] = '1'
                elif chars[idx] == 'Z': chars[idx] = '2'
                elif chars[idx] == 'S': chars[idx] = '5'
                elif chars[idx] == 'B': chars[idx] = '8'
            # Pos 10 debe ser H, M o X
            if chars[10] not in ('H', 'M', 'X'):
                if chars[10] in ('0', 'O', 'N'): chars[10] = 'M'
                elif chars[10] in ('1', 'I'): chars[10] = 'H'
            # Pos 11..12 deben ser letras (código de entidad federativa)
            for idx in (11, 12):
                if chars[idx] == '0': chars[idx] = 'O'
                elif chars[idx] == '1': chars[idx] = 'I'
                elif chars[idx] == '8': chars[idx] = 'B'
            # Pos 13..15 deben ser letras consonantes
            for idx in range(13, 16):
                if chars[idx] == '0': chars[idx] = 'O'
                elif chars[idx] == '1': chars[idx] = 'I'
                elif chars[idx] == '8': chars[idx] = 'B'
                elif chars[idx] == '5': chars[idx] = 'S'
            curp_limpia = ''.join(chars)
            valores['curp'] = curp_limpia

            # Deducción automática de fecha de nacimiento, género y estado a partir de CURP
            catalogo_estados_curp = {
                'AS': 'Aguascalientes', 'BC': 'Baja California', 'BS': 'Baja California Sur',
                'CC': 'Campeche', 'CL': 'Coahuila', 'CM': 'Colima', 'CS': 'Chiapas',
                'CH': 'Chihuahua', 'DF': 'Ciudad de México', 'DG': 'Durango',
                'GT': 'Guanajuato', 'GR': 'Guerrero', 'HG': 'Hidalgo', 'JC': 'Jalisco',
                'MC': 'Estado de México', 'MN': 'Michoacán', 'MS': 'Morelos', 'NT': 'Nayarit',
                'NL': 'Nuevo León', 'OC': 'Oaxaca', 'PL': 'Puebla', 'QT': 'Querétaro',
                'QR': 'Quintana Roo', 'SP': 'San Luis Potosí', 'SL': 'Sinaloa', 'SR': 'Sonora',
                'TC': 'Tabasco', 'TS': 'Tamaulipas', 'TL': 'Tlaxcala', 'VZ': 'Veracruz',
                'YN': 'Yucatán', 'ZS': 'Zacatecas', 'NE': 'Nacido en el Extranjero'
            }
            # Fecha de nacimiento (AAMMDD)
            if not valores.get('fecha_nac') and not valores.get('fecha_nacimiento'):
                try:
                    yy, mm, dd = curp_limpia[4:6], curp_limpia[6:8], curp_limpia[8:10]
                    anio_actual_2d = datetime.now().year % 100
                    siglo = '19' if int(yy) > anio_actual_2d else '20'
                    fn_iso = f"{siglo}{yy}-{mm}-{dd}"
                    datetime.strptime(fn_iso, '%Y-%m-%d')
                    valores['fecha_nac'] = fn_iso
                    valores['fecha_nacimiento'] = fn_iso
                except Exception:
                    pass

            # Género / Sexo
            if not valores.get('genero') and not valores.get('sexo'):
                if curp_limpia[10] == 'H':
                    valores['genero'] = 'MASCULINO'
                    valores['sexo'] = 'MASCULINO'
                elif curp_limpia[10] == 'M':
                    valores['genero'] = 'FEMENINO'
                    valores['sexo'] = 'FEMENINO'

            # Entidad federativa de nacimiento
            ent_cod = curp_limpia[11:13]
            if ent_cod in catalogo_estados_curp:
                if not valores.get('entidad_nacimiento'):
                    valores['entidad_nacimiento'] = catalogo_estados_curp[ent_cod]
                if not valores.get('lugar_nacimiento'):
                    valores['lugar_nacimiento'] = catalogo_estados_curp[ent_cod]

    # Rescate y normalización de RFC
    rfc_candidato = str(valores.get('rfc') or '').strip().upper()
    if not rfc_candidato or len(rfc_candidato) not in (12, 13):
        match_rfc = re.search(r'\b([A-Z&Ñ]{3,4}\d{6}[A-V1-9][A-Z1-9][0-9A])\b', texto_total.upper())
        if match_rfc:
            rfc_candidato = match_rfc.group(1)
    if rfc_candidato:
        rfc_limpio = re.sub(r'[^A-Z0-9&Ñ]', '', rfc_candidato)
        if len(rfc_limpio) in (12, 13):
            valores['rfc'] = rfc_limpio

    # Rescate y normalización de NSS (11 dígitos)
    nss_candidato = str(valores.get('nss') or '').strip()
    if not nss_candidato or len(nss_candidato) != 11:
        match_nss = re.search(r'\b(\d{11})\b', texto_total)
        if match_nss:
            nss_candidato = match_nss.group(1)
    if nss_candidato:
        nss_limpio = re.sub(r'\D', '', nss_candidato)
        if len(nss_limpio) == 11:
            valores['nss'] = nss_limpio

    # Homologar alias y campos compuestos
    if not valores.get('nombre_completo'):
        partes_n = [valores.get('nombre'), valores.get('primer_apellido'), valores.get('segundo_apellido')]
        comp = ' '.join(filter(None, [str(p).strip() for p in partes_n if p]))
        if comp:
            valores['nombre_completo'] = comp
    if not valores.get('genero') and valores.get('sexo'):
        valores['genero'] = valores['sexo']
    if not valores.get('sexo') and valores.get('genero'):
        valores['sexo'] = valores['genero']
    if not valores.get('fecha_nac') and valores.get('fecha_nacimiento'):
        valores['fecha_nac'] = valores['fecha_nacimiento']
    if not valores.get('fecha_nacimiento') and valores.get('fecha_nac'):
        valores['fecha_nacimiento'] = valores['fecha_nac']
    if not valores.get('num_ext') and valores.get('numero_exterior'):
        valores['num_ext'] = valores['numero_exterior']
    if not valores.get('numero_exterior') and valores.get('num_ext'):
        valores['numero_exterior'] = valores['num_ext']
    if not valores.get('num_int') and valores.get('numero_interior'):
        valores['num_int'] = valores['numero_interior']
    if not valores.get('numero_interior') and valores.get('num_int'):
        valores['numero_interior'] = valores['num_int']
    # Rescate y normalización de Código Postal (5 dígitos)
    cp_candidato = re.sub(r'\D', '', str(valores.get('cp') or valores.get('codigo_postal') or ''))
    if len(cp_candidato) != 5:
        match_cp = re.search(r'\b(?:C\.?P\.?|CODIGO\s*POSTAL|POSTAL)\s*[:.]?\s*(\d{5})\b', texto_total.upper())
        if match_cp:
            cp_candidato = match_cp.group(1)
        else:
            match_5d = re.findall(r'\b(\d{5})\b', texto_total)
            for cand_cp in match_5d:
                if not cand_cp.startswith('00'):
                    cp_candidato = cand_cp
                    break
    if len(cp_candidato) == 5:
        valores['cp'] = cp_candidato
        valores['codigo_postal'] = cp_candidato
    elif not valores.get('cp') and valores.get('codigo_postal'):
        valores['cp'] = valores['codigo_postal']
    elif not valores.get('codigo_postal') and valores.get('cp'):
        valores['codigo_postal'] = valores['cp']

    campos = {}
    for campo in campos_documento:
        valor = valores.get(campo)
        if valor is not None and not isinstance(valor, str):
            app.logger.error('Tipo de dato inesperado al extraer el campo %s.', campo)
            return jsonify({'error': 'El resultado del escaneo no tiene el formato esperado.'}), 502
        valor = valor.strip() if isinstance(valor, str) else None
        if valor and len(valor) > LONGITUD_MAXIMA_CAMPOS_DOCUMENTO.get(campo, 255):
            app.logger.warning('El valor extraído para %s excedió su longitud permitida.', campo)
            valor = None
        if campo == 'fecha_nac' and valor:
            try:
                datetime.strptime(valor, '%Y-%m-%d')
            except ValueError:
                app.logger.warning('La fecha extraída no tiene formato ISO válido.')
                valor = None
        campos[campo] = valor or None

    return jsonify({'campos': campos}), 200


def asegurar_tabla_incidencias(cur):
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS incidencias_empleado (
            id BIGSERIAL PRIMARY KEY,
            registro_id INTEGER NOT NULL REFERENCES registro(id) ON DELETE CASCADE,
            no_empleado VARCHAR(50) NOT NULL,
            tipo VARCHAR(40) NOT NULL,
            motivo TEXT NOT NULL,
            fecha_inicio DATE,
            fecha_reingreso DATE,
            dias SMALLINT CHECK (dias BETWEEN 1 AND 999),
            opcion VARCHAR(20),
            hora TIME,
            motivos JSONB NOT NULL DEFAULT '[]'::jsonb,
            otro_motivo TEXT,
            archivo_nombre TEXT,
            archivo_mime VARCHAR(100),
            archivo_contenido BYTEA,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    for col_sql in (
        "ALTER TABLE incidencias_empleado ADD COLUMN IF NOT EXISTS folio VARCHAR(80)",
        "ALTER TABLE incidencias_empleado ADD COLUMN IF NOT EXISTS qr_vence_at TIMESTAMPTZ",
        "ALTER TABLE incidencias_empleado ADD COLUMN IF NOT EXISTS confirmado BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE incidencias_empleado ADD COLUMN IF NOT EXISTS confirmado_at TIMESTAMPTZ",
        "ALTER TABLE incidencias_empleado ADD COLUMN IF NOT EXISTS confirmado_por VARCHAR(100)",
        "ALTER TABLE incidencias_empleado ADD COLUMN IF NOT EXISTS qr_enviado BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE incidencias_empleado ADD COLUMN IF NOT EXISTS tipo_incapacidad VARCHAR(100)",
    ):
        cur.execute(col_sql)
    cur.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_incidencias_empleado_registro_created
        ON incidencias_empleado (registro_id, created_at, id)
        """
    )


def serializar_incidencia(row):
    hora = row[7]
    res = {
        'id': row[0],
        'type': row[1],
        'motivo': row[2] or '',
        'fecha_inicio': row[3].isoformat() if row[3] else None,
        'fecha_reingreso': row[4].isoformat() if row[4] else None,
        'dias': row[5],
        'opcion': row[6],
        'hora': (
            hora.strftime('%H:%M')
            if hasattr(hora, 'strftime')
            else str(hora)[:5] if hora else None
        ),
        'motivos': row[8] or [],
        'otro_motivo': row[9] or '',
        'archivo_nombre': row[10],
        'createdAt': row[11].isoformat() if row[11] else None,
    }
    if len(row) > 12:
        res.update({
            'folio': row[12] or '',
            'qr_vence_at': row[13].isoformat() if row[13] else None,
            'confirmado': bool(row[14]),
            'confirmado_at': row[15].isoformat() if row[15] else None,
            'confirmado_por': row[16] or '',
            'qr_enviado': bool(row[17]),
            'tipo_incapacidad': row[18] or '',
        })
    return res





@app.route('/api/empleados/<int:registro_id>/incidencias', methods=['GET', 'POST'])
def incidencias_empleado(registro_id):
    if request.method == 'GET':
        try:
            with get_db_connection() as conn:
                with conn.cursor() as cur:
                    asegurar_tabla_incidencias(cur)
                    cur.execute(
                        """
                        SELECT id, tipo, motivo, fecha_inicio, fecha_reingreso,
                               dias, opcion, hora, motivos, otro_motivo, archivo_nombre,
                               created_at, folio, qr_vence_at, COALESCE(confirmado, FALSE),
                               confirmado_at, confirmado_por, COALESCE(qr_enviado, FALSE),
                               tipo_incapacidad
                        FROM incidencias_empleado
                        WHERE registro_id = %s
                        ORDER BY created_at ASC, id ASC
                        """,
                        (registro_id,),
                    )
                    incidencias = [serializar_incidencia(row) for row in cur.fetchall()]
            return jsonify({'incidencias': incidencias}), 200
        except psycopg2.Error as error:
            print(f"Error al consultar incidencias del empleado {registro_id}: {error}")
            return jsonify({'error': 'No se pudieron consultar las incidencias.'}), 500

    datos = request.form.to_dict() if request.form else request.get_json(silent=True)
    if not isinstance(datos, dict):
        return jsonify({'error': 'Se requieren datos de incidencia válidos.'}), 400

    tipo = str(datos.get('tipo') or '').strip()
    if tipo not in {'entrada-salida', 'vacaciones', 'incapacidad', 'suspension', 'carta-suspension', 'indisciplina'}:
        return jsonify({'error': 'El tipo de incidencia no es válido.'}), 400

    try:
        detalles = json.loads(datos.get('detalles') or '{}')
    except (TypeError, ValueError):
        return jsonify({'error': 'Los detalles de la incidencia no tienen un formato válido.'}), 400
    if not isinstance(detalles, dict):
        return jsonify({'error': 'Los detalles de la incidencia deben ser un objeto.'}), 400

    motivo = str(datos.get('motivo') or '').strip()
    if len(motivo) > 1000:
        return jsonify({'error': 'El motivo no puede superar 1000 caracteres.'}), 400
    if tipo in {'entrada-salida', 'suspension', 'carta-suspension'} and not motivo:
        return jsonify({'error': 'El motivo de la incidencia es obligatorio.'}), 400
    if tipo == 'indisciplina':
        categoria = str(detalles.get('categoria') or '').strip()
        otro_motivo = str(detalles.get('otro_motivo') or '').strip()
        if not categoria or (categoria == 'otro' and not otro_motivo):
            return jsonify({'error': 'Selecciona un motivo o especifica otro motivo.'}), 400
        if categoria == 'otro':
            motivo = otro_motivo
        else:
            motivo = categoria
        detalles['otro_motivo'] = otro_motivo

    opcion = None
    hora = None
    motivos = detalles.get('motivos') or []
    if not isinstance(motivos, list) or not all(isinstance(item, str) for item in motivos):
        return jsonify({'error': 'La lista de motivos no es válida.'}), 400
    if tipo == 'entrada-salida':
        opcion = str(detalles.get('opcion') or '').strip()
        hora = str(detalles.get('hora') or '').strip()
        otro_motivo = str(detalles.get('otro_motivo') or '').strip()
        if opcion not in {'entrada', 'salida'}:
            return jsonify({'error': 'Selecciona entrada o salida.'}), 400
        if not motivos and not otro_motivo:
            return jsonify({'error': 'Selecciona un motivo o especifica otro motivo.'}), 400
        try:
            datetime.strptime(hora, '%H:%M')
        except ValueError:
            return jsonify({'error': 'La hora de entrada o salida no es válida.'}), 400
        detalles['otro_motivo'] = otro_motivo

    fecha_inicio = fecha_reingreso = dias = None

    def fecha_payload(valor, nombre):
        if not valor:
            return None
        try:
            return datetime.strptime(str(valor), '%Y-%m-%d').date()
        except ValueError:
            raise ValueError(f'La fecha {nombre} no tiene un formato válido.')

    try:
        fecha_inicio = fecha_payload(datos.get('fecha_inicio'), 'inicial')
        fecha_reingreso = fecha_payload(datos.get('fecha_reingreso'), 'final')
        if tipo == 'entrada-salida':
            fecha_inicio = fecha_inicio or datetime.now().date()
            fecha_reingreso = fecha_inicio
        elif tipo == 'suspension' and (not fecha_inicio or not fecha_reingreso):
            return jsonify({'error': 'Las fechas de suspensión son obligatorias.'}), 400
        elif tipo == 'carta-suspension' and not fecha_inicio:
            return jsonify({'error': 'La fecha de carta compromiso es obligatoria.'}), 400
        elif tipo in {'vacaciones', 'incapacidad'} and (not fecha_inicio or not fecha_reingreso):
            return jsonify({'error': 'Las fechas inicial y final son obligatorias.'}), 400
        if fecha_inicio and fecha_reingreso and fecha_reingreso < fecha_inicio:
            return jsonify({'error': 'La fecha final no puede ser anterior a la inicial.'}), 400
        if fecha_inicio and fecha_reingreso and tipo in {'suspension', 'carta-suspension', 'vacaciones', 'incapacidad'}:
            dias = (fecha_reingreso - fecha_inicio).days + 1
            if tipo in {'suspension', 'carta-suspension'}:
                dias -= 1
            if not 1 <= dias <= 999:
                return jsonify({'error': 'El periodo debe contener entre 1 y 999 días.'}), 400
    except ValueError as error:
        return jsonify({'error': str(error)}), 400

    detalles['dias'] = dias
    enviar_qr = str(datos.get('enviar_qr') or '').strip().lower() in {'1', 'true', 'si', 'yes'}
    tipo_incapacidad = str(datos.get('tipo_incapacidad') or detalles.get('tipo_incapacidad') or '').strip()
    archivo = request.files.get('archivo')
    archivo_nombre = archivo_mime = archivo_contenido = None
    if archivo and archivo.filename:
        archivo_nombre = secure_filename(archivo.filename)
        archivo_extension = os.path.splitext(archivo_nombre)[1].lower()
        tipos_archivo = {
            '.pdf': 'application/pdf',
            '.png': 'image/png',
            '.jpg': 'image/jpeg',
            '.jpeg': 'image/jpeg',
        }
        if archivo_extension not in tipos_archivo:
            return jsonify({'error': 'El archivo debe ser PDF, PNG o JPG.'}), 400
        archivo_contenido = archivo.read(10 * 1024 * 1024 + 1)
        if len(archivo_contenido) > 10 * 1024 * 1024:
            return jsonify({'error': 'El archivo no puede superar 10 MB.'}), 413
        archivo_mime = tipos_archivo[archivo_extension]

    try:
        qr_imagen_base64 = None
        whatsapp_encolado = False
        sin_telefono = False
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                asegurar_tabla_incidencias(cur)
                seguridad_api.asegurar_tabla_whatsapp_cola(cur)
                cur.execute(
                    """
                    SELECT ip.no_empleado, r.nombre_completo, r.tel_movil, r.fotografia_base64
                    FROM registro AS r
                    LEFT JOIN ingresos_puesto AS ip ON ip.registro_id = r.id
                    WHERE r.id = %s
                    ORDER BY ip.id DESC NULLS LAST
                    LIMIT 1
                    """,
                    (registro_id,),
                )
                empleado = cur.fetchone()
                if not empleado:
                    return jsonify({'error': 'No se encontró al empleado.'}), 404
                no_empleado = empleado[0]
                nombre_emp = empleado[1] if len(empleado) > 1 else 'Empleado'
                tel_movil = empleado[2] if len(empleado) > 2 else ''
                foto_b64 = empleado[3] if len(empleado) > 3 else None
                if not no_empleado:
                    return jsonify({'error': 'El empleado no tiene un número de empleado registrado.'}), 409

                folio = None
                qr_vence_at = None
                qr_enviado = False
                if tipo in {'suspension', 'entrada-salida'}:
                    folio = seguridad_api.generar_folio(cur, nombre_emp, str(no_empleado))
                    qr_vence_at = datetime.now(timezone.utc) + timedelta(hours=24)
                    qr_enviado = enviar_qr

                numero_indisciplina = 1
                numero_falta = 0
                accion_falta = str(datos.get('accion_falta') or detalles.get('accion_falta') or '').strip().lower()
                es_falta_injustificada = (
                    tipo == 'indisciplina'
                    and (
                        str(detalles.get('categoria') or '').strip().upper() == 'FALTA INJUSTIFICADA'
                        or motivo.strip().upper() == 'FALTA INJUSTIFICADA'
                    )
                )
                if tipo == 'indisciplina':
                    if es_falta_injustificada:
                        cur.execute(
                            """
                            SELECT COUNT(*)
                            FROM incidencias_empleado
                            WHERE registro_id = %s
                              AND tipo = 'indisciplina'
                              AND UPPER(TRIM(COALESCE(motivo, ''))) = 'FALTA INJUSTIFICADA'
                            """,
                            (registro_id,),
                        )
                        fila_count = cur.fetchone()
                        faltas_previas = int((fila_count[0] if fila_count else 0) or 0)
                        numero_falta = faltas_previas + 1
                        if numero_falta >= 3 and accion_falta not in {'suspension', 'baja'}:
                            return jsonify({
                                'error': 'El empleado acumula 3 o más faltas injustificadas. Selecciona si el aviso es de Suspensión o Baja Confirmada.',
                                'requiere_decision_falta': True,
                                'faltas_previas': faltas_previas,
                            }), 409
                    else:
                        cur.execute(
                            """
                            SELECT COUNT(*)
                            FROM incidencias_empleado
                            WHERE registro_id = %s
                              AND tipo = 'indisciplina'
                            """,
                            (registro_id,),
                        )
                        fila_count = cur.fetchone()
                        indisciplinas_previas = int((fila_count[0] if fila_count else 0) or 0)
                        numero_indisciplina = indisciplinas_previas + 1

                cur.execute(
                    """
                    INSERT INTO incidencias_empleado (
                        registro_id, no_empleado, tipo, motivo, fecha_inicio, fecha_reingreso,
                        dias, opcion, hora, motivos, otro_motivo, archivo_nombre,
                        archivo_mime, archivo_contenido, folio, qr_vence_at, qr_enviado,
                        tipo_incapacidad
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id, tipo, motivo, fecha_inicio, fecha_reingreso,
                              dias, opcion, hora, motivos, otro_motivo, archivo_nombre,
                              created_at, folio, qr_vence_at, COALESCE(confirmado, FALSE),
                              confirmado_at, confirmado_por, COALESCE(qr_enviado, FALSE),
                              tipo_incapacidad
                    """,
                    (
                        registro_id,
                        str(no_empleado),
                        tipo,
                        motivo or tipo,
                        fecha_inicio,
                        fecha_reingreso,
                        dias,
                        opcion,
                        hora or None,
                        json.dumps(motivos, ensure_ascii=False),
                        detalles.get('otro_motivo') or None,
                        archivo_nombre,
                        archivo_mime,
                        archivo_contenido,
                        folio,
                        qr_vence_at,
                        qr_enviado,
                        tipo_incapacidad or None,
                    ),
                )
                incidencia = serializar_incidencia(cur.fetchone())
                sin_telefono = not bool(re.sub(r'\D', '', str(tel_movil or '')))

                if tipo in {'indisciplina', 'carta-suspension', 'vacaciones', 'incapacidad'}:
                    datos_msg = dict(incidencia)
                    if tipo == 'indisciplina':
                        datos_msg['numero_indisciplina'] = numero_indisciplina
                        datos_msg['numero_falta'] = numero_falta
                        datos_msg['accion_falta'] = accion_falta
                        datos_msg['tipo_incidencia'] = 'Indisciplina'
                    msg_wpp = seguridad_api.formatear_mensaje_whatsapp(tipo, nombre_emp, datos_msg)
                    cola_id = seguridad_api.encolar_whatsapp(cur, tel_movil, msg_wpp, incidencia_id=incidencia['id'])
                    whatsapp_encolado = bool(cola_id)
                elif tipo in {'suspension', 'entrada-salida'} and enviar_qr:
                    tipo_label = seguridad_api._etiqueta_tipo_permiso(tipo, opcion)
                    fecha_txt = seguridad_api._fecha_espanol(seguridad_api.ahora_mx())
                    png = seguridad_api.generar_imagen_qr_permiso(
                        nombre_emp, str(no_empleado), tipo_label, fecha_txt, folio, foto_b64
                    )
                    qr_imagen_base64 = base64.b64encode(png).decode('ascii')
                    msg_wpp = seguridad_api.formatear_mensaje_whatsapp(tipo, nombre_emp, incidencia)
                    cola_id = seguridad_api.encolar_whatsapp(
                        cur, tel_movil, msg_wpp, imagen_png=png, incidencia_id=incidencia['id']
                    )
                    whatsapp_encolado = bool(cola_id)
            conn.commit()
        return jsonify({
            'incidencia': incidencia,
            'whatsapp_encolado': whatsapp_encolado,
            'sin_telefono': sin_telefono,
            'qr_imagen_base64': qr_imagen_base64,
        }), 201
    except psycopg2.Error as error:
        print(f"Error al guardar incidencia del empleado {registro_id}: {error}")
        return jsonify({'error': 'No se pudo guardar la incidencia.'}), 500


@app.route('/api/empleados/<int:registro_id>/incidencias/<int:incidencia_id>', methods=['PUT'])
def actualizar_incidencia_empleado(registro_id, incidencia_id):
    datos = request.get_json(silent=True) or {}
    if not isinstance(datos, dict):
        return jsonify({'error': 'Datos no válidos.'}), 400
    motivo = str(datos.get('motivo') or '').strip()
    fecha_inicio_str = str(datos.get('fecha_inicio') or '').strip()
    fecha_reingreso_str = str(datos.get('fecha_reingreso') or '').strip()
    hora_str = str(datos.get('hora') or '').strip()
    opcion_str = str(datos.get('opcion') or '').strip()
    tipo_incapacidad = str(datos.get('tipo_incapacidad') or '').strip()
    otro_motivo = str(datos.get('otro_motivo') or '').strip()
    try:
        fecha_inicio = datetime.strptime(fecha_inicio_str, '%Y-%m-%d').date() if fecha_inicio_str else None
        fecha_reingreso = datetime.strptime(fecha_reingreso_str, '%Y-%m-%d').date() if fecha_reingreso_str else None
        if hora_str:
            datetime.strptime(hora_str, '%H:%M')
    except ValueError:
        return jsonify({'error': 'Formato de fecha u hora no válido.'}), 400

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                asegurar_tabla_incidencias(cur)
                cur.execute(
                    "SELECT tipo, dias FROM incidencias_empleado WHERE id = %s AND registro_id = %s LIMIT 1",
                    (incidencia_id, registro_id),
                )
                actual = cur.fetchone()
                if not actual:
                    return jsonify({'error': 'La incidencia no existe.'}), 404
                tipo_actual, dias_actual = actual
                if fecha_inicio and fecha_reingreso and tipo_actual in {'suspension', 'carta-suspension', 'vacaciones', 'incapacidad'}:
                    if fecha_reingreso < fecha_inicio:
                        return jsonify({'error': 'La fecha final no puede ser anterior a la inicial.'}), 400
                    dias_actual = (fecha_reingreso - fecha_inicio).days + 1
                    if tipo_actual in {'suspension', 'carta-suspension'}:
                        dias_actual -= 1
                    dias_actual = max(1, min(dias_actual, 999))

                cur.execute(
                    """
                    UPDATE incidencias_empleado
                    SET motivo = COALESCE(NULLIF(%s, ''), motivo),
                        fecha_inicio = COALESCE(%s, fecha_inicio),
                        fecha_reingreso = COALESCE(%s, fecha_reingreso),
                        dias = %s,
                        hora = COALESCE(%s, hora),
                        opcion = COALESCE(NULLIF(%s, ''), opcion),
                        otro_motivo = %s,
                        tipo_incapacidad = COALESCE(NULLIF(%s, ''), tipo_incapacidad)
                    WHERE id = %s AND registro_id = %s
                    RETURNING id, tipo, motivo, fecha_inicio, fecha_reingreso,
                              dias, opcion, hora, motivos, otro_motivo, archivo_nombre,
                              created_at, folio, qr_vence_at, COALESCE(confirmado, FALSE),
                              confirmado_at, confirmado_por, COALESCE(qr_enviado, FALSE),
                              tipo_incapacidad
                    """,
                    (
                        motivo,
                        fecha_inicio,
                        fecha_reingreso,
                        dias_actual,
                        hora_str or None,
                        opcion_str,
                        otro_motivo or None,
                        tipo_incapacidad,
                        incidencia_id,
                        registro_id,
                    ),
                )
                incidencia = serializar_incidencia(cur.fetchone())
            conn.commit()
        return jsonify({'incidencia': incidencia}), 200
    except psycopg2.Error as error:
        print(f"Error al actualizar incidencia {incidencia_id}: {error}")
        return jsonify({'error': 'No se pudo actualizar la incidencia.'}), 500


@app.route('/api/empleados/<int:registro_id>/incidencias/<int:incidencia_id>', methods=['DELETE'])
def eliminar_incidencia_empleado(registro_id, incidencia_id):
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                asegurar_tabla_incidencias(cur)
                cur.execute(
                    """
                    DELETE FROM incidencias_empleado
                    WHERE id = %s
                      AND registro_id = %s
                    RETURNING id
                    """,
                    (incidencia_id, registro_id),
                )
                eliminada = cur.fetchone()
            conn.commit()
        if not eliminada:
            return jsonify({
                'error': 'La incidencia no existe o no se puede eliminar.'
            }), 409
        return jsonify({'ok': True}), 200
    except psycopg2.Error as error:
        print(f"Error al eliminar incidencia {incidencia_id}: {error}")
        return jsonify({'error': 'No se pudo eliminar la incidencia.'}), 500


@app.route('/api/empleados/<int:registro_id>/incidencias/<int:incidencia_id>/archivo', methods=['GET'])
def descargar_archivo_incidencia(registro_id, incidencia_id):
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT archivo_nombre, archivo_mime, archivo_contenido
                    FROM incidencias_empleado
                    WHERE id = %s AND registro_id = %s
                    """,
                    (incidencia_id, registro_id),
                )
                archivo = cur.fetchone()
        if not archivo or not archivo[2]:
            return jsonify({'error': 'El archivo de la incidencia no existe.'}), 404
        return send_file(
            BytesIO(bytes(archivo[2])),
            as_attachment=True,
            download_name=secure_filename(archivo[0] or 'archivo-incidencia'),
            mimetype=archivo[1] or 'application/octet-stream',
        )
    except psycopg2.Error as error:
        print(f"Error al consultar el archivo de incidencia {incidencia_id}: {error}")
        return jsonify({'error': 'No se pudo consultar el archivo de la incidencia.'}), 500


DEFAULT_DOCS_ROOT = os.getenv(
    "EMPLOYEE_DOCS_ROOT",
    os.path.abspath(os.path.join(os.path.dirname(__file__), "uploads")),
)


def obtener_directorio_empresa(empresa):
    configured_root = app.config.get("UPLOAD_ROOT") or DEFAULT_DOCS_ROOT
    texto = (empresa or '').strip().upper()
    if 'KRONOS' in texto:
        override = os.getenv("KRONOS_DOCS_DIR")
        if override:
            return asegurar_directorio(os.path.abspath(override))
        return asegurar_directorio(os.path.abspath(os.path.join(configured_root, "KRONOS")))

    override = os.getenv("CHEONG_WOON_DOCS_DIR")
    if override:
        return asegurar_directorio(os.path.abspath(override))
    return asegurar_directorio(os.path.abspath(os.path.join(configured_root, "CHEONG_WOON")))

DOC_FILENAME_KEYS = {
    'ine': 'INE',
    'comprobante_domicilio': 'COMPROBANTE_DOMICILIO',
    'acta_nacimiento': 'ACTA_NACIMIENTO',
    'curp_doc': 'CURP',
    'rfc_doc': 'RFC',
    'nss_doc': 'NSS',
    'comprobante_estudios': 'COMPROBANTE_ESTUDIOS',
    'infonavit_doc': 'INFONAVIT',
    'carta_autorizacion': 'CARTA_AUTORIZACION',
    'contrato_firmado': 'CONTRATO_FIRMADO',
    'evaluacion': 'EVALUACION',
}

DOC_ALLOWED_MIME_TYPES = {
    'application/pdf',
    'image/png',
    'image/jpeg',
    'image/jpg',
    'image/webp',
}

def normalizar_empresa(empresa):
    texto = (empresa or '').strip().upper()
    if 'KRONOS' in texto:
        return 'KRONOS', obtener_directorio_empresa(texto)
    return 'CHEONG WOON', obtener_directorio_empresa(texto)


def limpiar_fragmento(texto):
    valor = (texto or '').strip().upper()
    valor = re.sub(r'[^A-Z0-9]+', '_', valor)
    valor = re.sub(r'_+', '_', valor).strip('_')
    return valor or 'SIN_DATO'


def extension_desde_nombre(nombre_archivo):
    _, extension = os.path.splitext(nombre_archivo or '')
    return extension.lower() if extension else '.dat'


def construir_nombre_documento(curp, empresa, doc_key, original_filename):
    empresa_normalizada, _ = normalizar_empresa(empresa)
    curp_texto = limpiar_fragmento(curp)
    empresa_texto = limpiar_fragmento(empresa_normalizada)
    doc_texto = DOC_FILENAME_KEYS.get(doc_key, limpiar_fragmento(doc_key))
    extension = extension_desde_nombre(original_filename)

    return f"{curp_texto}-{empresa_texto}-{doc_texto}{extension}"


def asegurar_directorio(directorio):
    directorio = os.path.abspath(directorio)
    try:
        os.makedirs(directorio, exist_ok=True)
        app.config["UPLOAD_ROOT"] = os.path.dirname(directorio)
        return directorio
    except OSError:
        fallback_candidates = []
        env_candidates = [os.getenv("EMPLOYEE_DOCS_ROOT"), os.getenv("TMPDIR"), os.getenv("TEMP"), os.getenv("TMP")]
        for value in env_candidates:
            if value:
                fallback_candidates.append(os.path.abspath(value))
        fallback_candidates.append(os.path.abspath(os.path.join(tempfile.gettempdir(), "prueba-rh-uploads")))

        for candidate in fallback_candidates:
            try:
                os.makedirs(candidate, exist_ok=True)
                if directorio != candidate:
                    subdir = os.path.basename(directorio)
                    if subdir and subdir.lower() != "uploads":
                        fallback_dir = os.path.join(candidate, subdir)
                        os.makedirs(fallback_dir, exist_ok=True)
                        app.config["UPLOAD_ROOT"] = candidate
                        return fallback_dir
                app.config["UPLOAD_ROOT"] = candidate
                return candidate
            except OSError:
                continue

        fallback_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "uploads"))
        os.makedirs(fallback_dir, exist_ok=True)
        app.config["UPLOAD_ROOT"] = os.path.dirname(fallback_dir)
        return fallback_dir


def buscar_documentos(curp, empresa):
    curp_texto = limpiar_fragmento(curp)
    empresa_texto = limpiar_fragmento(normalizar_empresa(empresa)[0])
    base_dir = asegurar_directorio(obtener_directorio_empresa(empresa))
    if not os.path.isdir(base_dir):
        return {}

    documentos = {}
    prefijo = f"{curp_texto}-{empresa_texto}-"

    for file_name in os.listdir(base_dir):
        nombre_upper = file_name.upper()
        if not nombre_upper.startswith(prefijo):
            continue

        nombre_base, _ = os.path.splitext(file_name)
        parte_concepto = nombre_base[len(prefijo):]
        doc_key = None
        for key, value in DOC_FILENAME_KEYS.items():
            if value == parte_concepto:
                doc_key = key
                break

        if not doc_key:
            continue

        documentos[doc_key] = {
            'fileName': file_name,
            'previewUrl': f"/api/documentos/{empresa_texto}/{file_name}",
        }

    return documentos


def asegurar_columna_documentos(cur):
    cur.execute("ALTER TABLE registro ADD COLUMN IF NOT EXISTS documentos_papeleria TEXT")


def asegurar_columna_nombre_completo(cur):
    cur.execute("ALTER TABLE registro ADD COLUMN IF NOT EXISTS nombre_completo VARCHAR(100)")
    cur.execute("ALTER TABLE registro ADD COLUMN IF NOT EXISTS numero_temporal VARCHAR(50)")
    columnas = obtener_columnas(cur, 'registro')
    campos_nombre_separados = {'nombre', 'apellido_paterno', 'apellido_materno'}
    if campos_nombre_separados.issubset(columnas):
        cur.execute(
            """
            UPDATE registro
            SET nombre_completo = NULLIF(
                TRIM(CONCAT_WS(
                    ' ',
                    NULLIF(BTRIM(nombre), ''),
                    NULLIF(BTRIM(apellido_paterno), ''),
                    NULLIF(BTRIM(apellido_materno), '')
                )),
                ''
            )
            WHERE NULLIF(BTRIM(nombre_completo), '') IS NULL
            """
        )


def asegurar_esquema_ingresos_puesto(cur):
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS ingresos_puesto (
            id SERIAL PRIMARY KEY,
            nombre_candidato VARCHAR(100),
            empresa VARCHAR(150),
            no_empleado VARCHAR(50),
            personal VARCHAR(100),
            puesto VARCHAR(150),
            area VARCHAR(150),
            turno VARCHAR(50),
            salario VARCHAR(50),
            pago VARCHAR(50),
            registro_id INTEGER REFERENCES registro(id) ON DELETE CASCADE
        )
        """
    )
    cur.execute(
        """
        ALTER TABLE ingresos_puesto
        ADD COLUMN IF NOT EXISTS registro_id INTEGER REFERENCES registro(id) ON DELETE CASCADE
        """
    )


def parsear_documentos_papeleria(raw_value):
    if not raw_value:
        return {}
    if isinstance(raw_value, dict):
        return raw_value

    try:
        parsed = json.loads(raw_value)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def resolver_registro_para_documentos(cur, registro_id=None, curp=None, empresa=None):
    if registro_id:
        try:
            rid = int(str(registro_id).strip())
            cur.execute("SELECT id FROM registro WHERE id = %s LIMIT 1", (rid,))
            row = cur.fetchone()
            return row[0] if row else None
        except (TypeError, ValueError):
            return None

    curp_texto = (curp or '').strip().upper()
    if not curp_texto:
        return None

    empresa_texto = limpiar_fragmento(normalizar_empresa(empresa or '')[0]) if empresa else ''
    if empresa_texto:
        cur.execute(
            """
            SELECT r.id
            FROM registro r
            LEFT JOIN ingresos_puesto ip ON ip.registro_id = r.id
            WHERE UPPER(COALESCE(r.curp, '')) = %s
              AND UPPER(REPLACE(COALESCE(ip.empresa, ''), ' ', '_')) = %s
            ORDER BY r.id DESC
            LIMIT 1
            """,
            (curp_texto, empresa_texto),
        )
        row = cur.fetchone()
        if row:
            return row[0]

    cur.execute(
        """
        SELECT id
        FROM registro
        WHERE UPPER(COALESCE(curp, '')) = %s
        ORDER BY id DESC
        LIMIT 1
        """,
        (curp_texto,),
    )
    row = cur.fetchone()
    return row[0] if row else None


def obtener_curp_empresa_para_registro(cur, registro_id):
    cur.execute(
        """
        SELECT r.curp, COALESCE(ip.empresa, '')
        FROM registro r
        LEFT JOIN ingresos_puesto ip ON ip.registro_id = r.id
        WHERE r.id = %s
        ORDER BY ip.id DESC NULLS LAST
        LIMIT 1
        """,
        (registro_id,),
    )
    row = cur.fetchone()
    if not row:
        return '', ''
    return (row[0] or '').strip(), (row[1] or '').strip()


def leer_documentos_papeleria(cur, registro_id):
    cur.execute("SELECT documentos_papeleria FROM registro WHERE id = %s LIMIT 1", (registro_id,))
    row = cur.fetchone()
    return parsear_documentos_papeleria(row[0] if row else None)


def serializar_documentos_para_respuesta(registro_id, documentos_guardados):
    documentos = {}
    for doc_key, doc_data in (documentos_guardados or {}).items():
        if doc_key not in DOC_FILENAME_KEYS or not isinstance(doc_data, dict):
            continue
        if not doc_data.get('base64Content'):
            continue
        documentos[doc_key] = {
            'fileName': doc_data.get('fileName') or '',
            'mimeType': doc_data.get('mimeType') or 'application/octet-stream',
            'previewUrl': f"/api/documentos-db/{registro_id}/{doc_key}",
        }
    return documentos

def obtener_ruta_documento(empresa, file_name):
    _, base_dir = normalizar_empresa(empresa)
    return os.path.join(base_dir, file_name)


def get_db_connection():
    host = os.getenv("POSTGRES_HOST", "postgres")
    if host == "postgres" and not os.path.exists("/.dockerenv"):
        host = "localhost"

    return psycopg2.connect(
        host=host,
        port=os.getenv("POSTGRES_PORT", "5432"),
        database=os.getenv("POSTGRES_DB", "rh_system"),
        user=os.getenv("POSTGRES_USER", "rh_app"),
        password=os.getenv("POSTGRES_PASSWORD", "S1s73m4s!"),
        options="-c lc_messages=C",
    )


def asegurar_tabla_usuarios_acceso(cur):
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS usuarios_acceso (
            id SERIAL PRIMARY KEY,
            usuario VARCHAR(100) NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            permisos JSONB NOT NULL DEFAULT '[]'::jsonb,
            nombre_notificacion VARCHAR(150),
            telefono_notificacion VARCHAR(30),
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
def normalizar_permisos(permisos):
    permitidos = {'admin', 'reclutamiento', 'notificaciones', 'seguridad'}
    if not isinstance(permisos, list):
        return []
    permisos_normalizados = [
        'admin' if permiso.strip().lower() == 'recursos_humanos' else permiso.strip().lower()
        for permiso in permisos if isinstance(permiso, str)
    ]
    return list(dict.fromkeys(permiso for permiso in permisos_normalizados if permiso in permitidos))


def usuario_acceso_dict(row):
    permisos = row[3] if isinstance(row[3], list) else json.loads(row[3] or '[]')
    return {
        'id': row[0],
        'usuario': row[1],
        'permisos': normalizar_permisos(permisos),
        'nombre_notificacion': row[4] or '',
        'telefono_notificacion': row[5] or '',
    }


def origen_es_mismo_host():
    origen = request.headers.get('Origin')
    if not origen:
        return True

    try:
        url_origen = urlsplit(origen)
        url_solicitud = urlsplit(f'//{request.host}')
        return bool(
            url_origen.hostname
            and url_solicitud.hostname
            and url_origen.hostname.casefold() == url_solicitud.hostname.casefold()
            and url_origen.port == url_solicitud.port
            and url_origen.scheme in {'http', 'https'}
        )
    except ValueError:
        return False


def solicitud_acceso_es_segura():
    origen = request.headers.get('Origin', '')
    esquema = urlsplit(origen).scheme if origen else request.scheme
    host = urlsplit(f'//{request.host}').hostname
    if esquema == 'https' or request.is_secure:
        return True
    if str(os.getenv('AUTH_COOKIE_SECURE', '0')).strip() != '1':
        return True
    return host in {'localhost', '127.0.0.1', '::1'}


def admin_acceso_requerido(funcion):
    @wraps(funcion)
    def wrapper(*args, **kwargs):
        usuario = getattr(g, 'usuario', None)
        if not usuario:
            return jsonify({'error': 'Se requiere iniciar sesión.'}), 401
        if 'admin' not in usuario['permisos']:
            return jsonify({'error': 'Se requiere permiso de administrador.'}), 403
        if request.method in {'POST', 'PUT', 'PATCH', 'DELETE'} and not origen_es_mismo_host():
            return jsonify({'error': 'Origen no permitido.'}), 403
        g.usuario_acceso = usuario
        return funcion(*args, **kwargs)

    return wrapper


def contrasena_valida(password):
    return isinstance(password, str) and 6 <= len(password) <= 256


@app.route('/api/access-users', methods=['GET'])
@admin_acceso_requerido
def listar_usuarios_acceso():
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                asegurar_tabla_usuarios_acceso(cur)
                cur.execute(
                    """
                    SELECT id, usuario, NULL, permisos,
                           nombre_notificacion, telefono_notificacion
                    FROM usuarios_acceso
                    ORDER BY usuario
                    """
                )
                usuarios = [usuario_acceso_dict(row) for row in cur.fetchall()]
            conn.commit()
        return jsonify({'usuarios': usuarios})
    except Exception as error:
        app.logger.exception('No se pudieron consultar las cuentas de acceso.')
        return jsonify({'error': 'No se pudieron consultar las cuentas de acceso.'}), 500


@app.route('/api/access-users', methods=['POST'])
@admin_acceso_requerido
def crear_usuario_acceso():
    datos = request.get_json(silent=True) or {}
    usuario = str(datos.get('usuario', '')).strip()
    password = datos.get('password', '')
    permisos = normalizar_permisos(datos.get('permisos'))

    if not usuario or len(usuario) > 100 or not contrasena_valida(password) or not permisos:
        return jsonify({'error': 'Usuario, contraseña y al menos un permiso son obligatorios.'}), 400

    nombre_notificacion = str(datos.get('nombre_notificacion', '')).strip() if 'notificaciones' in permisos else ''
    telefono_notificacion = str(datos.get('telefono_notificacion', '')).strip() if 'notificaciones' in permisos else ''
    if 'notificaciones' in permisos and (not nombre_notificacion or not telefono_notificacion):
        return jsonify({'error': 'Nombre y teléfono son obligatorios para Notificaciones.'}), 400

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                asegurar_tabla_usuarios_acceso(cur)
                cur.execute(
                    'SELECT 1 FROM usuarios_acceso WHERE LOWER(usuario) = LOWER(%s) LIMIT 1',
                    (usuario,),
                )
                if cur.fetchone():
                    return jsonify({'error': 'Ese usuario ya está registrado.'}), 409
                cur.execute(
                    """
                    INSERT INTO usuarios_acceso (
                        usuario, password_hash, permisos,
                        nombre_notificacion, telefono_notificacion
                    ) VALUES (%s, %s, %s::jsonb, %s, %s)
                    RETURNING id, usuario, NULL, permisos,
                              nombre_notificacion, telefono_notificacion
                    """,
                    (usuario, generate_password_hash(password), json.dumps(permisos),
                     nombre_notificacion, telefono_notificacion),
                )
                creado = usuario_acceso_dict(cur.fetchone())
            conn.commit()
        return jsonify(creado), 201
    except psycopg2.IntegrityError:
        return jsonify({'error': 'Ese usuario ya está registrado.'}), 409
    except Exception:
        app.logger.exception('No se pudo crear la cuenta de acceso.')
        return jsonify({'error': 'No se pudo crear la cuenta de acceso.'}), 500


@app.route('/api/access-users/import', methods=['POST'])
@admin_acceso_requerido
def importar_usuarios_acceso():
    datos = request.get_json(silent=True) or {}
    usuarios = datos.get('usuarios')
    if not isinstance(usuarios, list) or not usuarios or len(usuarios) > 100:
        return jsonify({'error': 'Selecciona entre 1 y 100 cuentas para migrar.'}), 400

    usuarios_normalizados = []
    nombres_vistos = set()
    for item in usuarios:
        if not isinstance(item, dict):
            return jsonify({'error': 'La lista contiene una cuenta no válida.'}), 400
        usuario = str(item.get('usuario', '')).strip()
        password = item.get('password', '')
        permisos = normalizar_permisos(item.get('permisos'))
        nombre_notificacion = str(item.get('nombre_notificacion', '')).strip() if 'notificaciones' in permisos else ''
        telefono_notificacion = str(item.get('telefono_notificacion', '')).strip() if 'notificaciones' in permisos else ''

        if not usuario or len(usuario) > 100 or not contrasena_valida(password) or not permisos:
            return jsonify({'error': 'Una cuenta migrada no tiene usuario, contraseña o permisos válidos.'}), 400
        nombre_normalizado = usuario.casefold()
        if nombre_normalizado in nombres_vistos:
            return jsonify({'error': f'La lista contiene el usuario duplicado {usuario}.'}), 400
        nombres_vistos.add(nombre_normalizado)
        if 'notificaciones' in permisos and (not nombre_notificacion or not telefono_notificacion):
            return jsonify({'error': f'La cuenta {usuario} requiere nombre y teléfono de notificación.'}), 400
        usuarios_normalizados.append((
            usuario,
            password,
            json.dumps(permisos),
            nombre_notificacion,
            telefono_notificacion,
        ))

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                asegurar_tabla_usuarios_acceso(cur)
                nombres = [item[0] for item in usuarios_normalizados]
                cur.execute(
                    'SELECT usuario FROM usuarios_acceso WHERE LOWER(usuario) = ANY(%s)',
                    ([nombre.casefold() for nombre in nombres],),
                )
                duplicados = [row[0] for row in cur.fetchall()]
                if duplicados:
                    return jsonify({
                        'error': 'Ya existen cuentas con estos nombres; no se migró ninguna: '
                                 + ', '.join(duplicados),
                    }), 409
                cur.executemany(
                    """
                    INSERT INTO usuarios_acceso (
                        usuario, password_hash, permisos,
                        nombre_notificacion, telefono_notificacion
                    ) VALUES (%s, %s, %s::jsonb, %s, %s)
                    """,
                    [
                        (usuario, generate_password_hash(password), permisos,
                         nombre_notificacion, telefono_notificacion)
                        for usuario, password, permisos, nombre_notificacion, telefono_notificacion
                        in usuarios_normalizados
                    ],
                )
            conn.commit()
        return jsonify({'ok': True, 'imported': len(usuarios_normalizados)}), 201
    except psycopg2.IntegrityError:
        return jsonify({'error': 'No se migró ninguna cuenta porque hubo un usuario duplicado.'}), 409
    except Exception:
        app.logger.exception('No se pudieron migrar las cuentas del navegador.')
        return jsonify({'error': 'No se pudieron migrar las cuentas del navegador.'}), 500


@app.route('/api/access-users/<int:usuario_id>', methods=['PUT'])
@admin_acceso_requerido
def actualizar_usuario_acceso(usuario_id):
    datos = request.get_json(silent=True) or {}
    usuario = str(datos.get('usuario', '')).strip()
    password = datos.get('password', '')
    permisos = normalizar_permisos(datos.get('permisos'))

    if not usuario or len(usuario) > 100 or not permisos:
        return jsonify({'error': 'Usuario y al menos un permiso son obligatorios.'}), 400
    if password and not contrasena_valida(password):
        return jsonify({'error': 'La contraseña debe tener entre 6 y 256 caracteres.'}), 400

    nombre_notificacion = str(datos.get('nombre_notificacion', '')).strip() if 'notificaciones' in permisos else ''
    telefono_notificacion = str(datos.get('telefono_notificacion', '')).strip() if 'notificaciones' in permisos else ''
    if 'notificaciones' in permisos and (not nombre_notificacion or not telefono_notificacion):
        return jsonify({'error': 'Nombre y teléfono son obligatorios para Notificaciones.'}), 400

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                asegurar_tabla_usuarios_acceso(cur)
                cur.execute(
                    'SELECT permisos FROM usuarios_acceso WHERE id = %s FOR UPDATE',
                    (usuario_id,),
                )
                existente = cur.fetchone()
                if not existente:
                    return jsonify({'error': 'Usuario no encontrado.'}), 404

                permisos_anteriores = normalizar_permisos(
                    existente[0] if isinstance(existente[0], list) else json.loads(existente[0] or '[]')
                )
                if (
                    usuario_id == g.usuario_acceso['id']
                    and 'admin' in permisos_anteriores
                    and 'admin' not in permisos
                ):
                    return jsonify({'error': 'No puedes quitarte tu propio acceso de administrador.'}), 400

                if 'admin' in permisos_anteriores and 'admin' not in permisos:
                    cur.execute(
                        "SELECT COUNT(*) FROM usuarios_acceso WHERE permisos @> '[\"admin\"]'::jsonb"
                    )
                    if cur.fetchone()[0] <= 1:
                        return jsonify({'error': 'No se puede quitar el último acceso de administrador.'}), 400

                cur.execute(
                        """
                        SELECT 1 FROM usuarios_acceso
                        WHERE LOWER(usuario) = LOWER(%s) AND id <> %s
                        LIMIT 1
                        """,
                        (usuario, usuario_id),
                )
                if cur.fetchone():
                        return jsonify({'error': 'Ese usuario ya está registrado.'}), 409

                if password:
                    cur.execute(
                        """UPDATE usuarios_acceso
                           SET usuario = %s, password_hash = %s, permisos = %s::jsonb,
                               nombre_notificacion = %s,
                               telefono_notificacion = %s, updated_at = CURRENT_TIMESTAMP
                           WHERE id = %s
                           RETURNING id, usuario, NULL, permisos,
                                     nombre_notificacion, telefono_notificacion""",
                        (usuario, generate_password_hash(password), json.dumps(permisos),
                         nombre_notificacion, telefono_notificacion, usuario_id),
                    )
                else:
                    cur.execute(
                        """UPDATE usuarios_acceso
                          SET usuario = %s, permisos = %s::jsonb,
                               nombre_notificacion = %s, telefono_notificacion = %s,
                               updated_at = CURRENT_TIMESTAMP
                           WHERE id = %s
                          RETURNING id, usuario, NULL, permisos,
                                     nombre_notificacion, telefono_notificacion""",
                        (usuario, json.dumps(permisos), nombre_notificacion,
                         telefono_notificacion, usuario_id),
                    )
                actualizado = cur.fetchone()
            conn.commit()
        if not actualizado:
            return jsonify({'error': 'Usuario no encontrado.'}), 404
        return jsonify(usuario_acceso_dict(actualizado))
    except psycopg2.IntegrityError:
        return jsonify({'error': 'Ese usuario ya está registrado.'}), 409
    except Exception:
        app.logger.exception('No se pudo actualizar la cuenta de acceso.')
        return jsonify({'error': 'No se pudo actualizar la cuenta de acceso.'}), 500


@app.route('/api/access-users/<int:usuario_id>', methods=['DELETE'])
@admin_acceso_requerido
def eliminar_usuario_acceso(usuario_id):
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                asegurar_tabla_usuarios_acceso(cur)
                cur.execute(
                    'SELECT permisos FROM usuarios_acceso WHERE id = %s FOR UPDATE',
                    (usuario_id,),
                )
                existente = cur.fetchone()
                if not existente:
                    return jsonify({'error': 'Usuario no encontrado.'}), 404
                permisos = normalizar_permisos(
                    existente[0] if isinstance(existente[0], list) else json.loads(existente[0] or '[]')
                )
                if usuario_id == g.usuario_acceso['id']:
                    return jsonify({'error': 'No puedes eliminar tu propio acceso.'}), 400
                if 'admin' in permisos:
                    cur.execute(
                        "SELECT COUNT(*) FROM usuarios_acceso WHERE permisos @> '[\"admin\"]'::jsonb"
                    )
                    if cur.fetchone()[0] <= 1:
                        return jsonify({'error': 'No se puede eliminar el último acceso de administrador.'}), 400
                cur.execute('DELETE FROM usuarios_acceso WHERE id = %s', (usuario_id,))
                eliminado = cur.rowcount
            conn.commit()
        if not eliminado:
            return jsonify({'error': 'Usuario no encontrado.'}), 404
        return jsonify({'ok': True})
    except Exception:
        app.logger.exception('No se pudo eliminar la cuenta de acceso.')
        return jsonify({'error': 'No se pudo eliminar la cuenta de acceso.'}), 500


@app.route('/api/auth/login', methods=['POST'])
def iniciar_sesion_acceso():
    if not origen_es_mismo_host():
        return jsonify({'error': 'Origen no permitido.'}), 403
    if not solicitud_acceso_es_segura():
        return jsonify({'error': 'Inicia sesión mediante HTTPS para proteger tus credenciales.'}), 400
    datos = request.get_json(silent=True) or {}
    usuario = str(datos.get('usuario', '')).strip()
    password = datos.get('password', '')

    if not usuario or not password:
        return jsonify({'error': 'Usuario y contraseña son obligatorios.'}), 400

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                asegurar_esquema_sesion(cur)
                sembrar_admin_inicial(cur)
                cur.execute(
                    """SELECT id, usuario, password_hash, permisos,
                              nombre_notificacion, telefono_notificacion
                       FROM usuarios_acceso WHERE usuario = %s LIMIT 1""",
                    (usuario,),
                )
                encontrado = cur.fetchone()
            conn.commit()
        if not encontrado or not check_password_hash(encontrado[2], password):
            return jsonify({'error': 'Usuario o contraseña incorrectos.'}), 401
        token = auth.emitir_token(encontrado[0], encontrado[2], auth.CANAL_WEB)
        cuerpo = usuario_acceso_dict(encontrado)
        cuerpo['token'] = token
        cuerpo['expira_en_minutos'] = auth.MINUTOS_POR_CANAL[auth.CANAL_WEB]
        response = auth.poner_cookie_sesion(jsonify(cuerpo), token)
        response.headers['Cache-Control'] = 'no-store'
        return response
    except Exception as error:
        app.logger.exception('No se pudo iniciar sesión.')
        return jsonify({'error': 'No se pudo iniciar sesión.'}), 500


@app.route('/api/auth/logout', methods=['POST'])
def cerrar_sesion_acceso():
    return auth.borrar_cookie_sesion(jsonify({'ok': True}))


@app.route('/api/auth/me', methods=['GET'])
def sesion_actual():
    usuario = g.usuario
    if not usuario:
        return jsonify({'error': 'Se requiere iniciar sesión.'}), 401
    response = jsonify(usuario)
    response.headers['Cache-Control'] = 'no-store'
    return response


def asegurar_esquema_sesion(cur):
    auth.asegurar_esquema_auth(cur, asegurar_tabla_usuarios_acceso)


def sembrar_admin_inicial(cur):
    """Si no hay ninguna cuenta, crea la de ADMIN_INICIAL_USUARIO/ADMIN_INICIAL_PASSWORD."""
    usuario = (os.getenv('ADMIN_INICIAL_USUARIO') or '').strip()
    password = (os.getenv('ADMIN_INICIAL_PASSWORD') or '').strip()
    if not usuario or len(password) < 8:
        return
    cur.execute('SELECT EXISTS (SELECT 1 FROM usuarios_acceso)')
    if cur.fetchone()[0]:
        return
    cur.execute(
        """INSERT INTO usuarios_acceso (usuario, password_hash, permisos)
           VALUES (%s, %s, '["admin"]'::jsonb) ON CONFLICT (usuario) DO NOTHING""",
        (usuario, generate_password_hash(password)),
    )
    app.logger.warning('Se creó la cuenta inicial %s; cambia su contraseña.', usuario)


def obtener_columnas(cur, tabla):
    cur.execute(
        """
        SELECT column_name
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = %s
        """,
        (tabla,),
    )
    return {row[0] for row in cur.fetchall()}


def obtener_empleado_dict(cur, registro_id):
    cols_registro = obtener_columnas(cur, 'registro')
    if 'procedencia' not in cols_registro:
        cur.execute("ALTER TABLE registro ADD COLUMN IF NOT EXISTS procedencia VARCHAR(150)")
        cols_registro = obtener_columnas(cur, 'registro')
    if 'nombre_completo' not in cols_registro or 'numero_temporal' not in cols_registro:
        asegurar_columna_nombre_completo(cur)
        cols_registro = obtener_columnas(cur, 'registro')

    cur.execute("SELECT to_regclass('public.chatbot_credenciales')")
    reg_chatbot = cur.fetchone()
    if not reg_chatbot or not reg_chatbot[0]:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS chatbot_credenciales (
                registro_id INTEGER PRIMARY KEY REFERENCES registro(id) ON DELETE CASCADE,
                contrasena TEXT NOT NULL,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

    fecha_col = None
    for candidato in ('fecha_ingreso', 'fecha_registro', 'created_at', 'fecha_alta'):
        if candidato in cols_registro:
            fecha_col = candidato
            break

    fecha_select = f"r.{fecha_col} AS fecha_ingreso" if fecha_col else "NULL::timestamp AS fecha_ingreso"
    fotografia_select = "r.fotografia_base64 AS fotografia_base64" if 'fotografia_base64' in cols_registro else "NULL::text AS fotografia_base64"
    procedencia_select = "r.procedencia AS procedencia" if 'procedencia' in cols_registro else "NULL::text AS procedencia"

    cur.execute(
        f"""
        SELECT
            r.id,
            r.nombre_completo,
            r.fecha_nacimiento,
            r.edad,
            r.genero,
            r.estado_civil,
            r.nacionalidad,
            {procedencia_select},
            r.curp,
            r.rfc,
            r.nss,
            r.tel_movil,
            r.correo,
            r.codigo_postal,
            r.colonia,
            r.calle,
            r.num_ext,
            r.num_int,
            r.municipio,
            r.estado,
            r.nombre_emergencia,
            r.parentesco_emergencia,
            r.telefono_emergencia,
            r.firma_archivo,
            {fotografia_select},
            {fecha_select},
            ip.empresa,
            ip.no_empleado,
            ip.personal,
            ip.puesto,
            ip.area,
            ip.turno,
            ip.salario,
            ip.pago,
            cc.contrasena
        FROM registro r
        LEFT JOIN ingresos_puesto ip ON ip.registro_id = r.id
        LEFT JOIN chatbot_credenciales cc ON cc.registro_id = r.id
        WHERE r.id = %s
        LIMIT 1
        """,
        (registro_id,),
    )
    row = cur.fetchone()

    if not row:
        return None

    return {
        'registro_id': row[0],
        'nombre_completo': row[1],
        'fecha_nacimiento': row[2].strftime('%Y-%m-%d') if hasattr(row[2], 'strftime') else (str(row[2]) if row[2] else None),
        'edad': row[3],
        'genero': row[4],
        'estado_civil': row[5],
        'nacionalidad': row[6],
        'procedencia': row[7],
        'curp': row[8],
        'rfc': row[9],
        'nss': row[10],
        'tel_movil': row[11],
        'correo': row[12],
        'codigo_postal': row[13],
        'colonia': row[14],
        'calle': row[15],
        'num_ext': row[16],
        'num_int': row[17],
        'municipio': row[18],
        'estado': row[19],
        'nombre_emergencia': row[20],
        'parentesco_emergencia': row[21],
        'telefono_emergencia': row[22],
        'firma_archivo': row[23],
        'fotografia_base64': row[24],
        'fecha_ingreso': row[25].strftime('%Y-%m-%d') if hasattr(row[25], 'strftime') else (str(row[25]) if row[25] else None),
        'empresa': row[26],
        'no_empleado': row[27],
        'personal': row[28],
        'puesto': row[29],
        'area': row[30],
        'turno': row[31],
        'salario': row[32],
        'pago': row[33],
        'contrasena_chatbot': row[34],
    }

def separar_numeracion(valor):
    texto = (valor or '').strip()
    if not texto:
        return None, None

    if '/' in texto:
        parte_ext, parte_int = texto.split('/', 1)
        return parte_ext.strip() or None, parte_int.strip() or None

    return texto, None


def separar_ubicacion(valor):
    texto = (valor or '').strip()
    if not texto:
        return None, None, None

    partes = [parte.strip() for parte in texto.split('/')]
    while len(partes) < 3:
        partes.append(None)

    return (
        partes[0] or None,
        partes[1] or None,
        partes[2] or None,
    )


@app.route('/guardar-registro', methods=['POST'])
@app.route('/api/guardar-registro', methods=['POST'])
def guardar_registro():
    datos = request.form.to_dict()
    if not datos:
        return ("ERROR: No se recibieron datos", 400)
    nombre_completo = str(datos.get('nombre_completo') or '').strip()
    if not nombre_completo:
        nombre_completo = ' '.join(filter(None, (
            str(datos.get(campo) or '').strip()
            for campo in ('nombre', 'apellido_paterno', 'apellido_materno')
        )))
    if not nombre_completo:
        return ("ERROR: El nombre completo es obligatorio.", 400)
    if len(nombre_completo) > 100:
        return ("ERROR: El nombre completo no puede superar 100 caracteres.", 400)

    try:
        firma_png = datos.get('firma_png') or None
        fotografia_base64 = datos.get('fotografia_base64') or None
        numero_temporal_raw = (datos.get('numero_temporal') or datos.get('temp_id') or '').strip()
        numero_temporal = (
            f"TEMP - {numero_temporal_raw.split('-', 1)[1].strip()}"
            if numero_temporal_raw.upper().startswith('TEMP')
            and '-' in numero_temporal_raw
            else f"TEMP - {numero_temporal_raw}" if numero_temporal_raw else None
        )
        query = """
        INSERT INTO registro (
            nombre_completo, numero_temporal,
            fecha_nacimiento, edad, genero, estado_civil, nacionalidad, procedencia,
            curp, rfc, nss, tel_movil, correo, codigo_postal, colonia, calle,
            num_ext, num_int, municipio, estado, nombre_emergencia,
            parentesco_emergencia, telefono_emergencia, firma_archivo, fotografia_base64
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """

        values = (
            nombre_completo or None, numero_temporal,
            datos.get('fecha_nac'), datos.get('edad'), datos.get('genero'),
            datos.get('edo_civil'), datos.get('nacionalidad'), datos.get('procedencia'), datos.get('curp'), datos.get('rfc'),
            datos.get('nss'), datos.get('tel_movil'), datos.get('correo'), datos.get('cp'),
            datos.get('colonia'), datos.get('calle'), datos.get('num_ext'), datos.get('num_int'),
            datos.get('municipio'), datos.get('estado'), datos.get('nom_eme1'), datos.get('par_eme1'),
            datos.get('tel_eme1'), firma_png, fotografia_base64,
        )

        with get_db_connection() as conn:
            with conn.cursor() as cur:
                asegurar_columna_nombre_completo(cur)
                cur.execute("ALTER TABLE registro ADD COLUMN IF NOT EXISTS fotografia_base64 TEXT")
                cur.execute("ALTER TABLE registro ADD COLUMN IF NOT EXISTS procedencia VARCHAR(150)")
                cur.execute(query, values)
            conn.commit()

        return ("OK", 200)
    except Exception as e:
        print(f"Error: {e}")
        return (f"ERROR: {str(e)}", 500)


@app.route('/guardar-encuesta', methods=['POST'])
@app.route('/api/guardar-encuesta', methods=['POST'])
def guardar_encuesta():
    datos = request.form.to_dict()
    fuente = (datos.get('fuente') or '').strip()
    sub_fuente = (datos.get('sub_fuente') or '').strip()

    def normalizar_fuente(fuente_raw, sub_raw):
        f = (fuente_raw or '').strip().upper()
        s = (sub_raw or '').strip().upper()

        if f == 'FACEBOOK':
            return 'FACEBOOK'
        if f == 'POSTEO':
            return 'POSTEO'
        if f == 'VOLANTE':
            return 'VOLANTE'
        if f.startswith('RECOM'):
            return 'RECOMENDACION'
        if f == 'AGENCIA':
            if s == 'CW':
                return 'RECLU CW'
            if s == 'PURO':
                return 'RECLU PURO'
            return s or 'AGENCIA'

        return f or s or 'OTRO'

    fuente_norm = normalizar_fuente(fuente, sub_fuente)

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "ALTER TABLE encuesta_reclutamiento "
                    "ADD COLUMN IF NOT EXISTS nombre_reclutador VARCHAR(255)"
                )
                cur.execute(
                    "ALTER TABLE encuesta_reclutamiento "
                    "ADD COLUMN IF NOT EXISTS nombre_empleado VARCHAR(200)"
                )
                cur.execute(
                    "ALTER TABLE encuesta_reclutamiento "
                    "ADD COLUMN IF NOT EXISTS registro_id INTEGER REFERENCES registro(id)"
                )
                cur.execute(
                    "ALTER TABLE encuesta_reclutamiento "
                    "ADD COLUMN IF NOT EXISTS sub_fuente VARCHAR(50)"
                )
                cur.execute(
                    """
                    SELECT id
                    FROM registro
                    WHERE UPPER(TRIM(curp)) = UPPER(TRIM(%s))
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    ((datos.get('curp') or '').strip(),),
                )
                registro = cur.fetchone()
                registro_id = registro[0] if registro else None
                cur.execute(
                    """
                    INSERT INTO encuesta_reclutamiento
                        (fuente, sub_fuente, fecha_registro, nombre_reclutador, nombre_empleado, registro_id)
                    VALUES (%s, %s, now(), %s, %s, %s)
                    """,
                    (
                        fuente_norm,
                        sub_fuente or None,
                        (datos.get('nombre_reclutador') or '').strip(),
                        (datos.get('nombre_empleado') or '').strip(),
                        registro_id,
                    )
                )
            conn.commit()
        return ("OK", 200)
    except Exception as e:
        print(f"ERROR: {e}")
        return (f"ERROR: {str(e)}", 500)


@app.route('/obtener-pendientes', methods=['GET'])
@app.route('/api/obtener-pendientes', methods=['GET'])
def obtener_pendientes():
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                asegurar_columna_nombre_completo(cur)
                asegurar_esquema_ingresos_puesto(cur)
                cur.execute(
                    """
                    SELECT
                        r.nombre_completo,
                        r.numero_temporal,
                        r.id
                    FROM registro r
                    WHERE NOT EXISTS (
                        SELECT 1
                        FROM ingresos_puesto ip
                        WHERE ip.registro_id = r.id
                    )
                    ORDER BY r.id DESC
                    """
                )
                rows = cur.fetchall()

        data = [
            {
                'nombre_completo': row[0],
                'numero_temporal': row[1],
                'id': row[2],
            }
            for row in rows
        ]
        return jsonify(data), 200
    except Exception as e:
        print(f"Error: {e}")
        return (f"ERROR: {str(e)}", 500)


@app.route('/api/ingresos-hoy', methods=['GET'])
def obtener_ingresos_hoy():
    """Devuelve los candidatos o empleados con fecha de ingreso/registro de hoy (o fecha indicada)."""
    fecha_param = request.args.get('fecha') or datetime.now().strftime('%Y-%m-%d')
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                asegurar_columna_nombre_completo(cur)
                asegurar_esquema_ingresos_puesto(cur)
                cols_registro = obtener_columnas(cur, 'registro')
                fecha_col = None
                for candidato in ('fecha_registro', 'fecha_ingreso', 'created_at', 'fecha_alta'):
                    if candidato in cols_registro:
                        fecha_col = candidato
                        break

                where_fecha = f"r.{fecha_col}::date = %s::date" if fecha_col else "FALSE"
                cur.execute(f"""
                    SELECT r.id,
                           r.nombre_completo,
                           r.numero_temporal,
                           ip.no_empleado,
                           COALESCE(ip.puesto, 'Operador') AS puesto,
                           COALESCE(ip.area, 'Producción') AS area,
                           COALESCE(ip.empresa, 'Cheong Woon') AS empresa,
                           COALESCE(r.curp, '') AS curp,
                           COALESCE(r.tel_movil, '') AS tel_movil,
                           COALESCE(ip.turno, '1') AS turno
                    FROM registro r
                    LEFT JOIN ingresos_puesto ip ON ip.registro_id = r.id
                    WHERE {where_fecha}
                    ORDER BY r.id ASC
                """, (fecha_param,))
                filas = cur.fetchall()
                data = [
                    {
                        'id': f[0],
                        'nombre_completo': f[1] or 'Sin nombre',
                        'numero_temporal': f[2] or '',
                        'no_empleado': f[3] or f[2] or '',
                        'puesto': f[4] or 'Operador',
                        'area': f[5] or 'Producción',
                        'empresa': f[6] or 'Cheong Woon',
                        'curp': f[7] or '',
                        'tel_movil': f[8] or '',
                        'turno': f[9] or '1',
                    }
                    for f in filas
                ]
                # Si no hubo registros específicos con fecha_registro = hoy, incluir también pendientes sin puesto
                if not data:
                    cur.execute("""
                        SELECT r.id, r.nombre_completo, r.numero_temporal, '', 'Operador', 'Producción', 'Cheong Woon', COALESCE(r.curp, ''), COALESCE(r.tel_movil, ''), '1'
                        FROM registro r
                        WHERE NOT EXISTS (SELECT 1 FROM ingresos_puesto ip WHERE ip.registro_id = r.id)
                        ORDER BY r.id DESC
                    """)
                    data = [
                        {
                            'id': f[0],
                            'nombre_completo': f[1] or 'Sin nombre',
                            'numero_temporal': f[2] or '',
                            'no_empleado': f[2] or '',
                            'puesto': f[4],
                            'area': f[5],
                            'empresa': f[6],
                            'curp': f[7],
                            'tel_movil': f[8],
                            'turno': f[9],
                        }
                        for f in cur.fetchall()
                    ]
        return jsonify(data), 200
    except Exception as e:
        print(f"Error en /api/ingresos-hoy: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/exportar-ingresos-dia', methods=['GET'])
def exportar_ingresos_dia():
    """Genera y descarga un Excel con formato profesional de los ingresos del día."""
    fecha_param = request.args.get('fecha') or datetime.now().strftime('%Y-%m-%d')
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                asegurar_columna_nombre_completo(cur)
                asegurar_esquema_ingresos_puesto(cur)
                cols_registro = obtener_columnas(cur, 'registro')
                fecha_col = None
                for candidato in ('fecha_registro', 'fecha_ingreso', 'created_at', 'fecha_alta'):
                    if candidato in cols_registro:
                        fecha_col = candidato
                        break

                where_fecha = f"r.{fecha_col}::date = %s::date" if fecha_col else "FALSE"

                cur.execute(f"""
                    SELECT r.id,
                           COALESCE(r.{fecha_col}::text, %s) AS fecha_reg,
                           COALESCE(ip.no_empleado, r.numero_temporal, '') AS no_emp,
                           r.nombre_completo,
                           COALESCE(ip.puesto, 'Operador') AS puesto,
                           COALESCE(ip.area, 'Producción') AS area,
                           COALESCE(ip.empresa, 'Cheong Woon') AS empresa,
                           COALESCE(ip.turno, '1') AS turno,
                           COALESCE(r.curp, '') AS curp,
                           COALESCE(r.tel_movil, '') AS tel_movil,
                           COALESCE(rec.fuente, 'Reclutamiento') AS medio,
                           COALESCE(rec.nombre_reclutador, '') AS reclutador,
                           COALESCE(r.estatus, 'ACTIVO') AS estatus
                    FROM registro r
                    LEFT JOIN ingresos_puesto ip ON ip.registro_id = r.id
                    LEFT JOIN LATERAL (
                        SELECT e.fuente, e.nombre_reclutador
                        FROM encuesta_reclutamiento e
                        WHERE e.registro_id = r.id
                           OR LOWER(TRIM(COALESCE(e.nombre_empleado, ''))) = LOWER(TRIM(r.nombre_completo))
                        ORDER BY e.id DESC
                        LIMIT 1
                    ) rec ON TRUE
                    WHERE {where_fecha}
                    ORDER BY r.id ASC
                """, (fecha_param, fecha_param))
                filas = cur.fetchall()

                if not filas:
                    cur.execute(f"""
                        SELECT r.id,
                               %s AS fecha_reg,
                               COALESCE(r.numero_temporal, '') AS no_emp,
                               r.nombre_completo,
                               'Operador' AS puesto,
                               'Producción' AS area,
                               'Cheong Woon' AS empresa,
                               '1' AS turno,
                               COALESCE(r.curp, '') AS curp,
                               COALESCE(r.tel_movil, '') AS tel_movil,
                               COALESCE(rec.fuente, 'Pendiente') AS medio,
                               COALESCE(rec.nombre_reclutador, '') AS reclutador,
                               'ACTIVO' AS estatus
                        FROM registro r
                        LEFT JOIN LATERAL (
                            SELECT e.fuente, e.nombre_reclutador
                            FROM encuesta_reclutamiento e
                            WHERE e.registro_id = r.id
                               OR LOWER(TRIM(COALESCE(e.nombre_empleado, ''))) = LOWER(TRIM(r.nombre_completo))
                            ORDER BY e.id DESC
                            LIMIT 1
                        ) rec ON TRUE
                        WHERE NOT EXISTS (SELECT 1 FROM ingresos_puesto ip WHERE ip.registro_id = r.id)
                        ORDER BY r.id DESC
                    """, (fecha_param,))
                    filas = cur.fetchall()

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Ingresos del Día"
        ws.views.sheetView[0].showGridLines = True

        headers = [
            "No.", "Fecha Registro", "N° Empleado", "Nombre del Empleado",
            "Puesto", "Área", "Empresa", "Turno", "CURP", "Teléfono",
            "Medio / Fuente", "Reclutador / Quien Recomendó", "Estatus"
        ]
        ws.append(headers)

        header_font = Font(name="Arial", size=11, bold=True, color="FFFFFF")
        header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
        header_align = Alignment(horizontal="center", vertical="center", wrap_text=True)
        thin_border = Border(
            left=Side(style='thin', color='D9D9D9'),
            right=Side(style='thin', color='D9D9D9'),
            top=Side(style='thin', color='D9D9D9'),
            bottom=Side(style='thin', color='D9D9D9')
        )

        for col_idx in range(1, len(headers) + 1):
            cell = ws.cell(row=1, column=col_idx)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = header_align
            cell.border = thin_border
        ws.row_dimensions[1].height = 28

        data_font = Font(name="Arial", size=10)
        data_align = Alignment(vertical="center")
        center_align = Alignment(horizontal="center", vertical="center")

        for idx, f in enumerate(filas, 1):
            row_data = [
                idx,
                str(f[1] or fecha_param),
                str(f[2] or ''),
                str(f[3] or ''),
                str(f[4] or ''),
                str(f[5] or ''),
                str(f[6] or ''),
                str(f[7] or ''),
                str(f[8] or ''),
                str(f[9] or ''),
                str(f[10] or ''),
                str(f[11] or ''),
                str(f[12] or '')
            ]
            ws.append(row_data)
            row_idx = ws.max_row
            ws.row_dimensions[row_idx].height = 20
            for col_idx in range(1, len(row_data) + 1):
                c = ws.cell(row=row_idx, column=col_idx)
                c.font = data_font
                c.border = thin_border
                if col_idx in (1, 2, 3, 7, 8, 13):
                    c.alignment = center_align
                else:
                    c.alignment = data_align

        for col in ws.columns:
            max_len = max(len(str(cell.value or '')) for cell in col)
            col_letter = col[0].column_letter
            ws.column_dimensions[col_letter].width = min(max(max_len + 3, 12), 40)

        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions

        output = BytesIO()
        wb.save(output)
        output.seek(0)

        return send_file(
            output,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            download_name=f'ingresos_del_dia_{fecha_param}.xlsx'
        )
    except Exception as e:
        print(f"Error en /api/exportar-ingresos-dia: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/eliminar-pendiente/<int:id>', methods=['DELETE'])
@app.route('/api/eliminar-pendiente/<id>', methods=['DELETE', 'OPTIONS'])
def eliminar_pendiente(id):
    if request.method == 'OPTIONS':
        return '', 200

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    DELETE FROM registro
                    WHERE id = %s
                      AND NOT EXISTS (
                          SELECT 1
                          FROM ingresos_puesto ip
                          WHERE ip.registro_id = registro.id
                      )
                    RETURNING id
                    """,
                    (id,),
                )
                eliminado = cur.fetchone()

            conn.commit()

        if not eliminado:
            return ("ERROR: El registro no existe o ya tiene un ingreso asignado", 409)
        return ("OK", 200)
    except Exception as e:
        return str(e), 500


@app.route('/api/eliminar-empleado/<int:registro_id>', methods=['DELETE', 'OPTIONS'])
def eliminar_empleado_completo(registro_id):
    if request.method == 'OPTIONS':
        return '', 200

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT r.curp,
                           COALESCE((
                               SELECT ip.empresa
                               FROM ingresos_puesto ip
                               WHERE ip.registro_id = r.id
                               ORDER BY ip.id DESC
                               LIMIT 1
                           ), 'CHEONG WOON') AS empresa
                    FROM registro r
                    WHERE r.id = %s
                    FOR UPDATE
                    """,
                    (registro_id,),
                )
                empleado = cur.fetchone()
                if not empleado:
                    return jsonify({'error': 'Empleado no encontrado.'}), 404

                curp, empresa = empleado
                cur.execute("DELETE FROM ingresos_puesto WHERE registro_id = %s", (registro_id,))
                cur.execute("DELETE FROM registro WHERE id = %s RETURNING id", (registro_id,))
                eliminado = cur.fetchone()

            conn.commit()

        archivos_pendientes = []
        if curp:
            empresa_normalizada, directorio = normalizar_empresa(empresa)
            prefijo = f"{limpiar_fragmento(curp)}-{limpiar_fragmento(empresa_normalizada)}-"
            try:
                for nombre_archivo in os.listdir(directorio):
                    ruta_archivo = os.path.join(directorio, nombre_archivo)
                    if nombre_archivo.upper().startswith(prefijo) and os.path.isfile(ruta_archivo):
                        try:
                            os.remove(ruta_archivo)
                        except OSError:
                            archivos_pendientes.append(nombre_archivo)
            except OSError:
                archivos_pendientes.append(directorio)

        if archivos_pendientes:
            return jsonify({
                'error': 'El expediente fue eliminado, pero algunos archivos heredados no pudieron borrarse.',
                'registro_eliminado': bool(eliminado),
                'archivos_pendientes': archivos_pendientes,
            }), 500

        return jsonify({'ok': True, 'registro_id': registro_id}), 200
    except Exception as e:
        print(f"Error al eliminar expediente {registro_id}: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/obtener-empleados/<empresa>', methods=['GET'])
@app.route('/api/obtener-empleados/<empresa>', methods=['GET'])
@app.route('/obtener-ingresos', methods=['GET'])
@app.route('/api/obtener-ingresos', methods=['GET'])
def obtener_ingresos(empresa=None):
    if empresa is None:
        empresa = request.args.get('empresa')
    empresa = (empresa or '').strip().upper()
    if not empresa:
        return ("ERROR: El parámetro empresa es obligatorio", 400)

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                asegurar_esquema_ingresos_puesto(cur)
                cur.execute("ALTER TABLE registro ADD COLUMN IF NOT EXISTS estatus VARCHAR(20) DEFAULT 'ACTIVO'")
                asegurar_columna_nombre_completo(cur)
                cur.execute(
                    """
                    SELECT column_name
                    FROM information_schema.columns
                    WHERE table_schema = 'public'
                      AND table_name = 'registro'
                    """
                )
                cols_registro = {row[0] for row in cur.fetchall()}

                fecha_col = None
                for candidato in ('fecha_ingreso', 'fecha_registro', 'created_at', 'fecha_alta'):
                    if candidato in cols_registro:
                        fecha_col = candidato
                        break

                fecha_select = f"r.{fecha_col}" if fecha_col else "NULL::timestamp"

                cur.execute(
                    f"""
                    SELECT ingresos_puesto.registro_id,
                           r.nombre_completo,
                           ingresos_puesto.no_empleado,
                           ingresos_puesto.empresa
                        , {fecha_select} AS fecha_ingreso
                        , r.fecha_nacimiento
                        , COALESCE(NULLIF(UPPER(TRIM(r.estatus)), ''), 'ACTIVO') AS estatus
                        , ingresos_puesto.area
                        , ingresos_puesto.puesto
                        , ingresos_puesto.turno
                        , r.curp
                    FROM ingresos_puesto
                    LEFT JOIN registro r ON r.id = ingresos_puesto.registro_id
                    WHERE UPPER(REPLACE(ingresos_puesto.empresa, ' ', '_')) = %s
                    ORDER BY ingresos_puesto.registro_id DESC
                    """,
                    (empresa,),
                )
                rows = cur.fetchall()

        data = [
            {
                'registro_id': row[0],
                'nombre_completo': row[1],
                'no_empleado': row[2],
                'empresa': row[3],
                'fecha_ingreso': row[4].strftime('%Y-%m-%d') if row[4] else None,
                'fecha_nacimiento': row[5].strftime('%Y-%m-%d') if row[5] else None,
                'estatus': row[6] or 'ACTIVO',
                'area': row[7] or '',
                'puesto': row[8] or '',
                'turno': row[9] or '',
                'curp': row[10] or '',
            }
            for row in rows
        ]
        return jsonify(data), 200
    except Exception as e:
        print(f"Error detallado: {e}")
        return (f"ERROR: {str(e)}", 500)


def dividir_nombre_apellidos(nombre_completo):
    """Divide nombre completo: las 2 últimas palabras son apellidos y el resto es nombre."""
    palabras = [p for p in re.split(r'\s+', str(nombre_completo or '').strip()) if p]
    if not palabras:
        return '', ''
    if len(palabras) >= 3:
        return ' '.join(palabras[:-2]), ' '.join(palabras[-2:])
    if len(palabras) == 2:
        return palabras[0], palabras[1]
    return palabras[0], ''


def _normalizar_fecha_importacion(valor):
    if valor is None:
        return None
    if isinstance(valor, (int, float)) and not isinstance(valor, bool):
        num = float(valor)
        if 1 <= num < 100000:
            base = datetime(1899, 12, 30)
            return (base + timedelta(days=int(num))).date().isoformat()
        return None
    texto = str(valor).strip()
    if not texto:
        return None
    for fmt in ('%Y-%m-%d', '%d/%m/%Y', '%d-%m-%Y', '%Y/%m/%d'):
        try:
            return datetime.strptime(texto[:10], fmt).date().isoformat()
        except ValueError:
            pass
    try:
        return datetime.fromisoformat(texto.replace('Z', '+00:00')).date().isoformat()
    except ValueError:
        return None


def _normalizar_genero_importacion(valor):
    texto = str(valor or '').strip().upper()
    if not texto:
        return None
    if texto in {'M', 'H', 'HOMBRE', 'MALE', 'VARON'} or texto.startswith('MASC'):
        return 'MASCULINO'
    if texto in {'F', 'MUJER', 'FEMALE'} or texto.startswith('FEM'):
        return 'FEMENINO'
    return texto[:30]


def _limpiar_campo_importacion(valor, max_len=None):
    texto = str(valor or '').strip()
    if not texto:
        return None
    if max_len and len(texto) > max_len:
        texto = texto[:max_len].strip()
    return texto or None


@app.route('/api/exportar-empleados/<empresa>', methods=['GET'])
def exportar_empleados(empresa):
    empresa = (empresa or '').strip().upper()
    if not empresa:
        return ("ERROR: El parámetro empresa es obligatorio", 400)

    incluir_todos = request.args.get('todos') == '1'
    solo_activos = request.args.get('solo_activos') == '1'
    if solo_activos:
        filtro_estatus = "AND COALESCE(NULLIF(UPPER(TRIM(r.estatus)), ''), 'ACTIVO') = 'ACTIVO'"
    elif incluir_todos:
        filtro_estatus = ''
    else:
        filtro_estatus = """
                      AND (
                          COALESCE(NULLIF(UPPER(TRIM(r.estatus)), ''), 'ACTIVO') = 'ACTIVO'
                          OR (
                              COALESCE(NULLIF(UPPER(TRIM(r.estatus)), ''), 'ACTIVO') = 'INACTIVO'
                              AND r.fecha_inactivo >= CURRENT_TIMESTAMP - INTERVAL '7 days'
                          )
                      )
    """

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("ALTER TABLE registro ADD COLUMN IF NOT EXISTS estatus VARCHAR(20) DEFAULT 'ACTIVO'")
                cur.execute("ALTER TABLE registro ADD COLUMN IF NOT EXISTS fecha_inactivo TIMESTAMP")
                cur.execute("ALTER TABLE registro ADD COLUMN IF NOT EXISTS procedencia VARCHAR(150)")
                asegurar_columna_nombre_completo(cur)
                nombre_persona_sql = "TRIM(r.nombre_completo)"
                cur.execute("ALTER TABLE encuesta_reclutamiento ADD COLUMN IF NOT EXISTS nombre_empleado VARCHAR(200)")
                cur.execute(
                    """
                    UPDATE registro
                    SET fecha_inactivo = CURRENT_TIMESTAMP
                    WHERE COALESCE(NULLIF(UPPER(TRIM(estatus)), ''), 'ACTIVO') = 'INACTIVO'
                      AND fecha_inactivo IS NULL
                    """
                )
                cur.execute(
                    f"""
                    SELECT r.fecha_registro,
                           r.nombre_completo,
                           r.fecha_nacimiento,
                           r.edad,
                           r.genero,
                           r.estado_civil,
                           r.nacionalidad,
                           r.procedencia,
                           r.curp,
                           r.rfc,
                           r.nss,
                           r.tel_movil,
                           r.correo,
                           r.codigo_postal,
                           r.colonia,
                           r.calle,
                           r.num_ext,
                           r.num_int,
                           r.municipio,
                           r.estado,
                           r.nombre_emergencia,
                           r.parentesco_emergencia,
                           r.telefono_emergencia,
                           ip.no_empleado,
                           ip.puesto,
                           ip.area,
                           ip.turno,
                           ip.salario,
                           reclutamiento.nombre_reclutador,
                           reclutamiento.fuente,
                           r.estatus,
                           r.fecha_inactivo
                    FROM registro AS r
                    JOIN ingresos_puesto AS ip ON ip.registro_id = r.id
                    LEFT JOIN LATERAL (
                        SELECT e.nombre_reclutador, e.fuente
                        FROM encuesta_reclutamiento AS e
                        WHERE LOWER(TRIM(COALESCE(e.nombre_empleado, ''))) =
                              LOWER({nombre_persona_sql})
                        ORDER BY e.fecha_registro DESC NULLS LAST, e.id DESC
                        LIMIT 1
                    ) AS reclutamiento ON TRUE
                    WHERE UPPER(REPLACE(ip.empresa, ' ', '_')) = %s
                    {filtro_estatus}
                    ORDER BY {nombre_persona_sql} ASC
                    """,
                    (empresa,),
                )
                rows = cur.fetchall()

        fields = (
            'fecha_registro', 'nombre_completo',
            'fecha_nacimiento', 'edad',
            'genero', 'estado_civil', 'nacionalidad', 'procedencia', 'curp', 'rfc', 'nss',
            'tel_movil', 'correo', 'codigo_postal', 'colonia', 'calle',
            'num_ext', 'num_int', 'municipio', 'estado', 'nombre_emergencia',
            'parentesco_emergencia', 'telefono_emergencia', 'no_empleado',
            'puesto', 'area', 'turno', 'salario', 'nombre_reclutador', 'fuente',
            'estatus', 'fecha_inactivo',
        )
        incluir_columnas_pagina = incluir_todos or solo_activos
        data = []
        for row in rows:
            empleado = dict(zip(fields, row))
            for field in ('fecha_registro', 'fecha_nacimiento', 'fecha_inactivo'):
                if empleado[field]:
                    empleado[field] = empleado[field].isoformat()
            if incluir_columnas_pagina:
                nom_split, ape_split = dividir_nombre_apellidos(empleado.get('nombre_completo'))
                empleado['nombre'] = nom_split
                empleado['apellidos'] = ape_split
            data.append(empleado)

        workbook = openpyxl.Workbook()
        worksheet = workbook.active
        worksheet.title = 'Empleados'
        columnas_base = [
            ('fecha_registro', 'fecha_registro'),
            ('nombre_completo', 'nombre_completo'),
        ]
        if incluir_columnas_pagina:
            columnas_base.extend([
                ('nombre', 'nombre'),
                ('apellidos', 'apellidos'),
            ])
        columnas_detalles = [
            ('fecha_nacimiento', 'fecha_nacimiento'),
            ('edad', 'edad'),
            ('genero', 'genero'),
            ('estado_civil', 'estado_civil'),
            ('nacionalidad', 'nacionalidad'),
        ]
        if incluir_columnas_pagina:
            columnas_detalles.append(('procedencia', 'lugar_nacimiento'))
        columnas = tuple(columnas_base + columnas_detalles + [
            ('curp', 'curp'),
            ('rfc', 'rfc'),
            ('nss', 'nss'),
            ('tel_movil', 'tel_movil'),
            ('correo', 'correo'),
            ('codigo_postal', 'codigo_postal'),
            ('colonia', 'colonia'),
            ('calle', 'calle'),
            ('num_ext', 'num_ext'),
            ('num_int', 'num_int'),
            ('municipio', 'municipio'),
            ('estado', 'estado'),
            ('nombre_emergencia', 'nombre_emergencia'),
            ('parentesco_emergencia', 'parentesco_emergencia'),
            ('telefono_emergencia', 'telefono_emergencia'),
            ('no_empleado', 'no_empleado'),
            ('puesto', 'puesto'),
            ('area', 'area'),
            ('turno', 'turno'),
            ('salario', 'salario'),
        ])
        worksheet.append([titulo for _, titulo in columnas])

        for empleado in data:
            worksheet.append([empleado.get(campo) for campo, _ in columnas])
            if empleado.get('estatus') == 'INACTIVO':
                for cell in worksheet[worksheet.max_row]:
                    font = copy(cell.font)
                    font.color = 'FFFF0000'
                    font.underline = 'single'
                    cell.font = font

        worksheet.freeze_panes = 'A2'
        worksheet.auto_filter.ref = worksheet.dimensions
        for column_cells in worksheet.columns:
            column_letter = column_cells[0].column_letter
            max_length = max(len(str(cell.value or '')) for cell in column_cells)
            worksheet.column_dimensions[column_letter].width = min(max(max_length + 2, 12), 32)

        output = BytesIO()
        workbook.save(output)
        output.seek(0)
        filename = f"empleados_{empresa.lower()}_{datetime.now():%Y%m%d}.xlsx"
        return send_file(
            output,
            as_attachment=True,
            download_name=filename,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
    except Exception as e:
        print(f"Error al exportar empleados: {e}")
        return (f"ERROR: {str(e)}", 500)


@app.route('/api/importar-empleados/<empresa>', methods=['POST'])
def importar_empleados(empresa):
    empresa_clave = (empresa or '').strip().upper().replace(' ', '_')
    if not empresa_clave:
        return jsonify({'error': 'El parámetro empresa es obligatorio.'}), 400
    empresa_db = empresa_clave.replace('_', ' ')

    payload = request.get_json(silent=True) or {}
    filas = payload.get('empleados') if isinstance(payload, dict) else None
    if not isinstance(filas, list) or not filas:
        return jsonify({'error': 'No se recibieron filas válidas para importar.'}), 400

    insertados = 0
    actualizados = 0
    omitidos = 0

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                asegurar_esquema_ingresos_puesto(cur)
                asegurar_columna_nombre_completo(cur)
                cur.execute("ALTER TABLE registro ADD COLUMN IF NOT EXISTS estatus VARCHAR(20) DEFAULT 'ACTIVO'")
                cur.execute("ALTER TABLE registro ADD COLUMN IF NOT EXISTS fecha_inactivo TIMESTAMP")
                cur.execute("ALTER TABLE registro ADD COLUMN IF NOT EXISTS procedencia VARCHAR(150)")
                cols_registro = obtener_columnas(cur, 'registro')

                # Precargar índices y valores actuales para evitar duplicados (CURP/RFC/NSS) y solo completar campos faltantes.
                por_no_emp = {}
                por_nombre_emp = {}
                por_curp = {}
                por_rfc = {}
                por_nss = {}
                ingreso_por_registro = {}
                datos_registro_actual = {}
                datos_ingreso_actual = {}

                cols_reg_cache = (
                    'fecha_registro', 'nombre_completo', 'fecha_nacimiento', 'edad', 'genero',
                    'estado_civil', 'nacionalidad', 'procedencia', 'curp', 'rfc', 'nss',
                    'tel_movil', 'correo', 'codigo_postal', 'colonia', 'calle', 'num_ext', 'num_int',
                    'municipio', 'estado', 'nombre_emergencia', 'parentesco_emergencia',
                    'telefono_emergencia', 'estatus',
                )
                cur.execute(
                    """
                    SELECT ip.id, ip.registro_id, ip.no_empleado, ip.puesto, ip.area, ip.turno, ip.salario,
                           r.fecha_registro, r.nombre_completo, r.fecha_nacimiento, r.edad, r.genero,
                           r.estado_civil, r.nacionalidad, r.procedencia, r.curp, r.rfc, r.nss,
                           r.tel_movil, r.correo, r.codigo_postal, r.colonia, r.calle, r.num_ext, r.num_int,
                           r.municipio, r.estado, r.nombre_emergencia, r.parentesco_emergencia,
                           r.telefono_emergencia, r.estatus
                    FROM ingresos_puesto AS ip
                    JOIN registro AS r ON r.id = ip.registro_id
                    WHERE UPPER(REPLACE(COALESCE(ip.empresa, ''), ' ', '_')) = %s
                    ORDER BY ip.id ASC
                    """,
                    (empresa_clave,),
                )
                for row in cur.fetchall():
                    ing_id, reg_id = row[0], row[1]
                    ing_dict = {
                        'no_empleado': row[2],
                        'puesto': row[3],
                        'area': row[4],
                        'turno': row[5],
                        'salario': row[6],
                    }
                    reg_dict = dict(zip(cols_reg_cache, row[7:]))
                    ingreso_por_registro[reg_id] = ing_id
                    datos_ingreso_actual[reg_id] = ing_dict
                    datos_registro_actual[reg_id] = reg_dict

                    n_emp = str(ing_dict.get('no_empleado') or '').strip()
                    nom_e = str(reg_dict.get('nombre_completo') or '').strip().upper()
                    curp_e = str(reg_dict.get('curp') or '').strip().upper()
                    rfc_e = str(reg_dict.get('rfc') or '').strip().upper()
                    nss_e = str(reg_dict.get('nss') or '').strip()
                    if n_emp:
                        por_no_emp[n_emp] = reg_id
                    if nom_e:
                        por_nombre_emp[nom_e] = reg_id
                    if curp_e:
                        por_curp[curp_e] = reg_id
                    if rfc_e:
                        por_rfc[rfc_e] = reg_id
                    if nss_e:
                        por_nss[nss_e] = reg_id

                curps_lote = list({
                    str(item.get('curp') or '').strip().upper()
                    for item in filas
                    if isinstance(item, dict) and str(item.get('curp') or '').strip()
                })
                rfcs_lote = list({
                    str(item.get('rfc') or '').strip().upper()
                    for item in filas
                    if isinstance(item, dict) and str(item.get('rfc') or '').strip()
                })
                nsss_lote = list({
                    str(item.get('nss') or '').strip()
                    for item in filas
                    if isinstance(item, dict) and str(item.get('nss') or '').strip()
                })
                condiciones = []
                params_lote = []
                if curps_lote:
                    condiciones.append("UPPER(TRIM(COALESCE(curp, ''))) = ANY(%s)")
                    params_lote.append(curps_lote)
                if rfcs_lote:
                    condiciones.append("UPPER(TRIM(COALESCE(rfc, ''))) = ANY(%s)")
                    params_lote.append(rfcs_lote)
                if nsss_lote:
                    condiciones.append("TRIM(COALESCE(nss, '')) = ANY(%s)")
                    params_lote.append(nsss_lote)
                if condiciones:
                    cur.execute(
                        f"""
                        SELECT id, fecha_registro, nombre_completo, fecha_nacimiento, edad, genero,
                               estado_civil, nacionalidad, procedencia, curp, rfc, nss,
                               tel_movil, correo, codigo_postal, colonia, calle, num_ext, num_int,
                               municipio, estado, nombre_emergencia, parentesco_emergencia,
                               telefono_emergencia, estatus
                        FROM registro
                        WHERE {' OR '.join(condiciones)}
                        ORDER BY id ASC
                        """,
                        params_lote,
                    )
                    for row in cur.fetchall():
                        reg_id = row[0]
                        reg_dict = dict(zip(cols_reg_cache, row[1:]))
                        datos_registro_actual.setdefault(reg_id, reg_dict)
                        curp_g = str(reg_dict.get('curp') or '').strip().upper()
                        rfc_g = str(reg_dict.get('rfc') or '').strip().upper()
                        nss_g = str(reg_dict.get('nss') or '').strip()
                        if curp_g and curp_g not in por_curp:
                            por_curp[curp_g] = reg_id
                        if rfc_g and rfc_g not in por_rfc:
                            por_rfc[rfc_g] = reg_id
                        if nss_g and nss_g not in por_nss:
                            por_nss[nss_g] = reg_id

                for item in filas:
                    if not isinstance(item, dict):
                        omitidos += 1
                        continue

                    nombre_completo = _limpiar_campo_importacion(item.get('nombre_completo'), 100)
                    if not nombre_completo:
                        nombre_part = _limpiar_campo_importacion(item.get('nombre'))
                        apellidos_part = _limpiar_campo_importacion(item.get('apellidos'))
                        if not apellidos_part:
                            apellidos_part = ' '.join(filter(None, (
                                _limpiar_campo_importacion(item.get('apellido_paterno')),
                                _limpiar_campo_importacion(item.get('apellido_materno')),
                            )))
                        nombre_completo = _limpiar_campo_importacion(
                            ' '.join(filter(None, (nombre_part, apellidos_part))),
                            100,
                        )

                    no_empleado = _limpiar_campo_importacion(item.get('no_empleado'), 50)
                    curp = _limpiar_campo_importacion(item.get('curp'), 18)
                    if curp:
                        curp = curp.upper()
                    rfc = _limpiar_campo_importacion(item.get('rfc'), 13)
                    if rfc:
                        rfc = rfc.upper()
                    nss = _limpiar_campo_importacion(item.get('nss'), 20)

                    if not nombre_completo and not no_empleado and not curp and not rfc and not nss:
                        omitidos += 1
                        continue

                    fecha_registro = _normalizar_fecha_importacion(item.get('fecha_registro') or item.get('fecha_ingreso'))
                    fecha_nacimiento = _normalizar_fecha_importacion(item.get('fecha_nacimiento'))

                    edad_raw = item.get('edad')
                    edad_val = None
                    if edad_raw not in (None, ''):
                        try:
                            edad_num = int(float(str(edad_raw).strip()))
                            if 0 < edad_num < 120:
                                edad_val = edad_num
                        except (TypeError, ValueError):
                            edad_val = None
                    if edad_val is None and fecha_nacimiento:
                        try:
                            fn_dt = datetime.strptime(fecha_nacimiento, '%Y-%m-%d').date()
                            hoy_dt = datetime.now().date()
                            calc_edad = hoy_dt.year - fn_dt.year - ((hoy_dt.month, hoy_dt.day) < (fn_dt.month, fn_dt.day))
                            if 0 < calc_edad < 120:
                                edad_val = calc_edad
                        except ValueError:
                            pass

                    estatus_raw = _limpiar_campo_importacion(item.get('estatus'), 20)
                    estatus_norm = None
                    if estatus_raw:
                        estatus_norm = 'INACTIVO' if estatus_raw.upper() in {'INACTIVO', 'BAJA'} else 'ACTIVO'

                    cp_val = _limpiar_campo_importacion(item.get('codigo_postal'), 10)
                    if cp_val and cp_val.isdigit() and len(cp_val) < 5:
                        cp_val = cp_val.zfill(5)

                    campos_reg = {
                        'fecha_registro': fecha_registro,
                        'nombre_completo': nombre_completo,
                        'fecha_nacimiento': fecha_nacimiento,
                        'edad': edad_val,
                        'genero': _normalizar_genero_importacion(item.get('genero')),
                        'estado_civil': _limpiar_campo_importacion(item.get('estado_civil'), 30),
                        'nacionalidad': _limpiar_campo_importacion(item.get('nacionalidad'), 60),
                        'procedencia': _limpiar_campo_importacion(item.get('procedencia') or item.get('lugar_nacimiento'), 150),
                        'curp': curp,
                        'rfc': rfc,
                        'nss': nss,
                        'tel_movil': _limpiar_campo_importacion(item.get('tel_movil'), 20),
                        'correo': _limpiar_campo_importacion(item.get('correo'), 255),
                        'codigo_postal': cp_val,
                        'colonia': _limpiar_campo_importacion(item.get('colonia'), 150),
                        'calle': _limpiar_campo_importacion(item.get('calle'), 150),
                        'num_ext': _limpiar_campo_importacion(item.get('num_ext'), 20),
                        'num_int': _limpiar_campo_importacion(item.get('num_int'), 20),
                        'municipio': _limpiar_campo_importacion(item.get('municipio'), 150),
                        'estado': _limpiar_campo_importacion(item.get('estado'), 100),
                        'nombre_emergencia': _limpiar_campo_importacion(item.get('nombre_emergencia'), 255),
                        'parentesco_emergencia': _limpiar_campo_importacion(item.get('parentesco_emergencia'), 100),
                        'telefono_emergencia': _limpiar_campo_importacion(item.get('telefono_emergencia'), 20),
                        'estatus': estatus_norm,
                    }
                    campos_ing = {
                        'no_empleado': no_empleado,
                        'puesto': _limpiar_campo_importacion(item.get('puesto'), 150),
                        'area': _limpiar_campo_importacion(item.get('area'), 150),
                        'turno': _limpiar_campo_importacion(item.get('turno'), 50),
                        'salario': _limpiar_campo_importacion(item.get('salario'), 50),
                    }

                    nombre_upper = nombre_completo.upper() if nombre_completo else ''
                    # Anti-duplicados: validar CURP, RFC (si tiene) y NSS (si tiene);
                    # solo si ninguno viene informado se respalda en no_empleado o nombre_completo.
                    registro_id = (
                        (por_curp.get(curp) if curp else None)
                        or (por_rfc.get(rfc) if rfc else None)
                        or (por_nss.get(nss) if nss else None)
                    )
                    if not registro_id and not curp and not rfc and not nss:
                        registro_id = (
                            (por_no_emp.get(no_empleado) if no_empleado else None)
                            or (por_nombre_emp.get(nombre_upper) if nombre_upper else None)
                        )

                    if registro_id:
                        actual_reg = datos_registro_actual.setdefault(registro_id, {})
                        updates = []
                        values = []
                        for col, val in campos_reg.items():
                            if col not in cols_registro or val is None:
                                continue
                            val_existente = actual_reg.get(col)
                            es_vacio = val_existente is None or (isinstance(val_existente, str) and not val_existente.strip())
                            if es_vacio:
                                updates.append(f"{col} = %s")
                                values.append(val)
                                actual_reg[col] = val
                        if updates:
                            values.append(registro_id)
                            cur.execute(
                                f"UPDATE registro SET {', '.join(updates)} WHERE id = %s",
                                values,
                            )

                        ingreso_existente_id = ingreso_por_registro.get(registro_id)
                        if ingreso_existente_id:
                            actual_ing = datos_ingreso_actual.setdefault(registro_id, {})
                            ing_updates = []
                            ing_values = []
                            for col, val in campos_ing.items():
                                if val is None:
                                    continue
                                val_ex = actual_ing.get(col)
                                es_vacio = val_ex is None or (isinstance(val_ex, str) and not val_ex.strip())
                                if es_vacio:
                                    ing_updates.append(f"{col} = %s")
                                    ing_values.append(val)
                                    actual_ing[col] = val
                            if ing_updates:
                                ing_values.append(ingreso_existente_id)
                                cur.execute(
                                    f"UPDATE ingresos_puesto SET {', '.join(ing_updates)} WHERE id = %s",
                                    ing_values,
                                )
                        else:
                            cur.execute(
                                """
                                INSERT INTO ingresos_puesto (
                                    registro_id, nombre_candidato, empresa, no_empleado,
                                    puesto, area, turno, salario
                                )
                                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                                """,
                                (
                                    registro_id,
                                    nombre_completo or no_empleado or 'Empleado',
                                    empresa_db,
                                    campos_ing['no_empleado'],
                                    campos_ing['puesto'],
                                    campos_ing['area'],
                                    campos_ing['turno'],
                                    campos_ing['salario'],
                                ),
                            )
                            ingreso_por_registro[registro_id] = True
                            datos_ingreso_actual[registro_id] = dict(campos_ing)
                        if no_empleado and no_empleado not in por_no_emp:
                            por_no_emp[no_empleado] = registro_id
                        if nombre_upper and nombre_upper not in por_nombre_emp:
                            por_nombre_emp[nombre_upper] = registro_id
                        if curp and curp not in por_curp:
                            por_curp[curp] = registro_id
                        if rfc and rfc not in por_rfc:
                            por_rfc[rfc] = registro_id
                        if nss and nss not in por_nss:
                            por_nss[nss] = registro_id
                        actualizados += 1
                    else:
                        if not campos_reg['nombre_completo']:
                            campos_reg['nombre_completo'] = no_empleado or curp or rfc or nss or 'Empleado'
                        if not campos_reg['estatus']:
                            campos_reg['estatus'] = 'ACTIVO'
                        cols_insert = [col for col, val in campos_reg.items() if col in cols_registro and val is not None]
                        vals_insert = [campos_reg[col] for col in cols_insert]
                        placeholders = ', '.join(['%s'] * len(cols_insert))
                        cur.execute(
                            f"INSERT INTO registro ({', '.join(cols_insert)}) VALUES ({placeholders}) RETURNING id",
                            vals_insert,
                        )
                        nuevo_id = cur.fetchone()[0]
                        cur.execute(
                            """
                            INSERT INTO ingresos_puesto (
                                registro_id, nombre_candidato, empresa, no_empleado,
                                puesto, area, turno, salario
                            )
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                            """,
                            (
                                nuevo_id,
                                campos_reg['nombre_completo'],
                                empresa_db,
                                campos_ing['no_empleado'],
                                campos_ing['puesto'],
                                campos_ing['area'],
                                campos_ing['turno'],
                                campos_ing['salario'],
                            ),
                        )
                        ingreso_por_registro[nuevo_id] = True
                        datos_registro_actual[nuevo_id] = dict(campos_reg)
                        datos_ingreso_actual[nuevo_id] = dict(campos_ing)
                        if no_empleado:
                            por_no_emp[no_empleado] = nuevo_id
                        if nombre_upper:
                            por_nombre_emp[nombre_upper] = nuevo_id
                        if curp:
                            por_curp[curp] = nuevo_id
                        if rfc:
                            por_rfc[rfc] = nuevo_id
                        if nss:
                            por_nss[nss] = nuevo_id
                        insertados += 1
            conn.commit()
        return jsonify({
            'ok': True,
            'total': len(filas),
            'insertados': insertados,
            'actualizados': actualizados,
            'omitidos': omitidos,
        }), 200
    except Exception as e:
        print(f"Error al importar empleados: {e}")
        return jsonify({'error': f'No se pudo importar el listado: {e}'}), 500


@app.route('/obtener-empleado/<int:registro_id>', methods=['GET'])
def obtener_empleado(registro_id):
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                data = obtener_empleado_dict(cur, registro_id)

        if not data:
            return ("ERROR: Empleado no encontrado", 404)
        return jsonify(data), 200
    except Exception as e:
        print(f"Error detallado: {e}")
        return (f"ERROR: {str(e)}", 500)


@app.route('/actualizar-empleado/<int:registro_id>', methods=['POST'])
@app.route('/api/actualizar-empleado/<int:registro_id>', methods=['POST'])
def actualizar_empleado(registro_id):
    payload = request.get_json(silent=True) or {}

    if not isinstance(payload, dict) or not payload:
        return ("ERROR: No se recibieron datos para actualizar", 400)

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("ALTER TABLE registro ADD COLUMN IF NOT EXISTS fotografia_base64 TEXT")
                cur.execute("ALTER TABLE registro ADD COLUMN IF NOT EXISTS procedencia VARCHAR(150)")
                cur.execute("ALTER TABLE registro ADD COLUMN IF NOT EXISTS estatus VARCHAR(20) DEFAULT 'ACTIVO'")
                cur.execute("ALTER TABLE registro ADD COLUMN IF NOT EXISTS fecha_inactivo TIMESTAMP")
                asegurar_columna_nombre_completo(cur)
                cols_registro = obtener_columnas(cur, 'registro')
                cols_ingresos = obtener_columnas(cur, 'ingresos_puesto')

                cur.execute(
                    "SELECT COALESCE(NULLIF(UPPER(TRIM(estatus)), ''), 'ACTIVO') "
                    "FROM registro WHERE id = %s FOR UPDATE",
                    (registro_id,),
                )
                estado_actual = cur.fetchone()
                estado_actual = estado_actual[0] if estado_actual else None

                nombre_ext, nombre_int = separar_numeracion(payload.get('numeracion'))
                municipio, estado, codigo_postal = separar_ubicacion(payload.get('ubicacion'))

                fecha_ingreso_valor = payload.get('fecha_ingreso') or payload.get('fecha_ingreso_raw') or payload.get('fecha_registro')
                fecha_col = None
                for candidato in ('fecha_ingreso', 'fecha_registro', 'created_at', 'fecha_alta'):
                    if candidato in cols_registro:
                        fecha_col = candidato
                        break

                edad_payload = payload.get('edad')
                edad_valor = None
                if edad_payload not in (None, ''):
                    try:
                        edad_valor = int(float(str(edad_payload).strip()))
                    except (TypeError, ValueError):
                        edad_valor = None

                registro_map = {
                    'nombre_completo': (payload.get('nombre_completo'), 'nombre_completo' in payload),
                    'fecha_nacimiento': (payload.get('fecha_nacimiento') or None, 'fecha_nacimiento' in payload),
                    'edad': (edad_valor, 'edad' in payload),
                    'genero': (_normalizar_genero_importacion(payload.get('genero')), 'genero' in payload),
                    'estado_civil': (payload.get('estado_civil') or None, 'estado_civil' in payload),
                    'nacionalidad': (payload.get('nacionalidad') or None, 'nacionalidad' in payload),
                    'procedencia': (payload.get('procedencia') or None, 'procedencia' in payload),
                    'curp': ((payload.get('curp') or '').strip().upper() or None, 'curp' in payload),
                    'rfc': ((payload.get('rfc') or '').strip().upper() or None, 'rfc' in payload),
                    'nss': (payload.get('nss') or None, 'nss' in payload),
                    'tel_movil': (payload.get('tel_movil') or None, 'tel_movil' in payload),
                    'correo': (payload.get('correo') or None, 'correo' in payload),
                    'calle': (payload.get('calle') or None, 'calle' in payload),
                    'colonia': (payload.get('colonia') or None, 'colonia' in payload),
                    'num_ext': (nombre_ext, 'numeracion' in payload),
                    'num_int': (nombre_int, 'numeracion' in payload),
                    'municipio': (municipio, 'ubicacion' in payload),
                    'estado': (estado, 'ubicacion' in payload),
                    'codigo_postal': (codigo_postal, 'ubicacion' in payload),
                    'nombre_emergencia': (payload.get('emergencia_nombre') or None, 'emergencia_nombre' in payload),
                    'parentesco_emergencia': (payload.get('emergencia_parentesco') or None, 'emergencia_parentesco' in payload),
                    'telefono_emergencia': (payload.get('emergencia_telefono') or None, 'emergencia_telefono' in payload),
                    'fotografia_base64': (payload.get('fotografia_base64'), False),
                    'estatus': (payload.get('estatus'), False),
                }

                if fecha_col:
                    tiene_fecha_ing = any(k in payload for k in ('fecha_ingreso', 'fecha_ingreso_raw', 'fecha_registro'))
                    registro_map[fecha_col] = (fecha_ingreso_valor or None, tiene_fecha_ing)

                registro_updates = []
                registro_values = []
                for campo, (valor, editable_si_presente) in registro_map.items():
                    if campo in cols_registro and (valor not in (None, '') or editable_si_presente):
                        registro_updates.append(f"{campo} = %s")
                        registro_values.append(valor if valor != '' else None)

                if registro_updates:
                    registro_values.append(registro_id)
                    cur.execute(
                        f"UPDATE registro SET {', '.join(registro_updates)} WHERE id = %s",
                        registro_values,
                    )

                estatus_nuevo = str(payload.get('estatus') or '').strip().upper()
                if estatus_nuevo == 'INACTIVO' and estado_actual != 'INACTIVO':
                    cur.execute(
                        "UPDATE registro SET fecha_inactivo = CURRENT_TIMESTAMP WHERE id = %s",
                        (registro_id,),
                    )
                elif estatus_nuevo == 'ACTIVO' and estado_actual == 'INACTIVO':
                    cur.execute(
                        "UPDATE registro SET fecha_inactivo = NULL WHERE id = %s",
                        (registro_id,),
                    )

                cur.execute(
                    "SELECT 1 FROM ingresos_puesto WHERE registro_id = %s LIMIT 1",
                    (registro_id,),
                )
                existe_ingreso = cur.fetchone() is not None

                ingreso_map = {
                    'empresa': payload.get('empresa'),
                    'nombre_candidato': payload.get('nombre_completo'),
                    'no_empleado': payload.get('no_empleado'),
                    'personal': payload.get('personal'),
                    'puesto': payload.get('puesto'),
                    'area': payload.get('area'),
                    'turno': payload.get('turno'),
                    'salario': payload.get('salario'),
                    'pago': payload.get('pago'),
                }

                ingreso_updates = []
                ingreso_values = []
                for campo, valor in ingreso_map.items():
                    presente = campo in payload or (campo == 'nombre_candidato' and 'nombre_completo' in payload)
                    if campo in cols_ingresos and (valor not in (None, '') or (existe_ingreso and presente)):
                        ingreso_updates.append(f"{campo} = %s")
                        ingreso_values.append(valor if valor != '' else None)

                if existe_ingreso:
                    if ingreso_updates:
                        ingreso_values.append(registro_id)
                        cur.execute(
                            f"UPDATE ingresos_puesto SET {', '.join(ingreso_updates)} WHERE registro_id = %s",
                            ingreso_values,
                        )
                elif ingreso_updates:
                    columnas = []
                    valores = []
                    for campo, valor in ingreso_map.items():
                        if campo in cols_ingresos and valor not in (None, ''):
                            columnas.append(campo)
                            valores.append(valor)

                    if 'registro_id' in cols_ingresos:
                        columnas.append('registro_id')
                        valores.append(registro_id)

                    if columnas:
                        placeholders = ', '.join(['%s'] * len(valores))
                        cur.execute(
                            f"INSERT INTO ingresos_puesto ({', '.join(columnas)}) VALUES ({placeholders})",
                            valores,
                        )

                if 'contrasena_chatbot' in payload:
                    nueva_pass = str(payload.get('contrasena_chatbot') or '').strip()
                    cur.execute(
                        """
                        CREATE TABLE IF NOT EXISTS chatbot_credenciales (
                            registro_id INTEGER PRIMARY KEY REFERENCES registro(id) ON DELETE CASCADE,
                            contrasena TEXT NOT NULL,
                            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                        )
                        """
                    )
                    if nueva_pass:
                        cur.execute(
                            """
                            INSERT INTO chatbot_credenciales (registro_id, contrasena)
                            VALUES (%s, %s)
                            ON CONFLICT (registro_id) DO UPDATE
                            SET contrasena = EXCLUDED.contrasena,
                                updated_at = CURRENT_TIMESTAMP
                            """,
                            (registro_id, nueva_pass),
                        )
                    else:
                        cur.execute(
                            "DELETE FROM chatbot_credenciales WHERE registro_id = %s",
                            (registro_id,),
                        )

                conn.commit()

                data = obtener_empleado_dict(cur, registro_id)

        if not data:
            return ("ERROR: Empleado no encontrado después de actualizar", 404)

        return jsonify(data), 200
    except Exception as e:
        print(f"Error detallado: {e}")
        if hasattr(e, 'pgerror') and e.pgerror:
            print(f"PostgreSQL error: {e.pgerror}")
        if hasattr(e, 'diag') and e.diag:
            if getattr(e.diag, 'message_detail', None):
                print(f"Detalle: {e.diag.message_detail}")
            if getattr(e.diag, 'constraint_name', None):
                print(f"Constraint: {e.diag.constraint_name}")
            if getattr(e.diag, 'column_name', None):
                print(f"Columna: {e.diag.column_name}")
        print(f"Payload recibido en /actualizar-empleado: {payload}")
        return (f"ERROR: {str(e)}", 500)


def asegurar_tabla_eventos_compartidos(cur):
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS agenda_eventos_compartidos (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            month_day VARCHAR(5) NOT NULL,
            start_time VARCHAR(5),
            end_time VARCHAR(5),
            asistentes TEXT,
            tipo VARCHAR(20) NOT NULL DEFAULT 'evento',
            descripcion TEXT,
            color VARCHAR(20),
            emoji VARCHAR(16),
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    cur.execute("ALTER TABLE agenda_eventos_compartidos ADD COLUMN IF NOT EXISTS color VARCHAR(20)")
    cur.execute("ALTER TABLE agenda_eventos_compartidos ADD COLUMN IF NOT EXISTS emoji VARCHAR(16)")


def normalizar_evento_compartido(payload):
    evento_id = str((payload or {}).get('id') or '').strip()
    title = str((payload or {}).get('title') or '').strip()
    month_day = str((payload or {}).get('monthDay') or (payload or {}).get('month_day') or '').strip()
    start_time = str((payload or {}).get('startTime') or (payload or {}).get('start_time') or '').strip()
    end_time = str((payload or {}).get('endTime') or (payload or {}).get('end_time') or '').strip()
    asistentes = str((payload or {}).get('asistentes') or '').strip()
    tipo = str((payload or {}).get('tipo') or 'evento').strip().lower() or 'evento'
    descripcion = str((payload or {}).get('descripcion') or '').strip()
    color = str((payload or {}).get('color') or '').strip()[:20]
    emoji = str((payload or {}).get('emoji') or '').strip()[:16]

    if not evento_id:
        raise ValueError('El id del evento es obligatorio.')
    if not title:
        raise ValueError('El titulo del evento es obligatorio.')
    if not re.match(r'^\d{2}-\d{2}$', month_day):
        raise ValueError('monthDay debe tener formato DD-MM.')
    if start_time and not re.match(r'^\d{2}:\d{2}$', start_time):
        raise ValueError('startTime debe tener formato HH:MM.')
    if end_time and not re.match(r'^\d{2}:\d{2}$', end_time):
        raise ValueError('endTime debe tener formato HH:MM.')

    if tipo not in {'cumpleanos', 'evento', 'aviso'}:
        tipo = 'evento'

    if tipo != 'cumpleanos':
        color = ''
        emoji = ''
    elif color and not re.match(r'^#[0-9a-fA-F]{3,8}$', color):
        color = ''

    return {
        'id': evento_id,
        'title': title,
        'month_day': month_day,
        'start_time': start_time,
        'end_time': end_time,
        'asistentes': asistentes,
        'tipo': tipo,
        'descripcion': descripcion,
        'color': color,
        'emoji': emoji,
    }


def listar_eventos_compartidos(cur):
    asegurar_tabla_eventos_compartidos(cur)
    cur.execute(
        """
        SELECT id, title, month_day, start_time, end_time, asistentes, tipo, descripcion, color, emoji
        FROM agenda_eventos_compartidos
        ORDER BY month_day ASC, COALESCE(start_time, ''), id ASC
        """
    )
    rows = cur.fetchall()
    return [
        {
            'id': row[0],
            'title': row[1],
            'monthDay': row[2],
            'startTime': row[3] or '',
            'endTime': row[4] or '',
            'asistentes': row[5] or '',
            'tipo': row[6] or 'evento',
            'descripcion': row[7] or '',
            'color': (row[8] or '') if (row[6] or 'evento') == 'cumpleanos' else '',
            'emoji': (row[9] or '') if (row[6] or 'evento') == 'cumpleanos' else '',
        }
        for row in rows
    ]


@app.route('/api/shared-events', methods=['GET'])
def obtener_eventos_compartidos():
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                eventos = listar_eventos_compartidos(cur)
        return jsonify({'eventos': eventos}), 200
    except Exception as e:
        print(f"Error en /api/shared-events GET: {e}")
        traceback.print_exc()
        return jsonify({'eventos': [], 'error': str(e)}), 500


@app.route('/api/shared-events', methods=['POST'])
def guardar_eventos_compartidos():
    payload = request.get_json(silent=True) or {}
    eventos_input = payload.get('eventos')
    if not isinstance(eventos_input, list):
        return ('ERROR: Debes enviar un arreglo en eventos.', 400)

    try:
        normalizados = [normalizar_evento_compartido(item) for item in eventos_input]
    except ValueError as error_validacion:
        return (f'ERROR: {str(error_validacion)}', 400)

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                asegurar_tabla_eventos_compartidos(cur)
                cur.execute("DELETE FROM agenda_eventos_compartidos")
                for evt in normalizados:
                    cur.execute(
                        """
                        INSERT INTO agenda_eventos_compartidos
                        (id, title, month_day, start_time, end_time, asistentes, tipo, descripcion, color, emoji, updated_at)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
                        """,
                        (
                            evt['id'],
                            evt['title'],
                            evt['month_day'],
                            evt['start_time'],
                            evt['end_time'],
                            evt['asistentes'],
                            evt['tipo'],
                            evt['descripcion'],
                            evt['color'],
                            evt['emoji'],
                        ),
                    )
                conn.commit()

                eventos = listar_eventos_compartidos(cur)
        return jsonify({'ok': True, 'eventos': eventos}), 200
    except Exception as e:
        print(f"Error en /api/shared-events POST: {e}")
        traceback.print_exc()
        return (f"ERROR: {str(e)}", 500)


@app.route('/api/obtener-empleado/<id_empleado>', methods=['GET'])
@app.route('/obtener-empleado/<id_empleado>', methods=['GET'])
def obtener_empleado_por_id(id_empleado):
    try:
        registro_id = int(str(id_empleado).strip())
    except (TypeError, ValueError):
        return ("ERROR: ID de empleado inválido", 400)

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                data = obtener_empleado_dict(cur, registro_id)

        if not data:
            return ("ERROR: Empleado no encontrado", 404)
        return jsonify(data), 200
    except Exception as e:
        print(f"Error detallado en /obtener-empleado: {e}")
        return (f"ERROR: {str(e)}", 500)


@app.route('/api/catalogos/ingreso', methods=['GET'])
def catalogo_ingreso():
    """Opciones del formulario de asignación de puesto (las mismas de Ingreso.html)."""
    return jsonify(catalogos.catalogo_ingreso())


@app.route('/api/empleados/buscar', methods=['GET'])
def buscar_empleados():
    """Búsqueda corta por número de empleado exacto o por parte del nombre."""
    no_empleado = str(request.args.get('no_empleado', '')).strip()
    texto = str(request.args.get('q', '')).strip()
    if not no_empleado and len(texto) < 2:
        return jsonify({'error': 'Indica no_empleado o al menos 2 caracteres de búsqueda (q).'}), 400
    try:
        limite = min(max(int(request.args.get('limite', 10)), 1), 25)
    except ValueError:
        limite = 10

    if no_empleado:
        filtro, params = 'BTRIM(ip.no_empleado::text) = %s', (no_empleado, limite)
    else:
        limpio = re.sub(r'\s+', ' ', texto.replace('%', '').replace('_', '')).strip()
        patron_nombre = f"%{'%'.join(limpio.split())}%" if limpio else '%'
        patron_numero = f"%{limpio.replace(' ', '')}%"
        filtro = (
            "(r.nombre_completo ILIKE %s "
            "OR REPLACE(COALESCE(ip.no_empleado::text, ''), ' ', '') ILIKE %s "
            "OR COALESCE(ip.no_empleado::text, '') ILIKE %s)"
        )
        params = (patron_nombre, patron_numero, f"%{limpio}%", limite)

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("ALTER TABLE registro ADD COLUMN IF NOT EXISTS estatus VARCHAR(20) DEFAULT 'ACTIVO'")
                asegurar_columna_nombre_completo(cur)
                cur.execute(
                    f"""
                    SELECT r.id, r.nombre_completo, ip.no_empleado, ip.empresa, ip.puesto,
                           ip.area, ip.turno,
                           COALESCE(NULLIF(UPPER(TRIM(r.estatus)), ''), 'ACTIVO') AS estatus
                    FROM registro r
                    JOIN LATERAL (
                        SELECT * FROM ingresos_puesto WHERE registro_id = r.id ORDER BY id DESC LIMIT 1
                    ) ip ON TRUE
                    WHERE {filtro}
                    ORDER BY r.nombre_completo
                    LIMIT %s
                    """,
                    params,
                )
                filas = cur.fetchall()
            conn.commit()
    except Exception as error:
        return jsonify({'error': str(error)}), 500

    return jsonify({'empleados': [
        {
            'registro_id': f[0],
            'nombre_completo': f[1],
            'no_empleado': f[2],
            'empresa': f[3],
            'puesto': f[4],
            'area': f[5],
            'turno': f[6],
            'estatus': f[7],
        }
        for f in filas
    ]})


@app.route('/api/employee-files', methods=['GET'])
def listar_archivos_empleado():
    curp = request.args.get('curp', '').strip()
    empresa = request.args.get('empresa', '').strip()
    registro_id = request.args.get('registro_id', '').strip()

    if not registro_id and (not curp or not empresa):
        return ("ERROR: registro_id o (curp y empresa) son obligatorios", 400)

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                asegurar_columna_documentos(cur)
                resolved_registro_id = resolver_registro_para_documentos(
                    cur,
                    registro_id=registro_id,
                    curp=curp,
                    empresa=empresa,
                )

                if not resolved_registro_id:
                    conn.commit()
                    return jsonify({'documentos': {}, 'registro_id': None}), 200

                documentos_guardados = leer_documentos_papeleria(cur, resolved_registro_id)
                documentos = serializar_documentos_para_respuesta(resolved_registro_id, documentos_guardados)

                # Compatibilidad con documentos legacy guardados en disco.
                if not documentos and curp and empresa:
                    documentos = buscar_documentos(curp, empresa)

            conn.commit()

        return jsonify({'documentos': documentos, 'registro_id': resolved_registro_id}), 200
    except Exception as e:
        print(f"Error detallado en /api/employee-files GET: {e}")
        return (f"ERROR: {str(e)}", 500)


@app.route('/api/employee-files', methods=['POST'])
def subir_archivo_empleado():
    curp = (request.form.get('curp') or '').strip()
    empresa = (request.form.get('empresa') or '').strip()
    registro_id = (request.form.get('registro_id') or '').strip()
    doc_key = (request.form.get('doc_key') or '').strip()
    archivo = request.files.get('file')

    if not doc_key or archivo is None:
        return ("ERROR: doc_key y file son obligatorios", 400)

    if not registro_id and (not curp or not empresa):
        return ("ERROR: registro_id o (curp y empresa) son obligatorios", 400)

    if doc_key not in DOC_FILENAME_KEYS:
        return ("ERROR: doc_key inválido", 400)

    mime_type = (archivo.mimetype or '').lower().strip()
    if mime_type not in DOC_ALLOWED_MIME_TYPES:
        return ("ERROR: Formato no permitido", 400)

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                asegurar_columna_documentos(cur)
                resolved_registro_id = resolver_registro_para_documentos(
                    cur,
                    registro_id=registro_id,
                    curp=curp,
                    empresa=empresa,
                )
                if not resolved_registro_id:
                    return ("ERROR: Empleado no encontrado", 404)

                if not curp or not empresa:
                    curp_db, empresa_db = obtener_curp_empresa_para_registro(cur, resolved_registro_id)
                    curp = curp or curp_db
                    empresa = empresa or empresa_db

                empresa_normalizada = normalizar_empresa(empresa or '')[0]
                file_name = construir_nombre_documento(curp, empresa_normalizada, doc_key, archivo.filename)
                contenido = archivo.read() or b''
                contenido_base64 = base64.b64encode(contenido).decode('ascii')

                documentos_guardados = leer_documentos_papeleria(cur, resolved_registro_id)
                documentos_guardados[doc_key] = {
                    'fileName': file_name,
                    'mimeType': mime_type,
                    'base64Content': contenido_base64,
                }

                cur.execute(
                    "UPDATE registro SET documentos_papeleria = %s WHERE id = %s",
                    (json.dumps(documentos_guardados), resolved_registro_id),
                )

            conn.commit()

        return jsonify({
            'ok': True,
            'registro_id': resolved_registro_id,
            'docKey': doc_key,
            'fileName': file_name,
            'previewUrl': f"/api/documentos-db/{resolved_registro_id}/{doc_key}",
        }), 200
    except Exception as e:
        print(f"Error detallado en /api/employee-files POST: {e}")
        return (f"ERROR: {str(e)}", 500)


@app.route('/api/employee-files', methods=['DELETE'])
def eliminar_archivo_empleado():
    curp = (request.args.get('curp') or '').strip()
    empresa = (request.args.get('empresa') or '').strip()
    registro_id = (request.args.get('registro_id') or '').strip()
    doc_key = (request.args.get('doc_key') or '').strip()

    if not doc_key:
        return ("ERROR: doc_key es obligatorio", 400)

    if not registro_id and (not curp or not empresa):
        return ("ERROR: registro_id o (curp y empresa) son obligatorios", 400)

    if doc_key not in DOC_FILENAME_KEYS:
        return ("ERROR: doc_key inválido", 400)

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                asegurar_columna_documentos(cur)
                resolved_registro_id = resolver_registro_para_documentos(
                    cur,
                    registro_id=registro_id,
                    curp=curp,
                    empresa=empresa,
                )
                if not resolved_registro_id:
                    return ("ERROR: Empleado no encontrado", 404)

                documentos_guardados = leer_documentos_papeleria(cur, resolved_registro_id)
                if doc_key in documentos_guardados:
                    del documentos_guardados[doc_key]
                    cur.execute(
                        "UPDATE registro SET documentos_papeleria = %s WHERE id = %s",
                        (json.dumps(documentos_guardados), resolved_registro_id),
                    )

                # Limpieza legacy en disco si existiera documento previo.
                if curp and empresa:
                    empresa_normalizada, directorio = normalizar_empresa(empresa)
                    directorio = asegurar_directorio(directorio)

                    file_name = construir_nombre_documento(curp, empresa_normalizada, doc_key, 'archivo.dat')
                    ruta = os.path.join(directorio, file_name)

                    if os.path.exists(ruta):
                        os.remove(ruta)
                    else:
                        prefijo = f"{limpiar_fragmento(curp)}-{limpiar_fragmento(empresa_normalizada)}-{DOC_FILENAME_KEYS[doc_key]}"
                        for existing_file in os.listdir(directorio) if os.path.isdir(directorio) else []:
                            if existing_file.upper().startswith(prefijo):
                                os.remove(os.path.join(directorio, existing_file))
                                break

            conn.commit()

        return ("OK", 200)
    except Exception as e:
        print(f"Error detallado en /api/employee-files DELETE: {e}")
        return (f"ERROR: {str(e)}", 500)


@app.route('/api/documentos-db/<int:registro_id>/<doc_key>', methods=['GET'])
def servir_documento_desde_db(registro_id, doc_key):
    if doc_key not in DOC_FILENAME_KEYS:
        return ("ERROR: doc_key inválido", 400)

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                asegurar_columna_documentos(cur)
                documentos_guardados = leer_documentos_papeleria(cur, registro_id)

        doc = documentos_guardados.get(doc_key)
        if not isinstance(doc, dict) or not doc.get('base64Content'):
            return ("ERROR: Archivo no encontrado", 404)

        contenido = base64.b64decode(doc.get('base64Content'))
        mime_type = (doc.get('mimeType') or 'application/octet-stream').strip() or 'application/octet-stream'
        file_name = (doc.get('fileName') or f"{doc_key}.dat").strip() or f"{doc_key}.dat"

        return send_file(
            BytesIO(contenido),
            mimetype=mime_type,
            as_attachment=False,
            download_name=file_name,
        )
    except Exception as e:
        print(f"Error detallado en /api/documentos-db: {e}")
        return (f"ERROR: {str(e)}", 500)


@app.route('/api/documentos/<empresa>/<path:file_name>', methods=['GET'])
def servir_documento_empleado(empresa, file_name):
    empresa_normalizada, directorio = normalizar_empresa(empresa)
    directorio = asegurar_directorio(directorio)
    if not os.path.isdir(directorio):
        return ("ERROR: Directorio no disponible", 404)

    mimetype, _ = mimetypes.guess_type(file_name)
    return send_from_directory(directorio, file_name, mimetype=mimetype or 'application/octet-stream')


def guardar_o_actualizar_ingreso(cur, payload):
    required_keys = [
        'nombre_candidato', 'empresa', 'no_empleado', 'personal', 'puesto', 'area',
        'turno', 'salario', 'pago', 'registro_id'
    ]

    faltantes = [k for k in required_keys if not str(payload.get(k, '')).strip()]
    if faltantes:
        return (f"ERROR: Fila incompleta ({', '.join(faltantes)})", 400)

    try:
        registro_id = int(str(payload.get('registro_id')).strip())
    except Exception:
        return ("ERROR: registro_id inválido", 400)

    valores = (
        str(payload.get('nombre_candidato')).strip(),
        str(payload.get('empresa')).strip(),
        str(payload.get('no_empleado')).strip(),
        str(payload.get('personal')).strip(),
        str(payload.get('puesto')).strip(),
        str(payload.get('area')).strip(),
        str(payload.get('turno')).strip(),
        str(payload.get('salario')).strip(),
        str(payload.get('pago')).strip(),
        registro_id,
    )

    cur.execute(
        """
        SELECT 1
        FROM ingresos_puesto
        WHERE registro_id = %s
        LIMIT 1
        """,
        (registro_id,),
    )

    existe = cur.fetchone() is not None

    if existe:
        cur.execute(
            """
            UPDATE ingresos_puesto
            SET nombre_candidato = %s,
                empresa = %s,
                no_empleado = %s,
                personal = %s,
                puesto = %s,
                area = %s,
                turno = %s,
                salario = %s,
                pago = %s
            WHERE registro_id = %s
            """,
            valores,
        )
    else:
        cur.execute(
            """
            INSERT INTO ingresos_puesto (
                nombre_candidato, empresa, no_empleado, personal, puesto, area,
                turno, salario, pago, registro_id
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            valores,
        )

    return ("OK", 200)


@app.route('/guardar-ingreso', methods=['POST'])
@app.route('/api/guardar-ingreso', methods=['POST'])
def guardar_ingreso():
    payload = request.get_json(silent=True) or {}

    if not isinstance(payload, dict) or not payload:
        return ("ERROR: No se recibieron datos para guardar", 400)

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                asegurar_esquema_ingresos_puesto(cur)
                resultado = guardar_o_actualizar_ingreso(cur, payload)
            conn.commit()

        return resultado
    except Exception as e:
        print(f"Error detallado: {e}")
        if hasattr(e, 'pgerror') and e.pgerror:
            print(f"PostgreSQL error: {e.pgerror}")
        if hasattr(e, 'diag') and e.diag:
            if getattr(e.diag, 'message_detail', None):
                print(f"Detalle: {e.diag.message_detail}")
            if getattr(e.diag, 'constraint_name', None):
                print(f"Constraint: {e.diag.constraint_name}")
            if getattr(e.diag, 'column_name', None):
                print(f"Columna: {e.diag.column_name}")
        print(f"Payload recibido en /guardar-ingreso: {payload}")
        return (f"ERROR: {str(e)}", 500)


@app.route('/guardar-ingresos', methods=['POST'])
@app.route('/api/guardar-ingresos', methods=['POST'])
def guardar_ingresos():
    payload = request.get_json(silent=True) or []

    if not isinstance(payload, list) or not payload:
        return ("ERROR: No se recibieron filas para guardar", 400)

    required_keys = [
        'nombre_candidato', 'empresa', 'no_empleado', 'personal', 'puesto',
        'area', 'turno', 'salario', 'pago', 'registro_id'
    ]

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                asegurar_esquema_ingresos_puesto(cur)
                for idx, fila in enumerate(payload, start=1):
                    if not isinstance(fila, dict):
                        return (f"ERROR: Fila {idx} inválida", 400)

                    resultado = guardar_o_actualizar_ingreso(cur, fila)
                    if resultado[1] != 200:
                        return (f"ERROR: Fila {idx}: {resultado[0]}", resultado[1])

            conn.commit()

        return ("OK", 200)
    except Exception as e:
        print(f"Error detallado: {e}")
        if hasattr(e, 'pgerror') and e.pgerror:
            print(f"PostgreSQL error: {e.pgerror}")
        if hasattr(e, 'diag') and e.diag:
            if getattr(e.diag, 'message_detail', None):
                print(f"Detalle: {e.diag.message_detail}")
            if getattr(e.diag, 'constraint_name', None):
                print(f"Constraint: {e.diag.constraint_name}")
            if getattr(e.diag, 'column_name', None):
                print(f"Columna: {e.diag.column_name}")
        print(f"Payload recibido en /guardar-ingresos: {payload}")
        return (f"ERROR: {str(e)}", 500)

#-----------------------------------------------------------------------------------------------------------------
@app.route('/admin/normalize-encuestas', methods=['POST'])
def admin_normalize_encuestas():
    """Endpoint temporal: normaliza los valores de `fuente` en encuesta_reclutamiento.
    Devuelve los recuentos antes y después. Usar con precaución (solo local).
    """
    case_sql = '''
UPDATE encuesta_reclutamiento
SET fuente = CASE
  WHEN UPPER(COALESCE(fuente, '')) LIKE '%FACEBOOK%' THEN 'FACEBOOK'
  WHEN UPPER(COALESCE(fuente, '')) LIKE '%POSTEO%' THEN 'POSTEO'
  WHEN UPPER(COALESCE(fuente, '')) LIKE '%VOLANTE%' THEN 'VOLANTE'
  WHEN UPPER(COALESCE(fuente, '')) LIKE '%RECOM%' THEN 'RECOMENDACION'
  WHEN UPPER(COALESCE(fuente, '')) LIKE '%AGENCIA%' AND (UPPER(COALESCE(fuente, '')) LIKE '%CW%' OR UPPER(COALESCE(fuente, '')) LIKE '%% C W%%') THEN 'RECLU CW'
  WHEN UPPER(COALESCE(fuente, '')) LIKE '%AGENCIA%' AND UPPER(COALESCE(fuente, '')) LIKE '%%PURO%%' THEN 'RECLU PURO'
  WHEN UPPER(COALESCE(fuente, '')) LIKE '%CW%' THEN 'RECLU CW'
  WHEN UPPER(COALESCE(fuente, '')) LIKE '%PURO%' THEN 'RECLU PURO'
  ELSE UPPER(TRIM(COALESCE(fuente, 'OTRO')))
END
WHERE fuente IS NOT NULL;
'''

    summary_sql = "SELECT fuente, COUNT(*) FROM encuesta_reclutamiento GROUP BY fuente ORDER BY COUNT(*) DESC;"

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(summary_sql)
                before = cur.fetchall()

                cur.execute(case_sql)
                conn.commit()

                cur.execute(summary_sql)
                after = cur.fetchall()

        return jsonify({'before': before, 'after': after}), 200
    except Exception as e:
        traceback.print_exc()
        return (f"ERROR: {str(e)}", 500)

@app.route('/admin/preview-encuestas', methods=['GET'])
def admin_preview_encuestas():
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM encuesta_reclutamiento LIMIT 20")
                filas = cur.fetchall()
                cols = [d[0] for d in cur.description]
        # convert to list of dicts
        data = [dict(zip(cols, f)) for f in filas]
        return jsonify(data), 200
    except Exception as e:
        traceback.print_exc()
        return (f"ERROR: {str(e)}", 500)

def expresion_fecha_local(cur, tabla, columna, tz):
    """SQL de la fecha en hora local y sus parámetros, según el tipo real de la columna.

    Una columna DATE (o TIMESTAMP sin zona) ya es una fecha local: pasarla por
    ``timezone()`` la toma como medianoche UTC y la mueve al día anterior en
    México, así que lo del día 1 caía en el mes anterior. Solo un TIMESTAMPTZ
    se convierte a la zona pedida.
    """
    cur.execute(
        "SELECT data_type FROM information_schema.columns WHERE table_name = %s AND column_name = %s",
        (tabla, columna),
    )
    fila = cur.fetchone()
    if fila and fila[0] == 'timestamp with time zone':
        return f'timezone(%s, {columna})', (tz,)
    return columna, ()


@app.route('/api/datos-grafica')
def api_datos_grafica():
    periodo = request.args.get('periodo')
    tz = request.args.get('tz') or 'America/Mexico_City'

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                fecha_sql, fecha_params = expresion_fecha_local(cur, 'encuesta_reclutamiento', 'fecha_registro', tz)
                fecha_sql_e = fecha_sql.replace('fecha_registro', 'e.fecha_registro')
                if periodo == 'mes':
                    mes = int(request.args.get('mes', '1'))

                    cur.execute("""
                        SELECT 1 FROM information_schema.columns
                        WHERE table_name = 'encuesta_reclutamiento' AND column_name = 'sub_fuente'
                    """)
                    has_sub = cur.fetchone() is not None

                    if has_sub:
                        query = """
                            SELECT
                              CASE
                                WHEN UPPER(COALESCE(sub_fuente, '')) LIKE '%%CW%%' THEN 'RECLU CW'
                                WHEN UPPER(COALESCE(sub_fuente, '')) LIKE '%%PURO%%' THEN 'RECLU PURO'
                                WHEN UPPER(TRIM(COALESCE(fuente, ''))) IN ('RECLU CW','RECLU PURO') THEN UPPER(TRIM(COALESCE(fuente, '')))
                                WHEN UPPER(COALESCE(fuente, '')) LIKE '%%FACEBOOK%%' THEN 'FACEBOOK'
                                WHEN UPPER(COALESCE(fuente, '')) LIKE '%%POSTEO%%' THEN 'POSTEO'
                                WHEN UPPER(COALESCE(fuente, '')) LIKE '%%VOLANTE%%' THEN 'VOLANTE'
                                WHEN UPPER(COALESCE(fuente, '')) LIKE '%%RECOM%%' THEN 'RECOMENDACION'
                                WHEN UPPER(COALESCE(fuente, '')) LIKE '%%AGENCIA%%' AND (UPPER(COALESCE(fuente, '')) LIKE '%%CW%%' OR UPPER(COALESCE(fuente, '')) LIKE '%% C W%%') THEN 'RECLU CW'
                                WHEN UPPER(COALESCE(fuente, '')) LIKE '%%AGENCIA%%' AND UPPER(COALESCE(fuente, '')) LIKE '%%PURO%%' THEN 'RECLU PURO'
                                WHEN UPPER(COALESCE(fuente, '')) LIKE '%%CW%%' THEN 'RECLU CW'
                                WHEN UPPER(COALESCE(fuente, '')) LIKE '%%PURO%%' THEN 'RECLU PURO'
                                ELSE UPPER(TRIM(COALESCE(fuente, 'OTRO')))
                              END as fuente_norm,
                              COUNT(*)
                            FROM encuesta_reclutamiento
                            WHERE EXTRACT(MONTH FROM {F}) = %s
                              AND EXTRACT(YEAR FROM {F}) = EXTRACT(YEAR FROM timezone(%s, now()))
                            GROUP BY fuente_norm
                        """
                    else:
                        query = """
                            SELECT
                              CASE
                                WHEN UPPER(TRIM(COALESCE(fuente, ''))) IN ('RECLU CW','RECLU PURO') THEN UPPER(TRIM(COALESCE(fuente, '')))
                                WHEN UPPER(COALESCE(fuente, '')) LIKE '%%FACEBOOK%%' THEN 'FACEBOOK'
                                WHEN UPPER(COALESCE(fuente, '')) LIKE '%%POSTEO%%' THEN 'POSTEO'
                                WHEN UPPER(COALESCE(fuente, '')) LIKE '%%VOLANTE%%' THEN 'VOLANTE'
                                WHEN UPPER(COALESCE(fuente, '')) LIKE '%%RECOM%%' THEN 'RECOMENDACION'
                                WHEN UPPER(COALESCE(fuente, '')) LIKE '%%AGENCIA%%' AND (UPPER(COALESCE(fuente, '')) LIKE '%%CW%%' OR UPPER(COALESCE(fuente, '')) LIKE '%% C W%%') THEN 'RECLU CW'
                                WHEN UPPER(COALESCE(fuente, '')) LIKE '%%AGENCIA%%' AND UPPER(COALESCE(fuente, '')) LIKE '%%PURO%%' THEN 'RECLU PURO'
                                WHEN UPPER(COALESCE(fuente, '')) LIKE '%%CW%%' THEN 'RECLU CW'
                                WHEN UPPER(COALESCE(fuente, '')) LIKE '%%PURO%%' THEN 'RECLU PURO'
                                ELSE UPPER(TRIM(COALESCE(fuente, 'OTRO')))
                              END as fuente_norm,
                              COUNT(*)
                            FROM encuesta_reclutamiento
                            WHERE EXTRACT(MONTH FROM {F}) = %s
                              AND EXTRACT(YEAR FROM {F}) = EXTRACT(YEAR FROM timezone(%s, now()))
                            GROUP BY fuente_norm
                        """
                    cur.execute(query.replace('{F}', fecha_sql), (*fecha_params, mes, *fecha_params, tz))
                    filas_raw = cur.fetchall()
                    resultados = {}
                    for row in filas_raw:
                        if isinstance(row, (list, tuple)) and len(row) >= 2:
                            try:
                                resultados[str(row[0])] = int(row[1])
                            except Exception:
                                resultados[str(row[0])] = 0

                    labels_orden = ['FACEBOOK', 'POSTEO', 'VOLANTE', 'RECOMENDACION', 'RECLU CW', 'RECLU PURO']
                    datos_ordenados = [int(resultados.get(label, 0)) for label in labels_orden]

                    return jsonify(datos_ordenados)

                elif periodo == 'reclutadores':
                    mes = int(request.args.get('mes', str(datetime.now().month)))

                    query = """
                        SELECT
                                                        TRIM(e.nombre_reclutador),
                            COUNT(e.id) AS total
                                                FROM encuesta_reclutamiento e
                                                WHERE NULLIF(TRIM(e.nombre_reclutador), '') IS NOT NULL
                                                    AND EXTRACT(MONTH FROM {FE}) = %s
                                                    AND EXTRACT(YEAR FROM {FE}) = EXTRACT(YEAR FROM timezone(%s, now()))
                                                GROUP BY TRIM(e.nombre_reclutador)
                                                ORDER BY total DESC, TRIM(e.nombre_reclutador) ASC
                    """
                    cur.execute(query.replace('{FE}', fecha_sql_e), (*fecha_params, mes, *fecha_params, tz))
                    filas = cur.fetchall()

                    datos = [
                        {
                            'nombre': str(row[0]).strip(),
                            'total': int(row[1] or 0),
                        }
                        for row in filas
                        if str(row[0] or '').strip()
                    ]
                    return jsonify(datos)

                elif periodo == '12meses':
                    query = """
                        SELECT EXTRACT(MONTH FROM {F}) as mes, COUNT(*)
                        FROM encuesta_reclutamiento
                        WHERE EXTRACT(YEAR FROM {F}) = EXTRACT(YEAR FROM timezone(%s, now()))
                        GROUP BY mes
                    """
                    cur.execute(query.replace('{F}', fecha_sql), (*fecha_params, *fecha_params, tz))
                    filas = cur.fetchall()

                    meses_counts = [0] * 12
                    for mes_val, total in filas:
                        m = int(mes_val)
                        if 1 <= m <= 12:
                            meses_counts[m - 1] = int(total)

                    return jsonify(meses_counts)

    except Exception as e:
        print(f"Error en API gráfica: {e}")
        traceback.print_exc()
        return jsonify([0] * 12), 500


# ===== ENDPOINTS PARA PERSONAL DE RECLUTAMIENTO =====

def _ensure_reclutamiento_schema(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS personal_reclutamiento (
            id SERIAL PRIMARY KEY,
            nombre VARCHAR(100) NOT NULL UNIQUE,
            team INT DEFAULT 1,
            fecha_registro DATE DEFAULT CURRENT_DATE,
            telefono VARCHAR(50)
        )
    """)
    for stmt in (
        "ALTER TABLE personal_reclutamiento ADD COLUMN IF NOT EXISTS team INT DEFAULT 1",
        "ALTER TABLE personal_reclutamiento ADD COLUMN IF NOT EXISTS telefono VARCHAR(50)",
        "ALTER TABLE personal_reclutamiento ALTER COLUMN telefono TYPE VARCHAR(50)",
        "ALTER TABLE encuesta_reclutamiento ADD COLUMN IF NOT EXISTS nombre_reclutador VARCHAR(255)",
        "ALTER TABLE encuesta_reclutamiento ADD COLUMN IF NOT EXISTS sub_fuente VARCHAR(50)",
    ):
        try:
            cur.execute(stmt)
        except Exception:
            pass


@app.route('/api/ingresos-por-team', methods=['GET'])
def obtener_ingresos_por_team():
    """Obtiene los reclutamientos por team para el mes solicitado."""
    try:
        mes = int(request.args.get('mes', str(datetime.now().month)))
        anio = int(request.args.get('anio', str(datetime.now().year)))
        if not 1 <= mes <= 12 or not 2000 <= anio <= 2100:
            return jsonify({'error': 'Mes o año inválido'}), 400

        with get_db_connection() as conn:
            with conn.cursor() as cur:
                _ensure_reclutamiento_schema(cur)
                cur.execute("""
                    SELECT p.id, p.nombre, COALESCE(p.team, 1), COUNT(e.id)
                    FROM personal_reclutamiento p
                    LEFT JOIN encuesta_reclutamiento e
                      ON LOWER(TRIM(COALESCE(e.nombre_reclutador, ''))) = LOWER(TRIM(p.nombre))
                     AND (
                         UPPER(TRIM(COALESCE(e.fuente, ''))) IN ('FACEBOOK', 'RECLU CW')
                         OR (
                             UPPER(TRIM(COALESCE(e.fuente, ''))) = 'AGENCIA'
                             AND UPPER(TRIM(COALESCE(e.sub_fuente, ''))) = 'CW'
                         )
                     )
                     AND EXTRACT(MONTH FROM e.fecha_registro) = %s
                     AND EXTRACT(YEAR FROM e.fecha_registro) = %s
                    WHERE COALESCE(p.team, 1) BETWEEN 1 AND 4
                    GROUP BY p.id, p.nombre, p.team
                    ORDER BY p.team, p.nombre
                """, (mes, anio))
                rows = cur.fetchall()

        equipos = {team: {'team': team, 'total': 0, 'reclutadores': []} for team in range(1, 5)}
        for reclutador_id, nombre, team, total in rows:
            team = int(team or 1)
            total = int(total or 0)
            equipos[team]['total'] += total
            equipos[team]['reclutadores'].append({
                'id': reclutador_id,
                'nombre': nombre,
                'total': total,
            })

        return jsonify({
            'mes': mes,
            'anio': anio,
            'equipos': list(equipos.values()),
        }), 200
    except Exception as e:
        print(f"Error en /api/ingresos-por-team: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/exportar-reclutamiento', methods=['GET'])
@app.route('/api/exportar-reclutamiento', methods=['GET'])
def exportar_reclutamiento():
    try:
        mes = int(request.args.get('mes', str(datetime.now().month)))
        anio = int(request.args.get('anio', str(datetime.now().year)))
        if not 1 <= mes <= 12 or not 2000 <= anio <= 2100:
            return jsonify({'error': 'Mes o año inválido'}), 400

        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    ALTER TABLE encuesta_reclutamiento
                    ADD COLUMN IF NOT EXISTS sub_fuente VARCHAR(50)
                """)
                cur.execute("""
                    ALTER TABLE encuesta_reclutamiento
                    ADD COLUMN IF NOT EXISTS registro_id INTEGER REFERENCES registro(id)
                """)
                cur.execute("""
                    ALTER TABLE encuesta_reclutamiento
                    ADD COLUMN IF NOT EXISTS nombre_empleado VARCHAR(200)
                """)
                cur.execute("""
                    ALTER TABLE encuesta_reclutamiento
                    ADD COLUMN IF NOT EXISTS nombre_reclutador VARCHAR(255)
                """)
                asegurar_columna_nombre_completo(cur)

                cur.execute("""
                    WITH encuestas_mes AS (
                        SELECT DISTINCT ON (COALESCE(registro_id, id))
                               id,
                               registro_id,
                               fuente,
                               sub_fuente,
                               nombre_reclutador,
                               nombre_empleado,
                               fecha_registro
                        FROM encuesta_reclutamiento
                        ORDER BY COALESCE(registro_id, id), id DESC
                    )
                    SELECT
                        COALESCE(r.fecha_registro, e.fecha_registro, CURRENT_DATE) AS f_reg,
                        CASE 
                            WHEN POSITION('RECOMEN' IN UPPER(COALESCE(e.fuente, ''))) > 0
                                 AND NULLIF(TRIM(COALESCE(r.nombre_completo, '')), '') IS NOT NULL 
                            THEN TRIM(r.nombre_completo)
                            WHEN POSITION('RECOMEN' IN UPPER(COALESCE(e.fuente, ''))) > 0
                                 AND NULLIF(TRIM(COALESCE(r.nombre_completo, '')), '') IS NULL 
                            THEN COALESCE(NULLIF(TRIM(e.nombre_empleado), ''), 'Sin nombre')
                            ELSE COALESCE(NULLIF(TRIM(r.nombre_completo), ''), NULLIF(TRIM(e.nombre_empleado), ''), 'Sin nombre')
                        END AS nombre_emp,
                        UPPER(TRIM(COALESCE(e.fuente, 'SIN MEDIO REGISTRADO'))) AS medio,
                        CASE
                            WHEN UPPER(TRIM(COALESCE(e.fuente, ''))) IN ('FACEBOOK', 'RECLU CW', 'RECLUTAMIENTO CW')
                                 OR (UPPER(TRIM(COALESCE(e.fuente, ''))) = 'AGENCIA' AND UPPER(TRIM(COALESCE(e.sub_fuente, ''))) = 'CW')
                            THEN COALESCE(NULLIF(TRIM(e.nombre_reclutador), ''), 'No especificado')
                            ELSE ''
                        END AS reclutador,
                        CASE
                            WHEN POSITION('RECOMEN' IN UPPER(COALESCE(e.fuente, ''))) > 0
                            THEN COALESCE(NULLIF(TRIM(e.nombre_empleado), ''), NULLIF(TRIM(e.nombre_reclutador), ''), 'No especificado')
                            ELSE ''
                        END AS persona_recomendo
                    FROM registro AS r
                    FULL OUTER JOIN encuestas_mes AS e 
                        ON e.registro_id = r.id
                    WHERE EXTRACT(MONTH FROM COALESCE(r.fecha_registro, e.fecha_registro)) = %s
                      AND EXTRACT(YEAR FROM COALESCE(r.fecha_registro, e.fecha_registro)) = %s
                    ORDER BY f_reg ASC NULLS LAST, nombre_emp ASC
                """, (mes, anio))
                filas = cur.fetchall()

        # Crear el archivo Excel con openpyxl estilizado
        workbook = openpyxl.Workbook()
        worksheet = workbook.active
        worksheet.title = 'Reclutamiento'
        worksheet.sheet_view.showGridLines = True

        encabezados = [
            'Fecha de Registro',
            'Mes',
            'Nombre del empleado',
            'Medio',
            'Nombre del Reclutador',
            'Nombre de la persona que recomendó'
        ]
        worksheet.append(encabezados)

        fill_header = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
        font_header = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
        border_thin = Border(
            left=Side(style='thin', color='D9D9D9'),
            right=Side(style='thin', color='D9D9D9'),
            top=Side(style='thin', color='D9D9D9'),
            bottom=Side(style='thin', color='D9D9D9'),
        )

        worksheet.row_dimensions[1].height = 28
        for col_idx in range(1, len(encabezados) + 1):
            cell = worksheet.cell(row=1, column=col_idx)
            cell.fill = fill_header
            cell.font = font_header
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

        nombres_meses = [
            'Enero', 'Febrero', 'Marzo', 'Abril', 'Mayo', 'Junio',
            'Julio', 'Agosto', 'Septiembre', 'Octubre', 'Noviembre', 'Diciembre',
        ]
        for idx, fila in enumerate(filas, start=2):
            f_fecha = fila[0]
            if hasattr(f_fecha, 'month'):
                nombre_mes = nombres_meses[f_fecha.month - 1]
            elif isinstance(f_fecha, str) and len(f_fecha) >= 7:
                try:
                    nombre_mes = nombres_meses[int(f_fecha.split('-')[1]) - 1]
                except Exception:
                    nombre_mes = nombres_meses[mes - 1]
            else:
                nombre_mes = nombres_meses[mes - 1]
            worksheet.append([
                f_fecha,
                nombre_mes,
                fila[1] or '',
                fila[2] or '',
                fila[3] or '',
                fila[4] or '',
            ])
            worksheet.row_dimensions[idx].height = 20
            for c_idx in range(1, len(encabezados) + 1):
                c = worksheet.cell(row=idx, column=c_idx)
                c.border = border_thin
                c.font = Font(name="Calibri", size=10)
                if c_idx in (1, 2, 4):
                    c.alignment = Alignment(horizontal="center", vertical="center")
                else:
                    c.alignment = Alignment(horizontal="left", vertical="center")
            if f_fecha and hasattr(f_fecha, 'month'):
                worksheet.cell(row=idx, column=1).number_format = 'dd/mm/yyyy'

        worksheet.freeze_panes = 'A2'
        if worksheet.dimensions:
            worksheet.auto_filter.ref = worksheet.dimensions

        for column_cells in worksheet.columns:
            column_letter = column_cells[0].column_letter
            max_length = max(len(str(cell.value or '')) for cell in column_cells)
            worksheet.column_dimensions[column_letter].width = min(max(max_length + 4, 16), 45)

        output = BytesIO()
        workbook.save(output)
        output.seek(0)
        filename = f"reporte_reclutamiento_{anio}_{mes:02d}.xlsx"
        
        return send_file(
            output,
            as_attachment=True,
            download_name=filename,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
    except Exception as e:
        print(f"Error en /api/exportar-reclutamiento: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/reclutadores-nombres', methods=['GET', 'POST', 'OPTIONS'])
def manejar_reclutadores():
    if request.method == 'OPTIONS':
        return '', 200

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                _ensure_reclutamiento_schema(cur)

                if request.method == 'POST':
                    datos = request.get_json(silent=True) or {}
                    nombre = str(datos.get('nombre', '')).strip()
                    telefono = str(datos.get('telefono', '')).strip()
                    try:
                        team = int(datos.get('team', 1))
                    except (TypeError, ValueError):
                        return jsonify({'error': 'El team debe ser un número válido.'}), 400

                    if not nombre:
                        return jsonify({'error': 'El nombre del reclutador es obligatorio.'}), 400
                    if not telefono:
                        return jsonify({'error': 'El teléfono del reclutador es obligatorio.'}), 400

                    cur.execute("""
                        INSERT INTO personal_reclutamiento (nombre, team, telefono)
                        VALUES (%s, %s, %s)
                        ON CONFLICT (nombre) DO UPDATE SET
                            team = EXCLUDED.team,
                            telefono = COALESCE(NULLIF(EXCLUDED.telefono, ''), personal_reclutamiento.telefono)
                        RETURNING id, nombre, team
                    """, (nombre, team, telefono))

                    row = cur.fetchone()
                    if row is None:
                        return jsonify({'error': 'No se pudo guardar el reclutador.'}), 500
                    conn.commit()
                    return jsonify({
                        'id': row[0],
                        'nombre': row[1],
                        'team': row[2],
                        'activo': True,
                    }), 201

                cur.execute("""
                    SELECT id, nombre, COALESCE(team, 1) as team, telefono
                    FROM personal_reclutamiento
                    ORDER BY nombre ASC
                """)
                rows = cur.fetchall()

        # La lista es pública (el formulario de registro la usa), pero los teléfonos
        # solo los ve el personal con sesión de admin o reclutamiento.
        usuario = getattr(g, 'usuario', None)
        ver_telefonos = bool(usuario and set(usuario.get('permisos') or []) & {'admin', 'reclutamiento'})
        reclutadores = [
            {'id': row[0], 'nombre': row[1], 'team': row[2], 'activo': True,
             **({'telefono': row[3]} if ver_telefonos else {})}
            for row in rows if row[1]
        ]
        return jsonify(reclutadores), 200

    except Exception as e:
        print(f"Error en /api/reclutadores-nombres: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/reclutadores-nombres/<int:reclutador_id>', methods=['POST', 'PUT', 'DELETE', 'OPTIONS'])
def actualizar_reclutador(reclutador_id):
    if request.method == 'OPTIONS':
        return '', 200

    if request.method == 'DELETE':
        try:
            with get_db_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM personal_reclutamiento WHERE id = %s", (reclutador_id,))
                    eliminado = cur.rowcount
                conn.commit()

            if not eliminado:
                return jsonify({'error': 'Reclutador no encontrado.'}), 404
            return jsonify({'ok': True}), 200
        except Exception as e:
            print(f"Error al eliminar reclutador: {e}")
            return jsonify({'error': str(e)}), 500

    datos = request.get_json(silent=True) or {}
    telefono = str(datos.get('telefono', '')).strip()
    try:
        team = int(datos.get('team', 1))
    except (TypeError, ValueError):
        return jsonify({'error': 'El team debe ser un número válido.'}), 400

    if not telefono:
        return jsonify({'error': 'El teléfono del reclutador es obligatorio.'}), 400

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE personal_reclutamiento SET telefono = %s WHERE id = %s",
                    (telefono, reclutador_id),
                )
                actualizado = cur.rowcount
                if actualizado:
                    cur.execute(
                        "UPDATE personal_reclutamiento SET team = %s WHERE id = %s",
                        (team, reclutador_id),
                    )
                    cur.execute(
                        "SELECT id, nombre, team, telefono FROM personal_reclutamiento WHERE id = %s",
                        (reclutador_id,),
                    )
                    row = cur.fetchone()
            conn.commit()

        if not actualizado:
            return jsonify({'error': 'Reclutador no encontrado.'}), 404
        return jsonify({
            'id': row[0],
            'nombre': row[1],
            'team': row[2],
            'telefono': row[3],
            'activo': True,
        }), 200
    except Exception as e:
        print(f"Error al actualizar reclutador: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/reclutadores-nombres/<int:reclutador_id>/telefono', methods=['DELETE', 'OPTIONS'])
def eliminar_telefono_reclutador(reclutador_id):
    if request.method == 'OPTIONS':
        return '', 200

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE personal_reclutamiento SET telefono = NULL WHERE id = %s",
                    (reclutador_id,),
                )
                actualizado = cur.rowcount
            conn.commit()

        if not actualizado:
            return jsonify({'error': 'Reclutador no encontrado.'}), 404
        return jsonify({'ok': True}), 200
    except Exception as e:
        print(f"Error al eliminar teléfono del reclutador: {e}")
        return jsonify({'error': str(e)}), 500

# =======================================================
@app.route('/api/exportar-excel', methods=['GET'])
def exportar_excel():
    try:
        # 1. Crear el libro de Excel con openpyxl
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Reporte"
        
        # Ejemplo de datos
        ws.append(["ID", "Nombre", "Empresa"])
        ws.append([1, "Ejemplo", "Cheong Woon"])

        # 2. Guardar en memoria
        output = BytesIO()
        wb.save(output)
        output.seek(0)

        # 3. Enviar como archivo descargable
        return send_file(
            output,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            download_name='reporte_personal.xlsx'
        )
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# =======================================================
# REGISTRO DE INDUCCIÓN DIARIO
# =======================================================

def _ensure_registro_induccion_schema(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS registro_induccion_diario (
            id SERIAL PRIMARY KEY,
            fecha DATE NOT NULL UNIQUE,
            nombre_archivo VARCHAR(255) NOT NULL,
            mime_type VARCHAR(100),
            archivo_base64 TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_registro_induccion_diario_fecha ON registro_induccion_diario(fecha)")


@app.route('/api/registro-induccion/estado-hoy', methods=['GET'])
def estado_registro_induccion_hoy():
    """Devuelve si el registro del día especificado (o hoy) ya fue subido."""
    fecha_param = request.args.get('fecha')
    if not fecha_param:
        fecha_param = datetime.now().strftime('%Y-%m-%d')
    try:
        datetime.strptime(fecha_param, '%Y-%m-%d')
    except ValueError:
        return jsonify({'error': 'Formato de fecha inválido (use YYYY-MM-DD)'}), 400

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                _ensure_registro_induccion_schema(cur)
                cur.execute(
                    "SELECT id, nombre_archivo, created_at FROM registro_induccion_diario WHERE fecha = %s",
                    (fecha_param,)
                )
                row = cur.fetchone()
                if row:
                    return jsonify({
                        'subido': True,
                        'fecha': fecha_param,
                        'id': row[0],
                        'nombre_archivo': row[1]
                    })
                return jsonify({
                    'subido': False,
                    'fecha': fecha_param,
                    'id': None,
                    'nombre_archivo': None
                })
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/registro-induccion/subir', methods=['POST'])
def subir_registro_induccion():
    """Sube o actualiza el registro de inducción para una fecha dada (por defecto hoy)."""
    archivo = (
        request.files.get('file')
        or request.files.get('archivo')
        or (list(request.files.values())[0] if request.files else None)
    )

    json_payload = request.get_json(silent=True) or {}
    fecha_param = request.form.get('fecha') or json_payload.get('fecha')
    if not fecha_param:
        fecha_param = datetime.now().strftime('%Y-%m-%d')
    try:
        datetime.strptime(str(fecha_param).strip(), '%Y-%m-%d')
        fecha_param = str(fecha_param).strip()
    except ValueError:
        return jsonify({'error': 'Formato de fecha inválido (use YYYY-MM-DD)'}), 400

    nombre_archivo = 'registro_induccion.pdf'
    mime_type = 'application/pdf'
    archivo_base64 = ''

    if archivo and archivo.filename:
        nombre_orig = archivo.filename.strip()
        ext = ('.' + nombre_orig.rsplit('.', 1)[-1].lower()) if '.' in nombre_orig else '.pdf'
        limpio = secure_filename(nombre_orig)
        if not limpio or limpio == ext.lstrip('.'):
            nombre_archivo = f"registro_induccion_{fecha_param}{ext}"
        else:
            if not limpio.lower().endswith(ext):
                limpio = f"{limpio}{ext}"
            nombre_archivo = limpio
        mime_type = archivo.mimetype or 'application/octet-stream'
        contenido = archivo.read() or b''
        if not contenido:
            return jsonify({'error': 'El archivo está vacío'}), 400
        archivo_base64 = base64.b64encode(contenido).decode('ascii')
    elif json_payload.get('archivo_base64') or request.form.get('archivo_base64'):
        raw_b64 = (json_payload.get('archivo_base64') or request.form.get('archivo_base64')).strip()
        if ',' in raw_b64:
            cabecera, raw_b64 = raw_b64.split(',', 1)
            if 'data:' in cabecera and ';' in cabecera:
                mime_type = cabecera.split('data:')[1].split(';')[0]
        archivo_base64 = raw_b64
        nombre_sugerido = json_payload.get('nombre_archivo') or request.form.get('nombre_archivo') or f"registro_induccion_{fecha_param}.pdf"
        nombre_archivo = secure_filename(nombre_sugerido) or f"registro_induccion_{fecha_param}.pdf"
    else:
        return jsonify({'error': 'El archivo es obligatorio'}), 400

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                _ensure_registro_induccion_schema(cur)
                cur.execute("""
                    INSERT INTO registro_induccion_diario (fecha, nombre_archivo, mime_type, archivo_base64, created_at)
                    VALUES (%s, %s, %s, %s, CURRENT_TIMESTAMP)
                    ON CONFLICT (fecha) DO UPDATE
                    SET nombre_archivo = EXCLUDED.nombre_archivo,
                        mime_type = EXCLUDED.mime_type,
                        archivo_base64 = EXCLUDED.archivo_base64,
                        created_at = CURRENT_TIMESTAMP
                    RETURNING id
                """, (fecha_param, nombre_archivo, mime_type, archivo_base64))
                registro_id = cur.fetchone()[0]
            conn.commit()
            return jsonify({
                'success': True,
                'mensaje': 'Registro del día guardado',
                'id': registro_id,
                'fecha': fecha_param,
                'nombre_archivo': nombre_archivo
            })
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/registro-induccion/historial-mes', methods=['GET'])
def historial_registro_induccion_mes():
    """Obtiene los días con registro subido en un mes y año dados."""
    try:
        mes = int(request.args.get('mes', datetime.now().month))
        anio = int(request.args.get('anio', datetime.now().year))
        if not 1 <= mes <= 12 or not 2000 <= anio <= 2100:
            return jsonify({'error': 'Mes o año inválido'}), 400

        with get_db_connection() as conn:
            with conn.cursor() as cur:
                _ensure_registro_induccion_schema(cur)
                cur.execute("""
                    SELECT id, fecha, nombre_archivo, mime_type
                    FROM registro_induccion_diario
                    WHERE EXTRACT(MONTH FROM fecha) = %s AND EXTRACT(YEAR FROM fecha) = %s
                    ORDER BY fecha ASC
                """, (mes, anio))
                rows = cur.fetchall()
                registros = [{
                    'id': r[0],
                    'fecha': r[1].strftime('%Y-%m-%d') if hasattr(r[1], 'strftime') else str(r[1]),
                    'nombre_archivo': r[2],
                    'mime_type': r[3]
                } for r in rows]
                return jsonify({
                    'mes': mes,
                    'anio': anio,
                    'registros': registros
                })
    except Exception as e:
        return jsonify({'error': str(e)}), 500


def _deducir_mime_type(nombre_archivo, mime_type, contenido):
    nombre_lower = (nombre_archivo or '').lower()
    if contenido.startswith(b'%PDF') or nombre_lower.endswith('.pdf'):
        return 'application/pdf'
    if contenido.startswith(b'\xff\xd8\xff') or nombre_lower.endswith(('.jpg', '.jpeg')):
        return 'image/jpeg'
    if contenido.startswith(b'\x89PNG') or nombre_lower.endswith('.png'):
        return 'image/png'
    if contenido.startswith(b'GIF') or nombre_lower.endswith('.gif'):
        return 'image/gif'
    if nombre_lower.endswith('.webp') or (len(contenido) > 12 and contenido[:4] == b'RIFF' and contenido[8:12] == b'WEBP'):
        return 'image/webp'
    return mime_type or 'application/pdf'


@app.route('/api/registro-induccion/archivo/<int:registro_id>', methods=['GET'])
def ver_archivo_registro_induccion(registro_id):
    """Devuelve el archivo de registro de inducción para visualización o descarga."""
    try:
        descargar = request.args.get('descargar') in ('1', 'true', 'True')
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                _ensure_registro_induccion_schema(cur)
                cur.execute(
                    "SELECT nombre_archivo, mime_type, archivo_base64 FROM registro_induccion_diario WHERE id = %s",
                    (registro_id,)
                )
                row = cur.fetchone()
                if not row:
                    return jsonify({'error': 'Registro no encontrado'}), 404

                nombre_archivo, mime_type, archivo_base64 = row
                contenido = base64.b64decode(archivo_base64)
                mime_real = _deducir_mime_type(nombre_archivo, mime_type, contenido)

                resp = send_file(
                    BytesIO(contenido),
                    mimetype=mime_real,
                    as_attachment=descargar,
                    download_name=nombre_archivo
                )
                disposition = 'attachment' if descargar else 'inline'
                resp.headers['Content-Disposition'] = f'{disposition}; filename="{nombre_archivo}"'
                return resp
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/registro-induccion/eliminar/<int:registro_id>', methods=['POST', 'DELETE'])
@app.route('/api/registro-induccion/<int:registro_id>', methods=['DELETE'])
def eliminar_registro_induccion(registro_id):
    """Elimina el registro de inducción por su ID."""
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                _ensure_registro_induccion_schema(cur)
                cur.execute(
                    "DELETE FROM registro_induccion_diario WHERE id = %s RETURNING id, fecha, nombre_archivo",
                    (registro_id,)
                )
                row = cur.fetchone()
                if not row:
                    return jsonify({'error': 'Registro no encontrado'}), 404
            conn.commit()
            return jsonify({
                'success': True,
                'mensaje': 'Registro de inducción eliminado correctamente',
                'id': row[0],
                'fecha': str(row[1]),
                'nombre_archivo': row[2]
            })
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/registro-induccion/detalle/<int:registro_id>', methods=['GET'])
def detalle_registro_induccion(registro_id):
    """Devuelve metadatos y data_url base64 del archivo para renderizado directo en cliente."""
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                _ensure_registro_induccion_schema(cur)
                cur.execute(
                    "SELECT nombre_archivo, mime_type, archivo_base64, fecha FROM registro_induccion_diario WHERE id = %s",
                    (registro_id,)
                )
                row = cur.fetchone()
                if not row:
                    return jsonify({'error': 'Registro no encontrado'}), 404

                nombre_archivo, mime_type, archivo_base64, fecha = row
                contenido_bytes = base64.b64decode(archivo_base64)
                mime_real = _deducir_mime_type(nombre_archivo, mime_type, contenido_bytes)

                return jsonify({
                    'id': registro_id,
                    'fecha': fecha.strftime('%Y-%m-%d') if hasattr(fecha, 'strftime') else str(fecha),
                    'nombre_archivo': nombre_archivo,
                    'mime_type': mime_real,
                    'data_url': f"data:{mime_real};base64,{archivo_base64}"
                })
    except Exception as e:
        return jsonify({'error': str(e)}), 500

# =======================================================
# Sesión y bitácora (se registran al final para cubrir todas las rutas).
auth.init_auth(app, lambda: get_db_connection(), normalizar_permisos, asegurar_esquema_sesion)
bitacora.init_bitacora(app, lambda: get_db_connection(), asegurar_esquema_sesion)
app.register_blueprint(telegram_api.crear_blueprint(
    lambda: get_db_connection(), normalizar_permisos, asegurar_esquema_sesion
))
app.register_blueprint(avisos.crear_blueprint(lambda: get_db_connection()))
app.register_blueprint(tareas.crear_blueprint(lambda: get_db_connection(), asegurar_esquema_sesion))
app.register_blueprint(memoria.crear_blueprint(lambda: get_db_connection(), asegurar_esquema_sesion))
app.register_blueprint(seguridad_api.crear_blueprint(lambda: get_db_connection()))

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 8000))
    app.run(host='0.0.0.0', port=port, debug=True)