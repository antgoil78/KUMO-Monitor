"""Validate app authentication settings against the installed connector parser."""
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
import warnings

from snowflake.connector.connection_config import ConnectionConfig

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import config
import snowflake_client as sf


class ConnectorConfigurationTests(unittest.TestCase):
    def setUp(self):
        settings = patch.multiple(
            config,
            SNOWFLAKE_ACCOUNT="test-account",
            SNOWFLAKE_USER="local-user",
            SNOWFLAKE_PASSWORD="test-password",
            SNOWFLAKE_ROLE="SERVICE_OWNER",
            SNOWFLAKE_DATABASE="KUMO_DEV",
            SNOWFLAKE_SCHEMA="MONITOR_APP",
            SNOWFLAKE_WAREHOUSE="APP_WAREHOUSE",
            SNOWFLAKE_PASSCODE="",
            SNOWFLAKE_PASSCODE_IN_PASSWORD=False,
            SNOWFLAKE_LOGIN_TIMEOUT_SECONDS=9,
            SNOWFLAKE_NETWORK_TIMEOUT_SECONDS=19,
            SNOWFLAKE_SOCKET_TIMEOUT_SECONDS=7,
        )
        settings.start()
        self.addCleanup(settings.stop)

    def parse(self, **options):
        # Deprecated aliases still connect in 5.x; fail here before they reach SPCS.
        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)
            warnings.simplefilter("error", FutureWarning)
            parsed = ConnectionConfig.from_kwargs(**sf._connection_kwargs(**options))
            parsed.to_proto_options()
        self.assertFalse(parsed._extra, "Unknown connector parameters")
        self.assertEqual(parsed.login_timeout, 9)
        self.assertEqual(parsed.query_timeout, 19)
        self.assertEqual(parsed.request_timeout, 19)
        self.assertEqual(parsed.connect_timeout, 7)
        self.assertFalse(parsed.client_store_temporary_credential)
        return parsed

    def test_password_connection_uses_supported_parameters(self):
        with patch.object(sf, "_read_spcs_token", return_value=None):
            parsed = self.parse()
        self.assertEqual(parsed.user, "local-user")
        self.assertEqual(parsed.password, "test-password")
        self.assertEqual(parsed.database, "KUMO_DEV")
        self.assertEqual(parsed.warehouse, "APP_WAREHOUSE")

    def test_spcs_service_caller_and_forced_service_credentials(self):
        with patch.dict(os.environ, SNOWFLAKE_HOST="test.snowflakecomputing.com",
                        SNOWFLAKE_ACCOUNT="test-account"), \
             patch.object(sf, "_read_spcs_token", return_value="service-token"):
            service = self.parse()
            self.assertEqual(service.authenticator, "oauth")
            self.assertEqual(service.token, "service-token")
            self.assertEqual(service.role, "SERVICE_OWNER")
            handle = sf.set_ingress_user_token("caller-token")
            try:
                caller = self.parse(include_context=False, include_warehouse=False)
                self.assertEqual(caller.token, "service-token.caller-token")
                self.assertIsNone(caller.role)
                self.assertIsNone(caller.database)
                self.assertIsNone(caller.warehouse)
                forced = self.parse(force_service=True)
                self.assertEqual(forced.token, "service-token")
                self.assertEqual(forced.role, "SERVICE_OWNER")
            finally:
                sf.reset_ingress_user_token(handle)


if __name__ == "__main__":
    unittest.main()
