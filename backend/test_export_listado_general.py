import unittest
from unittest.mock import patch

import utily


class FakeCursor:
    def __init__(self):
        self.queries = []
        self.rows = []
        self.fetchone_results = []
        self.executed = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def execute(self, query, params=None):
        self.queries.append(query)
        self.executed.append((query, params))
        if 'FROM information_schema.columns' in query:
            self.rows = [
                ('fecha_registro',), ('nombre_completo',), ('fecha_nacimiento',),
                ('edad',), ('genero',), ('estado_civil',), ('nacionalidad',),
                ('procedencia',), ('curp',), ('rfc',), ('nss',), ('tel_movil',), ('correo',),
                ('codigo_postal',), ('colonia',), ('calle',), ('num_ext',),
                ('num_int',), ('municipio',), ('estado',), ('nombre_emergencia',),
                ('parentesco_emergencia',), ('telefono_emergencia',), ('estatus',),
            ]
        elif 'RETURNING id' in query:
            self.fetchone_results = [(501,)]
        else:
            self.rows = []
            self.fetchone_results = []

    def fetchone(self):
        if self.fetchone_results:
            return self.fetchone_results.pop(0)
        return None

    def fetchall(self):
        return self.rows


class FakeConnection:
    def __init__(self, cursor):
        self.fake_cursor = cursor

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def cursor(self):
        return self.fake_cursor

    def commit(self):
        pass


class ListadoGeneralTests(unittest.TestCase):
    def setUp(self):
        self.cursor = FakeCursor()
        self.connection = FakeConnection(self.cursor)
        self.client = utily.app.test_client()

    def exportar(self, query=''):
        with patch.object(utily, 'get_db_connection', return_value=self.connection):
            return self.client.get(f'/api/exportar-empleados/CHEONG_WOON{query}')

    def test_listado_general_includes_inactive_employees_without_time_limit(self):
        response = self.exportar('?todos=1')

        self.assertEqual(response.status_code, 200)
        query = next(sql for sql in self.cursor.queries if 'FROM registro AS r' in sql)
        self.assertNotIn("fecha_inactivo >= CURRENT_TIMESTAMP - INTERVAL '7 days'", query)

    def test_existing_employee_export_keeps_recent_inactive_filter(self):
        response = self.exportar()

        self.assertEqual(response.status_code, 200)
        query = next(sql for sql in self.cursor.queries if 'FROM registro AS r' in sql)
        self.assertIn("fecha_inactivo >= CURRENT_TIMESTAMP - INTERVAL '7 days'", query)

    def test_employee_export_uses_full_name_column(self):
        response = self.exportar()

        self.assertEqual(response.status_code, 200)
        query = next(sql for sql in self.cursor.queries if 'FROM registro AS r' in sql)
        self.assertIn('r.nombre_completo,', query)
        self.assertNotIn('r.apellido_paterno', query)
        self.assertNotIn('r.apellido_materno', query)

    def test_dividir_nombre_apellidos_y_export_listado_general(self):
        import io
        import openpyxl

        self.assertEqual(
            utily.dividir_nombre_apellidos('JUAN CARLOS PEREZ LOPEZ'),
            ('JUAN CARLOS', 'PEREZ LOPEZ'),
        )
        self.assertEqual(
            utily.dividir_nombre_apellidos('ANA FLORES'),
            ('ANA', 'FLORES'),
        )

        response = self.exportar('?todos=1')
        self.assertEqual(response.status_code, 200)
        wb = openpyxl.load_workbook(io.BytesIO(response.data))
        headers = [cell.value for cell in wb.active[1]]
        self.assertIn('nombre_completo', headers)
        self.assertIn('nombre', headers)
        self.assertIn('apellidos', headers)

        response_sin_todos = self.exportar()
        wb2 = openpyxl.load_workbook(io.BytesIO(response_sin_todos.data))
        headers2 = [cell.value for cell in wb2.active[1]]
        self.assertNotIn('nombre', headers2)
        self.assertNotIn('apellidos', headers2)

        response_activos = self.exportar('?solo_activos=1')
        self.assertEqual(response_activos.status_code, 200)
        query_activos = [q for q in self.cursor.queries if 'FROM registro AS r' in q][-1]
        self.assertIn("= 'ACTIVO'", query_activos)
        self.assertNotIn("'INACTIVO'", query_activos)
        wb_act = openpyxl.load_workbook(io.BytesIO(response_activos.data))
        headers_act = [cell.value for cell in wb_act.active[1]]
        self.assertIn('nombre', headers_act)
        self.assertIn('apellidos', headers_act)
        self.assertIn('lugar_nacimiento', headers_act)

    def test_importar_empleados_inserta_registros_y_deja_faltantes_en_blanco(self):
        with patch.object(utily, 'get_db_connection', return_value=self.connection):
            response = self.client.post(
                '/api/importar-empleados/CHEONG_WOON',
                json={
                    'empleados': [
                        {
                            'nombre': 'JUAN CARLOS',
                            'apellidos': 'PEREZ LOPEZ',
                            'no_empleado': '2050',
                            'genero': 'M',
                            'nacionalidad': 'MEXICANA',
                            'procedencia': 'MONTERREY, NL',
                            'codigo_postal': '66600',
                            'municipio': 'Apodaca',
                            'estado': 'Nuevo León',
                            'colonia': '',
                        }
                    ]
                },
            )
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertTrue(data['ok'])
        self.assertEqual(data['insertados'], 1)
        insert_reg = next(p for q, p in self.cursor.executed if 'INSERT INTO registro' in q)
        self.assertIn('JUAN CARLOS PEREZ LOPEZ', insert_reg)
        self.assertIn('MASCULINO', insert_reg)
        self.assertIn('MONTERREY, NL', insert_reg)
        self.assertIn('66600', insert_reg)

    def test_importar_empleados_deduplica_por_curp_rfc_nss_y_solo_llena_vacios(self):
        with patch.object(utily, 'get_db_connection', return_value=self.connection):
            response = self.client.post(
                '/api/importar-empleados/CHEONG_WOON',
                json={
                    'empleados': [
                        {
                            'nombre_completo': 'ANA MARIA FLORES',
                            'curp': 'FOMA900101MNL01',
                            'rfc': 'FOMA900101',
                            'nss': '',
                            'genero': 'F',
                        },
                        {
                            'nombre_completo': 'ANA MARIA FLORES CAMBIADO',
                            'curp': 'FOMA900101MNL01',
                            'rfc': 'FOMA900101XYZ',
                            'nss': '12345678901',
                            'genero': 'M',
                        },
                    ]
                },
            )
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data['insertados'], 1)
        self.assertEqual(data['actualizados'], 1)
        update_reg = next((q, p) for q, p in self.cursor.executed if 'UPDATE registro SET' in q)
        self.assertIn('nss = %s', update_reg[0])
        self.assertNotIn('nombre_completo = %s', update_reg[0])
        self.assertNotIn('genero = %s', update_reg[0])
        self.assertIn('12345678901', update_reg[1])


if __name__ == '__main__':
    unittest.main()
