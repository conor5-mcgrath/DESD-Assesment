import os
import unittest
from unittest.mock import patch

from database import connect


class DatabaseConfigurationTests(unittest.TestCase):
    def test_connect_uses_database_url_from_environment(self) -> None:
        with (
            patch.dict(os.environ, {"DATABASE_URL": "postgresql://test/db"}),
            patch("database.psycopg.connect", return_value="connection") as driver,
        ):
            self.assertEqual(connect(), "connection")

        driver.assert_called_once_with("postgresql://test/db")

    def test_connect_requires_database_url(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "DATABASE_URL"):
                connect()


if __name__ == "__main__":
    unittest.main()
