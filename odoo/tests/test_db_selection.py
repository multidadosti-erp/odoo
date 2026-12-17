import unittest
from unittest import mock

from odoo import http, tools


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
