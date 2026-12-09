(function () {
    let cpCatalogoCache = null;

    function normalizarClave(texto) {
        return String(texto || '')
            .normalize('NFD')
            .replace(/[\u0300-\u036f]/g, '')
            .toLowerCase()
            .replace(/[^a-z0-9]+/g, '_')
            .replace(/^_+|_+$/g, '');
    }

    function normalizarTextoBusqueda(texto) {
        return String(texto || '')
            .normalize('NFD')
            .replace(/[\u0300-\u036f]/g, '')
            .toUpperCase()
            .replace(/\s+/g, ' ')
            .trim();
    }

    function limpiarTexto(valor) {
        if (valor === null || valor === undefined) return '';
        return String(valor).replace(/\s+/g, ' ').trim();
    }

    function normalizarGenero(valor) {
        const raw = normalizarTextoBusqueda(valor);
        if (!raw) return '';
        if (raw === 'M' || raw === 'H' || raw === 'HOMBRE' || raw === 'MALE' || raw === 'VARON' || raw.startsWith('MASC')) {
            return 'MASCULINO';
        }
        if (raw === 'F' || raw === 'MUJER' || raw === 'FEMALE' || raw.startsWith('FEM')) {
            return 'FEMENINO';
        }
        return limpiarTexto(valor).toUpperCase();
    }

    function dividirNombreApellidos(nombreCompleto) {
        const limpio = limpiarTexto(nombreCompleto);
        if (!limpio) return { nombre: '', apellidos: '' };
        const palabras = limpio.split(' ').filter(Boolean);
        if (palabras.length >= 3) {
            return {
                nombre: palabras.slice(0, -2).join(' '),
                apellidos: palabras.slice(-2).join(' '),
            };
        }
        if (palabras.length === 2) {
            return { nombre: palabras[0], apellidos: palabras[1] };
        }
        return { nombre: palabras[0] || '', apellidos: '' };
    }

    async function cargarCatalogoCPMap() {
        if (cpCatalogoCache) return cpCatalogoCache;
        const mapa = new Map();
        try {
            const resp = await fetch('cp.csv');
            if (!resp.ok) {
                cpCatalogoCache = mapa;
                return mapa;
            }
            const texto = await resp.text();
            const lineas = texto.split(/\r?\n/).filter(Boolean);
            if (!lineas.length) {
                cpCatalogoCache = mapa;
                return mapa;
            }
            const headers = lineas[0].split('|').map((h) => h.trim());
            const idxCP = headers.indexOf('d_codigo');
            const idxCol = headers.indexOf('d_asenta');
            const idxMun = headers.indexOf('D_mnpio');
            const idxEst = headers.indexOf('d_estado');
            if (idxCP < 0 || idxCol < 0 || idxMun < 0 || idxEst < 0) {
                cpCatalogoCache = mapa;
                return mapa;
            }
            for (let i = 1; i < lineas.length; i += 1) {
                const parts = lineas[i].split('|');
                const cp = (parts[idxCP] || '').trim();
                if (!cp) continue;
                const colonia = (parts[idxCol] || '').trim();
                const municipio = (parts[idxMun] || '').trim();
                const estado = (parts[idxEst] || '').trim();
                let entry = mapa.get(cp);
                if (!entry) {
                    entry = { municipio, estado, colonias: [] };
                    mapa.set(cp, entry);
                }
                if (colonia && !entry.colonias.includes(colonia)) {
                    entry.colonias.push(colonia);
                }
            }
        } catch (_) {
            // Si cp.csv no está disponible, se deja mapa vacío y los no encontrados quedan en blanco.
        }
        cpCatalogoCache = mapa;
        return mapa;
    }

    function escaparRegex(texto) {
        return texto.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    }

    function quitarTerminoDeTexto(textoOriginal, termino) {
        if (!textoOriginal || !termino) return textoOriginal;
        const normOrig = normalizarTextoBusqueda(textoOriginal);
        const normTerm = normalizarTextoBusqueda(termino);
        if (!normTerm) return textoOriginal;
        if (!normOrig.includes(normTerm)) return textoOriginal;

        const pattern = normTerm
            .split('')
            .map((ch) => (ch === ' ' ? '\\s+' : escaparRegex(ch)))
            .join('');
        const sinAcentos = textoOriginal
            .normalize('NFD')
            .replace(/[\u0300-\u036f]/g, '');
        const match = sinAcentos.match(new RegExp(pattern, 'i'));
        if (!match || match.index === undefined) return textoOriginal;
        return `${textoOriginal.slice(0, match.index)} ${textoOriginal.slice(match.index + match[0].length)}`
            .replace(/\s+/g, ' ')
            .trim();
    }

    function parsearDomicilio(domicilioTexto, cpMap) {
        const resultado = {
            codigo_postal: '',
            colonia: '',
            calle: '',
            num_ext: '',
            num_int: '',
            municipio: '',
            estado: '',
        };
        let restante = limpiarTexto(domicilioTexto);
        if (!restante) return resultado;

        // 1. Identificar primero el Código Postal.
        const cpEtiquetado = restante.match(/\b(?:C\.?\s*P\.?|CODIGO\s+POSTAL)\s*:?\s*#?\s*(\d{5})\b/i);
        let cpEncontrado = cpEtiquetado ? cpEtiquetado[1] : '';
        if (!cpEncontrado) {
            const candidatos = [...restante.matchAll(/\b(\d{5})\b/g)].map((m) => m[1]);
            if (candidatos.length) {
                cpEncontrado = candidatos.find((c) => cpMap && cpMap.has(c)) || candidatos[candidatos.length - 1];
            }
        }

        if (cpEncontrado) {
            resultado.codigo_postal = cpEncontrado;
            restante = restante
                .replace(new RegExp(`\\b(?:C\\.?\\s*P\\.?|CODIGO\\s+POSTAL)?\\s*:?\\s*#?\\s*${cpEncontrado}\\b`, 'i'), ' ')
                .replace(/\s+/g, ' ')
                .trim();

            const infoCP = cpMap ? cpMap.get(cpEncontrado) : null;
            if (infoCP) {
                resultado.municipio = infoCP.municipio || '';
                resultado.estado = infoCP.estado || '';

                const coloniasOrdenadas = [...(infoCP.colonias || [])].sort((a, b) => b.length - a.length);
                const restNorm = normalizarTextoBusqueda(restante);
                for (const col of coloniasOrdenadas) {
                    const colNorm = normalizarTextoBusqueda(col);
                    if (colNorm && restNorm.includes(colNorm)) {
                        resultado.colonia = col;
                        restante = quitarTerminoDeTexto(restante, col);
                        break;
                    }
                }
            }
        }

        // 2. Quitar municipio/estado conocidos.
        if (resultado.estado) {
            restante = quitarTerminoDeTexto(restante, resultado.estado);
            restante = restante.replace(/\bN\.?\s*L\.?\b/gi, ' ').trim();
        }
        if (resultado.municipio) {
            restante = quitarTerminoDeTexto(restante, resultado.municipio);
        }

        // 3. Colonia explícita si aún no se encontró.
        if (!resultado.colonia) {
            const colMatch = restante.match(/\b(?:COL\.?|COLONIA)\s*:?\s*([^,]+)(?:,|$)/i);
            if (colMatch) {
                resultado.colonia = limpiarTexto(colMatch[1]);
                restante = restante.replace(colMatch[0], ' ').trim();
            }
        } else {
            restante = restante.replace(/\b(?:COL\.?|COLONIA)\s*:?\s*/gi, ' ').trim();
        }

        // 4. Número interior si viene explícito.
        const intMatch = restante.match(/\b(?:INT\.?|INTERIOR|DEPTO\.?|DTO\.?)\s*:?\s*#?\s*([A-Za-z0-9\-]+)\b/i);
        if (intMatch) {
            resultado.num_int = limpiarTexto(intMatch[1]);
            restante = restante.replace(intMatch[0], ' ').trim();
        }

        // 5. Número exterior después del nombre de la calle.
        const extMatch = restante.match(/\b(?:NO\.?|NUM\.?|N[UÚ]MERO|#)\s*:?\s*(\d+[A-Za-z0-9\-]*|S\/N)\b/i)
            || restante.match(/(?:^|\s)(\d{1,5}[A-Za-z]?|S\/N)(?=\s*(?:,|$))/);
        if (extMatch) {
            resultado.num_ext = limpiarTexto(extMatch[1]);
            restante = restante.replace(extMatch[0], ' ').trim();
        }

        // 6. Calle restante.
        const calleLimpia = restante
            .replace(/^\s*(?:CALLE|C\.|AV\.?|AVENIDA|BLVD\.?|BOULEVARD|PRIV\.?|PRIVADA)\s+/i, (m) => {
                return /^\s*(?:CALLE|C\.)\s+/i.test(m) ? '' : m;
            })
            .replace(/[,;|]+/g, ' ')
            .replace(/\s+/g, ' ')
            .trim();
        if (calleLimpia) {
            resultado.calle = calleLimpia;
        }

        return resultado;
    }

    const MESES_TEXTO = {
        ene: '01', enero: '01', jan: '01',
        feb: '02', febrero: '02',
        mar: '03', marzo: '03',
        abr: '04', abril: '04', apr: '04',
        may: '05', mayo: '05',
        jun: '06', junio: '06',
        jul: '07', julio: '07',
        ago: '08', agosto: '08', aug: '08',
        sep: '09', sept: '09', septiembre: '09', set: '09',
        oct: '10', octubre: '10',
        nov: '11', noviembre: '11',
        dic: '12', diciembre: '12', dec: '12',
    };

    function normalizarFechaExcel(valor) {
        if (valor === null || valor === undefined || valor === '') return '';
        if (valor instanceof Date && !Number.isNaN(valor.getTime())) {
            const y = valor.getFullYear();
            const m = String(valor.getMonth() + 1).padStart(2, '0');
            const d = String(valor.getDate()).padStart(2, '0');
            return `${y}-${m}-${d}`;
        }
        if (typeof valor === 'number' && Number.isFinite(valor) && valor >= 1 && valor < 100000) {
            if (typeof XLSX !== 'undefined' && XLSX.SSF && typeof XLSX.SSF.parse_date_code === 'function') {
                const parsed = XLSX.SSF.parse_date_code(valor);
                if (parsed && parsed.y && parsed.m && parsed.d) {
                    return `${String(parsed.y).padStart(4, '0')}-${String(parsed.m).padStart(2, '0')}-${String(parsed.d).padStart(2, '0')}`;
                }
            }
            const utcDays = Math.floor(valor - 25569);
            const fecha = new Date(utcDays * 86400 * 1000);
            if (!Number.isNaN(fecha.getTime())) {
                return fecha.toISOString().slice(0, 10);
            }
        }
        const texto = limpiarTexto(valor);
        if (!texto) return '';

        // Número en texto (ej. "34773")
        if (/^\d{4,5}(\.\d+)?$/.test(texto)) {
            const num = Number(texto);
            if (num >= 1000 && num < 100000) {
                return normalizarFechaExcel(num);
            }
        }

        const iso = texto.match(/^(\d{4})[\/\-.](\d{1,2})[\/\-.](\d{1,2})/);
        if (iso) {
            return `${iso[1]}-${iso[2].padStart(2, '0')}-${iso[3].padStart(2, '0')}`;
        }

        const latam = texto.match(/^(\d{1,2})[\/\-.](\d{1,2})[\/\-.](\d{2,4})/);
        if (latam) {
            let p1 = Number(latam[1]);
            let p2 = Number(latam[2]);
            let anio = Number(latam[3]);
            if (latam[3].length === 2) {
                anio += anio <= 35 ? 2000 : 1900;
            }
            let dia = p1;
            let mes = p2;
            if (mes > 12 && dia <= 12) {
                // Formato MM/DD/YYYY cuando el segundo número excede 12
                dia = p2;
                mes = p1;
            }
            if (mes >= 1 && mes <= 12 && dia >= 1 && dia <= 31) {
                return `${String(anio).padStart(4, '0')}-${String(mes).padStart(2, '0')}-${String(dia).padStart(2, '0')}`;
            }
        }

        // Fechas con mes en texto: "15-mar-1995", "15 de marzo de 1995", "15 ENE 90"
        const mesTextoMatch = texto
            .normalize('NFD')
            .replace(/[\u0300-\u036f]/g, '')
            .toLowerCase()
            .match(/(\d{1,2})\s*(?:de\s+|[\/\-\s])([a-z]{3,10})\s*(?:de(?:l)?\s+|[\/\-\s])(\d{2,4})/);
        if (mesTextoMatch) {
            const mesNum = MESES_TEXTO[mesTextoMatch[2]];
            if (mesNum) {
                let anio = Number(mesTextoMatch[3]);
                if (mesTextoMatch[3].length === 2) {
                    anio += anio <= 35 ? 2000 : 1900;
                }
                const dia = mesTextoMatch[1].padStart(2, '0');
                return `${String(anio).padStart(4, '0')}-${mesNum}-${dia}`;
            }
        }

        return texto;
    }

    const ALIAS_ENCABEZADOS = {
        // Lugar de nacimiento / procedencia (evaluados antes que 'nacimiento' o 'estado')
        lugar_de_nacimiento: 'procedencia',
        lugar_nacimiento: 'procedencia',
        lug_nacimiento: 'procedencia',
        estado_de_nacimiento: 'procedencia',
        estado_nacimiento: 'procedencia',
        entidad_nacimiento: 'procedencia',
        municipio_nacimiento: 'procedencia',
        de_donde_vienes: 'procedencia',
        procedencia: 'procedencia',
        origen: 'procedencia',
        nacionalidad: 'nacionalidad',

        // Emergencia (evaluados antes que 'nombre' o 'telefono')
        nombre_emergencia: 'nombre_emergencia',
        contacto_emergencia: 'nombre_emergencia',
        emergencia_nombre: 'nombre_emergencia',
        parentesco_emergencia: 'parentesco_emergencia',
        emergencia_parentesco: 'parentesco_emergencia',
        parentesco: 'parentesco_emergencia',
        telefono_emergencia: 'telefono_emergencia',
        tel_emergencia: 'telefono_emergencia',
        emergencia_telefono: 'telefono_emergencia',
        tel_contacto: 'telefono_emergencia',

        // Fechas
        fecha_de_nacimiento: 'fecha_nacimiento',
        fecha_nacimiento: 'fecha_nacimiento',
        fec_nacimiento: 'fecha_nacimiento',
        f_nacimiento: 'fecha_nacimiento',
        fecha_nac: 'fecha_nacimiento',
        fec_nac: 'fecha_nacimiento',
        f_nac: 'fecha_nacimiento',
        nacimiento: 'fecha_nacimiento',
        fecha_de_registro: 'fecha_registro',
        fecha_registro: 'fecha_registro',
        fecha_de_ingreso: 'fecha_registro',
        fecha_ingreso: 'fecha_registro',
        fec_ingreso: 'fecha_registro',
        f_ingreso: 'fecha_registro',
        fecha_alta: 'fecha_registro',
        ingreso: 'fecha_registro',

        // Nombres
        nombre_completo: 'nombre_completo',
        nombre_del_empleado: 'nombre_completo',
        nombre_empleado: 'nombre_completo',
        apellido_paterno: 'apellido_paterno',
        primer_apellido: 'apellido_paterno',
        ap_paterno: 'apellido_paterno',
        apellido_materno: 'apellido_materno',
        segundo_apellido: 'apellido_materno',
        ap_materno: 'apellido_materno',
        apellidos: 'apellidos',
        apellido: 'apellidos',
        nombres: 'nombre',
        nombre: 'nombre',

        // Personales e IDs
        edad: 'edad',
        genero: 'genero',
        sexo: 'genero',
        estado_civil: 'estado_civil',
        edo_civil: 'estado_civil',
        curp: 'curp',
        rfc: 'rfc',
        numero_seguro_social: 'nss',
        numero_de_seguro_social: 'nss',
        no_de_seguro_social: 'nss',
        num_seguro_social: 'nss',
        seguro_social: 'nss',
        no_imss: 'nss',
        no_nss: 'nss',
        nss: 'nss',
        imss: 'nss',
        telefono_movil: 'tel_movil',
        tel_movil: 'tel_movil',
        tel_celular: 'tel_movil',
        telefono: 'tel_movil',
        celular: 'tel_movil',
        movil: 'tel_movil',
        correo_electronico: 'correo',
        correo: 'correo',
        email: 'correo',
        e_mail: 'correo',

        // Domicilio
        domicilio_completo: 'domicilio',
        direccion_completa: 'domicilio',
        domicilio: 'domicilio',
        direccion: 'domicilio',
        codigo_postal: 'codigo_postal',
        cod_postal: 'codigo_postal',
        c_p: 'codigo_postal',
        cp: 'codigo_postal',
        colonia: 'colonia',
        calle: 'calle',
        numero_exterior: 'num_ext',
        num_exterior: 'num_ext',
        no_exterior: 'num_ext',
        num_ext: 'num_ext',
        no_ext: 'num_ext',
        exterior: 'num_ext',
        numero_interior: 'num_int',
        num_interior: 'num_int',
        no_interior: 'num_int',
        num_int: 'num_int',
        no_int: 'num_int',
        interior: 'num_int',
        municipio: 'municipio',
        delegacion: 'municipio',
        alcaldia: 'municipio',
        ciudad: 'municipio',
        entidad_federativa: 'estado',
        estado: 'estado',
        entidad: 'estado',

        // Laborales
        numero_de_empleado: 'no_empleado',
        numero_empleado: 'no_empleado',
        num_empleado: 'no_empleado',
        no_empleado: 'no_empleado',
        no_emp: 'no_empleado',
        num_emp: 'no_empleado',
        clave_empleado: 'no_empleado',
        id_empleado: 'no_empleado',
        puesto: 'puesto',
        categoria: 'puesto',
        departamento: 'area',
        area: 'area',
        turno: 'turno',
        salario_diario: 'salario',
        salario: 'salario',
        sueldo: 'salario',
        estatus: 'estatus',
        status: 'estatus',
    };

    const ALIAS_ORDENADOS = Object.entries(ALIAS_ENCABEZADOS)
        .sort((a, b) => b[0].length - a[0].length);

    function mapearCampoEncabezado(rawHeader) {
        const clave = normalizarClave(rawHeader);
        if (!clave) return '';
        if (ALIAS_ENCABEZADOS[clave]) return ALIAS_ENCABEZADOS[clave];
        for (const [alias, campo] of ALIAS_ORDENADOS) {
            if (clave.includes(alias)) return campo;
        }
        return '';
    }

    function calcularEdadTexto(fechaIso) {
        if (!fechaIso || !/^\d{4}-\d{2}-\d{2}$/.test(fechaIso)) return '';
        const partes = fechaIso.split('-').map(Number);
        const hoy = new Date();
        let edad = hoy.getFullYear() - partes[0];
        const mDiff = (hoy.getMonth() + 1) - partes[1];
        if (mDiff < 0 || (mDiff === 0 && hoy.getDate() < partes[2])) {
            edad -= 1;
        }
        return edad > 0 && edad < 120 ? String(edad) : '';
    }

    async function leerYNormalizarExcel(file) {
        if (typeof XLSX === 'undefined') {
            throw new Error('No se cargó la librería XLSX. Recarga la página.');
        }
        const buffer = await file.arrayBuffer();
        const workbook = XLSX.read(buffer, { type: 'array', cellDates: false });
        const primeraHoja = workbook.SheetNames[0];
        if (!primeraHoja) {
            throw new Error('El archivo Excel no contiene hojas.');
        }
        const filasRaw = XLSX.utils.sheet_to_json(workbook.Sheets[primeraHoja], { header: 1, defval: '' });
        if (!filasRaw.length) {
            throw new Error('El archivo Excel está vacío.');
        }

        let headerIdx = -1;
        let mejorPuntaje = 0;
        let columnasMapeadas = [];
        for (let i = 0; i < Math.min(filasRaw.length, 25); i += 1) {
            const row = filasRaw[i];
            if (!Array.isArray(row)) continue;
            const mapped = row.map(mapearCampoEncabezado);
            const reconocidas = mapped.filter(Boolean).length;
            if (reconocidas >= 2 && reconocidas > mejorPuntaje) {
                mejorPuntaje = reconocidas;
                headerIdx = i;
                columnasMapeadas = mapped;
            }
        }
        if (headerIdx < 0) {
            throw new Error('No se reconocieron encabezados válidos en el Excel (ej. nombre_completo, nombre, apellidos, CURP, RFC, NSS).');
        }

        const cpMap = await cargarCatalogoCPMap();
        const empleados = [];

        for (let i = headerIdx + 1; i < filasRaw.length; i += 1) {
            const row = filasRaw[i];
            if (!Array.isArray(row) || row.every((cell) => limpiarTexto(cell) === '')) {
                continue;
            }
            const rawObj = {};
            for (let c = 0; c < columnasMapeadas.length; c += 1) {
                const campo = columnasMapeadas[c];
                if (!campo) continue;
                const val = row[c];
                if (limpiarTexto(val) === '' && typeof val !== 'number') continue;
                if (campo === 'fecha_registro' || campo === 'fecha_nacimiento') {
                    const f = normalizarFechaExcel(val);
                    if (f && !rawObj[campo]) rawObj[campo] = f;
                } else {
                    const txt = limpiarTexto(val);
                    if (txt && !rawObj[campo]) rawObj[campo] = txt;
                }
            }

            // Resolver nombre / apellidos / nombre_completo (últimas 2 palabras = apellidos).
            let nombreCompleto = rawObj.nombre_completo || '';
            let nombre = rawObj.nombre || '';
            let apellidos = rawObj.apellidos || [rawObj.apellido_paterno, rawObj.apellido_materno].filter(Boolean).join(' ').trim();

            if (!nombreCompleto && (nombre || apellidos)) {
                if (nombre && apellidos) {
                    nombreCompleto = `${nombre} ${apellidos}`.replace(/\s+/g, ' ').trim();
                } else {
                    const baseNombre = nombre || apellidos;
                    nombreCompleto = baseNombre;
                    const div = dividirNombreApellidos(baseNombre);
                    nombre = div.nombre;
                    apellidos = div.apellidos;
                }
            } else if (nombreCompleto && (!nombre || !apellidos)) {
                const div = dividirNombreApellidos(nombreCompleto);
                if (!nombre) nombre = div.nombre;
                if (!apellidos) apellidos = div.apellidos;
            }

            // Resolver domicilio junto vs separado (CP primero -> resto dirección -> lo no encontrado en blanco).
            let cp = limpiarTexto(rawObj.codigo_postal || '');
            if (/^\d{4}$/.test(cp)) cp = cp.padStart(5, '0');
            let colonia = limpiarTexto(rawObj.colonia || '');
            let calle = limpiarTexto(rawObj.calle || '');
            let numExt = limpiarTexto(rawObj.num_ext || '');
            let numInt = limpiarTexto(rawObj.num_int || '');
            let municipio = limpiarTexto(rawObj.municipio || '');
            let estado = limpiarTexto(rawObj.estado || '');

            if (rawObj.domicilio) {
                const domParsed = parsearDomicilio(rawObj.domicilio, cpMap);
                if (!cp) cp = domParsed.codigo_postal;
                if (!colonia) colonia = domParsed.colonia;
                if (!calle) calle = domParsed.calle;
                if (!numExt) numExt = domParsed.num_ext;
                if (!numInt) numInt = domParsed.num_int;
                if (!municipio) municipio = domParsed.municipio;
                if (!estado) estado = domParsed.estado;
            } else if (cp && (!municipio || !estado) && cpMap.has(cp)) {
                const infoCP = cpMap.get(cp);
                if (!municipio) municipio = infoCP.municipio || '';
                if (!estado) estado = infoCP.estado || '';
            }

            const curp = limpiarTexto(rawObj.curp || '').toUpperCase();
            const rfc = limpiarTexto(rawObj.rfc || '').toUpperCase();
            const nss = limpiarTexto(rawObj.nss || '');
            const genero = normalizarGenero(rawObj.genero || '');
            const fechaNac = rawObj.fecha_nacimiento || '';
            const edad = rawObj.edad || calcularEdadTexto(fechaNac);
            const nacionalidad = limpiarTexto(rawObj.nacionalidad || '');
            const procedencia = limpiarTexto(rawObj.procedencia || '');

            if (!nombreCompleto && !rawObj.no_empleado && !curp && !rfc && !nss) continue;

            empleados.push({
                fecha_registro: rawObj.fecha_registro || '',
                nombre_completo: nombreCompleto,
                nombre,
                apellidos,
                fecha_nacimiento: fechaNac,
                edad,
                genero,
                estado_civil: rawObj.estado_civil || '',
                nacionalidad,
                procedencia,
                curp,
                rfc,
                nss,
                tel_movil: rawObj.tel_movil || '',
                correo: rawObj.correo || '',
                codigo_postal: cp,
                colonia,
                calle,
                num_ext: numExt,
                num_int: numInt,
                municipio,
                estado,
                nombre_emergencia: rawObj.nombre_emergencia || '',
                parentesco_emergencia: rawObj.parentesco_emergencia || '',
                telefono_emergencia: rawObj.telefono_emergencia || '',
                no_empleado: rawObj.no_empleado || '',
                puesto: rawObj.puesto || '',
                area: rawObj.area || '',
                turno: rawObj.turno || '',
                salario: rawObj.salario || '',
                estatus: rawObj.estatus || '',
            });
        }

        if (!empleados.length) {
            throw new Error('No se encontraron registros de empleados válidos en el archivo.');
        }
        return empleados;
    }

    async function subirExcelListadoGeneral({ empresa, file, postConFallback, onSuccess, onProgress }) {
        const empleados = await leerYNormalizarExcel(file);
        const TAM_LOTE = 250;
        let totalInsertados = 0;
        let totalActualizados = 0;
        let totalOmitidos = 0;

        for (let inicio = 0; inicio < empleados.length; inicio += TAM_LOTE) {
            const lote = empleados.slice(inicio, inicio + TAM_LOTE);
            if (typeof onProgress === 'function') {
                onProgress(Math.min(inicio + lote.length, empleados.length), empleados.length);
            }
            const { respuesta, texto } = await postConFallback(
                `/api/importar-empleados/${encodeURIComponent(empresa)}`,
                { empleados: lote },
            );
            const resultado = JSON.parse(texto || '{}');
            if (!respuesta.ok) {
                throw new Error(resultado.error || `Error ${respuesta.status}: ${texto}`);
            }
            totalInsertados += Number(resultado.insertados || 0);
            totalActualizados += Number(resultado.actualizados || 0);
            totalOmitidos += Number(resultado.omitidos || 0);
        }

        if (typeof onSuccess === 'function') {
            await onSuccess();
        }
        alert(
            `Listado actualizado correctamente.\n` +
            `Procesados: ${empleados.length}\n` +
            `Nuevos: ${totalInsertados}\n` +
            `Actualizados (solo datos nuevos/faltantes): ${totalActualizados}` +
            (totalOmitidos ? `\nOmitidos: ${totalOmitidos}` : ''),
        );
        return {
            ok: true,
            total: empleados.length,
            insertados: totalInsertados,
            actualizados: totalActualizados,
            omitidos: totalOmitidos,
        };
    }

    window.ListadoExcelHelper = {
        dividirNombreApellidos,
        normalizarGenero,
        normalizarFechaExcel,
        parsearDomicilio,
        leerYNormalizarExcel,
        subirExcelListadoGeneral,
    };
})();
