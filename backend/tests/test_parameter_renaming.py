import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import kumo_repository as repo


class ParameterRenamingTests(unittest.TestCase):
    def test_rename_only_changes_the_parameter_row_and_retains_its_stored_role(self):
        body = dict(instanceName='DEFAULT', originalGroup='ENVIRONMENT', originalKey='DATABASE',
                    parameterGroup='ENVIRONMENT', parameterKey='WAREHOUSE_DATABASE',
                    parameterValue='KUMO_DEV', valueType='STRING', activeFl=True,
                    parameterRole='SPOOFED_ROLE')
        with patch.object(repo, '_execute') as execute:
            repo.save_application_parameter(body)
        execute.assert_called_once()
        sql, binds = execute.call_args.args
        self.assertIn('UPDATE ', sql)
        self.assertNotIn('PARAMETER_ROLE', sql)
        self.assertNotIn('REPLACE(', sql)
        self.assertEqual((binds['original_key'], binds['parameter_key']), ('DATABASE', 'WAREHOUSE_DATABASE'))

    def test_loading_exposes_the_retained_role_for_the_settings_editor(self):
        with patch.object(repo, '_query', return_value=[dict(PARAMETER_KEY='RENAMED_DB', PARAMETER_ROLE='DATABASE')]):
            parameter = repo.load_application_parameters()[0]
        self.assertEqual((parameter['parameterKey'], parameter['parameterRole']), ('RENAMED_DB', 'DATABASE'))
