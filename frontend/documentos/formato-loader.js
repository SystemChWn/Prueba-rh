(function () {
    const PORT = '8001';

    function buildEndpoints(idEmpleado) {
        const encodedId = encodeURIComponent(idEmpleado);
        const currentHost = window.location.hostname || 'localhost';
        const bases = ['', `http://${currentHost}:${PORT}`, `http://localhost:${PORT}`];
        const endpoints = [];

        bases.forEach((baseUrl) => {
            endpoints.push(`${baseUrl}/api/obtener-empleado/${encodedId}`);
            endpoints.push(`${baseUrl}/obtener-empleado/${encodedId}`);
        });

        return endpoints.filter((value, index, arr) => arr.indexOf(value) === index);
    }

    function getSessionBatchRecord(idEmpleado) {
        if (!idEmpleado) return null;
        try {
            const raw = sessionStorage.getItem('formatos_lote_empleados_v1');
            if (!raw) return null;
            const map = JSON.parse(raw);
            if (!map || typeof map !== 'object') return null;
            return map[String(idEmpleado)] || null;
        } catch (_) {
            return null;
        }
    }

    function getCacheRecord(idEmpleado) {
        if (!idEmpleado) return null;
        try {
            const manager = window.DataManager;
            if (manager && typeof manager.getEmpleados === 'function') {
                const empleados = manager.getEmpleados() || [];
                const found = empleados.find((item) => String(item.registro_id || '') === String(idEmpleado))
                    || empleados.find((item) => String(item.curp || '').toUpperCase() === String(idEmpleado).toUpperCase());
                if (found) return found;
            }
        } catch (_) {
            // continuar con sessionStorage
        }
        return getSessionBatchRecord(idEmpleado);
    }

    async function fetchConTimeout(url, timeoutMs = 5000) {
        const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
        const timerId = controller ? window.setTimeout(() => controller.abort(), timeoutMs) : null;
        try {
            return await fetch(url, controller ? { signal: controller.signal } : undefined);
        } finally {
            if (timerId !== null) window.clearTimeout(timerId);
        }
    }

    async function cargarEmpleadoFormato({ idEmpleado, cached, onData }) {
        const root = document.documentElement;
        root.dataset.formatoListo = '0';
        delete root.dataset.formatoError;

        const baseLocal = cached || getSessionBatchRecord(idEmpleado) || getCacheRecord(idEmpleado) || null;
        let aplicadoLocal = false;
        if (baseLocal && typeof onData === 'function') {
            try {
                onData(baseLocal);
                aplicadoLocal = Boolean(String(baseLocal.nombre_completo || '').trim());
            } catch (error) {
                console.warn('Error al aplicar datos locales al formato:', error);
            }
        }

        if (!idEmpleado) {
            root.dataset.formatoListo = '1';
            return baseLocal;
        }

        const endpoints = buildEndpoints(idEmpleado);
        let ultimoError = null;

        try {
            for (const endpoint of endpoints) {
                try {
                    const response = await fetchConTimeout(endpoint, 5000);
                    if (!response.ok) {
                        ultimoError = new Error(`HTTP ${response.status}`);
                        if (response.status === 404 && endpoint.startsWith('/')) {
                            // Probar la otra ruta (/api/obtener-empleado vs /obtener-empleado) o fallback
                            continue;
                        }
                        continue;
                    }

                    const data = await response.json();
                    const merged = { ...(baseLocal || {}), ...(data || {}) };
                    if (typeof onData === 'function') {
                        onData(merged);
                    }
                    root.dataset.formatoListo = '1';
                    return merged;
                } catch (error) {
                    ultimoError = error;
                }
            }

            if (!aplicadoLocal) {
                root.dataset.formatoError = ultimoError
                    ? `No se pudo consultar el empleado (${ultimoError.message}).`
                    : 'No se encontró información del empleado.';
            }
            return baseLocal;
        } finally {
            root.dataset.formatoListo = '1';
        }
    }

    window.FormatoLoader = {
        cargarEmpleadoFormato,
        getCacheRecord,
        getSessionBatchRecord,
    };
}());
