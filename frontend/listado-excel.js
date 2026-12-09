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
        const idx = normOrig.indexOf(normTerm);
        if (idx < 0) return textoOriginal;

        // Reconstruye removiendo el segmento coincidente de forma tolerante a acentos.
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

        // 1. Identificar primero el Código Postal (prioriza etiqueta C.P./CP o coincidencia en catálogo).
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

        // 2. Quitar municipio/estado conocidos y etiquetas de estado si quedaron en el texto.
        if (resultado.estado) {
            restante = quitarTerminoDeTexto(restante, resultado.estado);
            restante = restante.replace(/\bN\.?\s*L\.?\b/gi, ' ').trim();
        }
        if (resultado.municipio) {
            restante = quitarTerminoDeTexto(restante, resultado.municipio);
        }

        // 3. Si aún no hay colonia, buscar etiqueta explícita "Col." o "Colonia".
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

        // 5. Número exterior (#123, No. 123, 123A, S/N) después del nombre de la calle.
        const extMatch = restante.match(/\b(?:NO\.?|NUM\.?|N[UÚ]MERO|#)\s*:?\s*(\d+[A-Za-z0-9\-]*|S\/N)\b/i)
            || restante.match(/(?:^|\s)(\d{1,5}[A-Za-z]?|S\/N)(?=\s*(?:,|$))/);
        if (extMatch) {
            resultado.num_ext = limpiarTexto(extMatch[1]);
            restante = restante.replace(extMatch[0], ' ').trim();
        }

        // 6. Lo restante corresponde a la calle (limpio de etiquetas y comas sobrantes).
        let calleLimpia = restante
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

    function normalizarFechaExcel(valor) {
        if (valor === null || valor === undefined || valor === '') return '';
        if (valor instanceof Date && !Number.isNaN(valor.getTime())) {
            const y = valor.getFullYear();
            const m = String(valor.getMonth() + 1).padStart(2, '0');
            const d = String(valor.getDate()).padStart(2, '0');
            return `${y}-${m}-${d}`;
        }
        if (typeof valor === 'number' && valor > 10000 && valor < 90000) {
            const utcDays = Math.floor(valor - 25569);
            const fecha = new Date(utcDays * 86400 * 1000);
            if (!Number.isNaN(fecha.getTime())) {
                return fecha.toISOString().slice(0, 10);
            }
        }
        const texto = limpiarTexto(valor);
        const iso = texto.match(/^(\d{4})[\/\-](\d{1,2})[\/\-](\d{1,2})/);
        if (iso) {
            return `${iso[1]}-${iso[2].padStart(2, '0')}-${iso[3].padStart(2, '0')}`;
        }
        const latam = texto.match(/^(\d{1,2})[\/\-](\d{1,2})[\/\-](\d{4})/);
        if (latam) {
            return `${latam[3]}-${latam[2].padStart(2, '0')}-${latam[1].padStart(2, '0')}`;
        }
        return texto;
    }

    const ALIAS_ENCABEZADOS = {
        fecha_registro: 'fecha_registro',
        fecha_ingreso: 'fecha_registro',
        fecha_de_ingreso: 'fecha_registro',
        ingreso: 'fecha_registro',
        fecha_alta: 'fecha_registro',
        nombre_completo: 'nombre_completo',
        nombre_del_empleado: 'nombre_completo',
        empleado: 'nombre_completo',
        nombre: 'nombre',
        nombres: 'nombre',
        apellidos: 'apellidos',
        apellido: 'apellidos',
        apellido_paterno: 'apellido_paterno',
        paterno: 'apellido_paterno',
        apellido_materno: 'apellido_materno',
        materno: 'apellido_materno',
        fecha_nacimiento: 'fecha_nacimiento',
        fecha_de_nacimiento: 'fecha_nacimiento',
        nacimiento: 'fecha_nacimiento',
        edad: 'edad',
        genero: 'genero',
        sexo: 'genero',
        estado_civil: 'estado_civil',
        edo_civil: 'estado_civil',
        nacionalidad: 'nacionalidad',
        curp: 'curp',
        rfc: 'rfc',
        nss: 'nss',
        imss: 'nss',
        numero_seguro_social: 'nss',
        tel_movil: 'tel_movil',
        telefono_movil: 'tel_movil',
        telefono: 'tel_movil',
        celular: 'tel_movil',
        tel: 'tel_movil',
        correo: 'correo',
        correo_electronico: 'correo',
        email: 'correo',
        e_mail: 'correo',
        domicilio: 'domicilio',
        direccion: 'domicilio',
        direccion_completa: 'domicilio',
        domicilio_completo: 'domicilio',
        codigo_postal: 'codigo_postal',
        cp: 'codigo_postal',
        c_p: 'codigo_postal',
        colonia: 'colonia',
        calle: 'calle',
        num_ext: 'num_ext',
        no_ext: 'num_ext',
        numero_exterior: 'num_ext',
        exterior: 'num_ext',
        num_int: 'num_int',
        no_int: 'num_int',
        numero_interior: 'num_int',
        interior: 'num_int',
        municipio: 'municipio',
        delegacion: 'municipio',
        alcaldia: 'municipio',
        ciudad: 'municipio',
        estado: 'estado',
        entidad: 'estado',
        nombre_emergencia: 'nombre_emergencia',
        contacto_emergencia: 'nombre_emergencia',
        parentesco_emergencia: 'parentesco_emergencia',
        parentesco: 'parentesco_emergencia',
        telefono_emergencia: 'telefono_emergencia',
        tel_emergencia: 'telefono_emergencia',
        no_empleado: 'no_empleado',
        numero_empleado: 'no_empleado',
        num_empleado: 'no_empleado',
        no_emp: 'no_empleado',
        emp: 'no_empleado',
        puesto: 'puesto',
        area: 'area',
        departamento: 'area',
        turno: 'turno',
        salario: 'salario',
        sueldo: 'salario',
        estatus: 'estatus',
        status: 'estatus',
    };

    function mapearCampoEncabezado(rawHeader) {
        const clave = normalizarClave(rawHeader);
        if (!clave) return '';
        if (ALIAS_ENCABEZADOS[clave]) return ALIAS_ENCABEZADOS[clave];
        for (const [alias, campo] of Object.entries(ALIAS_ENCABEZADOS)) {
            if (clave.includes(alias)) return campo;
        }
        return '';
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
        let columnasMapeadas = [];
        for (let i = 0; i < Math.min(filasRaw.length, 10); i += 1) {
            const row = filasRaw[i];
            if (!Array.isArray(row)) continue;
            const mapped = row.map(mapearCampoEncabezado);
            const reconocidas = mapped.filter(Boolean).length;
            if (reconocidas >= 2) {
                headerIdx = i;
                columnasMapeadas = mapped;
                break;
            }
        }
        if (headerIdx < 0) {
            throw new Error('No se reconocieron encabezados válidos en el Excel (ej. nombre_completo, nombre, apellidos, no_empleado).');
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
                if (limpiarTexto(val) === '') continue;
                if (campo === 'fecha_registro' || campo === 'fecha_nacimiento') {
                    rawObj[campo] = normalizarFechaExcel(val);
                } else {
                    rawObj[campo] = limpiarTexto(val);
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

            if (!nombreCompleto && !rawObj.no_empleado) continue;

            empleados.push({
                fecha_registro: rawObj.fecha_registro || '',
                nombre_completo: nombreCompleto,
                nombre,
                apellidos,
                fecha_nacimiento: rawObj.fecha_nacimiento || '',
                edad: rawObj.edad || '',
                genero: rawObj.genero || '',
                estado_civil: rawObj.estado_civil || '',
                nacionalidad: rawObj.nacionalidad || '',
                curp: rawObj.curp || '',
                rfc: rawObj.rfc || '',
                nss: rawObj.nss || '',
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
            `Actualizados: ${totalActualizados}` +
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
        parsearDomicilio,
        leerYNormalizarExcel,
        subirExcelListadoGeneral,
    };
})();
