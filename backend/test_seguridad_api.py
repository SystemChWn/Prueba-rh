import io
import unittest

import zxingcpp
from PIL import Image

import seguridad_api
import utily


class SeguridadApiTests(unittest.TestCase):
    def test_normalizar_permisos_acepta_seguridad(self):
        self.assertEqual(utily.normalizar_permisos(['SEGURIDAD']), ['seguridad'])

    def test_extraer_iniciales(self):
        self.assertEqual(seguridad_api.extraer_iniciales('Juan Pérez López'), 'JPL')
        self.assertEqual(seguridad_api.extraer_iniciales('Ana'), 'A')

    def test_generar_imagen_qr_permiso_es_legible_por_zxing(self):
        folio = 'JPL-20261127-1045'
        png = seguridad_api.generar_imagen_qr_permiso(
            nombre_completo='Juan Pérez López',
            no_empleado='1045',
            tipo_permiso='Salida',
            fecha_texto='27 de noviembre de 2026',
            folio=folio,
        )
        img = Image.open(io.BytesIO(png))
        codigos = zxingcpp.read_barcodes(img)
        self.assertTrue(codigos, 'El QR generado debe ser legible por zxingcpp')
        self.assertEqual(codigos[0].text, folio)

    def test_generar_imagen_tarjeta_chica(self):
        png = seguridad_api.generar_imagen_tarjeta_chica('Juan Pérez López', '1045')
        img = Image.open(io.BytesIO(png))
        self.assertEqual(img.size, (680, 310))

    def test_formatos_whatsapp_contienen_campos_clave(self):
        msg_ind = seguridad_api.formatear_mensaje_whatsapp('indisciplina', 'Juan', {'motivo': 'Llegada tarde'})
        self.assertIn('acumulación de 2 reportes', msg_ind)
        self.assertIn('Llegada tarde', msg_ind)

        msg_carta = seguridad_api.formatear_mensaje_whatsapp('carta-suspension', 'Ana', {'motivo': 'Falta'})
        self.assertIn('firmó la carta compromiso', msg_carta)

        msg_vac = seguridad_api.formatear_mensaje_whatsapp(
            'vacaciones', 'Luis', {'dias': 3, 'fecha_inicio': '2026-12-01', 'fecha_reingreso': '2026-12-03'}
        )
        self.assertIn('Días solicitados: 3', msg_vac)

        msg_inc = seguridad_api.formatear_mensaje_whatsapp(
            'incapacidad', 'Sofía', {'tipo_incapacidad': 'Riesgo de Trabajo', 'dias': 5, 'fecha_inicio': '2026-12-01', 'fecha_reingreso': '2026-12-05'}
        )
        self.assertIn('Tipo: Riesgo de Trabajo', msg_inc)
        self.assertIn('IMSS', msg_inc)

    def test_formatos_whatsapp_indisciplina_segunda_y_faltas(self):
        msg_ind2 = seguridad_api.formatear_mensaje_whatsapp(
            'indisciplina',
            'Juan',
            {'motivo': 'Defectos', 'numero_indisciplina': 2, 'tipo_incidencia': 'Indisciplina'},
        )
        self.assertIn('el segundo reporte de indisciplina', msg_ind2)
        self.assertIn('Has acumulado 2 reportes de indisciplina', msg_ind2)
        self.assertIn('Defectos', msg_ind2)

        msg_f1 = seguridad_api.formatear_mensaje_whatsapp(
            'indisciplina', 'Juan', {'motivo': 'FALTA INJUSTIFICADA', 'numero_falta': 1}
        )
        self.assertIn('Se detectó una falta de su parte', msg_f1)
        self.assertIn('acumular 2 faltas sin justificar es motivo de suspensión', msg_f1)

        msg_f2 = seguridad_api.formatear_mensaje_whatsapp(
            'indisciplina', 'Juan', {'motivo': 'FALTA INJUSTIFICADA', 'numero_falta': 2}
        )
        self.assertIn('Se detectó una segunda falta de su parte', msg_f2)
        self.assertIn('aplicación de la carta compromiso', msg_f2)

        msg_f3_susp = seguridad_api.formatear_mensaje_whatsapp(
            'indisciplina', 'Juan', {'motivo': 'FALTA INJUSTIFICADA', 'numero_falta': 3, 'accion_falta': 'suspension'}
        )
        self.assertIn('se aplicará la suspensión correspondiente', msg_f3_susp)

        msg_f3_baja = seguridad_api.formatear_mensaje_whatsapp(
            'indisciplina', 'Juan', {'motivo': 'FALTA INJUSTIFICADA', 'numero_falta': 3, 'accion_falta': 'baja'}
        )
        self.assertIn('formalizar el término de su relación laboral conforme al reglamento interno', msg_f3_baja)


if __name__ == '__main__':
    unittest.main()
