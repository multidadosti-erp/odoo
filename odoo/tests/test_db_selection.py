import unittest
from unittest import mock

from odoo import http, tools
from odoo.service import db


class TestDatabaseSelection(unittest.TestCase):

    def test_single_database_requires_explicit_selection_without_db_name(self):
        request = mock.Mock()
        request.session.db = None
        with mock.patch.object(http, 'db_list', return_value=['neobambu']), \
                mock.patch.dict(tools.config.options, {'db_name': False}):
            self.assertIsNone(http.db_monodb(request))

    def test_fixed_single_database_is_selected(self):
        request = mock.Mock()
        request.session.db = None
        with mock.patch.object(http, 'db_list', return_value=['neobambu']), \
                mock.patch.dict(tools.config.options, {'db_name': 'neobambu'}):
            self.assertEqual('neobambu', http.db_monodb(request))

    def test_selected_session_is_preserved_without_db_name(self):
        request = mock.Mock()
        request.session.db = 'neobambu'
        with mock.patch.object(http, 'db_list', return_value=['neobambu']), \
                mock.patch.dict(tools.config.options, {'db_name': False}):
            self.assertEqual('neobambu', http.db_monodb(request))

    def test_multiple_databases_are_not_selected_automatically(self):
        request = mock.Mock()
        request.session.db = None
        with mock.patch.object(http, 'db_list', return_value=['first', 'second']), \
                mock.patch.dict(tools.config.options, {'db_name': 'first,second'}):
            self.assertIsNone(http.db_monodb(request))

    def test_incompatible_database_does_not_close_other_active_cursors(self):
        cursor = mock.Mock()
        active_cursor = mock.Mock()
        connection = mock.Mock()
        connection.cursor.return_value = cursor
        with mock.patch.object(db, 'db_connect', return_value=connection), \
                mock.patch.object(tools, 'table_exists', return_value=False), \
                mock.patch.object(db.odoo.sql_db, 'close_db', side_effect=lambda name: active_cursor.close()):
            self.assertEqual(['other_app'], db.list_db_incompatible(['other_app']))
        cursor.close.assert_called_once_with()
        active_cursor.close.assert_not_called()

    def test_database_check_failure_is_reported_as_incompatible(self):
        with mock.patch.object(db, 'db_connect', side_effect=RuntimeError('connection failed')), \
                mock.patch.object(db._logger, 'exception') as log_exception, \
                mock.patch.object(db.odoo.sql_db, 'close_db'):
            self.assertEqual(['unavailable'], db.list_db_incompatible(['unavailable']))
        log_exception.assert_called_once()

    def test_filter_keeps_only_compatible_databases(self):
        cursors = {name: mock.Mock() for name in ('odoo', 'other_app')}
        cursors['odoo'].fetchone.return_value = ('.'.join(map(str, db.version_info[:2])) + '.1',)
        connections = {name: mock.Mock() for name in cursors}
        for name, connection in connections.items():
            connection.cursor.return_value = cursors[name]
        with mock.patch.object(db, 'db_connect', side_effect=connections.get), \
                mock.patch.object(tools, 'table_exists', side_effect=lambda cursor, table: cursor is cursors['odoo']):
            self.assertEqual(['odoo'], db.filter_dbs_compatible(['odoo', 'other_app']))
