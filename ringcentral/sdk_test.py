import unittest
from .test import TestCase
from . import SDK
from .core import clean_decrypted, is_third, tostr


class TestSDK(TestCase):
    def test_instance(self):
        sdk = SDK('whatever', 'whatever', 'https://whatever')
        self.assertEqual(sdk.platform().create_url('/foo', add_server=True), 'https://whatever/restapi/v1.0/foo')

    def test_is_third(self):
        self.assertIs(is_third(), True)

    def test_tostr_decodes_utf8(self):
        self.assertEqual('café', tostr(b'caf\xc3\xa9'))

    def test_clean_decrypted_removes_control_characters_and_trims(self):
        self.assertEqual('foo bar\x11', clean_decrypted(' \x01foo \x10bar\x11 \n'))


if __name__ == '__main__':
    unittest.main()
