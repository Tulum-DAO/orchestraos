"""Run explicitly: python3 -m unittest discover -s tests/people_resolver -v.
Every resolver case MUST fail until implementation; no expectedFailure/xfail masks it.
"""
import copy
import json
from pathlib import Path
import unittest
from resolver_stub import Principal, ScreeningVerdict, resolve

CORPUS = json.loads((Path(__file__).parent / 'fixtures/cases.json').read_text())

class FixtureAccess:
    def can_read(self, principal, record):
        return (principal.authenticated and principal.role in ('reader', 'service')
                and record['tenant_id'] == principal.tenant_id
                and record['client_scope'] in principal.client_scope
                and principal.id in record['readers']
                and principal.id in record['source'].get('readers', record['readers']))

class FixtureScreening:
    def verdict(self, source):
        return ScreeningVerdict(**source['screening'])

class ResolverContract(unittest.TestCase):
    pass


def make_test(case):
    def test(self):
        records = copy.deepcopy(case['records'])
        before = copy.deepcopy(records)
        principal = Principal(**{**case['principal'],
                                 'client_scope': tuple(case['principal']['client_scope'])})
        actual = resolve(copy.deepcopy(case['request']), principal=principal,
                         records=records, access=FixtureAccess(), screening=FixtureScreening())
        self.assertEqual(actual, case['expected'], case['id'])
        self.assertEqual(records, before, 'resolution must not rewrite sources or merge records')
    return test

for case in CORPUS['cases']:
    setattr(ResolverContract, 'test_' + case['id'], make_test(case))

if __name__ == '__main__':
    unittest.main()
